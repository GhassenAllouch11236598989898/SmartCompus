"""SA-67 — Configuration des outils et des sources de l'agent : API (consultation, modification, droits, audit),
persistance et effet réel sur l'agent (sélection par les règles et le LLM, exécution, appels suivants, sources).

Base PostgreSQL réelle (transaction annulée) ; LLM et embeddings factices (aucun réseau).
"""

import json
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.agents import capabilities
from app.agents.service import run_agent
from app.agents.state import AgentContext
from app.agents.tool_calling import execute_call, plan_with_llm
from app.agents.tools import information
from app.agents.tools.base import SOURCES, AgentTool, NoArgs, ToolResult
from app.agents.tools.registry import REGISTRY
from app.core.database import get_db
from app.llm.client import FakeLLMClient, get_llm_client
from app.llm.memory import ConversationMemory
from app.main import create_app
from app.models import AgentCapabilitySetting, AuditLog
from app.rag.embeddings import FakeEmbeddings, get_embedding_client
from app.services import agent_config
from app.services.sessions import create_guest_session

BASE = "/api/v1/agent/configuration"
FEATURE_DISABLED = "momentanément désactivée par l'établissement"


def echo_facts(messages) -> str:
    return "FAITS:" + messages[-1].content.split("FAITS VÉRIFIÉS :", 1)[-1]


def make_client(db: Session) -> TestClient:
    app = create_app()
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_llm_client] = lambda: FakeLLMClient(responder=echo_facts)
    app.dependency_overrides[get_embedding_client] = lambda: FakeEmbeddings()
    return TestClient(app)


@pytest.fixture
def api(db: Session) -> Iterator[TestClient]:
    with make_client(db) as c:
        yield c


@pytest.fixture
def conversation(db: Session):
    return create_guest_session(db)[1]


@pytest.fixture
def ctx(db: Session, conversation) -> AgentContext:
    return AgentContext(db=db, llm=FakeLLMClient(), embedder=FakeEmbeddings(), conversation=conversation,
                        memory=ConversationMemory(), extras={"language": "fr"})


@pytest.fixture
def disable(db: Session, user_by_email):
    """disable("tool"|"source", code) : modification faite par un responsable, via le service de l'API."""
    manager = user_by_email("responsable.iit")

    def _set(scope: str, code: str, enabled: bool = False) -> None:
        setter = agent_config.set_tool if scope == "tool" else agent_config.set_source
        setter(db, code, enabled, manager)

    return _set


def ask(db, conversation, message, **kwargs):
    return run_agent(db, FakeLLMClient(responder=echo_facts), FakeEmbeddings(), conversation, message, **kwargs).state


def calls(state):
    return {c["tool"]: c["status"] for c in state["tool_calls"]}


# ------------------------------------------------------------------ liste blanche et métadonnées
def test_every_tool_has_display_metadata_and_known_sources():
    for tool in REGISTRY.tools:
        assert tool.title and tool.title != tool.name and tool.agent in capabilities.CATEGORIES
        assert set(tool.sources) <= set(SOURCES)
    assert {t.name for t in REGISTRY.tools if not t.configurable} == {"get_candidate_profile",
                                                                      "update_candidate_profile"}
    with pytest.raises(ValueError, match="Source inconnue"):
        AgentTool("x", "x", "information", "read", NoArgs, lambda c, a: ToolResult(), sources=("internet",))


def test_default_configuration_keeps_current_behaviour(db):
    state = capabilities.load_state(db)
    assert not state.disabled_tools and not state.disabled_sources
    assert all(capabilities.CapabilityState().blocked(t) is None for t in REGISTRY.tools)


# ------------------------------------------------------------------ consultation
def test_staff_reads_the_configuration(api, auth):
    body = api.get(BASE, headers=auth("responsable.iit")).json()
    assert len(body["tools"]) == len(REGISTRY.names) == 19 and len(body["sources"]) == len(SOURCES)
    fees = next(t for t in body["tools"] if t["id"] == "get_tuition_fees")
    assert fees == {"id": "get_tuition_fees", "name": "Frais de scolarité", "description": fees["description"],
                    "category": "information", "category_label": "Information", "kind": "read",
                    "sources": ["catalogue"], "configurable": True, "enabled": True, "available": True,
                    "unavailable_reason": None, "updated_at": None, "updated_by": None}
    docs = next(s for s in body["sources"] if s["id"] == "documents_officiels")
    assert docs["enabled"] and docs["tools"] == ["search_official_documents"]
    for local in ("admin", "direction", "responsable.isb", "responsable.entretien"):
        assert api.get(f"{BASE}/outils", headers=auth(local)).status_code == 200
        assert api.get(f"{BASE}/sources", headers=auth(local)).status_code == 200


