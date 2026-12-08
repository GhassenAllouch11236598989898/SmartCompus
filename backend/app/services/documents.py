"""SA-41 / SA-42 — documents officiels : import, consultation, modification, publication, versions, retrait.

Cycle de vie d'un document (aucune suppression physique, chaque changement de statut est historisé) :

    draft (importé) --publier--> active (publié, utilisé par l'agent IA)
    active --nouvelle version publiée--> superseded (remplacé, conservé pour la traçabilité)
    draft | active | superseded --retirer--> archived (retiré)

Périmètre (RBAC) :
- lecture : admin et direction (tous les documents) ; responsable IIT / ISB (son établissement + documents
  transverses sans établissement). Hors périmètre de lecture : 404, pour ne pas révéler l'existence du document ;
- écriture : admin (tout) ; responsable IIT / ISB (documents de son établissement uniquement). Les documents
  transverses sont réservés à l'admin.
"""

import unicodedata
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any

from sqlalchemy import Select, func, or_, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload

from app.core.config import get_settings
from app.core.errors import AppError, ConflictError, ForbiddenError, NotFoundError, UnprocessableError
from app.core.storage import (
    MIME_TYPES,
    DocumentFormat,
    LocalDocumentStorage,
    StoredFileCorruptedError,
    StoredFileMissingError,
    detect_format,
    key_from_uri,
    sha256_hex,
)
from app.models import AuditLog, DocumentChunk, Institution, Program, SourceDocument, SyncJob, User
from app.models.catalog import DocumentVisibility, ProgramStatus, SourceDocumentStatus, SourceDocumentType
from app.models.identity import RoleCode
from app.schemas.documents import (
    DocumentDetail,
    DocumentFile,
    IndexingJobSummary,
    DocumentPatch,
    DocumentSummary,
    DocumentVersion,
    DocumentVersions,
)
from app.services.formations import managed_institution_ids

API_PREFIX = "/api/v1/documents"
_FROZEN = (SourceDocumentStatus.superseded, SourceDocumentStatus.archived)


class FileIntegrityError(AppError):
    """Le fichier attendu est absent du stockage ou ne correspond plus à son empreinte."""

    status_code, code = 500, "file_integrity_error"


@dataclass(frozen=True)
class UploadedFile:
    data: bytes
    filename: str | None = None
    content_type: str | None = None


@dataclass(frozen=True)
class DocumentInput:
    """Informations saisies à l'import d'un document."""

    title: str
    doc_type: SourceDocumentType
    version: str
    institution_id: int | None = None
    program_id: int | None = None
    language: str = "fr"
    document_date: date | None = None
    visibility: DocumentVisibility = DocumentVisibility.public


# ------------------------------------------------------------------------- périmètre
def read_scope(user: User) -> list[int] | None:
    """None = tous les établissements ; sinon établissements lisibles (les documents transverses le sont aussi)."""
    if user.role_codes & {RoleCode.admin, RoleCode.direction}:
        return None
    return managed_institution_ids(user) or []


def _readable(user: User, document: SourceDocument) -> bool:
    scope = read_scope(user)
    return scope is None or document.institution_id is None or document.institution_id in scope


def _assert_can_manage(user: User, institution_id: int | None) -> None:
    allowed = managed_institution_ids(user)
    if allowed is None:  # admin
        return
    if institution_id is None:
        raise ForbiddenError("Les documents transverses (sans établissement) sont gérés par l'administrateur.")
    if institution_id not in allowed:
        raise ForbiddenError("Ce document est hors de votre périmètre (établissement).")


def _load(db: Session, document_id: int) -> SourceDocument | None:
    return db.scalars(
        select(SourceDocument)
        .options(joinedload(SourceDocument.institution), joinedload(SourceDocument.program))
        .where(SourceDocument.id == document_id)
    ).first()


