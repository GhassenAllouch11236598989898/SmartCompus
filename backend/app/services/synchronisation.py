"""SA-49 — Traitement automatique des changements de documents et indexation dans la base vectorielle.

    document_changes (SA-48, en attente)  ->  sync_jobs « pending »  ->  worker  ->  index_document (SA-43/46)

1. ``enqueue_pending_changes`` crée UN traitement (``sync_jobs``, statut ``pending``) par document ayant des
   changements en attente — jamais deux traitements en attente pour le même document ;
2. ``claim_next_job`` réserve le plus ancien traitement en attente (``FOR UPDATE SKIP LOCKED`` : plusieurs
   workers peuvent tourner sans jamais traiter deux fois le même) et le passe ``running`` ;
3. ``process_job`` extrait le texte, découpe en passages, calcule les embeddings et met à jour pgvector
   (``index_document``), puis marque les changements couverts comme traités (``processed_at`` + ``sync_job_id``).

Suivi de chaque traitement : ``pending`` (en attente) -> ``running`` (en cours) -> ``succeeded`` / ``partial``
(terminé) ou ``failed`` (échoué, avec l'erreur dans ``last_error`` et ``sync_logs``).
Le worker (``scripts/sync_worker.py``) appelle ``run_pending`` à intervalle régulier.
"""

from dataclasses import dataclass, field
from datetime import UTC, datetime

from sqlalchemy import func, or_, select, update
from sqlalchemy.orm import Session

from app.core.errors import AppError, NotFoundError
from app.core.storage import LocalDocumentStorage, key_from_uri
from app.models import DocumentChange, DocumentChunk, SourceDocument, SyncJob, SyncLog, User
from app.models.catalog import SourceDocumentStatus
from app.models.documents import SyncJobType, SyncLogLevel, SyncStatus
from app.rag.embeddings import EmbeddingClient
from app.services import document_indexing as indexing
from app.schemas.synchronisation import SyncJobDetail, SyncJobOut, SyncJobResult, SyncLogOut, SyncRunReport
from app.services.document_changes import _to_out as change_out
from app.services.document_changes import pending_changes
from app.services.documents import read_scope

TERMINAL = (SyncStatus.succeeded, SyncStatus.partial, SyncStatus.failed)


@dataclass
class JobResult:
    job_id: int
    document_id: int
    status: str
    chunks: int = 0
    error: str | None = None


@dataclass
class RunReport:
    jobs_created: int = 0
    results: list[JobResult] = field(default_factory=list)

    @property
    def succeeded(self) -> int:
        return sum(1 for r in self.results if r.status in ("succeeded", "partial"))

    @property
    def failed(self) -> int:
        return sum(1 for r in self.results if r.status == "failed")


def _now() -> datetime:
    return datetime.now(UTC)


def _has_chunks(db: Session, document_id: int) -> bool:
    return db.scalar(select(func.count()).select_from(DocumentChunk)
                     .where(DocumentChunk.source_document_id == document_id)) > 0


def _open_job_exists(db: Session, document_id: int) -> bool:
    return db.scalar(
        select(func.count()).select_from(SyncJob).where(
            SyncJob.source_document_id == document_id,
            SyncJob.status.in_([SyncStatus.pending, SyncStatus.running]),
        )
    ) > 0


def enqueue_pending_changes(db: Session, *, triggered_by: User | None = None) -> list[SyncJob]:
    """Un traitement « en attente » par document qui a des changements non traités (sans doublon)."""
    document_ids: list[int] = []
    for change in pending_changes(db):
        if change.source_document_id not in document_ids:
            document_ids.append(change.source_document_id)

    jobs = []
    for document_id in document_ids:
        if _open_job_exists(db, document_id):
            continue  # déjà en attente ou en cours : il couvrira aussi ces changements
        job = SyncJob(
            source_document_id=document_id,
            job_type=SyncJobType.reindex if _has_chunks(db, document_id) else SyncJobType.ingest,
            status=SyncStatus.pending,
            triggered_by=triggered_by.id if triggered_by else None,
        )
        db.add(job)
        jobs.append(job)
    db.commit()
    return jobs


def claim_next_job(db: Session) -> SyncJob | None:
    """Réserve le plus ancien traitement en attente et le passe « en cours »."""
    job = db.scalars(
        select(SyncJob)
        .where(SyncJob.status == SyncStatus.pending, SyncJob.source_document_id.is_not(None))
        .order_by(SyncJob.created_at, SyncJob.id)
        .limit(1)
        .with_for_update(skip_locked=True)
    ).first()
    if job is None:
        return None
    job.status = SyncStatus.running
    job.started_at = _now()
    db.commit()
    return job


def _finish(db: Session, job: SyncJob, status: SyncStatus, message: str, *, processed: int = 0,
            error: str | None = None) -> None:
    job.status = status
    job.started_at = job.started_at or _now()
    job.finished_at = _now()
    job.processed_count = processed
    job.error_count = 1 if status is SyncStatus.failed else 0
    job.last_error = error
    level = SyncLogLevel.error if status is SyncStatus.failed else SyncLogLevel.info
    db.add(SyncLog(job=job, level=level, message=message))
    db.commit()


