"""SA-43 / SA-46 — alimentation de la base vectorielle et recherche filtrée.

Vérification centrale (SA-46) : des documents de test dans tous les états (publié, brouillon, interne, retiré,
ancienne version, formation non publiée) sont indexés, puis la recherche ne doit renvoyer QUE les passages des
documents publiés et autorisés. Embeddings factices (déterministes, sans serveur), vraie base PostgreSQL + pgvector.
"""

import itertools
import math

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.storage import LocalDocumentStorage, get_document_storage, key_from_uri
from app.models import AuditLog, DocumentChunk, SourceDocument, SyncJob
from app.models.catalog import SourceDocumentType
from app.rag.chunking import ChunkingConfig
from app.rag.embeddings import FakeEmbeddings, get_embedding_client
from app.rag.vector_store import Audience, pgvector_version, replace_document_chunks, search_chunks
from scripts.sample_documents import append_scanned_page, build_docx, build_pdf, build_scanned_pdf

API = "/api/v1/documents"
_counter = itertools.count(1)


@pytest.fixture
def embedder() -> FakeEmbeddings:
    return FakeEmbeddings(dimension=get_settings().embedding_dim)


@pytest.fixture
def api(client, tmp_path, embedder):
    storage = LocalDocumentStorage(tmp_path / "documents")
    client.app.dependency_overrides[get_document_storage] = lambda: storage
    client.app.dependency_overrides[get_embedding_client] = lambda: embedder
    client.storage = storage
    return client


def guide_blocks(topic: str) -> list:
    n = next(_counter)
    return [
        ("h1", f"Guide {topic} (DEMO {n})"),
        ("p", f"Ce guide {topic} présente les frais de scolarité de la licence informatique et les conditions "
              f"d'admission. Référence interne {n}."),
        ("h2", "Pièces à fournir"),
        ("li", "Relevés de notes du baccalauréat"),
        ("li", "Copie de la carte d'identité nationale"),
        ("h2", "Frais de scolarité"),
        ("table", [["Formation", "Frais annuels"], ["Licence informatique", f"{5000 + n} TND"]]),
    ]


@pytest.fixture
def upload(api, auth):
    def _upload(topic: str = "admission", *, who: str = "admin", content: bytes | None = None, **fields) -> dict:
        data = {"title": f"Guide {topic} {next(_counter)}", "doc_type": "procedure", "version": "2026-2027",
                "institution_id": "1"} | {k: str(v).lower() if isinstance(v, bool) else str(v)
                                         for k, v in fields.items()}
        r = api.post(API, data=data, files={"file": ("doc.docx", content or build_docx(guide_blocks(topic)),
                                                     "application/octet-stream")}, headers=auth(who))
        assert r.status_code == 201, r.text
        return r.json()

    return _upload


def index(api, auth, doc_id: int, who: str = "admin"):
    return api.post(f"{API}/{doc_id}/indexer", headers=auth(who))


