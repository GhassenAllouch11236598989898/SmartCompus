"""SA-48 — Lecture des changements de documents détectés par PostgreSQL.

Les lignes de ``document_changes`` sont créées par le trigger ``trg_source_documents_changes``
(migration 0005) à chaque ajout, modification ou retrait d'un document : aucun code applicatif ne
peut « oublier » de signaler un changement. Ce module les expose (historique, changements en attente)
et fournit à la synchronisation (SA-49) la liste des documents à traiter.
"""

from collections.abc import Sequence

from sqlalchemy import Select, func, or_, select
from sqlalchemy.orm import Session

from app.models import DocumentChange, SourceDocument, User
from app.models.documents import DocumentChangeType
from app.schemas.synchronisation import ChangesSummary, DocumentChangeOut
from app.services.documents import read_scope


def _scoped(stmt: Select, user: User | None) -> Select:
    """Un responsable ne voit que les documents de son établissement (et les documents transverses)."""
    scope = read_scope(user) if user is not None else None
    if scope is None:
        return stmt
    return stmt.where(or_(SourceDocument.institution_id.is_(None), SourceDocument.institution_id.in_(scope)))


def _to_out(change: DocumentChange, title: str) -> DocumentChangeOut:
    return DocumentChangeOut(
        id=change.id,
        document_id=change.source_document_id,
        document_title=title,
        change_type=change.change_type,
        old_status=change.old_status,
        new_status=change.new_status,
        changed_fields=change.changed_fields,
        changed_by=change.changed_by,
        detected_at=change.detected_at,
        processed=change.processed_at is not None,
        processed_at=change.processed_at,
        sync_job_id=change.sync_job_id,
    )


def list_changes(
    db: Session,
    user: User | None,
    *,
    page: int = 1,
    page_size: int = 20,
    pending: bool | None = None,
    document_id: int | None = None,
    change_type: DocumentChangeType | None = None,
) -> tuple[list[DocumentChangeOut], int]:
    """Historique des changements, du plus récent au plus ancien."""
    stmt = select(DocumentChange, SourceDocument.title).join(
        SourceDocument, DocumentChange.source_document_id == SourceDocument.id
    )
    stmt = _scoped(stmt, user)
    if pending is True:
        stmt = stmt.where(DocumentChange.processed_at.is_(None))
    elif pending is False:
        stmt = stmt.where(DocumentChange.processed_at.is_not(None))
    if document_id is not None:
        stmt = stmt.where(DocumentChange.source_document_id == document_id)
    if change_type is not None:
        stmt = stmt.where(DocumentChange.change_type == change_type)

    total = db.scalar(select(func.count()).select_from(stmt.subquery()))
    rows = db.execute(
        stmt.order_by(DocumentChange.detected_at.desc(), DocumentChange.id.desc())
        .limit(page_size)
        .offset((page - 1) * page_size)
    ).all()
    return [_to_out(change, title) for change, title in rows], total


def pending_changes(db: Session, *, document_ids: Sequence[int] | None = None) -> list[DocumentChange]:
    """Changements non traités, du plus ancien au plus récent (ordre de traitement pour SA-49)."""
    stmt = select(DocumentChange).where(DocumentChange.processed_at.is_(None))
    if document_ids is not None:
        stmt = stmt.where(DocumentChange.source_document_id.in_(list(document_ids)))
    return list(db.scalars(stmt.order_by(DocumentChange.detected_at, DocumentChange.id)).all())


def pending_summary(db: Session, user: User | None) -> ChangesSummary:
    stmt = (
        select(DocumentChange.change_type, func.count(), func.count(func.distinct(DocumentChange.source_document_id)))
        .join(SourceDocument, DocumentChange.source_document_id == SourceDocument.id)
        .where(DocumentChange.processed_at.is_(None))
        .group_by(DocumentChange.change_type)
    )
    rows = db.execute(_scoped(stmt, user)).all()
    documents = db.scalar(
        _scoped(
            select(func.count(func.distinct(DocumentChange.source_document_id)))
            .join(SourceDocument, DocumentChange.source_document_id == SourceDocument.id)
            .where(DocumentChange.processed_at.is_(None)),
            user,
        )
    )
    by_type = {change_type.value: count for change_type, count, _ in rows}
    return ChangesSummary(pending=sum(by_type.values()), pending_documents=documents or 0, by_type=by_type)