"""SA-70 — dossier de demande d'équivalence du candidat : demande, pièces justificatives, matières et corrections.

Règles :

- **Propriété** : toute demande est lue à travers son dossier (``dossiers.candidate_id``) et le compte du candidat
  connecté. La demande d'un autre candidat répond 404 (son existence n'est pas révélée).
- **Statut** : le candidat modifie sa demande, ses pièces et ses matières tant qu'elle est ``submitted`` ou
  ``more_info_requested`` ; une fois à l'étude ou décidée, elle est en lecture seule (409). Les décisions restent
  humaines (SA-72) : aucun statut n'est changé ici.
- **Dossier** : créé automatiquement (ou réutilisé) pour la campagne ouverte de l'établissement de la formation visée.
- **Pièces** : type réel (signature), taille, intégrité (fichier lisible), doublons ; stockage PRIVÉ séparé des
  documents officiels, jamais indexé dans le RAG. Les PDF scannés sont acceptés mais signalés comme non lisibles.
- **Matières** : les valeurs lues (``extracted_data``) restent figées ; les corrections vont dans les colonnes et
  ``corrected_fields`` ; une matière écartée garde sa ligne (``removed_at``). Toute modification annule la validation.
- **Audit** : chaque action est journalisée dans ``audit_log`` (sans contenu des documents ni valeur personnelle).
"""

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.errors import ConflictError, NotFoundError, UnprocessableError
from app.core.storage import (
    MIME_TYPES,
    DocumentFormat,
    LocalDocumentStorage,
    StoredFileCorruptedError,
    StoredFileMissingError,
    detect_format,
    sha256_hex,
)
from app.llm.client import LLMClient
from app.models import (
    AdmissionCampaign,
    AuditLog,
    Candidate,
    Dossier,
    EquivalenceDocument,
    EquivalenceRequest,
    EquivalenceSubject,
    Program,
    User,
)
from app.models.applications import (
    DOSSIER_FINAL_STATUSES,
    EQUIVALENCE_EDITABLE_STATUSES,
    EquivalenceDocumentType,
    EquivalenceExtractionStatus,
    EquivalenceSubjectOrigin,
)
from app.models.catalog import CampaignStatus, ExtractionStatus, ProgramStatus
from app.rag.extraction import extract_text
from app.schemas.equivalences import (
    COMPARISON_FIELDS,
    SUBJECT_FIELDS,
    EquivalenceCreate,
    EquivalenceDocumentOut,
    EquivalenceOut,
    EquivalencePatch,
    ExtractionReportOut,
    ExtractionRunOut,
    SubjectCreate,
    SubjectListOut,
    SubjectOut,
    SubjectPatch,
    SubjectsValidationOut,
    SubjectValues,
    TargetProgramOut,
)
from app.services import equivalence_extraction as reader
from app.services.documents import FileIntegrityError, UploadedFile, _clean_filename

ENTITY = "equivalence_requests"
_RETRYABLE = (EquivalenceExtractionStatus.pending, EquivalenceExtractionStatus.failed)
_ACTIVE_REQUEST = ("submitted", "under_review", "more_info_requested")


def _now() -> datetime:
    return datetime.now(UTC)


def _field_error(field: str, message: str, kind: str = "value_error") -> list[dict[str, Any]]:
    return [{"loc": ["body", field], "msg": message, "type": kind}]


def _audit(db: Session, user: User, action: str, request: EquivalenceRequest, details: dict[str, Any]) -> None:
    db.add(AuditLog(actor_type="user", actor_user_id=user.id, action=action, entity_type=ENTITY,
                    entity_id=request.id, details=details))


def _commit(db: Session) -> None:
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise ConflictError("Modification refusée : données incohérentes ou déjà enregistrées.") from None