def test_candidates_and_visitors_cannot_read_or_change(api, auth):
    for headers, status in (({}, 401), (auth("amine.candidat"), 403)):
        assert api.get(BASE, headers=headers).status_code == status
        assert api.get(f"{BASE}/outils", headers=headers).status_code == status
        assert api.patch(f"{BASE}/outils/get_tuition_fees", json={"enabled": False},
                         headers=headers).status_code == status
        assert api.patch(f"{BASE}/sources/catalogue", json={"enabled": False}, headers=headers).status_code == status
    for local in ("direction", "responsable.entretien"):  # consultation seulement
        assert api.patch(f"{BASE}/outils/get_tuition_fees", json={"enabled": False},
                         headers=auth(local)).status_code == 403


# ------------------------------------------------------------------ modification
def test_disable_and_enable_a_tool(api, auth, db, user_by_email):
    manager = auth("responsable.isb")
    body = api.patch(f"{BASE}/outils/get_tuition_fees", json={"enabled": False}, headers=manager).json()
    assert (body["enabled"], body["available"], body["unavailable_reason"]) == (False, False, "tool_disabled")
    assert body["updated_by"] == user_by_email("responsable.isb").id and body["updated_at"]
    assert capabilities.load_state(db).disabled_tools == {"get_tuition_fees"}
    body = api.patch(f"{BASE}/outils/get_tuition_fees", json={"enabled": True}, headers=auth("admin")).json()
    assert body["enabled"] and body["available"]
    events = db.scalars(select(AuditLog).where(AuditLog.action == agent_config.AUDIT_ACTION)
                        .order_by(AuditLog.id)).all()
    assert [(e.details["code"], e.details["previous"], e.details["enabled"]) for e in events] == [
        ("get_tuition_fees", True, False), ("get_tuition_fees", False, True)]
    assert events[0].actor_user_id == user_by_email("responsable.isb").id
    # même état demandé deux fois : rien à journaliser
    api.patch(f"{BASE}/outils/get_tuition_fees", json={"enabled": True}, headers=manager)
    assert len(db.scalars(select(AuditLog).where(AuditLog.action == agent_config.AUDIT_ACTION)).all()) == 2


def test_disable_and_enable_a_source(api, auth):
    manager = auth("responsable.iit")
    body = api.patch(f"{BASE}/sources/documents_officiels", json={"enabled": False}, headers=manager).json()
    assert body["enabled"] is False and body["tools"] == ["search_official_documents"]
    search = next(t for t in api.get(f"{BASE}/outils", headers=manager).json()
                  if t["id"] == "search_official_documents")
    assert search["enabled"] and not search["available"] and search["unavailable_reason"] == "source_disabled"
    assert api.patch(f"{BASE}/sources/documents_officiels", json={"enabled": True},
                     headers=manager).json()["enabled"]


def test_only_predefined_and_configurable_items(api, auth, db):
    manager = auth("admin")
    unknown = api.patch(f"{BASE}/outils/delete_database", json={"enabled": True}, headers=manager)
    assert unknown.status_code == 404 and unknown.json()["error"]["code"] == "unknown_tool"
    assert api.patch(f"{BASE}/sources/internet", json={"enabled": True}, headers=manager).status_code == 404
    assert api.patch(f"{BASE}/outils/DROP TABLE", json={"enabled": False}, headers=manager).status_code == 422
    assert api.patch(f"{BASE}/outils/get_tuition_fees", json={"enabled": False, "handler": "os.system"},
                     headers=manager).status_code == 422  # aucun champ inconnu
    assert api.patch(f"{BASE}/outils/get_tuition_fees", json={}, headers=manager).status_code == 422
    essential = api.patch(f"{BASE}/outils/update_candidate_profile", json={"enabled": False}, headers=manager)
    assert essential.status_code == 409 and essential.json()["error"]["code"] == "not_configurable"
    assert api.patch(f"{BASE}/sources/memoire_conversation", json={"enabled": False},
                     headers=manager).status_code == 409
    assert not db.scalars(select(AgentCapabilitySetting)).all()  # aucun outil ajouté, rien enregistré
    assert len(api.get("/api/v1/agent/outils").json()) == len(REGISTRY.names)  # liste blanche inchangée