def get_visible_document(db: Session, user: User, document_id: int) -> SourceDocument:
    document = _load(db, document_id)
    if document is None or not _readable(user, document):
        raise NotFoundError(f"Document {document_id} introuvable.")
    return document


def get_managed_document(db: Session, user: User, document_id: int) -> SourceDocument:
    document = get_visible_document(db, user, document_id)
    _assert_can_manage(user, document.institution_id)
    return document


# ------------------------------------------------------------------------- lecture
def _successor_id(db: Session, document_id: int) -> int | None:
    return db.scalar(select(SourceDocument.id).where(SourceDocument.previous_version_id == document_id))


def chunk_count(db: Session, document_id: int) -> int:
    return db.scalar(
        select(func.count()).select_from(DocumentChunk).where(DocumentChunk.source_document_id == document_id)
    )


def last_indexing(db: Session, document_id: int) -> IndexingJobSummary | None:
    """Dernier traitement d'indexation (sync_jobs) : utile au suivi de l'indexation par le responsable."""
    job = db.scalars(select(SyncJob).where(SyncJob.source_document_id == document_id)
                     .order_by(SyncJob.id.desc()).limit(1)).first()
    if job is None:
        return None
    return IndexingJobSummary(job_id=job.id, job_type=job.job_type.value, status=job.status.value,
                              started_at=job.started_at, finished_at=job.finished_at,
                              processed_count=job.processed_count, last_error=job.last_error)


def to_detail(db: Session, document: SourceDocument) -> DocumentDetail:
    has_file = key_from_uri(document.uri) is not None
    summary = DocumentSummary.model_validate(document).model_dump()
    return DocumentDetail(
        **summary,
        file=DocumentFile(
            has_file=has_file,
            original_filename=document.original_filename,
            mime_type=document.mime_type,
            size_bytes=document.size_bytes,
            sha256=document.content_hash,
            download_url=f"{API_PREFIX}/{document.id}/fichier" if has_file else None,
        ),
        previous_version_id=document.previous_version_id,
        next_version_id=_successor_id(db, document.id),
        uploaded_by=document.uploaded_by,
        extraction_report=document.extraction_report,
        chunk_count=chunk_count(db, document.id),
        last_indexing=last_indexing(db, document.id),
    )


def document_detail(db: Session, user: User, document_id: int) -> DocumentDetail:
    return to_detail(db, get_visible_document(db, user, document_id))


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def list_documents(
    db: Session,
    user: User,
    *,
    page: int,
    page_size: int,
    institution_code: str | None = None,
    program_id: int | None = None,
    doc_type: SourceDocumentType | None = None,
    status: SourceDocumentStatus | None = None,
    visibility: DocumentVisibility | None = None,
    search: str | None = None,
    sort: str = "recent",
) -> tuple[list[DocumentSummary], int]:
    conditions: list[Any] = []
    scope = read_scope(user)
    if scope is not None:
        conditions.append(or_(SourceDocument.institution_id.is_(None), SourceDocument.institution_id.in_(scope)))
    if institution_code:
        conditions.append(SourceDocument.institution_id.in_(
            select(Institution.id).where(func.upper(Institution.code) == institution_code.strip().upper())
        ))
    if program_id is not None:
        conditions.append(SourceDocument.program_id == program_id)
    if doc_type is not None:
        conditions.append(SourceDocument.doc_type == doc_type)
    # Par défaut : versions courantes (les versions remplacées restent consultables via /versions).
    conditions.append(SourceDocument.status == status if status is not None
                      else SourceDocument.status != SourceDocumentStatus.superseded)
    if visibility is not None:
        conditions.append(SourceDocument.visibility == visibility)
    if search:
        conditions.append(SourceDocument.title.ilike(f"%{_escape_like(search.strip())}%", escape="\\"))

    total = db.scalar(select(func.count()).select_from(SourceDocument).where(*conditions))
    order = (
        (SourceDocument.title.asc(), SourceDocument.version.asc())
        if sort == "titre"
        else (SourceDocument.updated_at.desc(), SourceDocument.id.desc())
    )
    stmt: Select = (
        select(SourceDocument)
        .options(joinedload(SourceDocument.institution), joinedload(SourceDocument.program))
        .where(*conditions)
        .order_by(*order)
        .limit(page_size)
        .offset((page - 1) * page_size)
    )
    items = db.scalars(stmt).unique().all()
    return [DocumentSummary.model_validate(d) for d in items], total