def _mark_changes_processed(db: Session, job: SyncJob, cutoff: datetime) -> int:
    """Rattache au traitement tous les changements du document détectés avant son lancement."""
    result = db.execute(
        update(DocumentChange)
        .where(
            DocumentChange.source_document_id == job.source_document_id,
            DocumentChange.processed_at.is_(None),
            DocumentChange.detected_at <= cutoff,
        )
        .values(processed_at=_now(), sync_job_id=job.id)
    )
    db.commit()
    return result.rowcount


def process_job(db: Session, job: SyncJob, *, storage: LocalDocumentStorage, embedder: EmbeddingClient) -> JobResult:
    """Exécute un traitement : met la base vectorielle en accord avec l'état actuel du document."""
    cutoff = job.started_at or _now()
    document = db.get(SourceDocument, job.source_document_id)
    chunks = 0
    try:
        if document.status in (SourceDocumentStatus.superseded, SourceDocumentStatus.archived):
            # Retiré ou remplacé : plus rien à indexer (ses passages sont exclus de la recherche ;
            # leur suppression est gérée par SA-50).
            _finish(db, job, SyncStatus.succeeded, "Document retiré ou remplacé : aucune indexation nécessaire.")
        elif key_from_uri(document.uri) is None:
            _finish(db, job, SyncStatus.succeeded, "Document de démonstration sans fichier : rien à extraire.")
        else:
            report = indexing.index_document(db, document, storage=storage, embedder=embedder, job=job)
            chunks = report.chunks
    except AppError as exc:
        # index_document a déjà enregistré l'échec (statut failed, last_error, sync_logs) avant de lever l'erreur.
        db.rollback()
        db.refresh(job)
        if job.status not in TERMINAL:
            _finish(db, job, SyncStatus.failed, str(exc), error=str(exc))
    except Exception as exc:  # erreur inattendue : le traitement est marqué échoué, le worker continue
        db.rollback()
        db.refresh(job)
        _finish(db, job, SyncStatus.failed, f"Erreur inattendue : {exc}", error=str(exc)[:2000])

    db.refresh(job)
    _mark_changes_processed(db, job, cutoff)
    return JobResult(job_id=job.id, document_id=job.source_document_id, status=job.status.value, chunks=chunks,
                     error=job.last_error)


def run_pending(
    db: Session,
    *,
    storage: LocalDocumentStorage,
    embedder: EmbeddingClient,
    max_jobs: int = 20,
    triggered_by: User | None = None,
) -> RunReport:
    """Un passage du worker : crée les traitements en attente puis en exécute au plus ``max_jobs``."""
    report = RunReport(jobs_created=len(enqueue_pending_changes(db, triggered_by=triggered_by)))
    for _ in range(max_jobs):
        job = claim_next_job(db)
        if job is None:
            break
        report.results.append(process_job(db, job, storage=storage, embedder=embedder))
    return report


# --- Suivi des traitements (API) -------------------------------------------------------------------------------

def _job_out(job: SyncJob, title: str | None) -> SyncJobOut:
    return SyncJobOut(
        id=job.id, document_id=job.source_document_id, document_title=title, job_type=job.job_type.value,
        status=job.status.value, created_at=job.created_at, started_at=job.started_at, finished_at=job.finished_at,
        processed_count=job.processed_count, error_count=job.error_count, last_error=job.last_error,
    )


def _jobs_query(user: User | None):
    stmt = select(SyncJob, SourceDocument.title).outerjoin(
        SourceDocument, SyncJob.source_document_id == SourceDocument.id
    )
    scope = read_scope(user) if user is not None else None
    if scope is not None:
        stmt = stmt.where(or_(SourceDocument.institution_id.is_(None), SourceDocument.institution_id.in_(scope)))
    return stmt


def list_jobs(
    db: Session,
    user: User | None,
    *,
    page: int = 1,
    page_size: int = 20,
    status: SyncStatus | None = None,
    document_id: int | None = None,
) -> tuple[list[SyncJobOut], int]:
    stmt = _jobs_query(user)
    if status is not None:
        stmt = stmt.where(SyncJob.status == status)
    if document_id is not None:
        stmt = stmt.where(SyncJob.source_document_id == document_id)
    total = db.scalar(select(func.count()).select_from(stmt.subquery()))
    rows = db.execute(stmt.order_by(SyncJob.created_at.desc(), SyncJob.id.desc())
                      .limit(page_size).offset((page - 1) * page_size)).all()
    return [_job_out(job, title) for job, title in rows], total


def job_detail(db: Session, user: User | None, job_id: int) -> SyncJobDetail:
    row = db.execute(_jobs_query(user).where(SyncJob.id == job_id)).first()
    if row is None:
        raise NotFoundError("Traitement de synchronisation introuvable.")
    job, title = row
    changes = db.scalars(select(DocumentChange).where(DocumentChange.sync_job_id == job.id)
                         .order_by(DocumentChange.id)).all()
    return SyncJobDetail(
        **_job_out(job, title).model_dump(),
        logs=[SyncLogOut(level=log.level.value, message=log.message, created_at=log.created_at) for log in job.logs],
        changes=[change_out(change, title or "") for change in changes],
    )


def run_report_out(report: RunReport) -> SyncRunReport:
    return SyncRunReport(
        jobs_created=report.jobs_created, processed=len(report.results), succeeded=report.succeeded,
        failed=report.failed,
        results=[SyncJobResult(job_id=r.job_id, document_id=r.document_id, status=r.status, chunks=r.chunks,
                               error=r.error) for r in report.results],
    )