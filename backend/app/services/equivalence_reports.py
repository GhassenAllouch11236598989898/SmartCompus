"""SA-72 — rapports d'équivalence et décision humaine du responsable pédagogique.

* **Génération** (candidat, propriétaire de la demande) : instantané FIGÉ de la dernière analyse SA-71 et des
  données du dossier. Aucun score n'est recalculé : les correspondances sont reprises telles qu'enregistrées
  (``equivalence_course_matches``) ; aucune information académique n'est ajoutée hors des données sources.
  Chaque génération crée une nouvelle version ; les précédentes sont conservées.
* **Examen** (responsable IIT/ISB de l'établissement de la formation visée) : rapports à examiner, détail, pièces
  justificatives, observations, puis décision motivée ``validated`` / ``rejected``. La décision est reportée sur la
  demande (``accepted`` / ``rejected``, ``reviewed_by``, ``reviewed_at``, ``review_comment``).
* **Garde-fous** : décision impossible sur un rapport obsolète (matières, analyse ou programme modifiés depuis),
  déjà décidé, ou si la demande est déjà décidée ; verrous ``FOR UPDATE`` + index unique partiel (une décision par
  demande) ; triggers ``assert_human_responsable`` (jamais un agent IA / compte de service),
  ``guard_equivalence_report`` (contenu figé, transitions) et ``log_status_change`` (historique). Aucun outil
  de l'agent n'appelle ce service.
"""

from datetime import UTC, datetime
from typing import Any

from fastapi.encoders import jsonable_encoder
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.errors import ConflictError, ForbiddenError, NotFoundError
from app.core.storage import LocalDocumentStorage
from app.models import (
    AuditLog,
    EquivalenceAnalysis,
    EquivalenceDocument,
    EquivalenceReport,
    EquivalenceReportObservation,
    EquivalenceRequest,
    EquivalenceSubject,
    Program,
    ProgramCourse,
    User,
)
from app.models.applications import (
    REPORT_DECISION_REQUEST_STATUS,
    ActorType,
    EquivalenceReportStatus,
    EquivalenceStatus,
)
from app.models.identity import RoleCode
from app.schemas.equivalence_reports import (
    STATUS_LABELS,
    DecisionOut,
    FinalDecisionOut,
    ObservationOut,
    ReportOut,
    ReportStateOut,
    ReportSummaryOut,
    ReviewerOut,
    ReviewReportOut,
)
from app.schemas.equivalences import TargetProgramOut
from app.services import equivalence_analyses as analyses
from app.services.equivalences import _read_file, document_view, owned_request
from app.services.formations import managed_institution_ids

FORMAT_VERSION = "sa72-v1"
ENTITY = "equivalence_reports"
NATURE = ("Rapport INDICATIF issu de l'analyse automatique des correspondances : il ne constitue pas une décision. "
          "La décision finale d'équivalence appartient au responsable pédagogique, qui la motive.")
_DECIDED = (EquivalenceStatus.accepted, EquivalenceStatus.rejected)
REVIEWER_ROLES = (RoleCode.responsable_iit, RoleCode.responsable_isb)


def _now() -> datetime:
    return datetime.now(UTC)


def _set_actor(db: Session, user: User) -> None:
    # status_history.changed_by (trigger log_status_change).
    db.execute(text("SELECT set_config('app.current_user_id', :uid, true)"), {"uid": str(user.id)})


def _audit(db: Session, user: User, action: str, entity_type: str, entity_id: int, details: dict[str, Any]) -> None:
    db.add(AuditLog(actor_type=ActorType.user, actor_user_id=user.id, action=action, entity_type=entity_type,
                    entity_id=entity_id, details=details))


def _float(value: Any) -> float | None:
    return float(value) if value is not None else None


# ------------------------------------------------------------------------- contenu du rapport
def _active_subjects(db: Session, request_id: int) -> list[EquivalenceSubject]:
    return list(db.scalars(select(EquivalenceSubject)
                           .where(EquivalenceSubject.equivalence_request_id == request_id,
                                  EquivalenceSubject.removed_at.is_(None))
                           .order_by(EquivalenceSubject.position)))


def _documents(db: Session, request_id: int) -> list[EquivalenceDocument]:
    return list(db.scalars(select(EquivalenceDocument)
                           .where(EquivalenceDocument.equivalence_request_id == request_id)
                           .order_by(EquivalenceDocument.id)))