# ------------------------------------------------------------------------- périmètre
def _candidate(db: Session, user: User) -> Candidate:
    candidate = db.scalars(select(Candidate).where(Candidate.user_id == user.id)).first()
    if candidate is None:
        raise ConflictError("Profil candidat introuvable pour ce compte.", code="candidate_profile_missing")
    return candidate


def owned_request(db: Session, user: User, request_id: int, *, lock: bool = False) -> EquivalenceRequest:
    """Demande du candidat connecté ; 404 pour toute autre demande (existence non révélée)."""
    stmt = (
        select(EquivalenceRequest)
        .join(Dossier, Dossier.id == EquivalenceRequest.dossier_id)
        .join(Candidate, Candidate.id == Dossier.candidate_id)
        .where(EquivalenceRequest.id == request_id, Candidate.user_id == user.id)
    )
    if lock:
        stmt = stmt.with_for_update(of=EquivalenceRequest)
    request = db.scalars(stmt).first()
    if request is None:
        raise NotFoundError(f"Demande d'équivalence {request_id} introuvable.")
    return request


def is_editable(request: EquivalenceRequest) -> bool:
    status = request.status.value if hasattr(request.status, "value") else request.status
    return status in EQUIVALENCE_EDITABLE_STATUSES


def _assert_editable(request: EquivalenceRequest) -> None:
    if not is_editable(request):
        raise ConflictError("La demande est à l'étude ou décidée : elle ne peut plus être modifiée.",
                            code="request_locked")


def _program(db: Session, program_id: int) -> Program:
    program = db.get(Program, program_id)
    if program is None or program.status != ProgramStatus.published:
        raise UnprocessableError("Formation visée introuvable dans le catalogue publié.",
                                 details=_field_error("target_program_id", "formation inexistante", "reference"))
    return program


def _dossier_for(db: Session, candidate: Candidate, program: Program) -> Dossier:
    """Dossier actif du candidat pour la campagne ouverte de l'établissement ; créé s'il n'existe pas."""
    campaign = db.scalars(
        select(AdmissionCampaign)
        .where(AdmissionCampaign.institution_id == program.institution_id,
               AdmissionCampaign.status == CampaignStatus.open)
        .order_by(AdmissionCampaign.opens_at.desc(), AdmissionCampaign.id.desc())
    ).first()
    if campaign is None:
        raise ConflictError("Aucune campagne d'admission ouverte pour cet établissement.", code="no_open_campaign")
    dossier = db.scalars(
        select(Dossier).where(Dossier.candidate_id == candidate.id, Dossier.campaign_id == campaign.id,
                              Dossier.status.not_in(DOSSIER_FINAL_STATUSES))
    ).first()
    if dossier is None:
        dossier = Dossier(candidate_id=candidate.id, campaign_id=campaign.id)
        db.add(dossier)
        db.flush()
    return dossier


# ------------------------------------------------------------------------- vues
def _active_subjects(request_id: int):
    return select(EquivalenceSubject).where(EquivalenceSubject.equivalence_request_id == request_id,
                                            EquivalenceSubject.removed_at.is_(None))


def request_view(db: Session, request: EquivalenceRequest) -> EquivalenceOut:
    program = request.target_program
    documents = db.scalar(select(func.count()).select_from(EquivalenceDocument)
                          .where(EquivalenceDocument.equivalence_request_id == request.id))
    subjects = db.scalar(select(func.count()).select_from(_active_subjects(request.id).subquery()))
    return EquivalenceOut(
        id=request.id, dossier_id=request.dossier_id, status=request.status, editable=is_editable(request),
        target_program=TargetProgramOut(id=program.id, code=program.code, title=program.title,
                                        institution_code=program.institution.code),
        origin_diploma=request.origin_diploma, origin_institution=request.origin_institution,
        origin_country=request.origin_country, origin_level=request.origin_level, specialty=request.origin_program,
        requested_entry_level=request.requested_entry_level, submitted_at=request.submitted_at,
        updated_at=request.updated_at, review_comment=request.review_comment, documents_count=documents,
        subjects_count=subjects, subjects_validated_at=request.subjects_validated_at,
    )


