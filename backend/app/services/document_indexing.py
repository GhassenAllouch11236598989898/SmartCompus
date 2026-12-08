"""SA-43 / SA-46 — alimentation de la base vectorielle pour un document.

    fichier stocké (SA-42) -> texte structuré (SA-44) -> passages + embeddings (SA-45) -> pgvector (SA-46)

Chaque exécution est tracée dans ``sync_jobs`` (type ingest / reindex, statut, durée, compteurs, erreur) et
``sync_logs`` (problèmes d'extraction : pages scannées, texte illisible...). Le traitement est **ré-exécutable** :
ré-indexer un document remplace ses passages, sans jamais créer de doublon.

Les calculs longs (extraction, appels au modèle d'embeddings) sont faits avant toute écriture : la transaction
d'enregistrement reste courte. L'automatisation (détection des changements, traitement en arrière-plan, relance
des échecs) relève de la story SA-47 : son worker appellera ``index_document`` en lui passant son ``SyncJob``.
"""

import time
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.errors import ConflictError, ServiceUnavailableError
from app.core.storage import (
    DocumentFormat,
    LocalDocumentStorage,
    StoredFileCorruptedError,
    StoredFileMissingError,
    key_from_uri,
)
from app.models import AuditLog, DocumentChunk, SourceDocument, SyncJob, SyncLog, User
from app.models.catalog import ExtractionStatus, SourceDocumentStatus
from app.models.documents import SyncJobType, SyncLogLevel, SyncStatus
from app.rag.chunking import ChunkingConfig, SourceInfo, chunk_blocks
from app.rag.embeddings import EmbeddingClient, EmbeddingError
from app.rag.extraction import ExtractionResult, extract_text
from app.rag.vector_store import replace_document_chunks
from app.schemas.documents import ChunkOut, ExtractionIssueOut, IndexingReport
from app.services.documents import FileIntegrityError


@dataclass(frozen=True)
class _Run:
    """Ce qui a été calculé avant l'écriture en base."""

    started_at: datetime
    extraction: ExtractionResult


def _now() -> datetime:
    return datetime.now(UTC)


def chunking_config() -> ChunkingConfig:
    settings = get_settings()
    return ChunkingConfig(max_chars=settings.rag_chunk_max_chars, overlap_chars=settings.rag_chunk_overlap_chars,
                          min_chars=settings.rag_chunk_min_chars)


def source_info(document: SourceDocument) -> SourceInfo:
    program = document.program
    return SourceInfo(
        document_id=document.id,
        title=document.title,
        version=document.version,
        doc_type=document.doc_type.value,
        institution_code=document.institution.code if document.institution else None,
        program_code=program.code if program else None,
        program_title=program.title if program else None,
        language=document.language,
    )


def _check_indexable(document: SourceDocument) -> str:
    if document.status in (SourceDocumentStatus.superseded, SourceDocumentStatus.archived):
        raise ConflictError("Document remplacé ou retiré : il n'alimente plus la base de connaissances.")
    key = key_from_uri(document.uri)
    if key is None:
        raise ConflictError("Aucun fichier importé pour ce document (démonstration) : utiliser "
                            "« python -m scripts.index_documents --reembed » pour recalculer ses passages.")
    return key


def _record_extraction(db: Session, document: SourceDocument, job: SyncJob, extraction: ExtractionResult) -> None:
    document.extraction_status = extraction.status
    document.extraction_report = extraction.report() | {"extracted_at": _now().isoformat()}
    for issue in extraction.issues:
        level = SyncLogLevel.warning if issue.severity == "warning" else SyncLogLevel.info
        db.add(SyncLog(job=job, level=level, message=issue.message, details=issue.as_dict()))


def _finish(job: SyncJob, status: SyncStatus, *, processed: int = 0, errors: int = 0,
            error: str | None = None) -> None:
    job.status = status
    job.finished_at = _now()
    job.processed_count = processed
    job.error_count = errors
    job.last_error = error


def _audit(db: Session, user: User | None, document: SourceDocument, details: dict) -> None:
    db.add(AuditLog(actor_type="user" if user else "system", actor_user_id=user.id if user else None,
                    action="document.index", entity_type="source_documents", entity_id=document.id,
                    details=details))


def _report(document: SourceDocument, job: SyncJob, extraction: ExtractionResult, chunks: int,
            model: str | None, started: float) -> IndexingReport:
    status = {SyncStatus.succeeded: "succeeded", SyncStatus.partial: "partial"}.get(job.status, "failed")
    return IndexingReport(
        document_id=document.id, job_id=job.id, status=status, extraction_status=extraction.status,
        pages=extraction.page_count, characters=extraction.characters, headings=extraction.headings,
        chunks=chunks, embedding_model=model, duration_ms=round((time.perf_counter() - started) * 1000, 1),
        issues=[ExtractionIssueOut(**issue.as_dict()) for issue in extraction.issues],
    )