def build_content(db: Session, request: EquivalenceRequest, analysis: EquivalenceAnalysis) -> dict[str, Any]:
    """Assemble le rapport à partir des seules données enregistrées (dossier SA-70, analyse SA-71)."""
    candidate = request.dossier.candidate
    profile = candidate.profile
    program = request.target_program
    subjects = _active_subjects(db, request.id)
    used_documents = {s.document_id for s in subjects if s.document_id is not None}
    courses = [analyses.match_view(m).model_dump(mode="json") for m in analysis.matches]
    summary = analysis.summary

    def course_ref(c: dict[str, Any]) -> dict[str, Any]:
        return {"course_id": c["course"]["id"], "code": c["course"]["code"], "name": c["course"]["name"]}

    content = {
        "format_version": FORMAT_VERSION,
        "nature": NATURE,
        "dossier": {"request_id": request.id, "dossier_id": request.dossier_id, "candidate_id": candidate.id,
                    "submitted_at": request.submitted_at},
        "candidate_academic": {
            "profile": None if profile is None else {
                "education_level": profile.education_level, "bac_section": profile.bac_section,
                "bac_year": profile.bac_year, "bac_average": profile.bac_average,
                "current_program": profile.current_program,
            },
            "subjects_validated_at": request.subjects_validated_at,
            "subjects": [{
                "id": s.id, "name": s.name, "code": s.code, "semester": s.semester, "academic_year": s.academic_year,
                "grade": s.grade, "grade_scale": s.grade_scale, "coefficient": s.coefficient, "credits": s.credits,
                "hours": s.hours, "competencies": list(s.competencies), "origin": s.origin,
                "corrected_fields": list(s.corrected_fields), "document_id": s.document_id,
            } for s in subjects],
        },
        "origin": {"diploma": request.origin_diploma, "specialty": request.origin_program,
                   "institution": request.origin_institution, "country": request.origin_country,
                   "level": request.origin_level},
        "target": {"program": {"id": program.id, "code": program.code, "title": program.title,
                               "institution_code": program.institution.code},
                   "requested_entry_level": request.requested_entry_level,
                   "academic_year": analysis.inputs.get("academic_year")},
        "documents": [{
            "id": d.id, "document_type": d.document_type, "file_name": d.file_name, "mime_type": d.mime_type,
            "size_bytes": d.size_bytes, "sha256": d.sha256, "uploaded_at": d.created_at,
            "extraction_status": d.extraction_status, "used_for_subjects": d.id in used_documents,
        } for d in _documents(db, request.id)],
        "analysis": {"id": analysis.id, "created_at": analysis.created_at, "method_version": analysis.method_version,
                     "parameters": analysis.parameters, "inputs": analysis.inputs,
                     "demo_data": summary.get("demo_data", False)},
        "global": {"coverage_rate": analysis.coverage_rate, "coverage_low": analysis.coverage_low,
                   "coverage_high": analysis.coverage_high, "evaluated_share": analysis.evaluated_share,
                   "weighting": summary["weighting"], "categories": summary["categories"],
                   "disclaimer": summary["disclaimer"]},
        "courses": courses,
        "competencies": {
            "covered": [course_ref(c) | {"competencies": [x["competency"] for x in c["covered_competencies"]]}
                        for c in courses if c["covered_competencies"]],
            "missing": summary["missing_competencies"],
        },
        "gaps": [course_ref(c) | {"credit_gap": c["credit_gap"], "hours_gap": c["hours_gap"]}
                 for c in courses if c["credit_gap"] or c["hours_gap"]],
        "complement_courses": summary["complement_courses"],
        "missing_courses": summary["missing_courses"],
        "unused_subjects": summary["unused_subjects"],
        "uncertainties": {
            "warnings": analysis.warnings,
            "insufficient_courses": [course_ref(c) for c in courses if c["category"] == "insufficient"],
            "high_uncertainty_courses": [course_ref(c) for c in courses if c["uncertainty"] == "high"],
            "unavailable_information": [course_ref(c) | {"unavailable": c["unavailable"]}
                                        for c in courses if c["unavailable"]],
        },
        "justifications": [course_ref(c) | {"category": c["category"], "score": c["score"],
                                            "justification": c["justification"]} for c in courses],
    }
    return jsonable_encoder(content)


# ------------------------------------------------------------------------- obsolescence
def _latest_id(db: Session, model, request_id: int) -> int | None:
    return db.scalar(select(func.max(model.id)).where(model.equivalence_request_id == request_id))


