"""SA-61 — Architecture agentique : intentions, plan du Supervisor, routage LangGraph, erreurs et limites.

Base PostgreSQL réelle (seed DEMO, transaction annulée) ; LLM et embeddings factices (aucun réseau).
"""

import dataclasses
import json

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.agents import supervisor as supervisor_module
from app.agents.graph import mermaid
from app.agents.intents import Intent, classify, classify_llm, classify_rules
from app.agents.messages import lang_key, text
from app.agents.tools.registry import REGISTRY
from app.agents.orientation import level_rank, missing_fields, rank_programs
from app.agents.programs import resolve_programs
from app.agents.service import run_agent
from app.agents.supervisor import build_plan, next_route
from app.core.config import get_settings
from app.core.errors import ConflictError, UnprocessableError
from app.llm.client import FakeLLMClient
from app.models import Conversation, Message, Recommendation
from app.models.applications import ConversationStatus
from app.rag.embeddings import FakeEmbeddings
from app.services.sessions import create_guest_session

FACTS_ECHO = "Réponse rédigée à partir des faits."


@pytest.fixture
def conversation(db: Session) -> Conversation:
    return create_guest_session(db)[1]


@pytest.fixture
def llm() -> FakeLLMClient:
    return FakeLLMClient(responder=lambda msgs: FACTS_ECHO)


def tools(state, *, include_profile=False):
    return [c["tool"] for c in state["tool_calls"] if include_profile or c["agent"] != "profile"]


def turn(db, conversation, message, *, llm=None, embedder=None, user=None):
    return run_agent(db, llm or FakeLLMClient(responder=lambda m: FACTS_ECHO), embedder or FakeEmbeddings(),
                     conversation, message, user=user)


# ------------------------------------------------------------------ intentions
@pytest.mark.parametrize(("message", "expected"), [
    ("Quels sont les frais de la licence informatique ?", Intent.program_info),
    ("9adech el flous mta3 el licence info ?", Intent.program_info),
    ("قداش الفلوس متاع البريبا ؟", Intent.program_info),
    ("Je veux m'inscrire en licence informatique", Intent.preinscription),
    ("nheb nsajel fel prepa", Intent.preinscription),
    ("نحب نسجل في الليسانس", Intent.preinscription),
    ("Je voudrais un rendez-vous avec un conseiller", Intent.appointment),
    ("nheb maw3ed m3a responsable", Intent.appointment),
    ("Je veux passer le QCM", Intent.quiz),
    ("Quelle formation me convient ?", Intent.orientation),
    ("chnowa ynesbni ?", Intent.orientation),
    ("شنوة تنصحني نقرا ؟", Intent.orientation),
    ("Quand puis-je déposer ma candidature ?", Intent.document_question),
    ("Quelles pièces faut-il pour l'équivalence ?", Intent.document_question),
    ("aslema", Intent.greeting),
    ("Bonjour", Intent.greeting),
    ("chkoun rbe7 el match ?", Intent.out_of_scope),
])
def test_rules_recognise_intents_in_three_languages(message, expected):
    decision = classify_rules(message)
    assert decision is not None and decision.intent == expected and decision.source == "rules"


def test_comparison_needs_two_programs_otherwise_orientation():
    assert classify_rules("chnowa a7sen, el licence info walla el prepa ?", program_count=2).intent == Intent.comparison
    assert classify_rules("chnowa a7sen haja ynesbni ?", program_count=0).intent == Intent.orientation


def test_profile_only_message_is_profile_update():
    decision = classify_rules("3andi bac math b 15", profile_updates={"section_bac": "mathématiques"})
    assert decision.intent == Intent.profile_update


def test_secondary_intents_are_kept():
    decision = classify_rules("Je veux m'inscrire en licence info, combien coûte-t-elle ?", program_count=1)
    assert decision.intent == Intent.preinscription and Intent.program_info in decision.secondary


