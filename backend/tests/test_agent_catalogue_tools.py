"""SA-65 — Outils de consultation des formations : liste et recherche dans le catalogue publié, détails,
conditions d'admission et frais, branchés sur l'orchestration SA-61/62/63.

Base PostgreSQL réelle (seed DEMO, transaction annulée) ; LLM et embeddings factices (aucun réseau). Le LLM factice
renvoie les faits qu'il reçoit : on vérifie ainsi que la réponse repose uniquement sur les données récupérées.
"""

import dataclasses
import json
from datetime import UTC, datetime

import pytest
from sqlalchemy.orm import Session

from app.agents.intents import Intent, classify_rules
from app.agents.messages import text
from app.agents.programs import resolve_programs, search_criteria, topic_words
from app.agents.service import AGENT_MEMORY_KEY, run_agent
from app.agents.state import AgentContext
from app.agents.supervisor import build_plan
from app.agents.tool_calling import execute_call, plan_with_llm
from app.agents.tools import information
from app.agents.tools.base import ToolKind
from app.agents.tools.registry import REGISTRY
from app.core.errors import ServiceUnavailableError
from app.llm.client import FakeLLMClient
from app.llm.memory import ConversationMemory
from app.models import Program
from app.rag.embeddings import FakeEmbeddings
from app.services.sessions import create_guest_session

PUBLISHED_IIT = {"IIT-LIC-INFO", "IIT-PREPA-MP", "IIT-ING-GI"}


def echo_facts(messages) -> str:
    """LLM factice : recopie les faits vérifiés reçus (la réponse ne contient que ce que le backend a fourni)."""
    return "FAITS:" + messages[-1].content.split("FAITS VÉRIFIÉS :", 1)[-1]


@pytest.fixture
def conversation(db: Session):
    return create_guest_session(db)[1]


@pytest.fixture
def ctx(db: Session, conversation) -> AgentContext:
    return AgentContext(db=db, llm=FakeLLMClient(), embedder=FakeEmbeddings(), conversation=conversation,
                        memory=ConversationMemory(), extras={"language": "fr"})


def ask(db, conversation, message, *, llm=None):
    return run_agent(db, llm or FakeLLMClient(responder=echo_facts), FakeEmbeddings(), conversation, message).state


def called(state):
    return [(c["tool"], c["status"]) for c in state["tool_calls"] if c["agent"] != "profile"]


@pytest.fixture
def bare_program(db: Session, program_id):
    """Formation PUBLIÉE sans frais ni conditions d'admission renseignés (créée dans la transaction annulée)."""
    model = db.get(Program, program_id("IIT-LIC-INFO"))
    program = Program(institution_id=model.institution_id, program_type_id=model.program_type_id,
                      code="IIT-LIC-ROBO", title="Licence en Robotique (TEST)", summary="Robotique et systèmes.",
                      duration_semesters=6, status="published", published_at=datetime.now(UTC),
                      source_document_id=model.source_document_id, is_demo=True)
    db.add(program)
    db.flush()
    return program


# ------------------------------------------------------------------ outil et liste blanche
def test_search_tool_is_registered_read_only_and_described():
    tool = REGISTRY.get("search_formations")
    assert tool.agent == "information" and tool.kind == ToolKind.read
    schema = tool.schema()
    assert set(schema["parameters"]["properties"]) == {"query", "institution", "program_type",
                                                      "max_duration_semesters", "include"}
    assert schema["parameters"]["required"] == []
    assert "PUBLIÉES" in schema["description"] and "n'existe pas" in schema["description"]
    assert "search_formations" in REGISTRY.get("list_formations").description


@pytest.mark.parametrize("args", [
    {"institution": "XYZ"}, {"program_type": "DOCTORAT"}, {"include": ["sql"]}, {"query": "x"},
    {"query": "a" * 101}, {"max_duration_semesters": 0}, {"include": ["details"] * 4},
    {"query": "ia", "where": "1=1"},
])
def test_search_arguments_are_validated_before_execution(ctx, args):
    record, result = execute_call(ctx, "search_formations", args)
    assert record.status == result.status == "invalid_arguments" and record.duration_ms == 0


def test_meaningless_query_is_ignored():
    assert information.FormationSearchArgs(query="les formations").query is None
    assert information.FormationSearchArgs(query=" IA ").query == "IA"
    assert topic_words("dans le domaine de l'intelligence artificielle") == ["intelligence", "artificielle"]