def obsolete_reasons(db: Session, request: EquivalenceRequest, report: EquivalenceReport) -> list[str]:
    """Motifs pour lesquels le rapport ne reflète plus le dossier (vide = à jour)."""
    reasons = []
    if report.id != _latest_id(db, EquivalenceReport, request.id):
        reasons.append("Une version plus récente du rapport existe.")
    if report.analysis_id != _latest_id(db, EquivalenceAnalysis, request.id):
        reasons.append("Une analyse de correspondance plus récente existe.")
    if analyses._stale(request, report.analysis):
        reasons.append("Les matières du candidat ont été modifiées depuis l'analyse.")
    used = {c["id"]: c["updated_at"] for c in report.analysis.inputs.get("program_courses", [])}
    current = {c.id: c.updated_at.isoformat() for c in db.scalars(
        select(ProgramCourse).where(ProgramCourse.id.in_(used)))} if used else {}
    if current != used:
        reasons.append("Le programme officiel de la formation a été modifié depuis l'analyse.")
    return reasons


# ------------------------------------------------------------------------- vues
def _reviewer(user: User | None) -> ReviewerOut | None:
    return ReviewerOut(id=user.id, full_name=user.full_name) if user else None


def decision_view(db: Session, report: EquivalenceReport, *, with_reviewer: bool) -> DecisionOut | None:
    if report.status == EquivalenceReportStatus.pending_review:
        return None
    status = report.status.value
    return DecisionOut(report_id=report.id, report_version=report.version, decision=status,
                       request_status=REPORT_DECISION_REQUEST_STATUS[status],
                       justification=report.decision_justification, decided_at=report.decided_at,
                       decided_by=_reviewer(db.get(User, report.decided_by)) if with_reviewer else None)


def _state(db: Session, request: EquivalenceRequest, report: EquivalenceReport) -> dict[str, Any]:
    pending = report.status == EquivalenceReportStatus.pending_review
    reasons = obsolete_reasons(db, request, report) if pending else []
    return dict(id=report.id, request_id=request.id, version=report.version, status=report.status,
                status_label=STATUS_LABELS[report.status.value], generated_at=report.created_at,
                analysis_id=report.analysis_id, method_version=report.content["analysis"]["method_version"],
                coverage_rate=report.content["global"]["coverage_rate"], obsolete=bool(reasons),
                obsolete_reasons=reasons)


def report_view(db: Session, request: EquivalenceRequest, report: EquivalenceReport, *,
                with_reviewer: bool = False) -> ReportOut:
    return ReportOut(**_state(db, request, report), nature=NATURE, content=report.content,
                     decision=decision_view(db, report, with_reviewer=with_reviewer))


def _reports(db: Session, request_id: int) -> list[EquivalenceReport]:
    return list(db.scalars(select(EquivalenceReport).where(EquivalenceReport.equivalence_request_id == request_id)
                           .order_by(EquivalenceReport.version.desc())))


# ------------------------------------------------------------------------- candidat
def generate_report(db: Session, user: User, request_id: int) -> ReportOut:
    request = owned_request(db, user, request_id, lock=True)
    if request.status in _DECIDED:
        raise ConflictError("La demande a déjà fait l'objet d'une décision : aucun nouveau rapport.",
                            code="request_already_decided")
    analysis = db.scalars(select(EquivalenceAnalysis).where(EquivalenceAnalysis.equivalence_request_id == request.id)
                          .order_by(EquivalenceAnalysis.id.desc())).first()
    if analysis is None:
        raise ConflictError("Aucune analyse de correspondance : lancer d'abord l'analyse (SA-71).",
                            code="no_analysis")
    if analyses._stale(request, analysis):
        raise ConflictError("Les matières ont changé depuis la dernière analyse : la relancer avant de générer "
                            "le rapport.", code="analysis_stale", details={"analysis_id": analysis.id})
    existing = db.scalars(select(EquivalenceReport).where(EquivalenceReport.analysis_id == analysis.id)).first()
    if existing is not None:
        raise ConflictError("Un rapport existe déjà pour cette analyse.", code="report_already_generated",
                            details={"report_id": existing.id, "version": existing.version})
    version = (db.scalar(select(func.max(EquivalenceReport.version))
                         .where(EquivalenceReport.equivalence_request_id == request.id)) or 0) + 1
    _set_actor(db, user)
    report = EquivalenceReport(equivalence_request_id=request.id, analysis_id=analysis.id, version=version,
                               status=EquivalenceReportStatus.pending_review,
                               content=build_content(db, request, analysis), generated_by=user.id)
    db.add(report)
    db.flush()
    _audit(db, user, "equivalence.report_generate", ENTITY, report.id,
           {"request_id": request.id, "version": version, "analysis_id": analysis.id,
            "method_version": analysis.method_version, "coverage_rate": _float(analysis.coverage_rate)})
    db.commit()
    db.refresh(report)
    return report_view(db, request, report)


