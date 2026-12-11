"""SA-49 — Traitement automatique des changements de documents et indexation dans la base vectorielle."""

import itertools

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.storage import LocalDocumentStorage, get_document_storage
from app.models import DocumentChange, DocumentChunk, SourceDocument, SyncJob
from app.models.documents import SyncStatus
from app.rag.embeddings import EmbeddingError, FakeEmbeddings, get_embedding_client
from app.services import synchronisation as sync
from scripts.sample_documents import build_pdf

DOCS = "/api/v1/documents"
SYNC = "/api/v1/synchronisation"
PDF_MIME = "application/pdf"
_counter = itertools.count(1)


class BrokenEmbeddings(FakeEmbeddings):
    """Serveur d'embeddings en panne."""

    def embed_documents(self, texts):
        raise EmbeddingError("Serveur d'embeddings injoignable (test).")


def pdf() -> bytes:
    n = next(_counter)
    return build_pdf([("h1", f"Règlement des admissions {n} (DEMO)"),
                      ("p", f"Pour s'inscrire en licence, le candidat dépose son dossier avant le 15 juillet. Réf {n}."),
                      ("h2", "Pièces à fournir"),
                      ("p", "Relevé de notes du baccalauréat, copie de la carte d'identité et photo récente.")])


@pytest.fixture
def storage(tmp_path) -> LocalDocumentStorage:
    return LocalDocumentStorage(tmp_path / "documents")


@pytest.fixture
def embedder() -> FakeEmbeddings:
    return FakeEmbeddings(dimension=get_settings().embedding_dim)


@pytest.fixture
def api(client, storage, embedder):
    client.app.dependency_overrides[get_document_storage] = lambda: storage
    client.app.dependency_overrides[get_embedding_client] = lambda: embedder
    return client


@pytest.fixture
def upload(api, auth):
    def _upload(**fields) -> dict:
        data = {"title": f"Règlement SA-49 {next(_counter)}", "doc_type": "procedure", "version": "2026-2027"}
        data |= {k: str(v).lower() if isinstance(v, bool) else str(v) for k, v in fields.items()}
        r = api.post(DOCS, data=data, files={"file": ("reglement.pdf", pdf(), PDF_MIME)}, headers=auth("admin"))
        assert r.status_code == 201, r.text
        return r.json()

    return _upload


def _run(db, storage, embedder, **kwargs):
    return sync.run_pending(db, storage=storage, embedder=embedder, max_jobs=1000, **kwargs)


def _jobs(db: Session, document_id: int) -> list[SyncJob]:
    db.expire_all()
    return list(db.scalars(select(SyncJob).where(SyncJob.source_document_id == document_id)
                           .order_by(SyncJob.id)).all())


def _pending(db: Session, document_id: int) -> int:
    return db.scalar(select(func.count()).select_from(DocumentChange).where(
        DocumentChange.source_document_id == document_id, DocumentChange.processed_at.is_(None)))


def _chunks(db: Session, document_id: int) -> int:
    return db.scalar(select(func.count()).select_from(DocumentChunk)
                     .where(DocumentChunk.source_document_id == document_id))


def test_new_document_is_indexed_automatically(upload, db, storage, embedder):
    doc = upload()
    assert _chunks(db, doc["id"]) == 0 and _pending(db, doc["id"]) == 1

    report = _run(db, storage, embedder)

    result = next(r for r in report.results if r.document_id == doc["id"])
    assert result.status == "succeeded" and result.chunks > 0
    assert _chunks(db, doc["id"]) == result.chunks
    assert _pending(db, doc["id"]) == 0  # changement traité
    [job] = _jobs(db, doc["id"])
    assert job.status is SyncStatus.succeeded and job.job_type.value == "ingest"
    assert job.started_at is not None and job.finished_at >= job.started_at
    change = db.scalars(select(DocumentChange).where(DocumentChange.source_document_id == doc["id"])).one()
    assert change.sync_job_id == job.id and change.processed_at is not None
    assert db.get(SourceDocument, doc["id"]).last_synced_at is not None


def test_second_run_does_nothing_without_new_change(upload, db, storage, embedder):
    doc = upload()
    _run(db, storage, embedder)
    report = _run(db, storage, embedder)
    assert all(r.document_id != doc["id"] for r in report.results)
    assert len(_jobs(db, doc["id"])) == 1