def _lineage(db: Session, document: SourceDocument) -> list[SourceDocument]:
    """Toutes les versions du document, de la plus ancienne à la plus récente."""
    seen = {document.id}
    older: list[SourceDocument] = []
    current = document
    while current.previous_version_id is not None and current.previous_version_id not in seen:
        current = db.get(SourceDocument, current.previous_version_id)
        seen.add(current.id)
        older.append(current)
    newer: list[SourceDocument] = []
    next_id = _successor_id(db, document.id)
    while next_id is not None and next_id not in seen:
        seen.add(next_id)
        newer.append(db.get(SourceDocument, next_id))
        next_id = _successor_id(db, next_id)
    return [*reversed(older), document, *newer]


def document_versions(db: Session, user: User, document_id: int) -> DocumentVersions:
    document = get_visible_document(db, user, document_id)
    versions = _lineage(db, document)
    current = next((v.id for v in versions if v.status == SourceDocumentStatus.active), None)
    return DocumentVersions(
        document_id=document.id,
        current_version_id=current,
        versions=[DocumentVersion.model_validate(v) for v in versions],
    )


def document_file(
    db: Session, user: User, storage: LocalDocumentStorage, document_id: int
) -> tuple[bytes, str, str]:
    """Contenu, nom et type MIME du fichier d'origine ; l'intégrité (SHA-256) est vérifiée à chaque lecture."""
    document = get_visible_document(db, user, document_id)
    key = key_from_uri(document.uri)
    if key is None:
        raise NotFoundError("Aucun fichier importé pour ce document (document de démonstration sans fichier).")
    try:
        data = storage.read(key, expected_sha256=document.content_hash)
    except StoredFileMissingError:
        raise FileIntegrityError("Fichier absent du stockage : importer une nouvelle version du document.") from None
    except StoredFileCorruptedError:
        raise FileIntegrityError("Le fichier stocké a été modifié (empreinte SHA-256 différente).") from None
    extension = key.rsplit(".", 1)[-1]
    filename = document.original_filename or f"document-{document.id}.{extension}"
    return data, filename, document.mime_type or "application/octet-stream"


# ------------------------------------------------------------------------- écriture
def _now() -> datetime:
    return datetime.now(UTC)


def _set_actor(db: Session, user: User) -> None:
    # Lu par le trigger log_status_change (status_history.changed_by), le temps de la transaction.
    db.execute(text("SELECT set_config('app.current_user_id', :uid, true)"), {"uid": str(user.id)})


def _audit(db: Session, user: User, action: str, document: SourceDocument, details: dict[str, Any]) -> None:
    db.add(AuditLog(actor_type="user", actor_user_id=user.id, action=action, entity_type="source_documents",
                    entity_id=document.id, details=details))


def _commit(db: Session) -> None:
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        message = str(exc.orig)
        if "uq_source_documents_content_hash" in message:
            raise ConflictError("Ce fichier a déjà été importé.") from None
        if "uq_source_documents_title_version" in message:
            raise ConflictError("Un document porte déjà ce titre et cette version.") from None
        if "uq_source_documents_previous_version_id" in message:
            raise ConflictError("Une version plus récente existe déjà pour ce document.") from None
        raise UnprocessableError("Contrainte de données violée.") from None