def _owned_report(db: Session, request: EquivalenceRequest, report_id: int | None = None) -> EquivalenceReport:
    stmt = select(EquivalenceReport).where(EquivalenceReport.equivalence_request_id == request.id)
    stmt = stmt.where(EquivalenceReport.id == report_id) if report_id is not None else \
        stmt.order_by(EquivalenceReport.version.desc())
    report = db.scalars(stmt).first()
    if report is None:
        raise NotFoundError("Rapport introuvable." if report_id else
                            "Aucun rapport pour cette demande : le générer après l'analyse.", code="no_report")
    return report


def latest_report(db: Session, user: User, request_id: int) -> ReportOut:
    request = owned_request(db, user, request_id)
    return report_view(db, request, _owned_report(db, request))


def get_report(db: Session, user: User, request_id: int, report_id: int) -> ReportOut:
    request = owned_request(db, user, request_id)
    return report_view(db, request, _owned_report(db, request, report_id))


def report_history(db: Session, user: User, request_id: int) -> list[ReportStateOut]:
    request = owned_request(db, user, request_id)
    return [ReportStateOut(**_state(db, request, r)) for r in _reports(db, request.id)]


def _final_decision(db: Session, request: EquivalenceRequest, *, with_reviewer: bool) -> FinalDecisionOut:
    decided = db.scalars(select(EquivalenceReport).where(
        EquivalenceReport.equivalence_request_id == request.id,
        EquivalenceReport.status != EquivalenceReportStatus.pending_review)).first()
    if decided is None:
        return FinalDecisionOut(request_id=request.id, request_status=request.status, decided=False, decision=None,
                                message="Aucune décision : le rapport est à examiner par le responsable pédagogique.")
    return FinalDecisionOut(request_id=request.id, request_status=request.status, decided=True,
                            decision=decision_view(db, decided, with_reviewer=with_reviewer),
                            message="Décision prise et motivée par le responsable pédagogique.")


def candidate_decision(db: Session, user: User, request_id: int) -> FinalDecisionOut:
    return _final_decision(db, owned_request(db, user, request_id), with_reviewer=False)


# ------------------------------------------------------------------------- responsable pédagogique
def _assert_human_reviewer(user: User) -> None:
    if user.is_service_account or not (user.role_codes & set(REVIEWER_ROLES)):
        raise ForbiddenError("Seul un responsable pédagogique (humain) peut examiner et décider.")


def _scope(user: User) -> list[int] | None:
    _assert_human_reviewer(user)
    return managed_institution_ids(user)


def _reviewable(db: Session, user: User, report_id: int, *, lock: bool = False) \
        -> tuple[EquivalenceRequest, EquivalenceReport]:
    """Rapport d'une formation du périmètre du responsable ; 404 sinon (existence non révélée)."""
    allowed = _scope(user)
    report = db.get(EquivalenceReport, report_id)
    if report is None or (allowed is not None and report.request.target_program.institution_id not in allowed):
        raise NotFoundError(f"Rapport {report_id} introuvable.")
    if not lock:
        return report.request, report
    # Verrous dans un ordre fixe (demande puis rapport) : deux décisions simultanées sont sérialisées.
    request = db.scalars(select(EquivalenceRequest).where(EquivalenceRequest.id == report.equivalence_request_id)
                         .with_for_update().execution_options(populate_existing=True)).one()
    report = db.scalars(select(EquivalenceReport).where(EquivalenceReport.id == report_id)
                        .with_for_update().execution_options(populate_existing=True)).one()
    return request, report


def list_reports(db: Session, user: User, status: EquivalenceReportStatus | None) -> list[ReportSummaryOut]:
    allowed = _scope(user)
    stmt = (select(EquivalenceReport).join(EquivalenceRequest)
            .join(Program, Program.id == EquivalenceRequest.target_program_id)
            .order_by(EquivalenceReport.created_at, EquivalenceReport.id))
    if status is not None:
        stmt = stmt.where(EquivalenceReport.status == status)
    if allowed is not None:
        stmt = stmt.where(Program.institution_id.in_(allowed))
    items = []
    for report in db.scalars(stmt):
        request, program = report.request, report.request.target_program
        items.append(ReportSummaryOut(
            **_state(db, request, report),
            target_program=TargetProgramOut(id=program.id, code=program.code, title=program.title,
                                            institution_code=program.institution.code),
            origin_diploma=request.origin_diploma, origin_institution=request.origin_institution,
            categories=report.content["global"]["categories"], decided_at=report.decided_at))
    return items


