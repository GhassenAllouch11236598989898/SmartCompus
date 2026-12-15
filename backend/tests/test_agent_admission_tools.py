"""SA-76 — l'agent accompagne la préinscription et la prise de rendez-vous (sans décider ni agir à la place).

* intention « suivi de mes démarches » ; éligibilité avant la préparation d'une préinscription ; créneaux réels avant
  une demande de rendez-vous ;
* ``prepare_appointment`` sur un créneau : validé par un responsable sans saisir de date, le backend réserve le
  créneau s'il est encore libre (sinon ``failed`` motivé) ;
* un visiteur n'accède à aucune donnée de dossier.

Base PostgreSQL réelle (transaction annulée) ; LLM et embeddings factices (le LLM factice renvoie « Réponse. »,
les faits vérifiés sont donc contrôlés dans ``tool_calls`` / la réponse du backend).
"""

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.agents.intents import Intent, classify_rules
from app.agents.messages import text
from app.agents.state import AgentContext
from app.agents.tools.admission import check_preinscription_eligibility, get_application_status
from app.agents.tools.process import AppointmentArgs, prepare_appointment
from app.agents.tools.registry import REGISTRY
from app.llm.client import FakeLLMClient
from app.llm.memory import ConversationMemory
from app.models import AgentActionRequest, Appointment, AppointmentSlot, Conversation
from app.rag.embeddings import FakeEmbeddings
from app.services.sessions import create_guest_session
from test_agent_actions import AGENT, api, new_session  # noqa: F401 (fixture)

SLOTS = "/api/v1/dossiers/me/rendez-vous/creneaux"