# ------------------------------------------------------------------ recherche dans le catalogue
def test_list_formations_of_an_institution_hides_drafts_and_archives(ctx):
    _, result = execute_call(ctx, "search_formations", {"institution": "IIT"})
    codes = {s["code"] for s in result.sources}
    assert result.status == "ok" and codes == PUBLISHED_IIT
    assert result.facts[0].startswith("3 formation(s) publiée(s)") and "établissement IIT" in result.facts[0]
    joined = " ".join(result.facts)
    assert "IIT-ING-GC" not in joined and "brouillon" not in joined and "archivée" not in joined
    assert all(s["kind"] == "catalogue" and s["document_id"] for s in result.sources)
    assert ctx.extras["found_program_ids"] == result.data["formation_ids"]


def test_full_text_search_by_domain(ctx, program_id):
    for query in ("intelligence artificielle", "IA", "génie informatique"):
        _, result = execute_call(ctx, "search_formations", {"query": query})
        assert result.status == "ok" and result.data["formation_ids"] == [program_id("IIT-ING-GI")], query
    _, result = execute_call(ctx, "search_formations", {"query": "marketing", "program_type": "MASTER"})
    assert [s["code"] for s in result.sources] == ["ISB-MAS-MKT"]
    _, result = execute_call(ctx, "search_formations", {"max_duration_semesters": 4})
    assert {s["code"] for s in result.sources} == {"IIT-PREPA-MP", "ISB-MAS-MKT"}


def test_no_result_is_explicit_and_lists_real_formations(ctx):
    _, result = execute_call(ctx, "search_formations", {"query": "médecine", "program_type": "MASTER"})
    assert result.status == "not_found" and not result.sources and not result.follow_up
    assert result.facts[0] == ("Aucune formation publiée du catalogue officiel ne correspond à la recherche "
                               "(« médecine », type master).")
    assert "Master Marketing digital (DEMO) [ISB-MAS-MKT]" in result.facts[1] and "IIT-ING-GC" not in result.facts[1]
    assert ctx.extras["found_program_ids"] == []


def test_search_chains_conditions_and_fees_of_each_result(ctx, program_id):
    _, result = execute_call(ctx, "search_formations", {"institution": "ISB",
                                                        "include": ["tuition_fees", "admission_conditions"]})
    ids = [program_id("ISB-LIC-GEST"), program_id("ISB-MAS-MKT")]
    assert [(f.tool, f.args["formation_id"]) for f in result.follow_up] == [
        ("get_tuition_fees", ids[0]), ("get_admission_conditions", ids[0]),
        ("get_tuition_fees", ids[1]), ("get_admission_conditions", ids[1])]
    # trop de résultats : pas d'appels en cascade, le candidat est invité à choisir
    _, result = execute_call(ctx, "search_formations", {"include": ["tuition_fees"]})
    assert not result.follow_up and result.notices == [text("search_choose_program", "fr")]


def test_catalogue_unavailable_is_explicit(ctx, monkeypatch):
    def down(*args, **kwargs):
        raise ServiceUnavailableError("base indisponible")

    monkeypatch.setattr(information.catalogue, "list_formations", down)
    record, result = execute_call(ctx, "search_formations", {"query": "informatique"})
    assert record.status == result.status == "unavailable" and not result.facts
    assert result.notices == [text("service_unavailable", "fr")]


# ------------------------------------------------------------------ informations indisponibles
def test_unknown_or_draft_formation_is_reported_without_leak(ctx, program_id):
    for formation_id in (999_999, program_id("IIT-ING-GC")):
        for tool in ("get_formation_details", "get_admission_conditions", "get_tuition_fees"):
            _, result = execute_call(ctx, tool, {"formation_id": formation_id})
            assert result.status == "not_found" and not result.facts and not result.sources
            assert result.notices == [text("program_not_found", "fr")]


def test_fees_and_conditions_not_published_are_explicit(ctx, bare_program):
    _, fees = execute_call(ctx, "get_tuition_fees", {"formation_id": bare_program.id})
    assert fees.status == "not_found" and "TND" not in " ".join(fees.facts)
    assert fees.facts == ["Les frais de Licence en Robotique (TEST) ne sont pas renseignés dans le catalogue "
                          "officiel publié : aucun montant ne peut être indiqué."]
    _, conditions = execute_call(ctx, "get_admission_conditions", {"formation_id": bare_program.id})
    assert conditions.status == "not_found" and "ne sont pas renseignées" in conditions.facts[0]


