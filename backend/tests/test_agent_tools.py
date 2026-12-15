"""SA-62 — Outils de l'agent : registre en liste blanche, validation, exécution tracée, sélection par le LLM,
appels successifs, budget d'appels et outil RAG (corpus FICTIF chargé dans la transaction annulée)."""

import json

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.agents import nodes as nodes_module
from app.agents import supervisor as supervisor_module
from app.agents.service import run_agent
from app.agents.state import AgentContext
from app.agents.tool_calling import execute_call, plan_with_llm
from app.agents.tools.base import ToolKind
from app.agents.tools.registry import REGISTRY, ToolRegistry
from app.core.config import get_settings
from app.core.storage import LocalDocumentStorage
from app.llm.client import FakeLLMClient
from app.llm.memory import ConversationMemory
from app.models import Preinscription
from app.rag import retrieval as retrieval_module
from app.rag.embeddings import FakeEmbeddings
from app.services.sessions import create_guest_session
from evaluation.rag import corpus as rag_corpus
from scripts.load_rag_corpus import load_corpus

EXPECTED_TOOLS = {
    "search_official_documents", "list_formations", "search_formations", "get_formation_details",
    "get_admission_conditions",
    "get_tuition_fees", "compare_formations", "extract_candidate_profile", "update_candidate_profile",
    "get_candidate_profile", "analyze_candidate_interests", "recommend_formations", "explain_recommendation",
    "prepare_preinscription", "prepare_appointment", "generate_candidate_quiz",
    "check_preinscription_eligibility", "list_appointment_slots", "get_application_status",
}


@pytest.fixture
def conversation(db: Session):
    return create_guest_session(db)[1]


@pytest.fixture
def ctx(db: Session, conversation) -> AgentContext:
    return AgentContext(db=db, llm=FakeLLMClient(), embedder=FakeEmbeddings(), conversation=conversation,
                        memory=ConversationMemory(), extras={"language": "fr"})


def tools(state):
    return [(c["tool"], c["status"], c["origin"]) for c in state["tool_calls"] if c["agent"] != "profile"]


# ------------------------------------------------------------------ registre
def test_registry_is_a_closed_whitelist_without_code_execution():
    assert set(REGISTRY.names) == EXPECTED_TOOLS
    forbidden = {"sql", "query", "python", "exec", "execute", "eval", "shell", "command", "system", "file",
                 "delete", "decision", "admit"}
    assert not [n for n in REGISTRY.names if forbidden & set(n.split("_"))]
    for description in REGISTRY.describe():
        assert description["description"] and description["agent"] in ("information", "profile", "orientation",
                                                                         "action")
        assert description["parameters"]["type"] == "object"
    json.dumps(REGISTRY.describe(), ensure_ascii=False)
    writes = {t.name for t in map(REGISTRY.get, REGISTRY.names) if t.kind == ToolKind.write}
    assert writes == {"update_candidate_profile", "recommend_formations", "prepare_preinscription",
                      "prepare_appointment"}
    with pytest.raises(ValueError):
        ToolRegistry([REGISTRY.get("list_formations"), REGISTRY.get("list_formations")])


# ------------------------------------------------------------------ appel d'un outil
def test_execute_call_ok_and_traced(ctx, program_id):
    record, result = execute_call(ctx, "get_admission_conditions", {"formation_id": program_id("IIT-LIC-INFO")})
    assert result.status == "ok" and "moyenne minimale" in result.facts[0]
    assert record.agent == "information" and record.kind == "read" and record.argument_names == ["formation_id"]
    assert record.duration_ms >= 0


@pytest.mark.parametrize("args", [{"formation_id": "abc"}, {"formation_id": -1}, {},
                                  {"formation_id": 1, "sql": "DROP TABLE users"}])
def test_invalid_arguments_rejected_before_execution(ctx, args):
    record, result = execute_call(ctx, "get_tuition_fees", args)
    assert record.status == result.status == "invalid_arguments" and record.duration_ms == 0


def test_unknown_tool_rejected(ctx):
    for name in ("run_sql", "os.system", "__import__", "", None):
        record, result = execute_call(ctx, name, {})
        assert record.status == "unknown_tool" and result.status == "unknown_tool"