def test_llm_fallback_validated_against_closed_list():
    llm = FakeLLMClient(responses=['{"intent": "orientation", "confidence": 0.8}'])
    decision = classify("ena mouch fehem chnowa na3mel ba3d", llm)
    assert decision.intent == Intent.orientation and decision.source == "llm"
    assert classify_llm(FakeLLMClient(responses=['{"intent": "delete_database"}']), "x") is None
    assert classify_llm(FakeLLMClient(responses=["pas du JSON"]), "x") is None
    assert classify_llm(FakeLLMClient(fail=True), "x") is None
    default = classify("xyz", FakeLLMClient(fail=True))
    assert default.intent == Intent.document_question and default.source == "default"


# ------------------------------------------------------------------ formations et orientation
def test_resolve_programs_multilingual_and_hides_drafts(db, program_id, user_by_email):
    lic, prepa = program_id("IIT-LIC-INFO"), program_id("IIT-PREPA-MP")
    assert resolve_programs(db, None, "el licence info") == [lic]
    assert resolve_programs(db, None, "قداش البريبا") == [prepa]
    assert resolve_programs(db, None, "IIT-ING-GI") == [program_id("IIT-ING-GI")]
    draft = program_id("IIT-ING-GC")
    assert draft not in resolve_programs(db, None, "IIT-ING-GC genie civil")
    assert draft in resolve_programs(db, user_by_email("responsable.iit"), "IIT-ING-GC")


def test_orientation_scores_are_explained(db, program_id):
    profile = {"niveau": "bachelier", "section_bac": "mathématiques", "moyenne": "15",
               "interets": ["intelligence artificielle"]}
    matches = rank_programs(db, None, profile)
    assert matches and all(m.reasons for m in matches)
    assert program_id("IIT-ING-GC") not in [m.program_id for m in matches]  # brouillon jamais proposé
    master = rank_programs(db, None, {"niveau": "bachelier", "interets": ["marketing"]}, limit=10)
    mkt = next(m for m in master if m.code == "ISB-MAS-MKT") if any(m.code == "ISB-MAS-MKT" for m in master) else None
    assert mkt is None or any("bac+3" in w for w in mkt.warnings)
    assert level_rank("bac+2") == 2 and level_rank("terminale") == 0 and level_rank(None) is None
    assert missing_fields({"niveau": "bac"}) == ["domaine", "section_bac", "moyenne", "objectif"]  # SA-66


# ------------------------------------------------------------------ plan du Supervisor
def test_plan_fees_and_conditions_two_tools():
    plan, clarification = build_plan(Intent.program_info, (), message="9adech w chnowa chourout el licence ?",
                                     program_ids=[7], profile_updates={})
    assert [s["tool"] for s in plan] == ["get_tuition_fees", "get_admission_conditions"]
    assert all(s["agent"] == "information" for s in plan) and clarification is None


def test_plan_ambiguous_preinscription_asks_which_program():
    plan, clarification = build_plan(Intent.preinscription, (), message="je veux m'inscrire", program_ids=[],
                                     profile_updates={})
    assert [s["tool"] for s in plan] == ["list_formations"] and clarification == "program"


def test_plan_profile_update_first_and_dedup():
    plan, _ = build_plan(Intent.orientation, (Intent.orientation,), message="3andi bac math",
                         program_ids=[], profile_updates={"section_bac": "mathématiques"})
    assert [s["tool"] for s in plan] == ["update_candidate_profile", "get_candidate_profile",
                                         "analyze_candidate_interests", "recommend_formations"]
    assert [s["agent"] for s in plan] == ["profile", "profile", "orientation", "orientation"]


def test_next_route_error_limit_and_unknown_agent():
    step = {"tool": "get_formation_details", "agent": "information", "args": {}}
    assert next_route({"plan": [step], "steps": 1}) == "information"
    assert next_route({"plan": [], "steps": 1}) == "respond"
    assert next_route({"plan": [step], "error": "internal_error"}) == "error"
    assert next_route({"plan": [step], "steps": get_settings().agent_max_steps + 1}) == "respond"
    assert next_route({"plan": [{**step, "agent": "sql"}], "steps": 1}) == "error"


