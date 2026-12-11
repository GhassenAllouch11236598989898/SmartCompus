"""SA-53 — Recherche dans la base vectorielle : pertinence, documents publiés et autorisés, sans doublon."""

import itertools

import pytest

from app.core.config import get_settings
from app.core.errors import ServiceUnavailableError, UnprocessableError
from app.core.storage import LocalDocumentStorage, get_document_storage
from app.rag.embeddings import FakeEmbeddings, get_embedding_client
from app.rag.retrieval import deduplicate, retrieve
from app.rag.vector_store import ChunkHit
from scripts.sample_documents import build_pdf

DOCS = "/api/v1/documents"
SEARCH = "/api/v1/rag/recherche"
PDF_MIME = "application/pdf"
_counter = itertools.count(1)

FEES = ("Les frais d'inscription en licence informatique s'élèvent à trois mille dinars par an, "
        "payables en deux tranches, la première avant le quinze septembre.")
INTERVIEW = ("L'entretien de motivation dure vingt minutes devant un jury de deux enseignants ; "
             "le candidat présente son projet professionnel et répond aux questions du jury.")
QUESTION = "Combien coûtent les frais d'inscription en licence informatique ?"


@pytest.fixture
def embedder() -> FakeEmbeddings:
    return FakeEmbeddings(dimension=get_settings().embedding_dim)


@pytest.fixture
def api(client, tmp_path, embedder):
    storage = LocalDocumentStorage(tmp_path / "documents")
    client.app.dependency_overrides[get_document_storage] = lambda: storage
    client.app.dependency_overrides[get_embedding_client] = lambda: embedder
    return client


@pytest.fixture
def indexed(api, auth):
    """Importe un document (texte donné), le publie si demandé et l'indexe dans la base vectorielle."""

    def _indexed(*paragraphs: str, publish: bool = True, visibility: str = "public", institution_id: int = 1,
                 title: str | None = None) -> dict:
        n = next(_counter)
        content = build_pdf([("h1", title or f"Guide officiel {n} (DEMO)")]
                            + [("p", p) for p in paragraphs] + [("p", f"Référence du document : {n}.")])
        data = {"title": title or f"Guide officiel SA-53 {n}", "doc_type": "procedure", "version": "2026-2027",
                "publish": str(publish).lower(), "visibility": visibility, "institution_id": str(institution_id)}
        r = api.post(DOCS, data=data, files={"file": (f"guide{n}.pdf", content, PDF_MIME)}, headers=auth("admin"))
        assert r.status_code == 201, r.text
        doc = r.json()
        assert api.post(f"{DOCS}/{doc['id']}/indexer", headers=auth("admin")).status_code == 200
        return doc

    return _indexed


def _ids(result) -> set[int]:
    return {hit.document_id for hit in result.passages}


def test_finds_the_relevant_passage_first(indexed, db, embedder):
    fees, interview = indexed(FEES), indexed(INTERVIEW)
    result = retrieve(db, QUESTION, embedder=embedder, min_score=0.05)
    assert result.passages, "au moins un passage attendu"
    assert result.passages[0].document_id == fees["id"]
    assert "trois mille dinars" in result.passages[0].content
    scores = [hit.score for hit in result.passages]
    assert scores == sorted(scores, reverse=True)
    if interview["id"] in _ids(result):
        fees_score = next(h.score for h in result.passages if h.document_id == fees["id"])
        assert fees_score > next(h.score for h in result.passages if h.document_id == interview["id"])


def test_only_published_and_public_documents(indexed, api, auth, db, embedder):
    published = indexed(FEES)
    draft = indexed(FEES.replace("trois", "quatre"), publish=False)
    internal = indexed(FEES.replace("trois", "cinq"), visibility="internal")
    withdrawn = indexed(FEES.replace("trois", "six"))
    api.post(f"{DOCS}/{withdrawn['id']}/retirer", headers=auth("admin"))

    found = _ids(retrieve(db, QUESTION, embedder=embedder, min_score=0.05, top_k=20))

    assert published["id"] in found
    assert draft["id"] not in found
    assert internal["id"] not in found
    assert withdrawn["id"] not in found


def test_duplicate_passages_are_returned_once(indexed, db, embedder):
    first, second = indexed(FEES), indexed(FEES)  # même texte dans deux documents publiés
    result = retrieve(db, QUESTION, embedder=embedder, min_score=0.05, top_k=10)
    fee_passages = [hit for hit in result.passages if "trois mille dinars" in hit.content]
    assert len(fee_passages) == 1
    assert fee_passages[0].document_id in {first["id"], second["id"]}
    assert result.duplicates_removed >= 1


def test_min_score_rejects_unrelated_questions(indexed, db, embedder):
    indexed(FEES)
    result = retrieve(db, "Quel temps fera-t-il demain à Tunis ?", embedder=embedder, min_score=0.6)
    assert result.passages == []


def test_institution_filter(indexed, db, embedder):
    iit = indexed(FEES, institution_id=1)
    isb = indexed(FEES.replace("informatique", "informatique de gestion"), institution_id=2)
    found = _ids(retrieve(db, QUESTION, embedder=embedder, min_score=0.05, top_k=20, institution_ids=[2]))
    assert isb["id"] in found and iit["id"] not in found


def test_invalid_questions_and_embedding_failure(db, embedder):
    with pytest.raises(UnprocessableError):
        retrieve(db, " a ", embedder=embedder)
    with pytest.raises(ServiceUnavailableError):
        retrieve(db, QUESTION, embedder=FakeEmbeddings(dimension=get_settings().embedding_dim, fail=True))


def _hit(chunk_id: int, document_id: int, content: str, score: float) -> ChunkHit:
    return ChunkHit(chunk_id=chunk_id, document_id=document_id, document_title="T", document_version="v",
                    doc_type="faq", institution_code="IIT", program_id=None, section_title=None, page_number=1,
                    content=content, score=score, metadata=None)


def test_deduplicate_rules():
    hits = [
        _hit(1, 10, "Les frais sont de 3000 dinars par an.", 0.9),
        _hit(2, 11, "Les  FRAIS sont de 3000 dinars par an !", 0.8),          # identique (casse, ponctuation)
        _hit(3, 10, "Les frais sont de 3000 dinars par an, payables.", 0.7),  # quasi identique
        _hit(4, 10, "Le dossier comprend le relevé de notes.", 0.6),
        _hit(5, 10, "L'entretien dure vingt minutes.", 0.5),
        _hit(6, 10, "Les résultats sont publiés en juillet.", 0.4),
    ]
    kept, duplicates = deduplicate(hits, top_k=10, max_per_document=2)
    assert [h.chunk_id for h in kept] == [1, 4]  # 2 et 3 : doublons ; 5 et 6 : plus de 2 par document
    assert duplicates == 2
    kept, _ = deduplicate(hits, top_k=1, max_per_document=5)
    assert [h.chunk_id for h in kept] == [1]


def test_api_search_without_account(indexed, api):
    doc = indexed(FEES)
    r = api.post(SEARCH, json={"question": QUESTION, "min_score": 0.05})
    assert r.status_code == 200, r.text
    body = r.json()
    top = body["passages"][0]
    assert top["document_id"] == doc["id"] and top["document_title"] == doc["title"]
    assert top["institution"] == "IIT" and top["page"] == 1 and 0 < top["score"] <= 1
    assert api.post(SEARCH, json={"question": QUESTION, "etablissements": ["XYZ"]}).status_code == 422
    assert api.post(SEARCH, json={"question": "a"}).status_code == 422