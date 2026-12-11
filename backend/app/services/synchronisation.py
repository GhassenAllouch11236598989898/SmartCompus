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

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.orm import Session

from app.core.errors import AppError, ConflictError, NotFoundError
from app.core.storage import LocalDocumentStorage, key_from_uri
from app.models import AuditLog, DocumentChange, DocumentChunk, SourceDocument, SyncJob, SyncLog, User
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

def delete_document_chunks(db: Session, document: SourceDocument, job: SyncJob | None = None) -> int:
    """SA-50 — supprime tous les passages d'un document (retiré / remplacé). Ré-exécutable sans erreur."""
    # Même verrou court que l'indexation : une indexation et une suppression du même document s'enchaînent.
    db.execute(select(SourceDocument.id).where(SourceDocument.id == document.id).with_for_update(key_share=True))
    deleted = db.execute(delete(DocumentChunk).where(DocumentChunk.source_document_id == document.id)).rowcount
    document.last_synced_at = _now()
    db.add(AuditLog(actor_type="system", action="document.unindex", entity_type="source_documents",
                    entity_id=document.id, details={"job_id": job.id if job else None, "deleted_chunks": deleted}))
    db.flush()
    return deleted
def process_job(db: Session, job: SyncJob, *, storage: LocalDocumentStorage, embedder: EmbeddingClient) -> JobResult:
    """Exécute un traitement : met la base vectorielle en accord avec l'état actuel du document."""
    cutoff = job.started_at or _now()
    document = db.get(SourceDocument, job.source_document_id)
    chunks = 0
    try:
        if document.status in (SourceDocumentStatus.superseded, SourceDocumentStatus.archived):
            # SA-50 : document retiré ou remplacé -> ses passages ne doivent plus exister dans la base vectorielle.
            deleted = delete_document_chunks(db, document, job)
            _finish(db, job, SyncStatus.succeeded,
                    f"Document retiré ou remplacé : {deleted} passage(s) supprimé(s) de la base vectorielle.")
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

# --- SA-50 : relance des traitements échoués ----------------------------------------------------------------------

def _latest_job_id(db: Session, document_id: int) -> int | None:
    return db.scalar(select(func.max(SyncJob.id)).where(SyncJob.source_document_id == document_id))


def retry_job(
    db: Session,
    job_id: int,
    *,
    storage: LocalDocumentStorage,
    embedder: EmbeddingClient,
    user: User | None = None,
) -> JobResult:
    """Relance un traitement échoué : nouveau traitement du même document, exécuté tout de suite.

    Refusé (409) si le traitement n'a pas échoué, ou si un traitement plus récent existe déjà pour ce
    document (échec déjà rattrapé, ou relance en attente / en cours) : deux relances ne créent jamais
    deux traitements, et l'indexation remplace les passages (aucun doublon dans la base vectorielle).
    """
    failed = db.get(SyncJob, job_id)
    if failed is None or failed.source_document_id is None:
        raise NotFoundError("Traitement de synchronisation introuvable.")
    if failed.status is not SyncStatus.failed:
        raise ConflictError("Seul un traitement échoué peut être relancé.")
    if _latest_job_id(db, failed.source_document_id) != failed.id:
        raise ConflictError("Ce document a déjà été retraité depuis cet échec : relance inutile.")

    document_id = failed.source_document_id
    retry = SyncJob(
        source_document_id=document_id,
        job_type=SyncJobType.reindex if _has_chunks(db, document_id) else SyncJobType.ingest,
        status=SyncStatus.running,
        started_at=_now(),
        triggered_by=user.id if user else None,
    )
    db.add(retry)
    db.flush()
    db.add(SyncLog(job=failed, level=SyncLogLevel.info, message=f"Relancé : traitement n°{retry.id}."))
    db.add(SyncLog(job=retry, level=SyncLogLevel.info, message=f"Relance du traitement échoué n°{failed.id}."))
    db.commit()
    return process_job(db, retry, storage=storage, embedder=embedder)


def retry_failed_jobs(
    db: Session,
    *,
    storage: LocalDocumentStorage,
    embedder: EmbeddingClient,
    user: User | None = None,
    max_jobs: int = 20,
) -> RunReport:
    """Relance le dernier traitement de chaque document lorsqu'il a échoué."""
    latest = (
        select(func.max(SyncJob.id).label("job_id"))
        .where(SyncJob.source_document_id.is_not(None))
        .group_by(SyncJob.source_document_id)
        .subquery()
    )
    failed_ids = db.scalars(
        select(SyncJob.id).join(latest, SyncJob.id == latest.c.job_id)
        .where(SyncJob.status == SyncStatus.failed).order_by(SyncJob.id).limit(max_jobs)
    ).all()
    report = RunReport()
    for failed_id in failed_ids:
        report.results.append(retry_job(db, failed_id, storage=storage, embedder=embedder, user=user))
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