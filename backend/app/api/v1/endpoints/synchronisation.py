"""Story SA-47 — Synchronisation automatique PostgreSQL <-> base de données vectorielle.

SA-48 : consultation des changements de documents détectés automatiquement (trigger PostgreSQL).
SA-49 : traitement automatique (worker scripts/sync_worker.py) et suivi de l'état de chaque traitement.
Accès : admin et direction (tout), responsables IIT / ISB (leur établissement + documents transverses).
"""

import math
from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query

from app.api.deps import DbSession, require_roles
from app.core.config import get_settings
from app.core.storage import LocalDocumentStorage, get_document_storage
from app.models import User
from app.models.documents import DocumentChangeType, SyncStatus
from app.models.identity import RoleCode
from app.rag.embeddings import EmbeddingClient, get_embedding_client
from app.schemas.common import ERROR_RESPONSES, Page
from app.schemas.synchronisation import (
    ChangesSummary,
    DocumentChangeOut,
    SyncJobDetail,
    SyncJobOut,
    SyncJobResult,
    SyncRunReport,
)
from app.services import document_changes as changes_service
from app.services import synchronisation as sync_service

router = APIRouter()

SyncReader = Annotated[
    User,
    Depends(require_roles(RoleCode.admin, RoleCode.direction, RoleCode.responsable_iit, RoleCode.responsable_isb)),
]
SyncManager = Annotated[User, Depends(require_roles(RoleCode.admin))]
Storage = Annotated[LocalDocumentStorage, Depends(get_document_storage)]
Embedder = Annotated[EmbeddingClient, Depends(get_embedding_client)]
_RESPONSES = {code: ERROR_RESPONSES[code] for code in (401, 403, 422)}


@router.get(
    "/changements",
    response_model=Page[DocumentChangeOut],
    summary="Historique des changements de documents (ajouts, modifications, retraits)",
    responses=_RESPONSES,
)
def list_changes(
    db: DbSession,
    user: SyncReader,
    a_traiter: Annotated[bool | None, Query(description="true : en attente ; false : déjà synchronisés")] = None,
    document: Annotated[int | None, Query(ge=1, description="Identifiant du document")] = None,
    type: Annotated[DocumentChangeType | None, Query(description="Type de changement")] = None,  # noqa: A002
    page: Annotated[int, Query(ge=1)] = 1,
    taille: Annotated[int, Query(ge=1, le=100, description="Éléments par page")] = 20,
) -> Page[DocumentChangeOut]:
    items, total = changes_service.list_changes(
        db, user, page=page, page_size=taille, pending=a_traiter, document_id=document, change_type=type
    )
    return Page(items=items, page=page, page_size=taille, total=total, pages=math.ceil(total / taille))


@router.get(
    "/changements/resume",
    response_model=ChangesSummary,
    summary="Nombre de changements en attente de synchronisation",
    responses=_RESPONSES,
)
def changes_summary(db: DbSession, user: SyncReader) -> ChangesSummary:
    return changes_service.pending_summary(db, user)


# --- SA-49 : traitements -----------------------------------------------------------------------------------------

@router.post(
    "/lancer",
    response_model=SyncRunReport,
    summary="Lancer la synchronisation maintenant (admin)",
    description="Fait immédiatement ce que le worker fait automatiquement toutes les "
    "`SYNC_WORKER_INTERVAL_S` secondes : crée un traitement par document modifié, puis extrait, découpe, "
    "vectorise et met à jour la base vectorielle.",
    responses=_RESPONSES,
)
def run_now(db: DbSession, user: SyncManager, storage: Storage, embedder: Embedder) -> SyncRunReport:
    report = sync_service.run_pending(db, storage=storage, embedder=embedder,
                                      max_jobs=get_settings().sync_worker_batch_size, triggered_by=user)
    return sync_service.run_report_out(report)


@router.get(
    "/traitements",
    response_model=Page[SyncJobOut],
    summary="Suivi des traitements (en attente, en cours, terminés, échoués)",
    responses=_RESPONSES,
)
def list_jobs(
    db: DbSession,
    user: SyncReader,
    statut: Annotated[SyncStatus | None, Query(description="pending, running, succeeded, partial, failed")] = None,
    document: Annotated[int | None, Query(ge=1, description="Identifiant du document")] = None,
    page: Annotated[int, Query(ge=1)] = 1,
    taille: Annotated[int, Query(ge=1, le=100, description="Éléments par page")] = 20,
) -> Page[SyncJobOut]:
    items, total = sync_service.list_jobs(db, user, page=page, page_size=taille, status=statut, document_id=document)
    return Page(items=items, page=page, page_size=taille, total=total, pages=math.ceil(total / taille))


@router.get(
    "/traitements/{job_id}",
    response_model=SyncJobDetail,
    summary="Détail d'un traitement : journal et changements pris en compte",
    responses={code: ERROR_RESPONSES[code] for code in (401, 403, 404)},
)
def job_detail(db: DbSession, user: SyncReader, job_id: Annotated[int, Path(ge=1)]) -> SyncJobDetail:
    return sync_service.job_detail(db, user, job_id)


# --- SA-50 : relance des traitements échoués ------------------------------------------------------------------------

@router.post(
    "/traitements/relancer-echecs",
    response_model=SyncRunReport,
    summary="Relancer tous les traitements échoués (admin)",
    description="Relance, pour chaque document, son dernier traitement s'il a échoué. Les passages sont "
    "remplacés : une relance ne crée jamais de doublon.",
    responses=_RESPONSES,
)
def retry_failed(db: DbSession, user: SyncManager, storage: Storage, embedder: Embedder) -> SyncRunReport:
    report = sync_service.retry_failed_jobs(db, storage=storage, embedder=embedder, user=user,
                                            max_jobs=get_settings().sync_worker_batch_size)
    return sync_service.run_report_out(report)


@router.post(
    "/traitements/{job_id}/relancer",
    response_model=SyncJobResult,
    summary="Relancer un traitement échoué (admin)",
    description="Crée et exécute immédiatement un nouveau traitement du même document. 409 si le traitement "
    "n'a pas échoué ou si le document a déjà été retraité depuis.",
    responses={code: ERROR_RESPONSES[code] for code in (401, 403, 404, 409)},
)
def retry_job(
    db: DbSession, user: SyncManager, storage: Storage, embedder: Embedder, job_id: Annotated[int, Path(ge=1)]
) -> SyncJobResult:
    result = sync_service.retry_job(db, job_id, storage=storage, embedder=embedder, user=user)
    return SyncJobResult(job_id=result.job_id, document_id=result.document_id, status=result.status,
                         chunks=result.chunks, error=result.error)