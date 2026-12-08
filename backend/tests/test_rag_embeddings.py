"""SA-45 — client d'embeddings (API compatible OpenAI, ex. Ollama + bge-m3) et embeddings factices des tests."""

import json
import math

import httpx
import pytest

from app.core.config import get_settings
from app.rag.embeddings import (
    EmbeddingError,
    FakeEmbeddings,
    OpenAICompatibleEmbeddings,
    get_embedding_client,
    l2_normalize,
)

DIM = 8


def _server(handler):
    return httpx.MockTransport(handler)


def _ok(request: httpx.Request, *, dim: int = DIM, shuffle: bool = False) -> httpx.Response:
    texts = json.loads(request.content)["input"]
    data = [{"object": "embedding", "index": i, "embedding": [float(i + 1)] + [0.0] * (dim - 1)}
            for i in range(len(texts))]
    if shuffle:
        data.reverse()
    return httpx.Response(200, json={"object": "list", "data": data, "model": "bge-m3"})


def _client(handler, **kwargs) -> OpenAICompatibleEmbeddings:
    return OpenAICompatibleEmbeddings("http://ollama:11434/v1/", "bge-m3", DIM, transport=_server(handler), **kwargs)


def test_batches_prefixes_and_normalisation():
    requests: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/embeddings"
        assert request.headers["authorization"] == "Bearer secret"
        requests.append(json.loads(request.content))
        return _ok(request, shuffle=True)  # l'ordre est rétabli grâce à « index »

    client = _client(handler, api_key="secret", batch_size=2, document_prefix="passage: ")
    vectors = client.embed_documents(["a", "b", "c", "d", "e"])
    assert [r["input"] for r in requests] == [["passage: a", "passage: b"], ["passage: c", "passage: d"],
                                              ["passage: e"]]
    assert all(r["model"] == "bge-m3" for r in requests)
    assert len(vectors) == 5 and all(len(v) == DIM for v in vectors)
    assert all(math.isclose(sum(x * x for x in v), 1.0) for v in vectors)


def test_query_prefix():
    seen = []
    client = _client(lambda r: seen.append(json.loads(r.content)["input"]) or _ok(r), query_prefix="query: ")
    client.embed_query("frais de scolarité")
    assert seen == [["query: frais de scolarité"]]


def test_dimension_mismatch_is_explained():
    client = _client(lambda r: _ok(r, dim=768))
    with pytest.raises(EmbeddingError, match="dimension 768.*EMBEDDING_DIM"):
        client.embed_documents(["texte"])


def test_retries_then_succeeds():
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(503) if len(calls) == 1 else _ok(request)

    assert len(_client(handler).embed_documents(["texte"])) == 1
    assert len(calls) == 2


@pytest.mark.parametrize(("handler", "message"), [
    (lambda r: httpx.Response(503), "indisponible"),
    (lambda r: httpx.Response(429), "indisponible"),
    (lambda r: (_ for _ in ()).throw(httpx.ConnectError("refusé")), "indisponible"),
    (lambda r: httpx.Response(404, json={"error": "model not found"}), "ollama pull bge-m3"),
    (lambda r: httpx.Response(200, content=b"pas du json"), "illisible"),
    (lambda r: httpx.Response(200, json={"data": []}), "0 vecteur"),
    (lambda r: httpx.Response(200, json={"data": [{"index": 0, "embedding": [0.0] * DIM}]}), "nul"),
])
def test_errors(handler, message):
    with pytest.raises(EmbeddingError, match=message):
        _client(handler).embed_documents(["texte"])


def test_l2_normalize():
    assert l2_normalize([3.0, 4.0]) == [0.6, 0.8]
    with pytest.raises(EmbeddingError):
        l2_normalize([0.0, 0.0])


# ------------------------------------------------------------- embeddings factices
def _cosine(a, b):
    return sum(x * y for x, y in zip(a, b, strict=True))


def test_fake_embeddings_are_deterministic_and_lexical():
    fake = FakeEmbeddings()
    fees = "Les frais de scolarité de la licence sont de 5 900 TND par an."
    calendar = "Le calendrier des entretiens est publié en septembre."
    query = fake.embed_query("Quels sont les frais de la Licence ?")
    vectors = fake.embed_documents([fees, calendar])
    assert vectors == FakeEmbeddings().embed_documents([fees, calendar])
    assert all(len(v) == 1024 for v in vectors)
    assert _cosine(query, vectors[0]) > _cosine(query, vectors[1])
    assert fake.embed_query("Scolarité") == fake.embed_query("scolarite")  # accents et casse ignorés
    assert fake.embed_query("tarifs") == fake.embed_query("tarif")         # pluriel simple ignoré
    assert math.isclose(sum(x * x for x in fake.embed_query("")), 1.0)   # jamais de vecteur nul
    assert fake.calls[:2] == [1, 2]


def test_fake_embeddings_can_simulate_an_outage():
    with pytest.raises(EmbeddingError):
        FakeEmbeddings(fail=True).embed_documents(["x"])


def test_client_factory_uses_settings(monkeypatch):
    settings = get_settings()
    get_embedding_client.cache_clear()
    try:
        monkeypatch.setattr(settings, "embedding_provider", "fake")
        assert isinstance(get_embedding_client(), FakeEmbeddings)
        get_embedding_client.cache_clear()
        monkeypatch.setattr(settings, "embedding_provider", "openai_compatible")
        monkeypatch.setattr(settings, "embedding_model", "bge-m3")
        monkeypatch.setattr(settings, "embedding_query_prefix", "query: ")
        client = get_embedding_client()
        assert isinstance(client, OpenAICompatibleEmbeddings)
        assert (client.model, client.dimension, client.query_prefix) == ("bge-m3", settings.embedding_dim, "query: ")
    finally:
        get_embedding_client.cache_clear()