def _clean_title(title: str) -> str:
    cleaned = " ".join(title.split())
    if len(cleaned) < 3:
        raise UnprocessableError("Titre trop court (3 caractères minimum).",
                                 details=[{"loc": ["body", "title"], "msg": "trop court", "type": "value_error"}])
    return cleaned[:255]


def _clean_version(version: str) -> str:
    cleaned = " ".join(version.split())
    if not cleaned:
        raise UnprocessableError("Version obligatoire.",
                                 details=[{"loc": ["body", "version"], "msg": "vide", "type": "value_error"}])
    return cleaned[:50]


def _clean_filename(filename: str | None, fmt: DocumentFormat) -> str:
    """Nom d'origine affichable (jamais utilisé comme chemin) : sans dossier ni caractère de contrôle."""
    base = (filename or "").replace("\\", "/").rsplit("/", 1)[-1]
    base = "".join(ch for ch in base if unicodedata.category(ch)[0] != "C").strip()
    return (base or f"document.{fmt.value}")[:255]


def _validate_upload(upload: UploadedFile) -> DocumentFormat:
    max_mb = get_settings().documents_max_upload_mb
    if not upload.data:
        raise UnprocessableError("Le fichier est vide.",
                                 details=[{"loc": ["body", "file"], "msg": "fichier vide", "type": "value_error"}])
    if len(upload.data) > max_mb * 1024 * 1024:
        raise UnprocessableError(
            f"Fichier trop volumineux (maximum {max_mb} Mo).",
            details=[{"loc": ["body", "file"], "msg": f"taille > {max_mb} Mo", "type": "value_error"}],
        )
    fmt = detect_format(upload.data)
    if fmt is None:
        raise UnprocessableError(
            "Format non pris en charge : seuls les fichiers PDF et DOCX sont acceptés.",
            details=[{"loc": ["body", "file"], "msg": f"type annoncé : {upload.content_type or 'inconnu'}",
                      "type": "unsupported_format"}],
        )
    return fmt


def _resolve_scope(
    db: Session, user: User, institution_id: int | None, program_id: int | None, *, default_to_own: bool
) -> int | None:
    """Vérifie établissement + formation et le droit de gérer ; renvoie l'établissement retenu."""
    errors = []
    program: Program | None = None
    if program_id is not None:
        program = db.get(Program, program_id)
        if program is None:
            errors.append({"loc": ["body", "program_id"], "msg": "formation inexistante", "type": "reference"})
        elif program.status == ProgramStatus.archived:
            errors.append({"loc": ["body", "program_id"], "msg": "formation archivée", "type": "reference"})
    if institution_id is not None and db.get(Institution, institution_id) is None:
        errors.append({"loc": ["body", "institution_id"], "msg": "établissement inexistant", "type": "reference"})
    if errors:
        raise UnprocessableError("Références invalides.", details=errors)
    if program is not None:
        if institution_id is None:
            institution_id = program.institution_id
        elif institution_id != program.institution_id:
            raise UnprocessableError(
                "La formation n'appartient pas à cet établissement.",
                details=[{"loc": ["body", "program_id"], "msg": "établissement différent", "type": "reference"}],
            )
    if institution_id is None and default_to_own:
        own = managed_institution_ids(user)
        if own is not None and len(own) == 1:  # responsable : son établissement par défaut
            institution_id = own[0]
    _assert_can_manage(user, institution_id)
    return institution_id


def _assert_unique(
    db: Session, user: User, *, content_hash: str | None = None, title: str | None = None,
    version: str | None = None, exclude_id: int | None = None,
) -> None:
    if content_hash is not None:
        existing = db.scalars(select(SourceDocument).where(SourceDocument.content_hash == content_hash)).first()
        if existing is not None:
            if _readable(user, existing):
                raise ConflictError(
                    f"Ce fichier a déjà été importé (document {existing.id} « {existing.title} », "
                    f"version {existing.version}).",
                    details={"document_id": existing.id},
                )
            raise ConflictError("Ce fichier a déjà été importé dans un autre périmètre.")
    if title is not None and version is not None:
        stmt = select(SourceDocument.id).where(SourceDocument.title == title, SourceDocument.version == version)
        if exclude_id is not None:
            stmt = stmt.where(SourceDocument.id != exclude_id)
        existing_id = db.scalar(stmt)
        if existing_id is not None:
            raise ConflictError("Un document porte déjà ce titre et cette version.",
                                details={"document_id": existing_id})


