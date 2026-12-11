"""SA-55 — API de réponse avec sources : réponse fondée sur les documents, ou réponse explicite sinon."""

import itertools

import pytest

from app.core.config import get_settings
from app.core.storage import LocalDocumentStorage, get_document_storage
from app.llm.client import FakeLLMClient, get_llm_client
from app.rag import retrieval
from app.rag.answering import NO_ANSWER
from app.rag.embeddings import FakeEmbeddings, get_embedding_client
from scripts.sample_documents import build_pdf

DOCS = "/api/v1/documents"
ASK = "/api/v1/rag/repondre"
PDF_MIME = "application/pdf"
_counter = itertools.count(1)

FEES = ("Les frais d'inscription en licence informatique s'élèvent à trois mille dinars par an, "
        "payables en deux tranches, la première avant le quinze septembre.")
QUESTION = "Combien coûtent les frais d'inscription en licence informatique ?"


@pytest.fixture(autouse=True)
def low_threshold(monkeypatch):
    """Les embeddings factices donnent des scores plus bas qu'un vrai modèle : seuil abaissé pour les tests."""
    settings = get_settings().model_copy(update={"rag_min_score": 0.1})
    monkeypatch.setattr(retrieval, "get_settings", lambda: settings)


@pytest.fixture
def llm() -> FakeLLMClient:
    return FakeLLMClient(responses=["Les frais d'inscription en licence informatique sont de 3000 dinars par an, "
                                    "payables en deux tranches [1]."])


@pytest.fixture
def api(client, tmp_path, llm):
    storage = LocalDocumentStorage(tmp_path / "documents")
    client.app.dependency_overrides[get_document_storage] = lambda: storage
    client.app.dependency_overrides[get_embedding_client] = lambda: FakeEmbeddings(
        dimension=get_settings().embedding_dim)
    client.app.dependency_overrides[get_llm_client] = lambda: llm
    return client


@pytest.fixture
def indexed(api, auth):
    def _indexed(text: str = FEES) -> dict:
        n = next(_counter)
        content = build_pdf([("h1", f"Guide des frais {n} (DEMO)"), ("h2", "Frais d'inscription"), ("p", text)])
        data = {"title": f"Guide des frais SA-55 {n}", "doc_type": "procedure", "version": "2026-2027",
                "publish": "true", "institution_id": "1"}
        r = api.post(DOCS, data=data, files={"file": (f"frais{n}.pdf", content, PDF_MIME)}, headers=auth("admin"))
        assert r.status_code == 201, r.text
        doc = r.json()
        assert api.post(f"{DOCS}/{doc['id']}/indexer", headers=auth("admin")).status_code == 200
        return doc

    return _indexed


def test_answer_with_sources(indexed, api, llm):
    doc = indexed()
    r = api.post(ASK, json={"question": QUESTION})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["found"] is True and body["reason"] == "answered"
    assert "3000 dinars" in body["answer"] and "[1]" in body["answer"]
    assert body["language"] == "fr"
    source = body["sources"][0]
    assert source["number"] == 1 and source["cited"] is True
    assert source["document_id"] == doc["id"] and source["document_title"] == doc["title"]
    assert source["document_version"] == "2026-2027" and source["institution"] == "IIT"
    assert source["page"] == 1 and "trois mille dinars" in source["excerpt"]
    # Le LLM a reçu les passages et la consigne de n'utiliser qu'eux.
    system = llm.calls[0][0].content
    assert "trois mille dinars" in system and "UNIQUEMENT" in system


def test_explicit_answer_when_no_relevant_passage(api, llm):
    r = api.post(ASK, json={"question": "Quel temps fera-t-il demain à Tunis ?"})
    assert r.status_code == 200
    body = r.json()
    assert body["found"] is False and body["reason"] == "no_relevant_passage"
    assert "pas trouvé cette information" in body["answer"]
    assert body["sources"] == []
    assert llm.calls == []  # pas de passage fiable : le LLM n'est même pas appelé


def test_explicit_answer_when_documents_do_not_answer(indexed, api, llm):
    indexed()
    llm.responses = [NO_ANSWER]
    body = api.post(ASK, json={"question": "Combien coûte la licence en informatique avec hébergement ?"}).json()
    assert body["found"] is False and body["reason"] == "not_in_documents"
    assert body["sources"] == [] and "pas trouvé" in body["answer"]
    assert len(llm.calls) == 1


def test_not_found_message_follows_language(api):
    body = api.post(ASK, json={"question": "9addech el piscine fel campus mte3kom ?"}).json()
    assert body["found"] is False
    assert body["language"] in ("arabizi", "mixed")
    if body["language"] == "arabizi":
        assert "Ma l9itech" in body["answer"]


def test_answer_without_citation_lists_all_passages(indexed, api, llm):
    indexed()
    llm.responses = ["Les frais sont de 3000 dinars par an."]
    body = api.post(ASK, json={"question": QUESTION}).json()
    assert body["found"] is True
    assert body["sources"] and all(s["cited"] is False for s in body["sources"])


def test_conversation_context_is_sent_to_the_llm(indexed, api, client, llm):
    indexed()
    token = api.post("/api/v1/sessions").json()["session_token"]
    headers = {"X-Session-Token": token}
    # Un premier échange dans le chatbot (SA-36) : le candidat donne son profil.
    llm.responses = ["Très bien, je note que tu as un bac informatique.", llm.responses[0]]
    assert api.post("/api/v1/chat/messages", json={"content": "J'ai un bac informatique et je vise une licence."},
                    headers=headers).status_code == 200

    r = api.post(ASK, json={"question": "Et combien coûtent les frais d'inscription en licence informatique ?"},
                 headers=headers)
    assert r.status_code == 200, r.text
    prompt = llm.calls[-1]
    assert "MÉMOIRE" in prompt[0].content                       # mémoire du candidat
    assert any("bac informatique" in m.content for m in prompt[1:-1] if m.role == "user")  # derniers messages
    assert prompt[-1].content.startswith("Et combien coûtent")


def test_invalid_session_or_llm_down(indexed, api, llm):
    indexed()
    assert api.post(ASK, json={"question": QUESTION}, headers={"X-Session-Token": "faux"}).status_code == 401
    llm.fail = True
    r = api.post(ASK, json={"question": QUESTION})
    assert r.status_code == 503
    assert r.json()["error"]["code"] == "service_unavailable"


def test_validation(api):
    assert api.post(ASK, json={"question": "a"}).status_code == 422
    assert api.post(ASK, json={"question": QUESTION, "etablissements": ["XYZ"]}).status_code == 422