def document_view(document: EquivalenceDocument) -> EquivalenceDocumentOut:
    report = document.extraction_report
    return EquivalenceDocumentOut(
        id=document.id, document_type=getattr(document.document_type, "value", document.document_type),
        file_name=document.file_name, mime_type=document.mime_type, size_bytes=document.size_bytes,
        sha256=document.sha256, uploaded_at=document.created_at, extraction_status=document.extraction_status,
        extracted_at=document.extracted_at,
        extraction=ExtractionReportOut.model_validate(report) if report else None,
    )


def _current_values(subject: EquivalenceSubject) -> dict[str, Any]:
    return {name: getattr(subject, name) for name in SUBJECT_FIELDS}


def subject_view(subject: EquivalenceSubject) -> SubjectOut:
    values = _current_values(subject)
    document = subject.document
    source = None
    if document is not None:
        source = {"document_id": document.id, "file_name": document.file_name, "page": subject.source_page,
                  "excerpt": subject.source_excerpt}
    missing = [name for name in COMPARISON_FIELDS if values[name] in (None, [], "")]
    return SubjectOut(
        **values, id=subject.id, origin=subject.origin, position=subject.position, source=source,
        extracted=subject.extracted_data, corrected_fields=list(subject.corrected_fields or []),
        missing_fields=missing, removed=subject.removed_at is not None, updated_at=subject.updated_at,
    )


# ------------------------------------------------------------------------- demandes
def create_request(db: Session, user: User, data: EquivalenceCreate) -> EquivalenceOut:
    candidate = _candidate(db, user)
    program = _program(db, data.target_program_id)
    dossier = _dossier_for(db, candidate, program)
    duplicate = db.scalar(
        select(EquivalenceRequest.id).where(EquivalenceRequest.dossier_id == dossier.id,
                                            EquivalenceRequest.target_program_id == program.id,
                                            EquivalenceRequest.status.in_(_ACTIVE_REQUEST))
    )
    if duplicate is not None:
        raise ConflictError("Une demande d'équivalence est déjà en cours pour cette formation.",
                            details={"request_id": duplicate}, code="duplicate_request")
    request = EquivalenceRequest(
        dossier_id=dossier.id, target_program_id=program.id, origin_diploma=data.origin_diploma,
        origin_institution=data.origin_institution, origin_country=data.origin_country,
        origin_level=data.origin_level, origin_program=data.specialty,
        requested_entry_level=data.requested_entry_level,
    )
    db.add(request)
    db.flush()
    _audit(db, user, "equivalence.create", request, {"dossier_id": dossier.id, "target_program_id": program.id})
    _commit(db)
    db.refresh(request)
    return request_view(db, request)


def list_requests(db: Session, user: User) -> list[EquivalenceOut]:
    requests = db.scalars(
        select(EquivalenceRequest)
        .join(Dossier, Dossier.id == EquivalenceRequest.dossier_id)
        .join(Candidate, Candidate.id == Dossier.candidate_id)
        .where(Candidate.user_id == user.id)
        .order_by(EquivalenceRequest.submitted_at.desc(), EquivalenceRequest.id.desc())
    ).all()
    return [request_view(db, r) for r in requests]


def get_request(db: Session, user: User, request_id: int) -> EquivalenceOut:
    return request_view(db, owned_request(db, user, request_id))


_PATCH_COLUMNS = {"specialty": "origin_program"}