# ----------------------------------------------------------- indexation d'un document
def test_index_document_end_to_end(api, auth, upload, db: Session, program_id, embedder):
    doc = upload("informatique", program_id=program_id("IIT-LIC-INFO"))
    r = index(api, auth, doc["id"])
    assert r.status_code == 200, r.text
    report = r.json()
    assert (report["status"], report["extraction_status"], report["embedding_model"]) == (
        "succeeded", "ok", "fake-embeddings-v1")
    assert report["chunks"] >= 2 and report["headings"] == 3 and report["issues"] == []

    chunks = db.scalars(select(DocumentChunk).where(DocumentChunk.source_document_id == doc["id"])
                        .order_by(DocumentChunk.chunk_index)).all()
    assert len(chunks) == report["chunks"]
    assert [c.chunk_index for c in chunks] == list(range(len(chunks)))
    for chunk in chunks:
        vector = list(chunk.embedding)
        assert len(vector) == get_settings().embedding_dim
        assert math.isclose(sum(x * x for x in vector), 1.0, rel_tol=1e-5)
        assert chunk.embedding_model == "fake-embeddings-v1" and chunk.token_count > 0
        assert chunk.program_id == program_id("IIT-LIC-INFO")
        assert chunk.chunk_metadata["source"]["document_id"] == doc["id"]
        assert chunk.chunk_metadata["source"]["program_code"] == "IIT-LIC-INFO"
    assert chunks[-1].section_title.endswith("> Frais de scolarité")
    assert "Formation : Licence informatique ; Frais annuels" in chunks[-1].content

    detail = api.get(f"{API}/{doc['id']}", headers=auth("admin")).json()
    assert detail["chunk_count"] == len(chunks) and detail["extraction_status"] == "ok"
    assert detail["last_synced_at"] is not None
    assert detail["extraction_report"]["headings"] == 3 and "extracted_at" in detail["extraction_report"]
    assert detail["last_indexing"] | {"started_at": None, "finished_at": None} == {
        "job_id": report["job_id"], "job_type": "ingest", "status": "succeeded", "started_at": None,
        "finished_at": None, "processed_count": len(chunks), "last_error": None}
    job = db.get(SyncJob, report["job_id"])
    assert [log.level.value for log in job.logs] == ["info"]
    assert job.triggered_by == db.scalars(select(AuditLog.actor_user_id).where(
        AuditLog.action == "document.index", AuditLog.entity_id == doc["id"])).one()


def test_reindex_replaces_chunks_without_duplicates(api, auth, upload, db: Session):
    doc = upload()
    first = index(api, auth, doc["id"]).json()
    second = index(api, auth, doc["id"]).json()
    assert first["chunks"] == second["chunks"]
    assert db.scalar(select(func.count()).select_from(DocumentChunk)
                     .where(DocumentChunk.source_document_id == doc["id"])) == first["chunks"]
    assert db.get(SyncJob, second["job_id"]).job_type.value == "reindex"


def test_list_passages(api, auth, upload):
    doc = upload("passages")
    index(api, auth, doc["id"])
    r = api.get(f"{API}/{doc['id']}/passages", params={"taille": 1}, headers=auth("direction"))
    assert r.status_code == 200
    body = r.json()
    assert body["total"] >= 2 and len(body["items"]) == 1
    item = body["items"][0]
    assert item["chunk_index"] == 0 and item["has_embedding"] and item["metadata"]["heading_path"]
    assert api.get(f"{API}/{doc['id']}/passages", headers=auth("responsable.isb")).status_code == 404


def test_unreadable_document_is_reported(api, auth, upload, db: Session):
    doc = upload("scan", content=build_scanned_pdf(["Règlement scanné page 1", "Règlement scanné page 2"]))
    r = index(api, auth, doc["id"])
    assert r.status_code == 200
    report = r.json()
    assert (report["status"], report["extraction_status"], report["chunks"]) == ("failed", "unreadable", 0)
    assert [i["code"] for i in report["issues"]] == ["page_sans_texte", "page_sans_texte", "aucun_texte"]
    job = db.get(SyncJob, report["job_id"])
    assert job.status.value == "failed" and job.last_error.startswith("Document illisible")
    assert [log.level.value for log in job.logs] == ["warning", "warning", "warning"]
    detail = api.get(f"{API}/{doc['id']}", headers=auth("admin")).json()
    assert detail["extraction_status"] == "unreadable" and detail["chunk_count"] == 0


def test_partially_readable_document_is_indexed_with_a_warning(api, auth, upload, db: Session):
    content = append_scanned_page(build_pdf(guide_blocks("partiel")), "Annexe scannée")
    doc = upload("partiel", content=content)
    report = index(api, auth, doc["id"]).json()
    assert (report["status"], report["extraction_status"]) == ("partial", "partial")
    assert report["chunks"] > 0
    assert [(i["code"], i["page"]) for i in report["issues"] if i["severity"] == "warning"] == [
        ("page_sans_texte", 2)]
    job = db.get(SyncJob, report["job_id"])
    assert (job.status.value, job.error_count, job.processed_count) == ("partial", 1, report["chunks"])