def test_configuration_persists_across_restart(db, auth):
    with make_client(db) as first:
        first.patch(f"{BASE}/outils/compare_formations", json={"enabled": False}, headers=auth("admin"))
    with make_client(db) as restarted:  # nouvelle application : l'état vient de la base
        tool = next(t for t in restarted.get(f"{BASE}/outils", headers=auth("direction")).json()
                    if t["id"] == "compare_formations")
    assert tool["enabled"] is False
    row = db.scalars(select(AgentCapabilitySetting).where(AgentCapabilitySetting.code == "compare_formations")).one()
    assert row.scope.value == "tool" and row.enabled is False


def test_settings_table_privileges(db, owner_db, ai_engine, disable):
    disable("tool", "get_tuition_fees")
    with pytest.raises(DBAPIError), db.begin_nested():
        db.execute(text("DELETE FROM agent_capability_settings"))
    with pytest.raises(DBAPIError), db.begin_nested():  # identifiant hors format
        db.add(AgentCapabilitySetting(scope="tool", code="Robert'); DROP TABLE", enabled=False))
        db.flush()
    with ai_engine.connect() as conn, pytest.raises(DBAPIError):
        conn.execute(text("SELECT * FROM agent_capability_settings"))
    privileges = set(owner_db.scalars(text(
        "SELECT privilege_type FROM information_schema.role_table_grants "
        "WHERE table_name = 'agent_capability_settings' AND grantee = 'smartcampus_app'")))
    assert privileges == {"SELECT", "INSERT", "UPDATE"}


# ------------------------------------------------------------------ effet sur l'agent
def test_disabled_tool_is_removed_from_the_rules_plan(db, conversation, disable):
    disable("tool", "get_tuition_fees")
    state = ask(db, conversation, "Combien coûte la licence en informatique ?")
    assert calls(state)["get_tuition_fees"] == "disabled"
    assert all(c["status"] != "ok" for c in state["tool_calls"] if c["tool"] == "get_tuition_fees")
    assert FEATURE_DISABLED in state["answer"] and "6200" not in state["answer"].replace(" ", "")
    audited = db.scalars(select(AuditLog).where(AuditLog.action == "agent.tool_call",
                                                AuditLog.entity_id == conversation.id)).all()
    assert any(a.details["tool"] == "get_tuition_fees" and a.details["status"] == "disabled" for a in audited)
    # les autres fonctionnalités restent disponibles dans le même message
    state = ask(db, conversation, "Quelles sont les conditions d'admission de la licence en informatique ?")
    assert calls(state)["get_admission_conditions"] == "ok"


def test_disabled_tool_is_never_executed_even_if_the_llm_selects_it(ctx, disable, program_id):
    disable("tool", "get_tuition_fees")
    prompts = []

    def planner(messages):
        prompts.append(messages[0].content)
        return json.dumps({"tool_calls": [
            {"name": "get_tuition_fees", "arguments": {"formation_id": program_id("IIT-LIC-INFO")}},
            {"name": "get_formation_details", "arguments": {"formation_id": program_id("IIT-LIC-INFO")}}]})

    steps, rejected = plan_with_llm(ctx, "c'est combien ?", max_calls=4, llm=FakeLLMClient(responder=planner))
    assert [s["tool"] for s in steps] == ["get_formation_details"]
    assert [(r["tool"], r["status"], r["error"]) for r in rejected] == [("get_tuition_fees", "disabled",
                                                                        "tool_disabled")]
    assert '"get_tuition_fees"' not in prompts[0]  # l'outil n'est même pas présenté au LLM
    record, result = execute_call(ctx, "get_tuition_fees", {"formation_id": program_id("IIT-LIC-INFO")},
                                  origin="llm")
    assert record.status == result.status == "disabled" and not result.facts
    assert FEATURE_DISABLED in result.notices[0]