def update_request(db: Session, user: User, request_id: int, patch: EquivalencePatch) -> EquivalenceOut:
    request = owned_request(db, user, request_id, lock=True)
    _assert_editable(request)
    changes = patch.model_dump(exclude_unset=True)
    for required in ("target_program_id", "origin_diploma", "origin_institution", "origin_country"):
        if required in changes and changes[required] is None:
            raise UnprocessableError(f"Le champ {required} est obligatoire.",
                                     details=_field_error(required, "obligatoire"))
    if "target_program_id" in changes and changes["target_program_id"] != request.target_program_id:
        program = _program(db, changes["target_program_id"])
        if program.institution_id != request.target_program.institution_id:
            raise UnprocessableError(
                "La nouvelle formation doit appartenir au même établissement (même dossier de candidature) ; "
                "sinon, créer une nouvelle demande.",
                details=_field_error("target_program_id", "établissement différent", "reference"))
    changed = sorted(name for name, value in changes.items()
                     if getattr(request, _PATCH_COLUMNS.get(name, name)) != value)
    for name in changed:
        setattr(request, _PATCH_COLUMNS.get(name, name), changes[name])
    if changed:
        _audit(db, user, "equivalence.update", request, {"fields": changed})
        _commit(db)
        db.refresh(request)
    return request_view(db, request)


# ------------------------------------------------------------------------- pièces
@dataclass(frozen=True)
class _CheckedUpload:
    upload: UploadedFile
    fmt: DocumentFormat
    sha256: str
    scanned: bool


def _check_upload(upload: UploadedFile, index: int) -> _CheckedUpload:
    """Type réel, taille et intégrité ; un fichier illisible ou protégé est refusé, un scan est accepté."""
    loc = f"files[{index}]"
    max_mb = get_settings().equivalence_max_upload_mb
    if not upload.data:
        raise UnprocessableError("Le fichier est vide.", details=_field_error(loc, "fichier vide"))
    if len(upload.data) > max_mb * 1024 * 1024:
        raise UnprocessableError(f"Fichier trop volumineux (maximum {max_mb} Mo).",
                                 details=_field_error(loc, f"taille > {max_mb} Mo"))
    fmt = detect_format(upload.data)
    if fmt is None:
        raise UnprocessableError(
            "Format non pris en charge : seuls les fichiers PDF et DOCX sont acceptés.",
            details=_field_error(loc, f"type annoncé : {upload.content_type or 'inconnu'}", "unsupported_format"))
    text = extract_text(upload.data, fmt)
    codes = {issue.code for issue in text.issues}
    if "fichier_illisible" in codes or (fmt is DocumentFormat.pdf and not text.page_count):
        raise UnprocessableError("Fichier corrompu ou illisible : déposer une nouvelle copie.",
                                 details=_field_error(loc, "fichier corrompu", "corrupted_file"))
    if "pdf_protege" in codes:
        raise UnprocessableError("PDF protégé par mot de passe : déposer une version non protégée.",
                                 details=_field_error(loc, "pdf protégé", "protected_file"))
    scanned = text.status is ExtractionStatus.unreadable
    return _CheckedUpload(upload, fmt, sha256_hex(upload.data), scanned)