def test_embedding_outage_returns_503_and_is_traced(api, auth, upload, embedder, db: Session):
    doc = upload()
    embedder.fail = True
    r = index(api, auth, doc["id"])
    assert r.status_code == 503 and r.json()["error"]["code"] == "service_unavailable"
    detail = api.get(f"{API}/{doc['id']}", headers=auth("admin")).json()
    assert detail["last_indexing"]["status"] == "failed" and detail["chunk_count"] == 0
    assert detail["extraction_status"] == "ok"  # l'extraction a réussi, seuls les embeddings manquent


def test_tampered_file_is_not_indexed(api, auth, upload, db: Session):
    doc = upload()
    key = key_from_uri(db.get(SourceDocument, doc["id"]).uri)
    (api.storage.root / key).write_bytes(b"PK\x03\x04 fichier remplace")
    r = index(api, auth, doc["id"])
    assert r.status_code == 500 and r.json()["error"]["code"] == "file_integrity_error"
    assert api.get(f"{API}/{doc['id']}", headers=auth("admin")).json()["last_indexing"]["status"] == "failed"


@pytest.mark.parametrize(("case", "who", "code"), [
    ("archived", "admin", 409),
    ("superseded", "admin", 409),
    ("seed_demo", "admin", 409),       # document de démonstration sans fichier
    ("draft", "direction", 403),       # lecture seule
    ("draft", "responsable.isb", 404),  # hors périmètre
    ("draft", "amine.candidat", 403),
])
def test_index_rejections(api, auth, upload, db: Session, case, who, code):
    if case == "seed_demo":
        doc_id = db.scalars(select(SourceDocument.id).where(SourceDocument.version == "DEMO")).first()
    else:
        doc_id = upload(publish=case != "draft")["id"]
        if case == "archived":
            api.post(f"{API}/{doc_id}/retirer", headers=auth("admin"))
        elif case == "superseded":
            api.post(f"{API}/{doc_id}/versions", data={"version": "v2", "publish": "true"},
                     files={"file": ("v2.docx", build_docx(guide_blocks("v2")), "application/octet-stream")},
                     headers=auth("admin"))
    assert index(api, auth, doc_id, who).status_code == code


# ---------------------------------------- SA-46 : la recherche ne renvoie que l'autorisé
@pytest.fixture
def corpus(api, auth, upload, program_id) -> dict[str, int]:
    """Un document de test par cas, tous indexés AVANT leur changement d'état (les passages restent en base)."""
    ids: dict[str, int] = {}

    def add(name: str, **fields) -> int:
        doc = upload(name, **fields)
        assert index(api, auth, doc["id"]).json()["status"] == "succeeded"
        ids[name] = doc["id"]
        return doc["id"]

    add("publie_iit", publish=True)
    add("publie_isb", publish=True, institution_id=2)
    add("transverse", publish=True, institution_id="")  # admin : sans établissement
    add("interne", publish=True, visibility="internal")
    add("brouillon")
    add("retire", publish=True)
    api.post(f"{API}/{ids['retire']}/retirer", headers=auth("admin"))
    add("formation_brouillon", publish=True, program_id=program_id("IIT-ING-GC"))  # formation non publiée
    add("ancienne_version", publish=True)
    r = api.post(f"{API}/{ids['ancienne_version']}/versions", data={"version": "2027"},
                 files={"file": ("v2.docx", build_docx(guide_blocks("nouvelle_version")), "application/octet-stream")},
                 headers=auth("admin"))
    ids["nouvelle_version"] = r.json()["id"]
    assert index(api, auth, ids["nouvelle_version"]).json()["status"] == "succeeded"
    api.post(f"{API}/{ids['nouvelle_version']}/publier", headers=auth("admin"))  # l'ancienne est remplacée
    return ids


def _found(db: Session, embedder: FakeEmbeddings, corpus: dict[str, int], query: str, **kwargs) -> set[str]:
    hits = search_chunks(db, embedder.embed_query(query), model=embedder.model, limit=200, **kwargs)
    by_id = {doc_id: name for name, doc_id in corpus.items()}
    return {by_id.get(hit.document_id, "autre") for hit in hits}


QUERY = "frais de scolarité de la licence informatique et pièces à fournir"