def index_document(
    db: Session,
    document: SourceDocument,
    *,
    storage: LocalDocumentStorage,
    embedder: EmbeddingClient,
    user: User | None = None,
    config: ChunkingConfig | None = None,
    job: SyncJob | None = None,
) -> IndexingReport:
    """Extrait, découpe, vectorise et enregistre les passages d'un document (brouillon ou publié)."""
    started = time.perf_counter()
    started_at = _now()
    key = _check_indexable(document)
    already_indexed = db.scalar(select(func.count()).select_from(DocumentChunk)
                                .where(DocumentChunk.source_document_id == document.id)) > 0
    if job is None:
        job = SyncJob(source_document_id=document.id,
                      job_type=SyncJobType.reindex if already_indexed else SyncJobType.ingest,
                      triggered_by=user.id if user else None)
        db.add(job)
    job.status, job.started_at = SyncStatus.running, job.started_at or started_at

    try:
        data = storage.read(key, expected_sha256=document.content_hash)
    except (StoredFileMissingError, StoredFileCorruptedError) as exc:
        _finish(job, SyncStatus.failed, errors=1, error=str(exc))
        db.commit()
        raise FileIntegrityError(f"{exc} Importer une nouvelle version du document.") from None

    extraction = extract_text(data, DocumentFormat(key.rsplit(".", 1)[-1]))
    if extraction.status is ExtractionStatus.unreadable:
        _record_extraction(db, document, job, extraction)
        _finish(job, SyncStatus.failed, errors=1,
                error="Document illisible : " + "; ".join(i.message for i in extraction.warnings))
        db.flush()
        _audit(db, user, document, {"job_id": job.id, "status": "failed", "reason": "unreadable"})
        db.commit()
        return _report(document, job, extraction, 0, None, started)

    chunks = chunk_blocks(extraction.blocks, source_info(document), config or chunking_config())
    try:
        vectors = embedder.embed_documents([chunk.embedding_text() for chunk in chunks])
    except EmbeddingError as exc:
        _record_extraction(db, document, job, extraction)
        db.add(SyncLog(job=job, level=SyncLogLevel.error, message=str(exc), details={"code": "embeddings"}))
        _finish(job, SyncStatus.failed, errors=1, error=str(exc))
        db.commit()
        raise ServiceUnavailableError("Service d'embeddings indisponible : réessayer plus tard.") from exc

    # Verrou court sur le document (FOR NO KEY UPDATE, compatible avec la clé étrangère du sync_job) :
    # deux indexations simultanées du même document s'enchaînent au lieu de se percuter.
    db.execute(select(SourceDocument.id).where(SourceDocument.id == document.id).with_for_update(key_share=True))
    _record_extraction(db, document, job, extraction)
    count = replace_document_chunks(db, document, chunks, vectors, model=embedder.model)
    document.last_synced_at = _now()
    status = SyncStatus.partial if extraction.status is ExtractionStatus.partial else SyncStatus.succeeded
    _finish(job, status, processed=count, errors=len(extraction.warnings))
    db.add(SyncLog(job=job, level=SyncLogLevel.info,
                   message=f"{count} passage(s) indexé(s) avec le modèle {embedder.model}.",
                   details={"chunks": count, "model": embedder.model}))
    db.flush()
    _audit(db, user, document, {"job_id": job.id, "status": status.value, "chunks": count,
                                "model": embedder.model})
    db.commit()
    return _report(document, job, extraction, count, embedder.model, started)


def list_chunks(db: Session, document_id: int, *, page: int, page_size: int) -> tuple[list[ChunkOut], int]:
    total = db.scalar(select(func.count()).select_from(DocumentChunk)
                      .where(DocumentChunk.source_document_id == document_id))
    rows = db.scalars(select(DocumentChunk).where(DocumentChunk.source_document_id == document_id)
                      .order_by(DocumentChunk.chunk_index).limit(page_size).offset((page - 1) * page_size)).all()
    return [ChunkOut(id=c.id, chunk_index=c.chunk_index, section_title=c.section_title, page_number=c.page_number,
                     token_count=c.token_count, content=c.content, embedding_model=c.embedding_model,
                     has_embedding=c.embedding is not None, metadata=c.chunk_metadata) for c in rows], total