def upload_documents(
    db: Session, user: User, storage: LocalDocumentStorage, request_id: int,
    document_type: EquivalenceDocumentType, uploads: list[UploadedFile],
) -> list[EquivalenceDocumentOut]:
    """Dépôt de une ou plusieurs pièces du même type : tout est vérifié avant d'enregistrer quoi que ce soit."""
    request = owned_request(db, user, request_id, lock=True)
    _assert_editable(request)
    if not uploads:
        raise UnprocessableError("Aucun fichier reçu.", details=_field_error("files", "obligatoire"))
    checked = [_check_upload(upload, index) for index, upload in enumerate(uploads)]
    existing = dict(db.execute(
        select(EquivalenceDocument.sha256, EquivalenceDocument.id)
        .where(EquivalenceDocument.equivalence_request_id == request.id)).all())
    limit = get_settings().equivalence_max_documents
    if len(existing) + len(checked) > limit:
        raise ConflictError(f"Nombre maximal de pièces atteint ({limit} par demande).", code="too_many_documents")
    seen: set[str] = set()
    for index, item in enumerate(checked):
        if item.sha256 in existing or item.sha256 in seen:
            raise ConflictError("Ce fichier a déjà été déposé pour cette demande.", code="duplicate_document",
                                details={"file_index": index, "document_id": existing.get(item.sha256)})
        seen.add(item.sha256)

    extractable = document_type in reader.EXTRACTABLE_TYPES
    documents = []
    for item in checked:
        stored = storage.save(item.upload.data, item.fmt, namespace=f"eq{request.id}")
        document = EquivalenceDocument(
            equivalence_request_id=request.id, document_type=document_type,
            file_name=_clean_filename(item.upload.filename, item.fmt), storage_key=stored.key,
            mime_type=MIME_TYPES[item.fmt], size_bytes=stored.size_bytes, sha256=stored.sha256,
            extraction_status=EquivalenceExtractionStatus.pending if extractable
            else EquivalenceExtractionStatus.not_applicable,
        )
        if extractable and item.scanned:  # signalé dès le dépôt : aucune lecture automatique possible
            reading = reader.DocumentReading(
                EquivalenceExtractionStatus.unreadable, issues=[reader._issue("ocr_indisponible")],
                message=reader.MESSAGES["ocr_indisponible"])
            document.extraction_status = reading.status
            document.extraction_report = reading.report()
            document.extracted_at = _now()
        db.add(document)
        documents.append(document)
    db.flush()
    if extractable:
        request.subjects_validated_at = None
    for document in documents:
        _audit(db, user, "equivalence.document_upload", request,
               {"document_id": document.id, "document_type": document_type.value, "size_bytes": document.size_bytes,
                "format": document.mime_type})
    _commit(db)
    for document in documents:
        db.refresh(document)
    return [document_view(d) for d in documents]


def _owned_document(db: Session, request: EquivalenceRequest, document_id: int) -> EquivalenceDocument:
    document = db.get(EquivalenceDocument, document_id)
    if document is None or document.equivalence_request_id != request.id:
        raise NotFoundError(f"Pièce {document_id} introuvable.")
    return document


def list_documents(db: Session, user: User, request_id: int) -> list[EquivalenceDocumentOut]:
    request = owned_request(db, user, request_id)
    documents = db.scalars(select(EquivalenceDocument)
                           .where(EquivalenceDocument.equivalence_request_id == request.id)
                           .order_by(EquivalenceDocument.id)).all()
    return [document_view(d) for d in documents]


def get_document(db: Session, user: User, request_id: int, document_id: int) -> EquivalenceDocumentOut:
    return document_view(_owned_document(db, owned_request(db, user, request_id), document_id))


def _read_file(storage: LocalDocumentStorage, document: EquivalenceDocument) -> bytes:
    try:
        return storage.read(document.storage_key, expected_sha256=document.sha256)
    except StoredFileMissingError:
        raise FileIntegrityError("Fichier absent du stockage : déposer à nouveau la pièce.") from None
    except StoredFileCorruptedError:
        raise FileIntegrityError("Le fichier stocké a été modifié (empreinte SHA-256 différente).") from None


def document_file(
    db: Session, user: User, storage: LocalDocumentStorage, request_id: int, document_id: int,
) -> tuple[bytes, str, str]:
    document = _owned_document(db, owned_request(db, user, request_id), document_id)
    return _read_file(storage, document), document.file_name, document.mime_type


# ------------------------------------------------------------------------- extraction
def _next_position(db: Session, request_id: int) -> int:
    current = db.scalar(select(func.max(EquivalenceSubject.position))
                        .where(EquivalenceSubject.equivalence_request_id == request_id))
    return (current or 0) + 1


