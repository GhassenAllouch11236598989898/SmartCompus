"""SA-78 / SA-79 / SA-80 — API de l'entretien intelligent.

* ``/entretiens/banque`` (personnel d'admission) : compétences, questions, critères d'évaluation et grille commune.
  Écriture : responsable d'entretien et admin (toute la banque), responsables IIT / ISB (leur établissement).
* ``/dossiers/me/entretiens`` (candidat) : formations ouvertes à l'entretien, démarrage ou reprise, une question à
  la fois (avec relance éventuelle), abandon, rapport indicatif de compétences.
* ``/entretiens/rapports`` (personnel) : rapports de compétences détaillés, réévaluation, revue humaine définitive.
  Le rapport est INDICATIF : la décision d'admission reste celle d'un responsable.
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query, Response, status

from app.api.deps import DbSession, require_roles
from app.llm.client import LLMClient, get_llm_client
from app.models import User
from app.models.identity import RoleCode
from app.models.interviews import CompetencyReportStatus, InterviewQuestionStatus, InterviewQuestionType
from app.schemas.common import ERROR_RESPONSES
from app.schemas.interviews import (
    AnswerIn,
    CompetencyIn,
    CompetencyOut,
    CompetencyPatch,
    EligibleProgramOut,
    QuestionCreate,
    QuestionOut,
    QuestionPatch,
    ReportOut,
    ReportSummaryOut,
    ReviewIn,
    RubricOut,
    SessionOut,
    StaffReportOut,
    StartIn,
)
from app.services import interview_bank as bank
from app.services import interviews as service

bank_router = APIRouter()
router = APIRouter()
reports_router = APIRouter()

Staff = Annotated[User, Depends(require_roles(*bank.STAFF_ROLES))]
ReportStaff = Annotated[User, Depends(require_roles(*service.REPORT_ROLES))]
CandidateUser = Annotated[User, Depends(require_roles(RoleCode.candidate))]
LLM = Annotated[LLMClient, Depends(get_llm_client)]
Id = Annotated[int, Path(ge=1)]


def _responses(*codes: int) -> dict:
    return {c: ERROR_RESPONSES[c] for c in codes}


# ------------------------------------------------------------------------- SA-78 banque
@bank_router.get("/grille", response_model=RubricOut, summary="Grille d'évaluation commune",
                 description="Échelle 0 à 4 par critère, critères par défaut et niveaux de maîtrise.",
                 responses=_responses(401, 403))
def rubric(_: Staff) -> RubricOut:
    return RubricOut()


@bank_router.get("/competences", response_model=list[CompetencyOut], summary="Lister les compétences",
                 responses=_responses(401, 403))
def list_competencies(db: DbSession, _: Staff,
                      inclure_inactives: Annotated[bool, Query()] = False) -> list[CompetencyOut]:
    return bank.list_competencies(db, inclure_inactives)


@bank_router.post("/competences", response_model=CompetencyOut, status_code=status.HTTP_201_CREATED,
                  summary="Créer une compétence", responses=_responses(401, 403, 409, 422))
def create_competency(db: DbSession, user: Staff, body: CompetencyIn) -> CompetencyOut:
    return bank.create_competency(db, user, body)


@bank_router.patch("/competences/{competency_id}", response_model=CompetencyOut,
                   summary="Modifier ou désactiver une compétence", responses=_responses(401, 403, 404, 409, 422))
def update_competency(db: DbSession, user: Staff, competency_id: Id, body: CompetencyPatch) -> CompetencyOut:
    return bank.update_competency(db, user, competency_id, body)


@bank_router.get("/questions", response_model=list[QuestionOut], summary="Lister les questions",
                 responses=_responses(401, 403, 422))
def list_questions(db: DbSession, _: Staff,
                   competence_id: Annotated[int | None, Query(ge=1)] = None,
                   formation_id: Annotated[int | None, Query(ge=1)] = None,
                   statut: Annotated[InterviewQuestionStatus | None, Query()] = None,
                   type: Annotated[InterviewQuestionType | None, Query()] = None) -> list[QuestionOut]:
    return bank.list_questions(db, competency_id=competence_id, program_id=formation_id, status=statut,
                               question_type=type)


@bank_router.post("/questions", response_model=QuestionOut, status_code=status.HTTP_201_CREATED,
                  summary="Créer une question (brouillon)",
                  description="Question ouverte : éléments attendus obligatoires, critères pondérés (par défaut : "
                  "pertinence, justesse, clarté). Question à choix : choix et bonne réponse, correction automatique.",
                  responses=_responses(401, 403, 409, 422))
def create_question(db: DbSession, user: Staff, body: QuestionCreate) -> QuestionOut:
    return bank.create_question(db, user, body)


@bank_router.get("/questions/{question_id}", response_model=QuestionOut, summary="Consulter une question",
                 responses=_responses(401, 403, 404, 422))
def get_question(db: DbSession, _: Staff, question_id: Id) -> QuestionOut:
    return bank.get_question(db, question_id)


@bank_router.patch("/questions/{question_id}", response_model=QuestionOut,
                   summary="Modifier une question jamais posée", responses=_responses(401, 403, 404, 409, 422))
def update_question(db: DbSession, user: Staff, question_id: Id, body: QuestionPatch) -> QuestionOut:
    return bank.update_question(db, user, question_id, body)


@bank_router.post("/questions/{question_id}/activation", response_model=QuestionOut,
                  summary="Activer une question (utilisable en entretien)", responses=_responses(401, 403, 404, 409))
def activate_question(db: DbSession, user: Staff, question_id: Id) -> QuestionOut:
    return bank.set_status(db, user, question_id, InterviewQuestionStatus.active)


@bank_router.post("/questions/{question_id}/archivage", response_model=QuestionOut,
                  summary="Archiver une question", responses=_responses(401, 403, 404, 409))
def archive_question(db: DbSession, user: Staff, question_id: Id) -> QuestionOut:
    return bank.set_status(db, user, question_id, InterviewQuestionStatus.archived)


# ------------------------------------------------------------------------- SA-79 candidat
@router.get("/formations", response_model=list[EligibleProgramOut],
            summary="Formations pour lesquelles je peux passer l'entretien", responses=_responses(401, 403, 409))
def eligible(db: DbSession, user: CandidateUser) -> list[EligibleProgramOut]:
    return service.eligible_programs(db, user)


@router.post("", response_model=SessionOut, status_code=status.HTTP_201_CREATED,
             summary="Démarrer (201) ou reprendre (200) mon entretien pour une formation",
             description="Préinscription soumise exigée. Le plan de questions est figé au démarrage ; durée limitée "
             "(`INTERVIEW_DURATION_MINUTES`).", responses=_responses(401, 403, 409, 422))
def start(db: DbSession, user: CandidateUser, body: StartIn, response: Response) -> SessionOut:
    session, created = service.start(db, user, body.formation_id)
    if not created:
        response.status_code = status.HTTP_200_OK
    return session


@router.get("", response_model=list[SessionOut], summary="Lister mes entretiens", responses=_responses(401, 403))
def list_sessions(db: DbSession, user: CandidateUser) -> list[SessionOut]:
    return service.list_mine(db, user)


@router.get("/{session_id}", response_model=SessionOut, summary="Consulter mon entretien et la question en cours",
            responses=_responses(401, 403, 404, 422))
def get_session(db: DbSession, user: CandidateUser, session_id: Id) -> SessionOut:
    return service.get_mine(db, user, session_id)


@router.post("/{session_id}/reponses", response_model=SessionOut,
             summary="Répondre à la question en cours",
             description="`answer_text` pour une question ouverte ou une relance, `choice_index` pour une question à "
             "choix. Une réponse enregistrée n'est plus modifiable. Après la dernière question, le rapport est généré.",
             responses=_responses(401, 403, 404, 409, 422))
def submit_answer(db: DbSession, user: CandidateUser, session_id: Id, body: AnswerIn, llm: LLM) -> SessionOut:
    return service.answer(db, user, session_id, body, llm)


@router.post("/{session_id}/abandon", response_model=SessionOut, summary="Abandonner mon entretien",
             responses=_responses(401, 403, 404, 409))
def abandon(db: DbSession, user: CandidateUser, session_id: Id) -> SessionOut:
    return service.abandon(db, user, session_id)


@router.get("/{session_id}/rapport", response_model=ReportOut, summary="Mon rapport de compétences (indicatif)",
            responses=_responses(401, 403, 404))
def my_report(db: DbSession, user: CandidateUser, session_id: Id) -> ReportOut:
    return service.my_report(db, user, session_id)


# ------------------------------------------------------------------------- SA-80 personnel
@reports_router.get("", response_model=list[ReportSummaryOut], summary="Lister les rapports (dernière version)",
                    responses=_responses(401, 403, 422))
def list_reports(db: DbSession, user: ReportStaff,
                 statut: Annotated[CompetencyReportStatus | None, Query()] = None,
                 formation_id: Annotated[int | None, Query(ge=1)] = None) -> list[ReportSummaryOut]:
    return service.list_reports(db, user, statut, formation_id)


@reports_router.get("/{report_id}", response_model=StaffReportOut, summary="Rapport détaillé",
                    responses=_responses(401, 403, 404, 422))
def get_report(db: DbSession, user: ReportStaff, report_id: Id) -> StaffReportOut:
    return service.get_report(db, user, report_id)


@reports_router.post("/{report_id}/revue", response_model=StaffReportOut,
                     summary="Revue humaine du rapport (définitive)", responses=_responses(401, 403, 404, 409, 422))
def review_report(db: DbSession, user: ReportStaff, report_id: Id, body: ReviewIn) -> StaffReportOut:
    return service.review(db, user, report_id, body.opinion, body.comment)


@reports_router.post("/{report_id}/reevaluation", response_model=StaffReportOut,
                     status_code=status.HTTP_201_CREATED, summary="Réévaluer (nouvelle version du rapport)",
                     responses=_responses(401, 403, 404, 409))
def reevaluate(db: DbSession, user: ReportStaff, report_id: Id, llm: LLM) -> StaffReportOut:
    return service.reevaluate(db, user, report_id, llm)