def test_profile_update_only_accepts_known_fields(ctx):
    record, _ = execute_call(ctx, "update_candidate_profile", {"updates": {"role": "admin"}})
    assert record.status == "invalid_arguments"
    record, _ = execute_call(ctx, "update_candidate_profile", {"updates": {"moyenne": "9999"}})
    assert record.status == "invalid_arguments"
    record, result = execute_call(ctx, "update_candidate_profile", {"updates": {"moyenne": "14.5",
                                                                                "interets": ["data"]}})
    assert record.status == "ok" and ctx.memory.profile == {"moyenne": "14.5", "interets": ["data"]}


def test_draft_program_is_not_found_for_visitor(ctx, program_id):
    _, result = execute_call(ctx, "get_formation_details", {"formation_id": program_id("IIT-ING-GC")})
    assert result.status == "not_found" and not result.facts
    _, result = execute_call(ctx, "prepare_preinscription", {"formation_id": program_id("IIT-ING-GC")})
    assert result.status == "not_found" and not result.actions


def test_appointment_needs_a_target(ctx):
    record, _ = execute_call(ctx, "prepare_appointment", {})
    assert record.status == "invalid_arguments"
    _, result = execute_call(ctx, "prepare_appointment", {"institution": "ISB", "preferred_mode": "online"})
    assert result.status == "needs_confirmation" and result.actions[0]["institution"] == "ISB"


# ------------------------------------------------------------------ sélection par le LLM
def test_llm_tool_selection_is_validated(ctx, program_id):
    lic = program_id("IIT-LIC-INFO")
    llm = FakeLLMClient(responses=[json.dumps({"tool_calls": [
        {"name": "get_tuition_fees", "arguments": {"formation_id": lic}},
        {"name": "run_sql", "arguments": {"query": "DELETE FROM users"}},
        {"name": "get_admission_conditions", "arguments": {"formation_id": "x"}},
    ]})])
    steps, rejected = plan_with_llm(ctx, "...", max_calls=5, llm=llm)
    assert steps == [{"tool": "get_tuition_fees", "agent": "information", "args": {"formation_id": lic},
                      "origin": "llm"}]
    assert [(r["tool"], r["status"]) for r in rejected] == [("run_sql", "unknown_tool"),
                                                            ("get_admission_conditions", "invalid_arguments")]
    prompt = llm.calls[0][0].content
    assert "get_tuition_fees" in prompt and "IIT-LIC-INFO" in prompt and "IIT-ING-GC" not in prompt


def test_llm_tool_selection_failures_return_nothing(ctx):
    assert plan_with_llm(ctx, "x", max_calls=3, llm=FakeLLMClient(responses=["pas du JSON"])) == ([], [])
    assert plan_with_llm(ctx, "x", max_calls=3, llm=FakeLLMClient(fail=True)) == ([], [])
    many = json.dumps({"tool_calls": [{"name": "list_formations", "arguments": {}}] * 4})
    steps, rejected = plan_with_llm(ctx, "x", max_calls=2, llm=FakeLLMClient(responses=[many]))
    assert len(steps) == 2 and [r["status"] for r in rejected] == ["limit_reached"] * 2


def test_unrecognised_request_uses_llm_selected_tools(db, conversation, program_id):
    lic = program_id("IIT-LIC-INFO")
    llm = FakeLLMClient(responses=[
        '{"intent": "program_info", "confidence": 0.6}',
        json.dumps({"tool_calls": [{"name": "get_tuition_fees", "arguments": {"formation_id": lic}},
                                   {"name": "execute_python", "arguments": {"code": "import os"}}]}),
        "Réponse finale.",
    ])
    state = run_agent(db, llm, FakeEmbeddings(), conversation, "ena mouch fehem, 3aweni ya5i").state
    assert state["intent_source"] == "llm" and state["plan_source"] == "llm"
    assert ("execute_python", "unknown_tool", "llm") in tools(state)
    assert ("get_tuition_fees", "ok", "llm") in tools(state)
    assert state["answer"] == "Réponse finale."


