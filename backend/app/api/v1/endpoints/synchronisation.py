"""Story SA-47 — Synchronisation automatique PostgreSQL <-> base de données vectorielle.

SA-48 : consultation des changements de documents détectés automatiquement (trigger PostgreSQL).
Accès : admin et direction (tout), responsables IIT / ISB (leur établissement + documents transverses).
"""

import math
from typing import Annotated

from fastapi import APIRouter, Depends, Query

from app.api.deps import DbSession, require_roles
from app.models import User
from app.models.documents import DocumentChangeType
from app.models.identity import RoleCode
from app.schemas.common import ERROR_RESPONSES, Page
from app.schemas.synchronisation import ChangesSummary, DocumentChangeOut
from app.services import document_changes as changes_service

router = APIRouter()

SyncReader = Annotated[
    User,
    Depends(require_roles(RoleCode.admin, RoleCode.direction, RoleCode.responsable_iit, RoleCode.responsable_isb)),
]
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