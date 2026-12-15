"""SA-71 — analyses de correspondance d'une demande d'équivalence : déclenchement, persistance, consultation.

Conditions d'une analyse (sinon 409, avec un code explicite) :

- la demande appartient au candidat connecté (404 sinon, comme pour SA-70) ;
- ses matières ont été **validées** par le candidat (``subjects_validated_at``) : seules ces données sont utilisées ;
- la source « Catalogue officiel des formations » est activée dans la configuration de l'agent (SA-67) ;
- le programme officiel de la formation visée est disponible (``program_courses``) : aucun programme n'est inventé.

Chaque analyse est conservée avec ses entrées (références des matières et de leur version), sa méthode (version,
pondérations, seuils, modèles) et sa date ; une relance crée une nouvelle analyse. Les documents privés du candidat
ne sont pas utilisés ici (seulement ses matières validées) et rien n'est indexé dans le RAG. Le résultat est
indicatif : ce n'est jamais une décision d'équivalence (SA-72).
"""

from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.agents import capabilities
from app.core.errors import ConflictError, NotFoundError, ServiceUnavailableError
from app.llm.client import LLMClient
from app.models import (
    AuditLog,
    EquivalenceAnalysis,
    EquivalenceCourseMatch,
    EquivalenceRequest,
    EquivalenceSubject,
    ProgramCourse,
    User,
)
from app.rag.embeddings import EmbeddingClient, EmbeddingError
from app.schemas.equivalences import (
    AnalysisOut,
    AnalysisSummaryOut,
    CourseMatchOut,
    CoverageOut,
    MissingOut,
    TargetProgramOut,
)
from app.services import equivalence_matching as matching
from app.services.equivalences import owned_request

DEMO_WARNING = ("Programme officiel de DÉMONSTRATION (données FICTIVES) : ce résultat sert uniquement à illustrer la "
                "méthode.")


def _iso(value: Any) -> str | None:
    return value.isoformat() if value is not None else None


def official_courses(db: Session, program_id: int) -> list[ProgramCourse]:
    """Matières du programme officiel, pour l'année universitaire la plus récente disponible."""
    year = db.scalar(select(func.max(ProgramCourse.academic_year)).where(ProgramCourse.program_id == program_id))
    if year is None:
        return []
    return list(db.scalars(select(ProgramCourse)
                           .where(ProgramCourse.program_id == program_id, ProgramCourse.academic_year == year)
                           .order_by(ProgramCourse.position, ProgramCourse.id)))


def run_analysis(
    db: Session, user: User, request_id: int, embedder: EmbeddingClient, llm: LLMClient | None,
) -> AnalysisOut:
    request = owned_request(db, user, request_id, lock=True)
    if request.subjects_validated_at is None:
        raise ConflictError("Les matières de la demande doivent être validées par le candidat avant l'analyse.",
                            code="subjects_not_validated")
    if not capabilities.load_state(db).source_enabled("catalogue"):
        raise ConflictError("Le catalogue officiel des formations est désactivé par l'établissement : analyse "
                            "momentanément indisponible.", code="source_disabled")
    courses = official_courses(db, request.target_program_id)
    if not courses:
        raise ConflictError("Programme officiel (matières) de la formation visée indisponible : la correspondance "
                            "ne peut pas être calculée.", code="official_program_unavailable",
                            details={"target_program_id": request.target_program_id})
    subjects = list(db.scalars(select(EquivalenceSubject)
                               .where(EquivalenceSubject.equivalence_request_id == request.id,
                                      EquivalenceSubject.removed_at.is_(None))
                               .order_by(EquivalenceSubject.position)))

    params = matching.Params.from_settings(request.origin_country)
    try:
        result = matching.analyse(
            [matching.Subject(s.id, s.name, s.code, s.description, tuple(s.competencies), s.credits, s.hours)
             for s in subjects],
            [matching.Course(c.id, c.name, c.code, c.semester, c.description, tuple(c.competencies), c.credits,
                             c.hours) for c in courses],
            params, embedder, llm,
        )
    except EmbeddingError:
        raise ServiceUnavailableError("Service de similarité sémantique (embeddings) indisponible : relancer "
                                      "l'analyse plus tard.", code="embeddings_unavailable") from None

    demo = any(c.is_demo for c in courses)
    warnings = ([DEMO_WARNING] if demo else []) + result.warnings
    analysis = EquivalenceAnalysis(
        equivalence_request_id=request.id, target_program_id=request.target_program_id,
        method_version=matching.METHOD_VERSION, coverage_rate=result.coverage_rate,
        coverage_low=result.coverage_low, coverage_high=result.coverage_high,
        evaluated_share=result.evaluated_share, summary=result.summary | {"demo_data": demo},
        inputs={
            "subjects_validated_at": _iso(request.subjects_validated_at),
            "subjects": [{"id": s.id, "updated_at": _iso(s.updated_at)} for s in subjects],
            "academic_year": courses[0].academic_year,
            "program_courses": [{"id": c.id, "updated_at": _iso(c.updated_at)} for c in courses],
            "source_documents": sorted({c.source_document_id for c in courses}),
            "origin_country": request.origin_country,
        },
        parameters=params.as_dict() | {"embedding_model": result.embedding_model, "llm_model": result.llm_model},
        warnings=warnings, requested_by=user.id,
    )
    db.add(analysis)
    db.flush()
    for position, item in enumerate(result.courses, 1):
        db.add(EquivalenceCourseMatch(
            analysis_id=analysis.id, program_course_id=item.course.id, position=position, category=item.category,
            score=item.score, information_coverage=item.information_coverage, uncertainty=item.uncertainty,
            counted=item.counted, needs_complement=item.needs_complement, details=item.details,
            justification=item.justification,
        ))
    db.add(AuditLog(actor_type="user", actor_user_id=user.id, action="equivalence.analysis",
                    entity_type="equivalence_requests", entity_id=request.id,
                    details={"analysis_id": analysis.id, "method_version": matching.METHOD_VERSION,
                             "coverage_rate": result.coverage_rate, "categories": result.summary["categories"]}))
    db.commit()
    db.refresh(analysis)
    return analysis_view(request, analysis)


