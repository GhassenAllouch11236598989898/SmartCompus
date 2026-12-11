"""SA-50 — Modifications, suppressions et erreurs de la synchronisation (sans doublon)."""

import itertools

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.errors import ConflictError
from app.core.storage import LocalDocumentStorage, get_document_storage
from app.models import AuditLog, DocumentChunk, SourceDocument, SyncJob
from app.models.documents import SyncStatus
from app.rag.embeddings import EmbeddingError, FakeEmbeddings, get_embedding_client
from app.services import synchronisation as sync
from scripts.sample_documents import build_pdf

DOCS = "/api/v1/documents"
SYNC = "/api/v1/synchronisation"
PDF_MIME = "application/pdf"
_counter = itertools.count(1)


class BrokenEmbeddings(FakeEmbeddings):
    def embed_documents(self, texts):
        raise EmbeddingError("Serveur d'embeddings injoignable (test).")


def pdf() -> bytes:
    n = next(_counter)
    return build_pdf([("h1", f"Guide des inscriptions {n} (DEMO)"),
                      ("p", f"Les inscriptions en master ouvrent le 1er septembre. Référence {n}."),
                      ("h2", "Frais"),
                      ("p", "Les frais d'inscription sont payables en deux tranches.")])


@pytest.fixture
def storage(tmp_path) -> LocalDocumentStorage:
    return LocalDocumentStorage(tmp_path / "documents")


@pytest.fixture
def embedder() -> FakeEmbeddings:
    return FakeEmbeddings(dimension=get_settings().embedding_dim)


@pytest.fixture
def broken() -> BrokenEmbeddings:
    return BrokenEmbeddings(dimension=get_settings().embedding_dim)


@pytest.fixture
def api(client, storage, embedder):
    client.app.dependency_overrides[get_document_storage] = lambda: storage
    client.app.dependency_overrides[get_embedding_client] = lambda: embedder
    return client


@pytest.fixture
def upload(api, auth):
    def _upload(**fields) -> dict:
        data = {"title": f"Guide SA-50 {next(_counter)}", "doc_type": "procedure", "version": "2026-2027"}
        data |= {k: str(v).lower() if isinstance(v, bool) else str(v) for k, v in fields.items()}
        r = api.post(DOCS, data=data, files={"file": ("guide.pdf", pdf(), PDF_MIME)}, headers=auth("admin"))
        assert r.status_code == 201, r.text
        return r.json()

    return _upload


def _run(db, storage, embedder):
    return sync.run_pending(db, storage=storage, embedder=embedder, max_jobs=1000)


def _chunks(db: Session, document_id: int) -> list[DocumentChunk]:
    db.expire_all()
    return list(db.scalars(select(DocumentChunk).where(DocumentChunk.source_document_id == document_id)
                           .order_by(DocumentChunk.chunk_index)).all())


def _last_job(db: Session, document_id: int) -> SyncJob:
    db.expire_all()
    return db.scalars(select(SyncJob).where(SyncJob.source_document_id == document_id)
                      .order_by(SyncJob.id.desc())).first()


# --- Modifications -----------------------------------------------------------------------------------------------

def test_modified_document_passages_are_replaced_not_duplicated(upload, api, auth, db, storage, embedder):
    doc = upload(publish=True)
    _run(db, storage, embedder)
    before = _chunks(db, doc["id"])
    assert before
    before_ids, before_count = {c.id for c in before}, len(before)

    api.patch(f"{DOCS}/{doc['id']}", json={"title": "Guide SA-50 renommé"}, headers=auth("admin"))
    _run(db, storage, embedder)

    after = _chunks(db, doc["id"])
    assert len(after) == before_count  # remplacés, pas ajoutés
    assert [c.chunk_index for c in after] == list(range(len(after)))
    assert {c.id for c in after}.isdisjoint(before_ids)  # nouveaux passages
    assert all(c.chunk_metadata["source"]["title"] == "Guide SA-50 renommé" for c in after)


# --- Suppressions ------------------------------------------------------------------------------------------------

def test_withdrawn_document_passages_are_deleted(upload, api, auth, db, storage, embedder):
    doc = upload(publish=True)
    _run(db, storage, embedder)
    count = len(_chunks(db, doc["id"]))
    assert count > 0

    api.post(f"{DOCS}/{doc['id']}/retirer", headers=auth("admin"))
    _run(db, storage, embedder)

    assert _chunks(db, doc["id"]) == []
    job = _last_job(db, doc["id"])
    assert job.status is SyncStatus.succeeded
    assert f"{count} passage(s) supprimé(s)" in job.logs[-1].message
    audit = db.scalars(select(AuditLog).where(AuditLog.action == "document.unindex",
                                              AuditLog.entity_id == doc["id"])).one()
    assert audit.details["deleted_chunks"] == count