# ------------------------------------------------------------------ graphe de bout en bout
def test_fees_question_routes_to_information_agent(db, conversation, llm):
    result = turn(db, conversation, "9adech el flous mta3 el licence info ?", llm=llm)
    state = result.state
    assert state["intent"] == "program_info" and state["intent_source"] == "rules"
    # l'agent Profil mémorise la formation évoquée, puis l'agent Information répond
    assert state["trace"] == ["understand", "supervisor", "profile", "supervisor", "information", "supervisor",
                              "respond"]
    assert tools(state, include_profile=True) == ["update_candidate_profile", "get_tuition_fees"]
    assert any("5 900 TND" in f for f in state["facts"])
    assert state["answer"] == FACTS_ECHO and state["answer_source"] == "llm"
    assert state["sources"][0]["kind"] == "catalogue" and state["sources"][0]["code"] == "IIT-LIC-INFO"
    prompt = llm.calls[-1]
    assert "5 900 TND" in prompt[1].content and "DONNÉES" in prompt[0].content


def test_llm_down_answer_built_from_verified_facts(db, conversation):
    result = turn(db, conversation, "Quels sont les frais de la licence informatique ?", llm=FakeLLMClient(fail=True))
    assert result.state["answer_source"] == "template"
    assert "5 900 TND" in result.reply.content and result.reply.content.startswith(text("facts_intro", "fr"))


def test_comparison_uses_catalogue(db, conversation, llm):
    state = turn(db, conversation, "Compare la licence info et la prépa", llm=llm).state
    assert state["intent"] == "comparison"
    assert tools(state) == ["compare_formations"]
    assert len(state["facts"]) == 2


def test_orientation_saves_pending_recommendations(db, conversation, llm):
    state = turn(db, conversation, "3andi bac math b 15 w nheb l'informatique, chnowa ynesbni ?", llm=llm).state
    assert state["intent"] == "orientation"
    assert [c["tool"] for c in state["tool_calls"]][:2] == ["update_candidate_profile", "get_candidate_profile"]
    assert state["trace"][:5] == ["understand", "supervisor", "profile", "supervisor", "orientation"]
    recs = db.scalars(select(Recommendation).where(Recommendation.conversation_id == conversation.id)).all()
    assert recs and all(r.review_status.value == "pending" and r.reviewed_by is None for r in recs)
    assert [r["rank"] for r in state["recommendations"]] == list(range(1, len(recs) + 1))
    # même demande au tour suivant : mise à jour, pas de doublon
    turn(db, conversation, "chnowa ynesbni ?", llm=llm)
    assert len(db.scalars(select(Recommendation).where(Recommendation.conversation_id == conversation.id)).all()) \
        == len(recs)


def test_incomplete_profile_asks_next_question(db, conversation, llm):
    state = turn(db, conversation, "Quelle formation me convient ?", llm=llm).state
    assert state["missing_fields"] == ["diplome", "domaine", "moyenne", "objectif"]  # SA-66
    assert state["answer"].endswith(state["next_question"])
    assert not db.scalars(select(Recommendation).where(Recommendation.conversation_id == conversation.id)).all()


def test_preinscription_is_only_proposed(db, conversation, llm):
    state = turn(db, conversation, "nheb nsajel fel licence info", llm=llm).state
    assert state["intent"] == "preinscription"
    assert state["actions"][0]["status"] == "proposed" and state["actions"][0]["type"] == "preinscription"
    assert state["tool_calls"][-1]["status"] == "needs_confirmation"
    assert "Mazelt mich préinscription" in state["answer"]  # message du backend, en Arabizi
    assert not llm.calls  # aucun fait à reformuler : le LLM n'intervient pas sur une action


def test_ambiguous_request_asks_for_clarification(db, conversation, llm):
    state = turn(db, conversation, "Je veux m'inscrire", llm=llm).state
    assert state["clarification"] == "program"
    assert state["answer"].startswith(text("clarify_program", "fr"))
    assert "IIT-LIC-INFO" in state["answer"] and "IIT-ING-GC" not in state["answer"]


