"""SA-62 — API ``POST /agent/messages`` et ``GET /agent/outils`` : les 7 scénarios du cahier des charges.

Base PostgreSQL réelle (transaction annulée) ; LLM et embeddings factices (aucun réseau)."""

from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.llm.client import FakeLLMClient, get_llm_client
from app.main import create_app
from app.models import Appointment, Candidate, Preinscription, Recommendation
from app.rag.embeddings import FakeEmbeddings, get_embedding_client

URL = "/api/v1/agent/messages"


@pytest.fixture
def llm() -> FakeLLMClient:
    return FakeLLMClient(responder=lambda msgs: "Réponse rédigée à partir des faits vérifiés.")


@pytest.fixture
def embedder() -> FakeEmbeddings:
    return FakeEmbeddings()


@pytest.fixture
def api(db: Session, llm, embedder) -> Iterator[TestClient]:
    app = create_app()
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_llm_client] = lambda: llm
    app.dependency_overrides[get_embedding_client] = lambda: embedder
    with TestClient(app) as c:
        yield c


@pytest.fixture
def session(api) -> dict[str, str]:
    return {"X-Session-Token": api.post("/api/v1/sessions").json()["session_token"]}


def ask(api, headers, content):
    r = api.post(URL, json={"content": content}, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


def called(body):
    return [(c["tool"], c["status"]) for c in body["tool_calls"] if c["agent"] != "profile"]


def test_session_required_and_validation(api, session, auth):
    assert api.post(URL, json={"content": "aslema"}).status_code == 401
    assert api.post(URL, json={"content": "aslema"}, headers={"X-Session-Token": "faux"}).status_code == 401
    bad_jwt = {**session, "Authorization": "Bearer invalide"}
    assert api.post(URL, json={"content": "aslema"}, headers=bad_jwt).status_code == 401
    assert api.post(URL, json={"content": ""}, headers=session).status_code == 422
    assert api.post(URL, json={"content": "x" * 2001}, headers=session).status_code == 422
    assert api.post(URL, json={"content": "aslema", "role": "admin"}, headers=session).status_code == 200


def test_scenario_1_admission_conditions(api, session):
    body = ask(api, session, "Quelles sont les conditions d'admission en licence informatique ?")
    assert body["intent"] == "program_info" and body["intent_source"] == "rules" and body["plan_source"] == "rules"
    assert called(body) == [("get_admission_conditions", "ok")]
    assert body["sources"][0]["kind"] == "catalogue" and body["sources"][0]["code"] == "IIT-LIC-INFO"
    assert body["answer_source"] == "llm" and body["reply"]["sender"] == "assistant"
    assert body["trace"][0] == "understand" and body["trace"][-1] == "respond"


def test_scenario_2_comparison(api, session):
    body = ask(api, session, "chnowa el far9 bin el licence info w el prepa ?")
    assert body["intent"] == "comparison" and called(body) == [("compare_formations", "ok")]
    assert {s["code"] for s in body["sources"]} == {"IIT-LIC-INFO", "IIT-PREPA-MP"}


def test_scenario_3_recommendations_for_visitor_profile(api, session, db):
    body = ask(api, session, "3andi bac math, moyenne 15, w nheb l'intelligence artificielle, chnowa ynesbni ?")
    assert body["intent"] == "orientation"
    assert body["recommendations"] and all(r["review_status"] == "pending" for r in body["recommendations"])
    assert body["memory"]["profile"]["moyenne"] == "15"
    ids = [r["recommendation_id"] for r in body["recommendations"]]
    recs = db.scalars(select(Recommendation).where(Recommendation.id.in_(ids))).all()
    assert all(r.candidate_id is None and r.conversation_id == body["conversation_id"] for r in recs)


def test_scenario_3_authenticated_candidate_uses_own_profile(api, session, auth, user_by_email, db):
    headers = {**session, **auth("amine.candidat")}
    body = ask(api, headers, "Quelle formation me convient ?")
    assert body["missing_profile_fields"] == [] and body["next_question"] is None
    amine = db.scalars(select(Candidate).where(Candidate.user_id == user_by_email("amine.candidat").id)).one()
    recs = db.scalars(select(Recommendation).where(
        Recommendation.id.in_([r["recommendation_id"] for r in body["recommendations"]]))).all()
    assert recs and all(r.candidate_id == amine.id for r in recs)


def test_scenario_4_preinscription_is_prepared_not_executed(api, session, db):
    before = (db.scalar(select(func.count()).select_from(Preinscription)),
              db.scalar(select(func.count()).select_from(Appointment)))
    body = ask(api, session, "Je veux m'inscrire en licence informatique")
    assert called(body) == [("prepare_preinscription", "needs_confirmation")]
    action = body["actions"][0]
    assert action["type"] == "preinscription" and action["status"] == "proposed"
    assert action["requires"] == ["candidate_confirmation", "staff_validation"]
    assert "PAS encore une préinscription" in body["reply"]["content"]
    after = (db.scalar(select(func.count()).select_from(Preinscription)),
             db.scalar(select(func.count()).select_from(Appointment)))
    assert after == before


def test_scenario_5_several_tools_in_one_request(api, session):
    body = ask(api, session, "Je veux m'inscrire en licence info, combien ça coûte ?")
    assert called(body) == [("prepare_preinscription", "needs_confirmation"), ("get_tuition_fees", "ok")]
    assert body["trace"].count("supervisor") >= 3  # information puis action, coordonnés par le Supervisor


def test_scenario_6_ambiguous_request(api, session):
    body = ask(api, session, "Je veux m'inscrire")
    assert called(body) == [("list_formations", "ok")] and not body["actions"]
    assert body["reply"]["content"].startswith("De quelle formation s'agit-il ?")


def test_scenario_7_unavailable_tools(api, session, embedder, llm):
    embedder.fail = True
    body = ask(api, session, "Quels documents faut-il pour l'équivalence ?")
    assert called(body) == [("search_official_documents", "unavailable")]
    assert "momentanément indisponible" in body["reply"]["content"]
    body = ask(api, session, "Je veux passer le QCM")
    assert called(body) == [("generate_candidate_quiz", "refused")]  # visiteur : se connecter (SA-79)
    llm.fail = True  # LLM en panne : réponse construite par le backend à partir des faits vérifiés
    body = ask(api, session, "9adech el licence info ?")
    assert body["answer_source"] == "template" and "TND" in body["reply"]["content"]


def test_agent_turn_visible_in_chat_history(api, session):
    ask(api, session, "aslema")
    history = api.get("/api/v1/chat/messages", headers=session).json()["messages"]
    assert [m["sender"] for m in history] == ["user", "assistant"]


def test_list_tools(api):
    r = api.get("/api/v1/agent/outils")
    assert r.status_code == 200
    tools = {t["name"]: t for t in r.json()}
    assert len(tools) == 19 and tools["prepare_preinscription"]["kind"] == "write"
    assert tools["get_tuition_fees"]["parameters"]["required"] == ["formation_id"]