def say(api, headers, message: str) -> dict:
    r = api.post(f"{AGENT}/messages", json={"content": message}, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


def calls(body) -> list[tuple[str, str]]:
    return [(c["tool"], c["status"]) for c in body["tool_calls"] if c["agent"] != "profile"]


@pytest.fixture
def ctx_for(db: Session, user_by_email):
    def _make(who: str | None) -> AgentContext:
        return AgentContext(db=db, llm=FakeLLMClient(), embedder=FakeEmbeddings(),
                            conversation=create_guest_session(db)[1], memory=ConversationMemory(),
                            user=user_by_email(who) if who else None, extras={"language": "fr"})

    return _make


# ------------------------------------------------------------------ intentions
@pytest.mark.parametrize(("message", "intent"), [
    ("Où en est ma préinscription ?", Intent.application_status),
    ("Je voudrais connaître le statut de ma candidature", Intent.application_status),
    ("mes rendez-vous", Intent.application_status),
    ("win wselt el dossier mte3i ?", Intent.application_status),
    ("Je veux m'inscrire en licence", Intent.preinscription),
    ("Je veux un rendez-vous", Intent.appointment),
    ("Comment constituer mon dossier ?", Intent.document_question),
])
def test_status_intent(message, intent):
    assert classify_rules(message).intent == intent


def test_registry_has_accompaniment_tools():
    for name in ("check_preinscription_eligibility", "list_appointment_slots", "get_application_status"):
        assert REGISTRY.get(name).agent == "action" and REGISTRY.get(name).kind.value == "read"


# ------------------------------------------------------------------ suivi
def test_status_for_candidate(api, auth):
    headers = {**new_session(api), **auth("yasmine.candidat")}
    body = say(api, headers, "Où en est ma préinscription ?")
    assert body["intent"] == "application_status"
    assert calls(body) == [("get_application_status", "ok")]


def test_status_tool_reads_only_own_dossier(ctx_for):
    result = get_application_status.handler(ctx_for("yasmine.candidat"), get_application_status.args_model())
    assert result.status == "ok"
    assert any("Licence en Informatique" in f and "soumise" in f for f in result.facts)
    assert any(f.startswith("Rendez-vous (entretien d'admission)") for f in result.facts)
    assert [p["status"] for p in result.data["preinscriptions"]] == ["submitted"]
    empty = get_application_status.handler(ctx_for("karim.candidat"), get_application_status.args_model())
    assert "Aucune préinscription enregistrée pour le moment." in empty.facts


def test_visitor_has_no_dossier_access(api, ctx_for, program_id):
    body = say(api, new_session(api), "Où en est ma préinscription ?")
    assert calls(body) == [("get_application_status", "refused")]
    assert text("login_required_status", "fr") in body["reply"]["content"]
    args = check_preinscription_eligibility.args_model(formation_id=program_id("IIT-ING-GI"))
    assert check_preinscription_eligibility.handler(ctx_for(None), args).status == "refused"


# ------------------------------------------------------------------ préinscription accompagnée
def test_eligibility_checked_before_preparing(api, auth):
    headers = {**new_session(api), **auth("karim.candidat")}
    body = say(api, headers, "Je veux m'inscrire au cycle ingénieur génie informatique")
    assert calls(body) == [("check_preinscription_eligibility", "ok"), ("prepare_preinscription", "needs_confirmation")]


def test_eligibility_facts(ctx_for, program_id):
    args = check_preinscription_eligibility.args_model(formation_id=program_id("IIT-PREPA-MP"))
    result = check_preinscription_eligibility.handler(ctx_for("salma.candidat"), args)
    assert result.status == "ok" and result.data["eligibility"]["verdict"] == "to_verify"
    assert result.facts[0].startswith("Contrôle indicatif pour « Cycle préparatoire intégré (DEMO) »")
    assert any("à vérifier par l'établissement" in f for f in result.facts)


def test_visitor_preinscription_unchanged(api):
    body = say(api, new_session(api), "Je veux m'inscrire en licence informatique")
    assert calls(body) == [("prepare_preinscription", "needs_confirmation")]


# ------------------------------------------------------------------ rendez-vous accompagné
def test_slots_listed_before_appointment_request(api, auth):
    body = say(api, {**new_session(api), **auth("karim.candidat")}, "Je veux un rendez-vous à l'IIT")
    assert calls(body) == [("list_appointment_slots", "ok"), ("prepare_appointment", "needs_confirmation")]


def test_no_slot_message(ctx_for, db: Session):
    db.query(AppointmentSlot).update({"status": "closed"})
    tool = REGISTRY.get("list_appointment_slots")
    result = tool.handler(ctx_for("karim.candidat"), tool.args_model(institution="IIT"))
    assert result.status == "not_found" and result.notices == [text("no_slots", "fr")]


def test_slot_request_executed_on_validation(api, auth, ctx_for, db: Session):
    slot = db.scalars(select(AppointmentSlot).where(AppointmentSlot.purpose == "orientation")
                      .order_by(AppointmentSlot.starts_at)).first()
    session = new_session(api)
    # Demande sur un créneau précis préparée par l'outil, dans la conversation de la session
    conversation_id = say(api, session, "Bonjour")["conversation_id"]
    ctx = ctx_for(None)
    ctx.conversation = db.get(Conversation, conversation_id)
    result = prepare_appointment.handler(ctx, AppointmentArgs(slot_id=slot.id))
    assert result.status == "needs_confirmation"
    action = result.actions[0]
    assert action["payload"] == {"slot_id": slot.id} and action["institution"] == "IIT"
    assert f"créneau n° {slot.id}" in result.notices[0]

    karim = {**session, **auth("karim.candidat")}
    aid = action["action_id"]
    assert api.post(f"{AGENT}/actions/{aid}/confirmer", headers=karim).status_code == 200
    r = api.post(f"{AGENT}/actions/{aid}/valider", json={}, headers=auth("responsable.iit"))
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "executed"
    appointment = db.get(Appointment, db.get(AgentActionRequest, aid).result_entity_id)
    assert appointment.slot_id == slot.id and appointment.scheduled_at == slot.starts_at
    assert appointment.organizer_id == slot.organizer_id and appointment.purpose.value == "orientation"
    # le créneau n'est plus proposé
    assert slot.id not in [s["id"] for s in api.get(SLOTS, headers=auth("salma.candidat")).json()]
    again = prepare_appointment.handler(ctx, AppointmentArgs(slot_id=slot.id))
    assert again.status == "refused" and again.notices == [text("slot_unavailable", "fr")]
    assert again.follow_up[0].tool == "list_appointment_slots"


def test_slot_taken_before_validation_fails_cleanly(api, auth, ctx_for, db: Session):
    slot = db.scalars(select(AppointmentSlot).where(AppointmentSlot.purpose == "orientation")
                      .order_by(AppointmentSlot.starts_at)).first()
    session = new_session(api)
    conversation_id = say(api, session, "Bonjour")["conversation_id"]
    ctx = ctx_for(None)
    ctx.conversation = db.get(Conversation, conversation_id)
    aid = prepare_appointment.handler(ctx, AppointmentArgs(slot_id=slot.id)).actions[0]["action_id"]
    assert api.post(f"{AGENT}/actions/{aid}/confirmer", headers={**session, **auth("karim.candidat")}
                    ).status_code == 200
    # un autre candidat réserve le créneau entre-temps
    assert api.post("/api/v1/dossiers/me/rendez-vous", json={"slot_id": slot.id},
                    headers=auth("salma.candidat")).status_code == 201
    r = api.post(f"{AGENT}/actions/{aid}/valider", json={}, headers=auth("responsable.iit"))
    assert r.status_code == 200 and r.json()["status"] == "failed"
    assert "déjà été réservé" in db.get(AgentActionRequest, aid).failure_reason


# ------------------------------------------------------------------ SA-79 : l'agent oriente vers l'entretien en ligne
def test_quiz_points_to_online_interview(ctx_for):
    tool = REGISTRY.get("generate_candidate_quiz")
    result = tool.handler(ctx_for("yasmine.candidat"), tool.args_model())
    assert result.status == "ok" and "Licence en Informatique" in result.facts[0]
    assert "Licence en Informatique" in result.notices[0]
    none = tool.handler(ctx_for("karim.candidat"), tool.args_model())
    assert none.status == "not_found" and none.notices == [text("quiz_unavailable", "fr")]
    assert tool.handler(ctx_for(None), tool.args_model()).status == "refused"