def _publish(db: Session, document: SourceDocument) -> list[int]:
    """Publie le document ; la version publiée précédente de sa lignée passe en « remplacée »."""
    superseded: list[int] = []
    seen = {document.id}
    previous_id = document.previous_version_id
    while previous_id is not None and previous_id not in seen:
        seen.add(previous_id)
        previous = db.get(SourceDocument, previous_id)
        if previous.status == SourceDocumentStatus.active:
            previous.status = SourceDocumentStatus.superseded
            superseded.append(previous.id)
        previous_id = previous.previous_version_id
    document.status = SourceDocumentStatus.active
    document.published_at = _now()
    return superseded


def _store_new_document(
    db: Session, user: User, storage: LocalDocumentStorage, upload: UploadedFile, fmt: DocumentFormat,
    **values: Any,
) -> SourceDocument:
    stored = storage.save(upload.data, fmt)
    document = SourceDocument(
        content_hash=stored.sha256,
        uri=stored.uri,
        original_filename=_clean_filename(upload.filename, fmt),
        mime_type=MIME_TYPES[fmt],
        size_bytes=stored.size_bytes,
        uploaded_by=user.id,
        status=SourceDocumentStatus.draft,
        is_demo=False,
        **values,
    )
    db.add(document)
    db.flush()
    return document


def create_document(
    db: Session, user: User, storage: LocalDocumentStorage, data: DocumentInput, upload: UploadedFile,
    *, publish: bool = False,
) -> DocumentDetail:
    fmt = _validate_upload(upload)
    title, version = _clean_title(data.title), _clean_version(data.version)
    institution_id = _resolve_scope(db, user, data.institution_id, data.program_id, default_to_own=True)
    _assert_unique(db, user, content_hash=sha256_hex(upload.data), title=title, version=version)
    _set_actor(db, user)
    document = _store_new_document(
        db, user, storage, upload, fmt,
        institution_id=institution_id, program_id=data.program_id, title=title, doc_type=data.doc_type,
        version=version, language=data.language, document_date=data.document_date, visibility=data.visibility,
    )
    details: dict[str, Any] = {"title": title, "version": version, "sha256": document.content_hash}
    if publish:
        _publish(db, document)
        details["published"] = True
    _audit(db, user, "document.create", document, details)
    _commit(db)
    return document_detail(db, user, document.id)


def create_new_version(
    db: Session, user: User, storage: LocalDocumentStorage, document_id: int, upload: UploadedFile, *,
    version: str, title: str | None = None, document_date: date | None = None, language: str | None = None,
    publish: bool = False,
) -> DocumentDetail:
    base = get_managed_document(db, user, document_id)
    successor = _successor_id(db, base.id)
    if successor is not None:
        latest = _lineage(db, base)[-1]
        raise ConflictError(
            f"Une version plus récente existe déjà (document {latest.id}) : partir de la dernière version.",
            details={"latest_version_id": latest.id},
        )
    fmt = _validate_upload(upload)
    new_title = _clean_title(title) if title else base.title
    new_version = _clean_version(version)
    _assert_unique(db, user, content_hash=sha256_hex(upload.data), title=new_title, version=new_version)
    _set_actor(db, user)
    document = _store_new_document(
        db, user, storage, upload, fmt,
        institution_id=base.institution_id, program_id=base.program_id, title=new_title, doc_type=base.doc_type,
        version=new_version, language=language or base.language, document_date=document_date,
        visibility=base.visibility, previous_version_id=base.id,
    )
    details: dict[str, Any] = {"previous_version_id": base.id, "version": new_version,
                               "sha256": document.content_hash}
    if publish:
        details["superseded_ids"] = _publish(db, document)
    _audit(db, user, "document.new_version", document, details)
    _commit(db)
    return document_detail(db, user, document.id)