def test_follow_up_calls_are_checked_at_execution(ctx, disable):
    disable("tool", "get_tuition_fees")
    _, result = execute_call(ctx, "search_formations", {"query": "informatique", "include": ["tuition_fees"]})
    assert [f.tool for f in result.follow_up][:1] == ["get_tuition_fees"]
    record, follow = execute_call(ctx, result.follow_up[0].tool, result.follow_up[0].args, origin="follow_up")
    assert record.status == "disabled" and record.origin == "follow_up" and not follow.facts


def test_disabled_documents_source_is_never_consulted(db, conversation, disable, monkeypatch):
    disable("source", "documents_officiels")

    def forbidden(*args, **kwargs):
        raise AssertionError("documents officiels consultés malgré la source désactivée")

    monkeypatch.setattr(information, "retrieve", forbidden)
    state = ask(db, conversation, "Quelles sont les pièces à fournir pour le dossier ?")
    assert calls(state).get("search_official_documents") == "disabled"
    assert FEATURE_DISABLED in state["answer"]


def test_disabled_catalogue_blocks_direct_and_indirect_use(db, conversation, disable, monkeypatch):
    disable("source", "catalogue")
    from app.agents import supervisor

    monkeypatch.setattr(supervisor, "resolve_programs",
                        lambda *a, **k: pytest.fail("catalogue lu pour reconnaître les formations"))
    state = ask(db, conversation, "Combien coûte la licence en informatique ?")
    assert not any(s == "ok" for t, s in calls(state).items() if REGISTRY.get(t).sources == ("catalogue",))
    assert not state["sources"] and FEATURE_DISABLED in state["answer"]
    # orientation : les outils qui comparent au catalogue sont indisponibles, le profil reste mémorisé
    state = ask(db, conversation, "J'ai un bac maths avec 15 de moyenne, je veux me spécialiser en informatique, "
                                  "quelle formation me convient ?")
    assert calls(state)["recommend_formations"] == "disabled" and calls(state)["get_candidate_profile"] == "ok"
    assert not state.get("recommendations") and conversation.memory["profil"]["moyenne"] == "15"


def test_disabled_stored_profile_is_not_read(db, user_by_email, disable):
    amine = user_by_email("amine.candidat")
    conversation = create_guest_session(db)[1]
    state = ask(db, conversation, "Quelle formation me convient ?", user=amine)
    assert any("Moyenne : 15.2" in f for f in state["facts"])  # profil enregistré utilisé par défaut
    disable("source", "profil_enregistre")
    state = ask(db, conversation, "Quelle formation me convient ?", user=amine)
    assert not any("15.2" in f for f in state["facts"])


def test_reactivation_applies_without_restart(api, auth):
    session = {"X-Session-Token": api.post("/api/v1/sessions").json()["session_token"]}
    manager = auth("responsable.iit")
    api.patch(f"{BASE}/outils/get_tuition_fees", json={"enabled": False}, headers=manager)
    body = api.post("/api/v1/agent/messages", json={"content": "Combien coûte la licence en informatique ?"},
                    headers=session).json()
    assert {c["tool"]: c["status"] for c in body["tool_calls"]}["get_tuition_fees"] == "disabled"
    api.patch(f"{BASE}/outils/get_tuition_fees", json={"enabled": True}, headers=manager)
    body = api.post("/api/v1/agent/messages", json={"content": "Combien coûte la licence en informatique ?"},
                    headers=session).json()
    assert {c["tool"]: c["status"] for c in body["tool_calls"]}["get_tuition_fees"] == "ok"
    assert FEATURE_DISABLED not in body["reply"]["content"]


def test_security_and_human_validation_are_unchanged(db, user_by_email, disable, program_id):
    """La configuration ne contourne pas SA-63 : un compte du personnel ne prépare toujours pas de démarche."""
    disable("tool", "get_tuition_fees")
    ctx = AgentContext(db=db, llm=FakeLLMClient(), embedder=FakeEmbeddings(),
                       conversation=create_guest_session(db)[1], memory=ConversationMemory(),
                       user=user_by_email("responsable.iit"), extras={"language": "fr"})
    record, _ = execute_call(ctx, "prepare_preinscription", {"formation_id": program_id("IIT-LIC-INFO")})
    assert record.status == "refused" and record.error == "candidate_only"
    record, _ = execute_call(ctx, "run_sql", {"query": "DROP TABLE users"}, origin="llm")
    assert record.status == "unknown_tool"