def run_extraction(
    db: Session, user: User, storage: LocalDocumentStorage, llm: LLMClient | None, request_id: int,
) -> ExtractionRunOut:
    """Lit les pièces en attente (ou en échec) ; les pièces déjà lues ne sont jamais relues (corrections préservées)."""
    request = owned_request(db, user, request_id, lock=True)
    _assert_editable(request)
    candidate = _candidate(db, user)
    documents = db.scalars(
        select(EquivalenceDocument)
        .where(EquivalenceDocument.equivalence_request_id == request.id,
               EquivalenceDocument.extraction_status.in_(_RETRYABLE))
        .order_by(EquivalenceDocument.id)
    ).all()
    position = _next_position(db, request.id)
    added = 0
    summary = []
    for document in documents:
        try:
            data = storage.read(document.storage_key, expected_sha256=document.sha256)
        except (StoredFileMissingError, StoredFileCorruptedError):
            reading = reader.DocumentReading(
                EquivalenceExtractionStatus.failed, issues=[reader._issue(
                    "fichier_altere", "Fichier absent ou modifié dans le stockage : déposer à nouveau la pièce.")],
                message="Fichier absent ou modifié dans le stockage : déposer à nouveau la pièce.")
        else:
            fmt = DocumentFormat.pdf if document.mime_type == MIME_TYPES[DocumentFormat.pdf] else DocumentFormat.docx
            reading = reader.read_document(data, fmt, EquivalenceDocumentType(document.document_type), llm=llm,
                                           names=[candidate.first_name, candidate.last_name])
        for found in reading.subjects:
            original = SubjectValues.model_validate(found.values).model_dump(mode="json")
            db.add(EquivalenceSubject(
                equivalence_request_id=request.id, document_id=document.id,
                origin=EquivalenceSubjectOrigin.extracted, position=position, source_page=found.page,
                source_excerpt=found.excerpt, extracted_data=original, **found.values,
            ))
            position += 1
            added += 1
        document.extraction_status = reading.status
        document.extraction_report = reading.report()
        document.extracted_at = _now()
        summary.append({"document_id": document.id, "status": reading.status.value, "method": reading.method,
                        "subjects": len(reading.subjects)})
    if added:
        request.subjects_validated_at = None
    if summary:
        _audit(db, user, "equivalence.extraction", request, {"documents": summary, "subjects_added": added})
        _commit(db)
    total = db.scalar(select(func.count()).select_from(_active_subjects(request.id).subquery()))
    if not documents:
        message = "Aucune pièce en attente de lecture (les pièces déjà lues ne sont pas relues)."
    elif any(item["status"] == "failed" for item in summary):
        message = "Lecture terminée avec des échecs : relancer l'extraction plus tard ou ajouter les matières."
    else:
        message = f"Lecture terminée : {added} matière(s) ajoutée(s). Vérifiez-les puis validez-les."
    for document in documents:
        db.refresh(document)
    return ExtractionRunOut(request_id=request.id, documents=[document_view(d) for d in documents],
                            subjects_added=added, subjects_total=total, message=message)


# ------------------------------------------------------------------------- matières
def list_subjects(db: Session, user: User, request_id: int, *, include_removed: bool = False) -> SubjectListOut:
    request = owned_request(db, user, request_id)
    stmt = select(EquivalenceSubject).where(EquivalenceSubject.equivalence_request_id == request.id)
    if not include_removed:
        stmt = stmt.where(EquivalenceSubject.removed_at.is_(None))
    subjects = db.scalars(stmt.order_by(EquivalenceSubject.position, EquivalenceSubject.id)).all()
    return SubjectListOut(request_id=request.id, subjects_validated_at=request.subjects_validated_at,
                          editable=is_editable(request), items=[subject_view(s) for s in subjects])


def _owned_subject(db: Session, request: EquivalenceRequest, subject_id: int) -> EquivalenceSubject:
    subject = db.get(EquivalenceSubject, subject_id)
    if subject is None or subject.equivalence_request_id != request.id or subject.removed_at is not None:
        raise NotFoundError(f"Matière {subject_id} introuvable.")
    return subject