def review_report(db: Session, user: User, report_id: int) -> ReviewReportOut:
    request, report = _reviewable(db, user, report_id)
    candidate = request.dossier.candidate
    return ReviewReportOut(
        **report_view(db, request, report, with_reviewer=True).model_dump(),
        candidate_name=f"{candidate.first_name} {candidate.last_name}", request_status=request.status,
        documents=[document_view(d) for d in _documents(db, request.id)],
        observations=[ObservationOut(id=o.id, author=_reviewer(db.get(User, o.author_id)), content=o.content,
                                     created_at=o.created_at) for o in report.observations],
        versions=[ReportStateOut(**_state(db, request, r)) for r in _reports(db, request.id)],
    )


def review_document(db: Session, user: User, storage: LocalDocumentStorage, report_id: int, document_id: int) \
        -> tuple[bytes, str, str]:
    request, report = _reviewable(db, user, report_id)
    document = db.get(EquivalenceDocument, document_id)
    if document is None or document.equivalence_request_id != request.id:
        raise NotFoundError(f"Pièce {document_id} introuvable.")
    data = _read_file(storage, document)
    _audit(db, user, "equivalence.document_view", "equivalence_documents", document.id,
           {"request_id": request.id, "report_id": report.id})
    db.commit()
    return data, document.file_name, document.mime_type


def add_observation(db: Session, user: User, report_id: int, content: str) -> ObservationOut:
    request, report = _reviewable(db, user, report_id)
    observation = EquivalenceReportObservation(report_id=report.id, author_id=user.id, content=content)
    db.add(observation)
    db.flush()
    _audit(db, user, "equivalence.report_observation", ENTITY, report.id,
           {"request_id": request.id, "observation_id": observation.id})
    db.commit()
    db.refresh(observation)
    return ObservationOut(id=observation.id, author=_reviewer(user), content=observation.content,
                          created_at=observation.created_at)


def decide(db: Session, user: User, report_id: int, decision: EquivalenceReportStatus, justification: str) \
        -> ReviewReportOut:
    """Décision HUMAINE finale : uniquement depuis l'API responsable (jamais depuis l'agent ou le LLM)."""
    if decision == EquivalenceReportStatus.pending_review:
        raise ConflictError("Décision invalide.", code="invalid_transition")
    request, report = _reviewable(db, user, report_id, lock=True)
    if report.status != EquivalenceReportStatus.pending_review:
        raise ConflictError(f"Rapport déjà décidé ({STATUS_LABELS[report.status.value]}) : décision non modifiable.",
                            code="report_already_decided")
    if request.status in _DECIDED:
        raise ConflictError("La demande a déjà fait l'objet d'une décision sur un autre rapport.",
                            code="request_already_decided")
    reasons = obsolete_reasons(db, request, report)
    if reasons:
        raise ConflictError("Rapport obsolète : les données ou l'analyse du dossier ont changé. Faire générer une "
                            "nouvelle version.", code="report_obsolete", details={"reasons": reasons})
    now = _now()
    _set_actor(db, user)
    previous = request.status.value
    report.status, report.decided_by, report.decided_at = decision, user.id, now
    report.decision_justification = justification
    request.status = EquivalenceStatus(REPORT_DECISION_REQUEST_STATUS[decision.value])
    request.reviewed_by, request.reviewed_at, request.review_comment = user.id, now, justification
    _audit(db, user, f"equivalence.report_{'validate' if decision == EquivalenceReportStatus.validated else 'reject'}",
           ENTITY, report.id, {"request_id": request.id, "version": report.version, "analysis_id": report.analysis_id,
                               "decision": decision.value, "request_status": request.status.value,
                               "previous_request_status": previous,
                               "indicative_coverage_rate": report.content["global"]["coverage_rate"]})
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise ConflictError("Une décision a déjà été enregistrée pour cette demande.",
                            code="request_already_decided") from None
    db.refresh(report)
    return review_report(db, user, report.id)


def reviewer_decision(db: Session, user: User, report_id: int) -> FinalDecisionOut:
    request, _ = _reviewable(db, user, report_id)
    return _final_decision(db, request, with_reviewer=True)