# ------------------------------------------------------------------ compréhension de la demande
@pytest.mark.parametrize(("message", "expected"), [
    ("Quelles sont les formations disponibles à l'IIT ?", Intent.program_search),
    ("Propose-moi les formations dans le domaine de l'intelligence artificielle.", Intent.program_search),
    ("Avez-vous des formations en marketing ?", Intent.program_search),
    ("chnowa el formations elli fel ISB ?", Intent.program_search),
    ("شنوة التكوينات الموجودة ؟", Intent.program_search),
    ("Quelles formations me conviennent ?", Intent.orientation),
    ("Quelle formation me convient ?", Intent.orientation),
    ("Quelles sont les conditions d'admission en génie informatique ?", Intent.program_info),
])
def test_catalogue_requests_are_recognised(message, expected):
    assert classify_rules(message).intent == expected


@pytest.mark.parametrize(("message", "query", "institution", "program_type"), [
    ("Propose-moi les formations dans le domaine de l'intelligence artificielle.", "intelligence artificielle",
     None, None),
    ("Quelles sont les formations disponibles à l'IIT ?", None, "IIT", None),
    ("Quels sont les frais du master en médecine ?", "médecine", None, "MASTER"),
    ("Conditions d'admission en génie informatique à l'IIT svp", "génie informatique", "IIT", None),
    ("Avez-vous des licences en lien avec la data science et leurs frais ?", "data science", None, "LICENCE"),
    ("Quels sont les frais de scolarité de cette formation ?", None, None, None),
    ("Quelle est la meilleure filière pour moi ?", None, None, None),
])
def test_search_criteria_extraction(message, query, institution, program_type):
    assert dataclasses.astuple(search_criteria(message)) == (query, institution, program_type)


def test_topic_narrows_recognised_formations(db, program_id):
    gi, lic, gest = program_id("IIT-ING-GI"), program_id("IIT-LIC-INFO"), program_id("ISB-LIC-GEST")
    assert resolve_programs(db, None, "conditions d'admission en génie informatique") == [gi]
    assert resolve_programs(db, None, "frais du master en médecine") == []  # pas « le seul master »
    assert resolve_programs(db, None, "je veux m'inscrire en licence de droit") == []
    assert resolve_programs(db, None, "Compare la licence en informatique et la licence en gestion") == [lic, gest]
    assert resolve_programs(db, None, "la prépa en maths") == [program_id("IIT-PREPA-MP")]


def test_plans_use_the_catalogue():
    plan, clarification = build_plan(Intent.program_search, (), message="Formations à l'IIT ?", program_ids=[],
                                     profile_updates={})
    assert [(s["tool"], s["args"]) for s in plan] == [("search_formations", {
        "query": None, "institution": "IIT", "program_type": None, "include": []})] and clarification is None
    plan, _ = build_plan(Intent.program_info, (), message="Frais du master en médecine ?", program_ids=[],
                         profile_updates={})
    assert plan[0]["args"] == {"query": "médecine", "institution": None, "program_type": "MASTER",
                               "include": ["tuition_fees"]}
    plan, clarification = build_plan(Intent.program_info, (), message="Quels sont les frais ?", program_ids=[],
                                     profile_updates={})
    assert [s["tool"] for s in plan] == ["list_formations"] and clarification == "program"
    plan, _ = build_plan(Intent.program_info, (), message="Quelle est la durée ?", program_ids=[], profile_updates={})
    assert [s["tool"] for s in plan] == ["search_official_documents"]  # inchangé : question générale
    plan, _ = build_plan(Intent.program_search, (Intent.program_info,), message="Formations à l'ISB et leurs frais ?",
                         program_ids=[], profile_updates={})
    assert [s["tool"] for s in plan] == ["search_formations"] and plan[0]["args"]["include"] == ["tuition_fees"]


# ------------------------------------------------------------------ scénarios de bout en bout
def test_scenario_formations_available_at_iit(db, conversation):
    state = ask(db, conversation, "Quelles sont les formations disponibles à l'IIT ?")
    assert state["intent"] == "program_search" and called(state) == [("search_formations", "ok")]
    assert {s["code"] for s in state["sources"]} == PUBLISHED_IIT
    for code in PUBLISHED_IIT:
        assert code in state["answer"]
    assert "ISB-" not in state["answer"] and "IIT-ING-GC" not in state["answer"]