def publish_document(db: Session, user: User, document_id: int) -> DocumentDetail:
    document = get_managed_document(db, user, document_id)
    if document.status == SourceDocumentStatus.active:
        return to_detail(db, document)  # déjà publié : rien à faire
    if document.status == SourceDocumentStatus.archived:
        raise ConflictError("Document retiré : importer une nouvelle version pour le republier.")
    if document.status == SourceDocumentStatus.superseded:
        raise ConflictError("Version remplacée par une version plus récente : elle ne peut plus être publiée.")
    successor = _successor_id(db, document.id)
    if successor is not None:
        raise ConflictError(f"Une version plus récente existe (document {successor}) : publier celle-ci.",
                            details={"latest_version_id": _lineage(db, document)[-1].id})
    _set_actor(db, user)
    superseded = _publish(db, document)
    _audit(db, user, "document.publish", document, {"superseded_ids": superseded})
    _commit(db)
    return document_detail(db, user, document.id)


def withdraw_document(db: Session, user: User, document_id: int) -> DocumentDetail:
    document = get_managed_document(db, user, document_id)
    if document.status != SourceDocumentStatus.archived:
        previous_status = document.status.value
        _set_actor(db, user)
        document.status = SourceDocumentStatus.archived
        document.archived_at = _now()
        _audit(db, user, "document.withdraw", document, {"previous_status": previous_status})
        _commit(db)
    return document_detail(db, user, document.id)


def update_document(db: Session, user: User, document_id: int, patch: DocumentPatch) -> DocumentDetail:
    document = get_managed_document(db, user, document_id)
    data = patch.model_dump(exclude_unset=True)
    if not data:
        return to_detail(db, document)
    if document.status in _FROZEN:
        raise ConflictError("Version remplacée ou retirée : ses informations sont figées (traçabilité).")
    required = [f for f in ("title", "doc_type", "version", "language", "visibility") if f in data and data[f] is None]
    if required:
        raise UnprocessableError("Champs obligatoires.", details=[
            {"loc": ["body", f], "msg": "ne peut pas être null", "type": "value_error"} for f in required
        ])
    if "title" in data:
        data["title"] = _clean_title(data["title"])
    if "version" in data:
        data["version"] = _clean_version(data["version"])
        if data["version"] != document.version and document.status != SourceDocumentStatus.draft:
            raise UnprocessableError(
                "La version d'un document publié ne se modifie pas : importer une nouvelle version.",
                details=[{"loc": ["body", "version"], "msg": "document publié", "type": "value_error"}],
            )
    if "institution_id" in data or "program_id" in data:
        data["institution_id"] = _resolve_scope(
            db, user,
            data.get("institution_id", document.institution_id),
            data.get("program_id", document.program_id),
            default_to_own=False,
        )
    changes = {key: value for key, value in data.items() if getattr(document, key) != value}
    if not changes:
        return to_detail(db, document)
    if "title" in changes or "version" in changes:
        _assert_unique(db, user, title=changes.get("title", document.title),
                       version=changes.get("version", document.version), exclude_id=document.id)
    _set_actor(db, user)
    for key, value in changes.items():
        setattr(document, key, value)
    if "program_id" in changes:  # les passages déjà indexés suivent la formation du document
        db.execute(update(DocumentChunk).where(DocumentChunk.source_document_id == document.id)
                   .values(program_id=changes["program_id"]))
    _audit(db, user, "document.update", document, {"fields": sorted(changes)})
    _commit(db)
    db.expire_all()
    return document_detail(db, user, document.id)
