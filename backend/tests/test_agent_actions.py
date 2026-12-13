"""SA-63 — Validation humaine des actions de l'agent : proposition → confirmation du candidat → validation d'un
responsable de son périmètre → exécution par le backend. Migration 0006 : contraintes, triggers et droits.

Base PostgreSQL réelle (transaction annulée) ; LLM et embeddings factices."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.llm.client import FakeLLMClient, get_llm_client
from app.main import create_app
from app.models import (
    AgentActionRequest,
    Appointment,
    AuditLog,
    Candidate,
    Conversation,
    Preinscription,
    StatusHistory,
)
from app.models.agent import AgentActionStatus
from app.rag.embeddings import FakeEmbeddings, get_embedding_client

AGENT = "/api/v1/agent"


@pytest.fixture
def api(db: Session) -> Iterator[TestClient]:
    app = create_app()
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_llm_client] = lambda: FakeLLMClient(responder=lambda m: "Réponse.")
    app.dependency_overrides[get_embedding_client] = lambda: FakeEmbeddings()
    with TestClient(app) as c:
        yield c


def new_session(api) -> dict[str, str]:
    return {"X-Session-Token": api.post("/api/v1/sessions").json()["session_token"]}


def propose(api, session, message="Je veux m'inscrire en licence informatique") -> dict:
    body = api.post(f"{AGENT}/messages", json={"content": message}, headers=session).json()
    assert body["actions"], body
    return body["actions"][0]


def candidate_id(db, user_by_email, local):
    return db.scalar(select(Candidate.id).where(Candidate.user_id == user_by_email(local).id))


def in_one_hour() -> str:
    return (datetime.now(UTC) + timedelta(hours=1)).isoformat()


# ------------------------------------------------------------------ cycle complet
def test_full_flow_preinscription_executed_by_backend(api, db, auth, user_by_email):
    session = new_session(api)
    action = propose(api, session)
    assert action["status"] == "proposed" and action["action_id"]
    aid = action["action_id"]
    assert [a["id"] for a in api.get(f"{AGENT}/actions", headers=session).json()] == [aid]

    # un visiteur non authentifié ne peut pas confirmer ; le responsable ne peut pas valider avant confirmation
    assert api.post(f"{AGENT}/actions/{aid}/confirmer", headers=session).status_code == 401
    assert api.post(f"{AGENT}/actions/{aid}/valider", json={}, headers=auth("responsable.iit")).status_code == 409

    amine = {**session, **auth("amine.candidat")}
    r = api.post(f"{AGENT}/actions/{aid}/confirmer", headers=amine)
    assert r.status_code == 200 and r.json()["status"] == "confirmed"
    amine_id = candidate_id(db, user_by_email, "amine.candidat")
    conversation = db.get(Conversation, db.get(AgentActionRequest, aid).conversation_id)
    assert conversation.candidate_id == amine_id and conversation.attached_at is not None

    before = db.scalar(select(func.count()).select_from(Preinscription))
    r = api.post(f"{AGENT}/actions/{aid}/valider", json={"comment": "Dossier conforme"},
                 headers=auth("responsable.iit"))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "executed" and body["result_entity_type"] == "preinscriptions"
    pre = db.get(Preinscription, body["result_entity_id"])
    assert pre.status.value == "submitted" and pre.submitted_at is not None
    assert db.scalar(select(func.count()).select_from(Preinscription)) == before + 1

    statuses = db.scalars(select(StatusHistory.new_status).where(
        StatusHistory.entity_type == "agent_action_requests", StatusHistory.entity_id == aid)
        .order_by(StatusHistory.id)).all()
    assert statuses == ["proposed", "confirmed", "approved", "executed"]
    events = db.scalars(select(AuditLog.action).where(AuditLog.entity_type == "agent_action_requests",
                                                      AuditLog.entity_id == aid).order_by(AuditLog.id)).all()
    assert events == ["agent_action.propose", "agent_action.confirm", "agent_action.approve", "agent_action.execute"]
    assert api.post(f"{AGENT}/actions/{aid}/valider", json={}, headers=auth("responsable.iit")).status_code == 409


def test_execution_failure_is_reported_not_hidden(api, db, auth):
    session = new_session(api)
    aid = propose(api, session)["action_id"]
    yasmine = {**session, **auth("yasmine.candidat")}  # déjà préinscrite en licence info (seed)
    assert api.post(f"{AGENT}/actions/{aid}/confirmer", headers=yasmine).status_code == 200
    body = api.post(f"{AGENT}/actions/{aid}/valider", json={}, headers=auth("responsable.iit")).json()
    assert body["status"] == "failed" and "existe déjà" in body["failure_reason"]
    assert body["result_entity_id"] is None


def test_appointment_requires_schedule_and_creates_dossier(api, db, auth, user_by_email):
    session = new_session(api)
    action = propose(api, session, "nheb maw3ed m3a l'ISB")
    assert action["type"] == "appointment" and action["institution"] == "ISB"
    aid = action["action_id"]
    assert api.post(f"{AGENT}/actions/{aid}/confirmer", headers={**session, **auth("yasmine.candidat")}).status_code == 200
    reviewer = auth("responsable.entretien")
    assert api.post(f"{AGENT}/actions/{aid}/valider", json={}, headers=reviewer).status_code == 422
    past = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    assert api.post(f"{AGENT}/actions/{aid}/valider", json={"scheduled_at": past, "mode": "on_site"},
                    headers=reviewer).status_code == 422
    r = api.post(f"{AGENT}/actions/{aid}/valider",
                 json={"scheduled_at": in_one_hour(), "mode": "on_site", "location": "ISB — bureau des admissions"},
                 headers=reviewer)
    assert r.status_code == 200 and r.json()["status"] == "executed", r.text
    appointment = db.get(Appointment, r.json()["result_entity_id"])
    assert appointment.organizer_id == user_by_email("responsable.entretien").id
    assert appointment.status.value == "scheduled"


# ------------------------------------------------------------------ autorisations
def test_only_reviewers_of_the_right_institution_can_validate(api, auth):
    session = new_session(api)
    aid = propose(api, session)["action_id"]  # action IIT
    assert api.post(f"{AGENT}/actions/{aid}/confirmer", headers={**session, **auth("amine.candidat")}).status_code == 200
    for local in ("responsable.isb", "responsable.entretien"):  # hors périmètre (préinscription IIT)
        assert api.post(f"{AGENT}/actions/{aid}/valider", json={}, headers=auth(local)).status_code == 403
    for local in ("admin", "direction", "amine.candidat"):  # rôle insuffisant : décision réservée aux responsables
        assert api.post(f"{AGENT}/actions/{aid}/valider", json={}, headers=auth(local)).status_code == 403
    assert api.post(f"{AGENT}/actions/{aid}/valider", json={}).status_code == 401
    assert api.post(f"{AGENT}/actions/{aid}/rejeter", json={"comment": "no"}, headers=auth("responsable.iit")) \
        .status_code == 422
    r = api.post(f"{AGENT}/actions/{aid}/rejeter", json={"comment": "Pièces manquantes"},
                 headers=auth("responsable.iit"))
    assert r.status_code == 200 and r.json()["status"] == "rejected"
    assert api.post(f"{AGENT}/actions/{aid}/valider", json={}, headers=auth("responsable.iit")).status_code == 409


def test_candidate_cannot_touch_another_candidates_request(api, auth):
    session_a = new_session(api)
    aid = propose(api, session_a)["action_id"]
    session_b = new_session(api)
    # autre session : la demande n'existe pas pour elle
    assert api.post(f"{AGENT}/actions/{aid}/confirmer",
                    headers={**session_b, **auth("yasmine.candidat")}).status_code == 404
    assert api.post(f"{AGENT}/actions/{aid}/annuler", headers=session_b).status_code == 404
    assert aid not in [a["id"] for a in api.get(f"{AGENT}/actions", headers=session_b).json()]
    # A confirme : la conversation lui est rattachée, B ne peut plus l'utiliser avec son compte
    assert api.post(f"{AGENT}/actions/{aid}/confirmer", headers={**session_a, **auth("amine.candidat")}) \
        .status_code == 200
    stolen = {**session_a, **auth("yasmine.candidat")}
    assert api.post(f"{AGENT}/messages", json={"content": "aslema"}, headers=stolen).status_code == 403
    assert aid not in [a["id"] for a in api.get(f"{AGENT}/actions", headers=auth("yasmine.candidat")).json()]
    assert aid in [a["id"] for a in api.get(f"{AGENT}/actions", headers=auth("amine.candidat")).json()]


def test_staff_listing_is_scoped(api, auth):
    session = new_session(api)
    iit = propose(api, session)["action_id"]
    isb = propose(api, session, "nheb maw3ed m3a l'ISB")["action_id"]
    seen = lambda local: {a["id"] for a in api.get(f"{AGENT}/actions", headers=auth(local)).json()}  # noqa: E731
    assert iit in seen("responsable.iit") and isb not in seen("responsable.iit")
    assert isb in seen("responsable.isb") and iit not in seen("responsable.isb")
    assert isb in seen("responsable.entretien") and iit not in seen("responsable.entretien")
    assert api.get(f"{AGENT}/actions").status_code == 401
    assert api.get(f"{AGENT}/actions", headers=auth("admin")).status_code == 403


def test_staff_cannot_prepare_actions_through_the_agent(api, auth):
    session = new_session(api)
    body = api.post(f"{AGENT}/messages", json={"content": "Je veux m'inscrire en licence informatique"},
                    headers={**session, **auth("responsable.iit")}).json()
    assert body["tool_calls"][-1]["status"] == "refused" and not body["actions"]
    assert "candidat lui-même" in body["reply"]["content"]


# ------------------------------------------------------------------ cycle de vie
def test_cancel_duplicates_and_expiry(api, db, auth):
    session = new_session(api)
    first = propose(api, session)["action_id"]
    assert propose(api, session)["action_id"] == first  # pas de doublon tant que la demande est ouverte
    r = api.post(f"{AGENT}/actions/{first}/annuler", headers=session)
    assert r.status_code == 200 and r.json()["status"] == "cancelled"
    assert api.post(f"{AGENT}/actions/{first}/annuler", headers=session).status_code == 409
    second = propose(api, session)["action_id"]
    assert second != first
    action = db.get(AgentActionRequest, second)
    action.created_at = datetime.now(UTC) - timedelta(days=5)
    action.expires_at = datetime.now(UTC) - timedelta(days=1)
    db.flush()
    r = api.post(f"{AGENT}/actions/{second}/confirmer", headers={**session, **auth("amine.candidat")})
    assert r.status_code == 409
    assert db.get(AgentActionRequest, second).status == AgentActionStatus.expired


# ------------------------------------------------------------------ base de données (migration 0006)
def test_db_constraints_enforce_the_workflow(api, db, user_by_email):
    aid = propose(api, new_session(api))["action_id"]
    action = db.get(AgentActionRequest, aid)
    for status in (AgentActionStatus.executed,    # exécution sans résultat ni relecture
                   AgentActionStatus.confirmed,   # confirmation sans candidat
                   AgentActionStatus.rejected):   # rejet sans relecteur
        with pytest.raises(IntegrityError), db.begin_nested():
            action.status = status
            db.flush()
        db.refresh(action)
    admin_id = user_by_email("admin").id
    with pytest.raises(DBAPIError), db.begin_nested():  # un admin (ou l'agent) ne peut pas être relecteur
        action.reviewed_by = admin_id
        db.flush()


def test_table_privileges(db, owner_db, ai_engine):
    with pytest.raises(DBAPIError), db.begin_nested():
        db.execute(text("DELETE FROM agent_action_requests"))
    # même le propriétaire des tables ne peut pas supprimer une demande (trigger prevent_delete)
    owner_db.execute(text("INSERT INTO conversations (session_token_hash) VALUES (repeat('a', 64))"))
    inserted = owner_db.execute(text(
        "INSERT INTO agent_action_requests (conversation_id, action_type, institution_id, expires_at) "
        "SELECT (SELECT max(id) FROM conversations), 'appointment', i.id, now() + interval '1 day' "
        "FROM institutions i LIMIT 1")).rowcount
    assert inserted == 1
    with pytest.raises(DBAPIError, match="(?i)suppression"), owner_db.begin_nested():
        owner_db.execute(text("DELETE FROM agent_action_requests"))
    with ai_engine.connect() as conn, pytest.raises(DBAPIError):
        conn.execute(text("SELECT * FROM agent_action_requests"))
    privileges = set(owner_db.scalars(text(
        "SELECT privilege_type FROM information_schema.role_table_grants "
        "WHERE table_name = 'agent_action_requests' AND grantee = 'smartcampus_app'")))
    assert privileges == {"SELECT", "INSERT", "UPDATE"}