def test_several_changes_give_a_single_job(upload, api, auth, db, storage, embedder):
    doc = upload()
    api.post(f"{DOCS}/{doc['id']}/publier", headers=auth("admin"))
    api.patch(f"{DOCS}/{doc['id']}", json={"title": "Titre modifié SA-49"}, headers=auth("admin"))
    assert _pending(db, doc["id"]) == 3

    _run(db, storage, embedder)

    [job] = _jobs(db, doc["id"])
    linked = db.scalar(select(func.count()).select_from(DocumentChange).where(DocumentChange.sync_job_id == job.id))
    assert linked == 3


def test_modified_document_is_reindexed(upload, api, auth, db, storage, embedder):
    doc = upload(publish=True)
    _run(db, storage, embedder)
    api.patch(f"{DOCS}/{doc['id']}", json={"title": "Nouveau titre SA-49"}, headers=auth("admin"))

    _run(db, storage, embedder)

    jobs = _jobs(db, doc["id"])
    assert [j.job_type.value for j in jobs] == ["ingest", "reindex"]
    assert all(j.status is SyncStatus.succeeded for j in jobs)


def test_enqueue_never_duplicates_pending_jobs(upload, db):
    doc = upload()
    first = sync.enqueue_pending_changes(db)
    second = sync.enqueue_pending_changes(db)
    assert doc["id"] in {j.source_document_id for j in first}
    assert doc["id"] not in {j.source_document_id for j in second}
    [job] = _jobs(db, doc["id"])
    assert job.status is SyncStatus.pending


def test_claim_moves_job_to_running(upload, db):
    upload()
    sync.enqueue_pending_changes(db)
    job = sync.claim_next_job(db)
    assert job is not None
    assert job.status is SyncStatus.running and job.started_at is not None


def test_failure_is_recorded_and_worker_continues(upload, db, storage, embedder):
    doc = upload()
    report = _run(db, storage, BrokenEmbeddings(dimension=get_settings().embedding_dim))

    result = next(r for r in report.results if r.document_id == doc["id"])
    assert result.status == "failed" and "injoignable" in result.error
    [job] = _jobs(db, doc["id"])
    assert job.status is SyncStatus.failed and job.finished_at is not None and job.last_error
    assert _chunks(db, doc["id"]) == 0
    assert _pending(db, doc["id"]) == 0  # rattaché au traitement échoué (relance : SA-50)

    other = upload()  # le worker n'est pas bloqué : le document suivant est traité normalement
    report = _run(db, storage, embedder)
    assert next(r for r in report.results if r.document_id == other["id"]).status == "succeeded"


def test_withdrawn_document_needs_no_indexing(upload, api, auth, db, storage, embedder):
    doc = upload(publish=True)
    api.post(f"{DOCS}/{doc['id']}/retirer", headers=auth("admin"))
    _run(db, storage, embedder)
    [job] = _jobs(db, doc["id"])
    assert job.status is SyncStatus.succeeded
    assert "retiré" in job.logs[-1].message


def test_api_run_now_and_follow_jobs(upload, api, auth):
    doc = upload()
    r = api.post(f"{SYNC}/lancer", headers=auth("admin"))
    assert r.status_code == 200, r.text
    body = r.json()
    result = next(item for item in body["results"] if item["document_id"] == doc["id"])
    assert result["status"] == "succeeded" and body["succeeded"] >= 1

    r = api.get(f"{SYNC}/traitements", params={"document": doc["id"]}, headers=auth("admin"))
    [job] = r.json()["items"]
    assert job["status"] == "succeeded" and job["document_title"] == doc["title"]
    assert job["processed_count"] == result["chunks"]

    detail = api.get(f"{SYNC}/traitements/{job['id']}", headers=auth("admin")).json()
    assert detail["logs"] and detail["changes"][0]["change_type"] == "created"
    assert detail["changes"][0]["processed"] is True


def test_api_filters_failed_jobs(upload, api, auth, client):
    doc = upload()
    client.app.dependency_overrides[get_embedding_client] = lambda: BrokenEmbeddings(
        dimension=get_settings().embedding_dim)
    api.post(f"{SYNC}/lancer", headers=auth("admin"))
    r = api.get(f"{SYNC}/traitements", params={"statut": "failed", "document": doc["id"]}, headers=auth("admin"))
    assert r.json()["total"] == 1
    assert r.json()["items"][0]["last_error"]


def test_api_access_rules(api, auth):
    assert api.post(f"{SYNC}/lancer").status_code == 401
    assert api.post(f"{SYNC}/lancer", headers=auth("responsable.isb")).status_code == 403
    assert api.get(f"{SYNC}/traitements", headers=auth("amine.candidat")).status_code == 403
    assert api.get(f"{SYNC}/traitements", headers=auth("direction")).status_code == 200
    assert api.get(f"{SYNC}/traitements/999999", headers=auth("admin")).status_code == 404