def test_search_returns_only_published_and_authorized_documents(db: Session, embedder, corpus):
    # Les documents exclus ont bien des passages en base, vectorisés avec le même modèle : seul le filtre les écarte.
    for name in ("brouillon", "retire", "ancienne_version", "interne", "formation_brouillon"):
        assert db.scalar(select(func.count()).select_from(DocumentChunk).where(
            DocumentChunk.source_document_id == corpus[name], DocumentChunk.embedding_model == embedder.model)) > 0
    assert _found(db, embedder, corpus, QUERY) == {"publie_iit", "publie_isb", "transverse", "nouvelle_version"}


def test_staff_audience_also_sees_internal_documents(db: Session, embedder, corpus):
    found = _found(db, embedder, corpus, QUERY, audience=Audience.staff)
    assert found == {"publie_iit", "publie_isb", "transverse", "nouvelle_version", "interne", "formation_brouillon"}
    assert not found & {"brouillon", "retire", "ancienne_version"}  # jamais, quelle que soit l'audience


def test_search_filters(db: Session, embedder, corpus, program_id):
    assert _found(db, embedder, corpus, QUERY, institution_ids=[2]) == {"publie_isb", "transverse"}
    assert _found(db, embedder, corpus, QUERY, doc_types=[SourceDocumentType.faq]) == set()
    assert "publie_iit" in _found(db, embedder, corpus, QUERY, program_id=program_id("IIT-LIC-INFO"))
    assert _found(db, embedder, corpus, QUERY, min_score=0.9999) == set()


def test_search_ranks_the_most_relevant_passage_first(db: Session, embedder, corpus):
    hits = search_chunks(db, embedder.embed_query("Relevés de notes du baccalauréat carte d'identité nationale"),
                         model=embedder.model, limit=3)
    assert hits[0].section_title.endswith("Pièces à fournir")
    assert hits[0].score >= hits[1].score >= hits[2].score
    assert hits[0].content == "- Relevés de notes du baccalauréat\n- Copie de la carte d'identité nationale"


def test_chunks_of_another_embedding_model_are_ignored(db: Session, embedder):
    # Les passages DEMO du seed (vecteurs « DEMO-fake-embedding ») ne sont pas comparables : jamais renvoyés.
    seed_chunks = db.scalar(select(func.count()).select_from(DocumentChunk)
                            .where(DocumentChunk.embedding_model != embedder.model))
    assert seed_chunks > 0
    assert search_chunks(db, embedder.embed_query("licence informatique"), model=embedder.model, limit=50) == []


# -------------------------------------------------------- configuration de la base vectorielle
def test_vector_column_and_index_match_the_embedding_model(owner_db: Session, embedder):
    column_type = owner_db.scalar(text(
        "SELECT format_type(atttypid, atttypmod) FROM pg_attribute "
        "WHERE attrelid = 'document_chunks'::regclass AND attname = 'embedding'"))
    assert column_type == f"vector({get_settings().embedding_dim})" == f"vector({embedder.dimension})"
    index_def = owner_db.scalar(text(
        "SELECT indexdef FROM pg_indexes WHERE indexname = 'ix_document_chunks_embedding_hnsw'"))
    assert "USING hnsw" in index_def and "vector_cosine_ops" in index_def


def test_pgvector_version_is_detected(db: Session):
    assert pgvector_version(db) >= (0, 5)


def test_replace_document_chunks_requires_one_vector_per_chunk(db: Session):
    document = db.scalars(select(SourceDocument)).first()
    with pytest.raises(ValueError):
        replace_document_chunks(db, document, [], [[0.1]], model="x")


def test_chunking_settings_are_used(api, auth, upload, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "rag_chunk_max_chars", 300)
    monkeypatch.setattr(settings, "rag_chunk_overlap_chars", 0)
    monkeypatch.setattr(settings, "rag_chunk_min_chars", 0)
    long_text = " ".join(f"Phrase {i} du règlement des études." for i in range(60))
    doc = upload(content=build_docx([("h1", "Règlement"), ("p", long_text)]))
    report = index(api, auth, doc["id"]).json()
    assert report["chunks"] >= len(long_text) // 300
    assert ChunkingConfig(300, 0, 0).max_chars == 300