def add_subject(db: Session, user: User, request_id: int, data: SubjectCreate) -> SubjectOut:
    request = owned_request(db, user, request_id, lock=True)
    _assert_editable(request)
    subject = EquivalenceSubject(equivalence_request_id=request.id, origin=EquivalenceSubjectOrigin.manual,
                                 position=_next_position(db, request.id), **data.model_dump())
    db.add(subject)
    db.flush()
    request.subjects_validated_at = None
    _audit(db, user, "equivalence.subject_add", request, {"subject_id": subject.id})
    _commit(db)
    db.refresh(subject)
    return subject_view(subject)


def _corrected_fields(subject: EquivalenceSubject) -> list[str]:
    if subject.extracted_data is None:
        return []
    current = SubjectValues.model_validate(_current_values(subject)).model_dump(mode="json")
    return [name for name in SUBJECT_FIELDS if current[name] != subject.extracted_data.get(name)]


def update_subject(db: Session, user: User, request_id: int, subject_id: int, patch: SubjectPatch) -> SubjectOut:
    request = owned_request(db, user, request_id, lock=True)
    _assert_editable(request)
    subject = _owned_subject(db, request, subject_id)
    changes = patch.model_dump(exclude_unset=True)
    if "name" in changes and not changes["name"]:
        raise UnprocessableError("L'intitulé de la matière est obligatoire.",
                                 details=_field_error("name", "obligatoire"))
    if "competencies" in changes and changes["competencies"] is None:
        changes["competencies"] = []
    merged = _current_values(subject) | changes
    try:
        values = SubjectValues.model_validate(merged)
    except ValueError as exc:
        raise UnprocessableError("Correction invalide.", details=[{"loc": ["body"], "msg": str(exc).splitlines()[-1],
                                                                  "type": "value_error"}]) from None
    changed = sorted(name for name in changes if getattr(subject, name) != getattr(values, name))
    for name in changed:
        setattr(subject, name, getattr(values, name))
    if changed:
        subject.corrected_fields = _corrected_fields(subject)
        request.subjects_validated_at = None
        _audit(db, user, "equivalence.subject_update", request, {"subject_id": subject.id, "fields": changed})
        _commit(db)
        db.refresh(subject)
    return subject_view(subject)


def remove_subject(db: Session, user: User, request_id: int, subject_id: int) -> None:
    request = owned_request(db, user, request_id, lock=True)
    _assert_editable(request)
    subject = _owned_subject(db, request, subject_id)
    subject.removed_at = _now()
    request.subjects_validated_at = None
    _audit(db, user, "equivalence.subject_remove", request, {"subject_id": subject.id})
    _commit(db)


def validate_subjects(db: Session, user: User, request_id: int) -> SubjectsValidationOut:
    request = owned_request(db, user, request_id, lock=True)
    _assert_editable(request)
    pending = db.scalar(select(func.count()).select_from(EquivalenceDocument).where(
        EquivalenceDocument.equivalence_request_id == request.id,
        EquivalenceDocument.extraction_status == EquivalenceExtractionStatus.pending))
    if pending:
        raise ConflictError("Des pièces n'ont pas encore été lues : lancer l'extraction avant de valider.",
                            code="extraction_pending", details={"pending_documents": pending})
    subjects = db.scalars(_active_subjects(request.id).order_by(EquivalenceSubject.position)).all()
    if not subjects:
        raise ConflictError("Aucune matière à valider : lancer l'extraction ou ajouter les matières.",
                            code="no_subjects")
    request.subjects_validated_at = _now()
    views = [subject_view(s) for s in subjects]
    incomplete = [{"id": v.id, "name": v.name, "missing_fields": v.missing_fields} for v in views if v.missing_fields]
    _audit(db, user, "equivalence.subjects_validate", request,
           {"subjects": len(subjects), "incomplete": len(incomplete)})
    _commit(db)
    db.refresh(request)
    return SubjectsValidationOut(request_id=request.id, subjects_validated_at=request.subjects_validated_at,
                                 subjects_count=len(subjects), incomplete=incomplete)