def test_quiz_redirects_visitor_to_login(db, conversation, llm):
    state = turn(db, conversation, "Je veux passer le QCM", llm=llm).state
    assert state["tool_calls"][0]["status"] == "refused"
    assert text("login_required_status", "fr") in state["answer"]


def test_greeting_and_out_of_scope_need_no_llm(db, conversation, llm):
    assert turn(db, conversation, "aslema", llm=llm).state["answer"] == text("greeting", "arabizi")
    assert turn(db, conversation, "chkoun rbe7 el match ?", llm=llm).state["answer_source"] == "template"
    assert not llm.calls


def test_document_question_not_found_and_unavailable(db, conversation, llm):
    state = turn(db, conversation, "Quelles pièces faut-il pour l'équivalence ?", llm=llm).state
    assert state["tool_calls"][0] == {**state["tool_calls"][0], "tool": "search_official_documents",
                                      "status": "not_found"}
    assert "documents officiels" in state["answer"]
    down = turn(db, conversation, "Quelles pièces faut-il pour l'équivalence ?", llm=llm,
                embedder=FakeEmbeddings(fail=True)).state
    assert down["tool_calls"][0]["status"] == "unavailable"
    assert text("documents_unavailable", "fr") in down["answer"]


def test_unexpected_error_goes_to_error_node(db, conversation, llm, monkeypatch):
    def boom(ctx, args):
        raise RuntimeError("secret interne : mot de passe")

    broken = dataclasses.replace(REGISTRY.get("get_tuition_fees"), handler=boom)
    monkeypatch.setitem(REGISTRY._tools, "get_tuition_fees", broken)
    result = turn(db, conversation, "9adech el licence info ?", llm=llm)
    assert result.state["answer_source"] == "error" and "information:error" in result.state["trace"]
    assert "secret" not in result.reply.content and result.reply.content == text("error", "arabizi")


def test_step_limit_answers_with_partial_results(db, conversation, llm, monkeypatch):
    settings = get_settings().model_copy(update={"agent_max_steps": 4})
    monkeypatch.setattr(supervisor_module, "get_settings", lambda: settings)
    many = [{"tool": "get_formation_details", "agent": a, "args": {"formation_id": 1}}
            for a in ("information", "profile") * 5]
    monkeypatch.setattr(supervisor_module, "build_plan", lambda *a, **k: (many, None))
    state = turn(db, conversation, "licence info", llm=llm).state
    assert state["steps"] == 5 and state["plan"]
    assert text("step_limit", "fr") in state["answer"]


def test_turn_is_persisted_with_agent_memory(db, conversation, llm):
    turn(db, conversation, "Parle-moi de la licence informatique", llm=llm)
    state = turn(db, conversation, "Et combien ça coûte ?", llm=llm).state
    assert tools(state) == ["get_tuition_fees"]  # formation reprise du tour précédent
    messages = db.scalars(select(Message).where(Message.conversation_id == conversation.id)
                          .order_by(Message.sequence)).all()
    assert [m.sender.value for m in messages] == ["user", "assistant"] * 2
    memory = db.get(Conversation, conversation.id).memory
    assert memory["tours"] == 2 and memory["agent"]["last_intent"] == "program_info"
    assert json.dumps(memory)  # sérialisable


def test_invalid_messages_and_closed_conversation(db, conversation, llm):
    with pytest.raises(UnprocessableError):
        turn(db, conversation, "   ", llm=llm)
    conversation.status = ConversationStatus.closed
    with pytest.raises(ConflictError):
        turn(db, conversation, "aslema", llm=llm)


def test_language_keys_and_mermaid():
    assert lang_key("mixed") == "arabizi" and lang_key("ar") == "tn_darija" and lang_key(None) == "fr"
    diagram = mermaid()
    for node in ("understand", "supervisor", "information", "profile", "orientation", "action", "respond", "error"):
        assert node in diagram