# ------------------------------------------------------------------------- consultation
def _stale(request: EquivalenceRequest, analysis: EquivalenceAnalysis) -> bool:
    return (request.subjects_validated_at is None
            or _iso(request.subjects_validated_at) != analysis.inputs.get("subjects_validated_at"))


def _float(value: Any) -> float | None:
    return float(value) if value is not None else None


def match_view(match: EquivalenceCourseMatch) -> CourseMatchOut:
    d = match.details
    return CourseMatchOut(
        course=d["course"], category=match.category, score=_float(match.score),
        information_coverage=float(match.information_coverage), uncertainty=match.uncertainty,
        counted=match.counted, needs_complement=match.needs_complement, matched_subjects=d["matched_subjects"],
        criteria=d["criteria"], covered_competencies=d["covered_competencies"],
        missing_competencies=d["missing_competencies"], credit_gap=d.get("credit_gap"),
        hours_gap=d.get("hours_gap"), unavailable=d["unavailable"],
        close_titles_not_retained=d["close_titles_not_retained"], llm_review=d.get("llm_review"),
        justification=match.justification,
    )


def coverage_view(request: EquivalenceRequest, analysis: EquivalenceAnalysis) -> CoverageOut:
    return CoverageOut(
        analysis_id=analysis.id, coverage_rate=_float(analysis.coverage_rate),
        coverage_low=_float(analysis.coverage_low), coverage_high=_float(analysis.coverage_high),
        evaluated_share=float(analysis.evaluated_share), weighting=analysis.summary["weighting"],
        categories=analysis.summary["categories"], stale=_stale(request, analysis),
        disclaimer=analysis.summary["disclaimer"],
    )


def analysis_view(request: EquivalenceRequest, analysis: EquivalenceAnalysis, *, with_courses: bool = True) \
        -> AnalysisOut:
    program = request.target_program
    coverage = coverage_view(request, analysis).model_dump()
    return AnalysisOut(
        **coverage, id=analysis.id, request_id=request.id, created_at=analysis.created_at,
        method_version=analysis.method_version,
        target_program=TargetProgramOut(id=program.id, code=program.code, title=program.title,
                                        institution_code=program.institution.code),
        academic_year=analysis.inputs["academic_year"], demo_data=analysis.summary.get("demo_data", False),
        warnings=analysis.warnings, parameters=analysis.parameters, inputs=analysis.inputs,
        courses=[match_view(m) for m in analysis.matches] if with_courses else [],
    )


def _latest(db: Session, request: EquivalenceRequest) -> EquivalenceAnalysis:
    analysis = db.scalars(select(EquivalenceAnalysis)
                          .where(EquivalenceAnalysis.equivalence_request_id == request.id)
                          .order_by(EquivalenceAnalysis.id.desc())).first()
    if analysis is None:
        raise NotFoundError("Aucune analyse de correspondance pour cette demande : la lancer d'abord.",
                            code="no_analysis")
    return analysis


def latest_analysis(db: Session, user: User, request_id: int) -> AnalysisOut:
    request = owned_request(db, user, request_id)
    return analysis_view(request, _latest(db, request))


def get_analysis(db: Session, user: User, request_id: int, analysis_id: int) -> AnalysisOut:
    request = owned_request(db, user, request_id)
    analysis = db.get(EquivalenceAnalysis, analysis_id)
    if analysis is None or analysis.equivalence_request_id != request.id:
        raise NotFoundError(f"Analyse {analysis_id} introuvable.")
    return analysis_view(request, analysis)


def course_matches(db: Session, user: User, request_id: int, category: str | None = None) -> list[CourseMatchOut]:
    request = owned_request(db, user, request_id)
    analysis = _latest(db, request)
    return [match_view(m) for m in analysis.matches if category is None or m.category.value == category]


def coverage(db: Session, user: User, request_id: int) -> CoverageOut:
    request = owned_request(db, user, request_id)
    return coverage_view(request, _latest(db, request))


def missing(db: Session, user: User, request_id: int) -> MissingOut:
    request = owned_request(db, user, request_id)
    analysis = _latest(db, request)
    summary = analysis.summary
    return MissingOut(analysis_id=analysis.id, missing_courses=summary["missing_courses"],
                      complement_courses=summary["complement_courses"],
                      missing_competencies=summary["missing_competencies"],
                      unused_subjects=summary["unused_subjects"], stale=_stale(request, analysis),
                      disclaimer=summary["disclaimer"])


def history(db: Session, user: User, request_id: int) -> list[AnalysisSummaryOut]:
    request = owned_request(db, user, request_id)
    analyses = db.scalars(select(EquivalenceAnalysis)
                          .where(EquivalenceAnalysis.equivalence_request_id == request.id)
                          .order_by(EquivalenceAnalysis.id.desc())).all()
    return [AnalysisSummaryOut(id=a.id, created_at=a.created_at, method_version=a.method_version,
                               coverage_rate=_float(a.coverage_rate), evaluated_share=float(a.evaluated_share),
                               categories=a.summary["categories"], stale=_stale(request, a)) for a in analyses]