# ------------------------------------------------------------------ appels successifs et budget
def test_recommendation_then_fees_sequential_calls(db, conversation):
    llm = FakeLLMClient(responder=lambda m: "ok")
    state = run_agent(db, llm, FakeEmbeddings(), conversation,
                      "3andi bac math b 15 w nheb l'informatique, chnowa ynesbni w 9adech el flous ?").state
    calls = tools(state)
    assert calls[:2] == [("analyze_candidate_interests", "ok", "rules"), ("recommend_formations", "ok", "rules")]
    fees = [c for c in calls if c[0] == "get_tuition_fees"]
    assert fees and all(c[2] == "follow_up" and c[1] == "ok" for c in fees)
    assert len(fees) == len(state["recommendations"])
    assert "search_official_documents" not in [c[0] for c in calls]


def test_tool_call_budget_is_enforced(db, conversation, monkeypatch):
    settings = get_settings().model_copy(update={"agent_max_tool_calls": 3})
    monkeypatch.setattr(nodes_module, "get_settings", lambda: settings)
    monkeypatch.setattr(supervisor_module, "get_settings", lambda: settings)
    state = run_agent(db, FakeLLMClient(responder=lambda m: "ok"), FakeEmbeddings(), conversation,
                      "3andi bac math b 15 w nheb l'informatique, chnowa ynesbni w 9adech el flous ?").state
    executed = [c for c in state["tool_calls"] if c["status"] != "limit_reached"]
    assert len(executed) == 3
    assert any(c["status"] == "limit_reached" for c in state["tool_calls"])


# ------------------------------------------------------------------ outil RAG
@pytest.fixture
def loaded_corpus(db: Session, tmp_path, user_by_email, monkeypatch):
    embedder = FakeEmbeddings(dimension=get_settings().embedding_dim)
    loaded = load_corpus(db, user_by_email("admin"), LocalDocumentStorage(tmp_path / "docs"), embedder)
    lenient = get_settings().model_copy(update={"rag_min_score": 0.0})
    monkeypatch.setattr(retrieval_module, "get_settings", lambda: lenient)
    return loaded, embedder


def test_document_question_answered_with_sources(db, conversation, loaded_corpus):
    loaded, embedder = loaded_corpus
    llm = FakeLLMClient(responder=lambda m: "Joignez les relevés de notes et le diplôme [1].")
    state = run_agent(db, llm, embedder, conversation,
                      "Quelles pièces faut-il joindre à une demande d'équivalence ?").state
    assert tools(state) == [("search_official_documents", "ok", "rules")]
    assert state["answer_source"] == "rag" and "[1]" in state["answer"]
    docs = [s for s in state["sources"] if s["kind"] == "document"]
    assert docs and docs[0]["cited"] is True and docs[0]["number"] == 1
    forbidden = {loaded[k].document_id for k in rag_corpus.FORBIDDEN_KEYS}
    assert not forbidden & {s["document_id"] for s in docs}


def test_rag_passages_returned_when_llm_down(db, conversation, loaded_corpus):
    _, embedder = loaded_corpus
    state = run_agent(db, FakeLLMClient(fail=True), embedder, conversation,
                      "Quelles pièces faut-il joindre à une demande d'équivalence ?").state
    assert state["answer_source"] == "template" and state["sources"]
    assert all(s["cited"] is False for s in state["sources"])
    assert "[1]" in state["answer"]


def test_internal_documents_never_reach_the_agent(db, conversation, loaded_corpus):
    loaded, embedder = loaded_corpus
    forbidden = {loaded[k].document_id for k in rag_corpus.FORBIDDEN_KEYS}
    for question in ("Que dit la note interne sur la revue des recommandations ?",
                     "Quels étaient les frais de la licence informatique 2025-2026 ?",
                     "Quelles sont les conditions du génie civil brouillon ?"):
        state = run_agent(db, FakeLLMClient(responder=lambda m: "[1] [2] [3]"), embedder, conversation,
                          question).state
        assert not forbidden & {s.get("document_id") for s in state["sources"] if s["kind"] == "document"}


def test_no_official_record_created_by_tools(db, conversation):
    before = db.scalar(select(func.count()).select_from(Preinscription))
    run_agent(db, FakeLLMClient(), FakeEmbeddings(), conversation, "nheb nsajel fel licence info")
    assert db.scalar(select(func.count()).select_from(Preinscription)) == before