def test_new_version_replaces_old_passages(upload, api, auth, db, storage, embedder):
    old = upload(publish=True)
    _run(db, storage, embedder)
    r = api.post(f"{DOCS}/{old['id']}/versions", data={"version": "2027-2028", "publish": "true"},
                 files={"file": ("v2.pdf", pdf(), PDF_MIME)}, headers=auth("admin"))
    new = r.json()

    _run(db, storage, embedder)

    assert _chunks(db, old["id"]) == []  # ancienne version : passages supprimés
    assert _chunks(db, new["id"])        # nouvelle version : indexée


def test_deleting_twice_is_harmless(upload, api, auth, db, storage, embedder):
    doc = upload(publish=True)
    _run(db, storage, embedder)
    api.post(f"{DOCS}/{doc['id']}/retirer", headers=auth("admin"))
    _run(db, storage, embedder)
    assert sync.delete_document_chunks(db, db.get(SourceDocument, doc["id"])) == 0


# --- Erreurs et relances -----------------------------------------------------------------------------------------

def test_retry_failed_job_indexes_without_duplicates(upload, db, storage, embedder, broken):
    doc = upload()
    _run(db, storage, broken)
    failed = _last_job(db, doc["id"])
    assert failed.status is SyncStatus.failed and _chunks(db, doc["id"]) == []

    result = sync.retry_job(db, failed.id, storage=storage, embedder=embedder)

    assert result.status == "succeeded" and result.chunks > 0
    chunks = _chunks(db, doc["id"])
    assert len(chunks) == result.chunks
    assert len({c.chunk_index for c in chunks}) == len(chunks)  # aucun doublon
    retry = _last_job(db, doc["id"])
    assert retry.id == result.job_id != failed.id
    assert any("Relance du traitement échoué" in log.message for log in retry.logs)
    db.refresh(failed)
    assert any("Relancé" in log.message for log in failed.logs)


def test_retry_cannot_be_done_twice(upload, db, storage, embedder, broken):
    doc = upload()
    _run(db, storage, broken)
    failed = _last_job(db, doc["id"])
    sync.retry_job(db, failed.id, storage=storage, embedder=embedder)
    with pytest.raises(ConflictError):
        sync.retry_job(db, failed.id, storage=storage, embedder=embedder)
    jobs = db.scalar(select(func.count()).select_from(SyncJob).where(SyncJob.source_document_id == doc["id"]))
    assert jobs == 2  # l'échec + UNE relance


def test_only_failed_jobs_can_be_retried(upload, db, storage, embedder):
    doc = upload()
    _run(db, storage, embedder)
    with pytest.raises(ConflictError):
        sync.retry_job(db, _last_job(db, doc["id"]).id, storage=storage, embedder=embedder)


def test_retry_that_fails_again_can_be_retried_later(upload, db, storage, embedder, broken):
    doc = upload()
    _run(db, storage, broken)
    second = sync.retry_job(db, _last_job(db, doc["id"]).id, storage=storage, embedder=broken)
    assert second.status == "failed"
    third = sync.retry_job(db, second.job_id, storage=storage, embedder=embedder)
    assert third.status == "succeeded"
    assert len(_chunks(db, doc["id"])) == third.chunks


def test_retry_all_failed_jobs(upload, db, storage, embedder, broken):
    a, b = upload(), upload()
    _run(db, storage, broken)
    report = sync.retry_failed_jobs(db, storage=storage, embedder=embedder, max_jobs=1000)
    statuses = {r.document_id: r.status for r in report.results}
    assert statuses[a["id"]] == "succeeded" and statuses[b["id"]] == "succeeded"
    again = sync.retry_failed_jobs(db, storage=storage, embedder=embedder, max_jobs=1000)
    assert a["id"] not in {r.document_id for r in again.results}  # plus rien à relancer pour eux


# --- API ---------------------------------------------------------------------------------------------------------

def test_api_retry_flow(upload, api, auth, client, db, broken, embedder):
    doc = upload()
    client.app.dependency_overrides[get_embedding_client] = lambda: broken
    api.post(f"{SYNC}/lancer", headers=auth("admin"))
    failed_id = _last_job(db, doc["id"]).id

    client.app.dependency_overrides[get_embedding_client] = lambda: embedder
    r = api.post(f"{SYNC}/traitements/{failed_id}/relancer", headers=auth("admin"))
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "succeeded" and r.json()["chunks"] > 0

    assert api.post(f"{SYNC}/traitements/{failed_id}/relancer", headers=auth("admin")).status_code == 409
    assert api.post(f"{SYNC}/traitements/999999/relancer", headers=auth("admin")).status_code == 404


def test_api_retry_all_and_access(upload, api, auth, client, broken, embedder):
    upload()
    client.app.dependency_overrides[get_embedding_client] = lambda: broken
    api.post(f"{SYNC}/lancer", headers=auth("admin"))
    client.app.dependency_overrides[get_embedding_client] = lambda: embedder

    assert api.post(f"{SYNC}/traitements/relancer-echecs", headers=auth("responsable.iit")).status_code == 403
    r = api.post(f"{SYNC}/traitements/relancer-echecs", headers=auth("admin"))
    assert r.status_code == 200
    assert r.json()["failed"] == 0 and r.json()["succeeded"] >= 1