def test_scenario_admission_conditions_then_fees_of_this_formation(db, conversation, program_id):
    state = ask(db, conversation, "Quelles sont les conditions d'admission en génie informatique ?")
    assert state["program_ids"] == [program_id("IIT-ING-GI")]
    assert called(state) == [("get_admission_conditions", "ok")]
    assert "moyenne minimale 11" in state["answer"] and "Licence en Informatique" not in state["answer"]
    state = ask(db, conversation, "Quels sont les frais de scolarité de cette formation ?")
    assert called(state) == [("get_tuition_fees", "ok")]
    assert "Cycle ingénieur Génie Informatique" in state["answer"] and "7 800 TND" in state["answer"]


def test_scenario_formations_in_artificial_intelligence(db, conversation):
    state = ask(db, conversation, "Propose-moi les formations dans le domaine de l'intelligence artificielle.")
    assert called(state) == [("search_formations", "ok")]
    assert [s["code"] for s in state["sources"]] == ["IIT-ING-GI"]
    assert "« intelligence artificielle »" in state["answer"]
    # la formation trouvée devient la formation courante
    state = ask(db, conversation, "Et ses frais ?")
    assert called(state) == [("get_tuition_fees", "ok")] and "7 800 TND" in state["answer"]


def test_scenario_formation_that_does_not_exist(db, conversation):
    ask(db, conversation, "Quels sont les frais de la licence informatique ?")  # formation courante : la licence
    state = ask(db, conversation, "Quels sont les frais du master en médecine ?")
    assert called(state) == [("search_formations", "not_found")]  # ni le master marketing, ni la licence
    assert "Aucune formation publiée" in state["answer"] and "TND" not in state["answer"]
    memory = db.get(type(conversation), conversation.id).memory[AGENT_MEMORY_KEY]
    assert memory["last_program_ids"] == []
    state = ask(db, conversation, "Et les conditions d'admission ?")
    assert ("get_admission_conditions", "ok") not in called(state)  # rien n'est supposé : précision demandée
    assert state["clarification"] == "program"


def test_scenario_fees_not_published(db, conversation, bare_program):
    state = ask(db, conversation, "Quels sont les frais de IIT-LIC-ROBO ?")
    assert called(state) == [("get_tuition_fees", "not_found")]
    assert "ne sont pas renseignés" in state["answer"] and "TND" not in state["answer"]
    # LLM indisponible : la réponse du backend le dit tout autant
    state = ask(db, conversation, "Quels sont les frais de IIT-LIC-ROBO ?", llm=FakeLLMClient(fail=True))
    assert state["answer_source"] == "template" and "ne sont pas renseignés" in state["answer"]


def test_scenario_llm_down_lists_formations_from_the_catalogue(db, conversation):
    state = ask(db, conversation, "Avez-vous des formations en marketing ?", llm=FakeLLMClient(fail=True))
    assert state["answer"].startswith(text("facts_intro", "fr")) and "ISB-MAS-MKT" in state["answer"]


def test_llm_selected_list_is_shown_to_the_candidate(db, conversation):
    llm = FakeLLMClient(responses=[
        '{"intent": "program_info", "confidence": 0.6}',
        json.dumps({"tool_calls": [{"name": "list_formations", "arguments": {"institution": "ISB"}}]}),
    ])
    state = ask(db, conversation, "ena mouch fehem, 3aweni ya5i", llm=llm)
    assert state["plan_source"] == "llm" and called(state) == [("list_formations", "ok")]
    assert state["answer"].startswith(text("formations_list", "arabizi")) and "ISB-LIC-GEST" in state["answer"]


def test_llm_selected_search_is_validated(ctx):
    llm = FakeLLMClient(responses=[json.dumps({"tool_calls": [
        {"name": "search_formations", "arguments": {"query": "intelligence artificielle", "include": ["tuition_fees"]}},
        {"name": "search_formations", "arguments": {"institution": "SORBONNE"}},
    ]})])
    steps, rejected = plan_with_llm(ctx, "formations IA et prix", max_calls=4, llm=llm)
    assert [s["tool"] for s in steps] == ["search_formations"]
    assert [(r["tool"], r["status"]) for r in rejected] == [("search_formations", "invalid_arguments")]
    assert '"search_formations"' in llm.calls[0][0].content


def test_scenario_formations_and_fees_are_read_only_calls(db, conversation):
    state = ask(db, conversation, "Quelles formations à l'ISB et leurs frais ?")
    assert called(state) == [("search_formations", "ok"), ("get_tuition_fees", "ok"), ("get_tuition_fees", "ok")]
    assert [c["origin"] for c in state["tool_calls"]] == ["rules", "follow_up", "follow_up"]
    assert all(c["kind"] == "read" for c in state["tool_calls"])
    assert "5 450 TND" in state["answer"] and "7 050 TND" in state["answer"]  # totaux réels du catalogue
