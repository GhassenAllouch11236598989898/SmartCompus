"""SA-78 / SA-79 / SA-80 — schémas de l'entretien intelligent (banque, session, rapport)."""

from datetime import datetime
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.models.applications import InterviewOpinion
from app.models.interviews import (
    CompetencyReportStatus,
    InterviewQuestionStatus,
    InterviewQuestionType,
    InterviewSessionStatus,
)

# Échelle commune à tous les critères (SA-78) : la note d'un critère est un entier de 0 à 4.
SCALE: dict[int, str] = {
    0: "absent ou hors sujet",
    1: "insuffisant : éléments très partiels ou erronés",
    2: "partiel : quelques éléments justes, peu développés",
    3: "satisfaisant : éléments attendus présents et corrects",
    4: "excellent : complet, précis, argumenté et illustré",
}
DEFAULT_CRITERIA: list[dict] = [
    {"code": "pertinence", "label": "Pertinence", "weight": 0.4,
     "description": "La réponse traite la question et couvre les éléments attendus."},
    {"code": "justesse", "label": "Justesse et précision", "weight": 0.35,
     "description": "Les notions sont exactes et employées avec précision."},
    {"code": "clarte", "label": "Clarté et structure", "weight": 0.25,
     "description": "La réponse est organisée, compréhensible et illustrée."},
]
LEVELS = [(80, "excellent", "Excellent"), (60, "satisfaisant", "Satisfaisant"),
          (40, "a_consolider", "À consolider"), (0, "insuffisant", "Insuffisant")]


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


def _clean_list(values: list[str]) -> list[str]:
    out = [v.strip() for v in values if v and v.strip()]
    return list(dict.fromkeys(out))


# ------------------------------------------------------------------------- SA-78 banque
class CriterionIn(_In):
    code: str = Field(pattern=r"^[a-z][a-z0-9_]{1,29}$")
    label: str = Field(min_length=2, max_length=100)
    weight: float = Field(gt=0, le=1)
    description: str | None = Field(default=None, max_length=500)


class CompetencyIn(_In):
    code: str = Field(pattern=r"^[a-z][a-z0-9_]{1,49}$")
    name: str = Field(min_length=2, max_length=150)
    description: str | None = Field(default=None, max_length=2000)
    institution: str | None = Field(default=None, max_length=20, description="NULL = compétence transverse")


class CompetencyPatch(_In):
    name: str | None = Field(default=None, min_length=2, max_length=150)
    description: str | None = Field(default=None, max_length=2000)
    is_active: bool | None = None


class CompetencyOut(BaseModel):
    id: int
    code: str
    name: str
    description: str | None = None
    institution_code: str | None = None
    is_active: bool
    active_questions: int = 0


class QuestionBase(_In):
    prompt: str | None = Field(default=None, min_length=10, max_length=2000)
    choices: list[str] | None = Field(default=None, min_length=2, max_length=8)
    correct_choice_index: int | None = Field(default=None, ge=0, le=7)
    difficulty: int | None = Field(default=None, ge=1, le=3)
    expected_points: list[str] | None = Field(default=None, max_length=10)
    keywords: list[str] | None = Field(default=None, max_length=30)
    criteria: list[CriterionIn] | None = Field(default=None, max_length=6,
                                               description="Vide = critères par défaut (pertinence, justesse, clarté)")
    max_answer_chars: int | None = Field(default=None, ge=100, le=5000)

    _lists = field_validator("expected_points", "keywords")(lambda v: _clean_list(v) if v is not None else v)

    @field_validator("criteria")
    @classmethod
    def _unique_codes(cls, v: list[CriterionIn] | None) -> list[CriterionIn] | None:
        if v is not None and len({c.code for c in v}) != len(v):
            raise ValueError("codes de critères en double")
        return v


class QuestionCreate(QuestionBase):
    competency_id: int = Field(ge=1)
    formation_id: int | None = Field(default=None, ge=1, description="NULL = question transverse")
    question_type: InterviewQuestionType
    prompt: str = Field(min_length=10, max_length=2000)
    difficulty: int = Field(default=2, ge=1, le=3)

    @model_validator(mode="after")
    def _by_type(self) -> Self:
        if self.question_type == InterviewQuestionType.mcq:
            if not self.choices or self.correct_choice_index is None:
                raise ValueError("une question à choix exige choices et correct_choice_index")
            if self.correct_choice_index >= len(self.choices):
                raise ValueError("correct_choice_index hors de la liste des choix")
            if self.criteria:
                raise ValueError("une question à choix est corrigée automatiquement : pas de critères")
        else:
            if self.choices is not None or self.correct_choice_index is not None:
                raise ValueError("une question ouverte n'a pas de choix")
            if not self.expected_points:
                raise ValueError("une question ouverte exige au moins un élément attendu (expected_points)")
        return self


class QuestionPatch(QuestionBase):
    competency_id: int | None = Field(default=None, ge=1)


class QuestionOut(BaseModel):
    id: int
    competency: CompetencyOut
    formation_id: int | None = None
    formation: str | None = None
    question_type: InterviewQuestionType
    prompt: str
    choices: list[str] | None = None
    correct_choice_index: int | None = None
    difficulty: int
    expected_points: list[str]
    keywords: list[str]
    criteria: list[dict]
    max_answer_chars: int
    status: InterviewQuestionStatus
    used_in_sessions: int
    created_at: datetime
    updated_at: datetime


class RubricOut(BaseModel):
    scale: dict[int, str] = SCALE
    default_criteria: list[dict] = DEFAULT_CRITERIA
    levels: list[dict] = [{"min_score": m, "code": c, "label": lbl} for m, c, lbl in LEVELS]


# ------------------------------------------------------------------------- SA-79 session
class StartIn(_In):
    formation_id: int = Field(ge=1)


class AnswerIn(_In):
    answer_text: str | None = Field(default=None, min_length=1, max_length=5000)
    choice_index: int | None = Field(default=None, ge=0, le=7)

    @model_validator(mode="after")
    def _one(self) -> Self:
        if (self.answer_text is None) == (self.choice_index is None):
            raise ValueError("fournir answer_text (question ouverte) OU choice_index (question à choix)")
        return self


class CurrentQuestionOut(BaseModel):
    question_id: int
    position: int = Field(description="Numéro de la question (à partir de 1)")
    kind: Literal["question", "followup"]
    question_type: InterviewQuestionType
    competency: str
    prompt: str
    choices: list[str] | None = None
    max_answer_chars: int


class SessionOut(BaseModel):
    id: int
    formation_id: int
    formation: str
    status: InterviewSessionStatus
    total_questions: int
    answered_questions: int
    current: CurrentQuestionOut | None = None
    started_at: datetime
    expires_at: datetime
    completed_at: datetime | None = None
    report_id: int | None = None
    message: str | None = None


class EligibleProgramOut(BaseModel):
    formation_id: int
    formation: str
    institution_code: str
    preinscription_status: str
    in_progress_session_id: int | None = None
    completed_sessions: int


# ------------------------------------------------------------------------- SA-80 rapport
class ReviewIn(_In):
    opinion: InterviewOpinion
    comment: str = Field(min_length=10, max_length=4000)


class CompetencyScoreOut(BaseModel):
    code: str
    name: str
    score: float
    level: str
    level_label: str
    questions: int


class ReportOut(BaseModel):
    id: int
    session_id: int
    version: int
    status: CompetencyReportStatus
    formation: str
    overall_score: float = Field(description="Note globale INDICATIVE sur 20")
    overall_level: str
    competencies: list[CompetencyScoreOut]
    strengths: list[str]
    improvements: list[str]
    summary: str
    nature: str
    created_at: datetime
    reviewed_at: datetime | None = None
    reviewer_opinion: InterviewOpinion | None = None
    reviewer_comment: str | None = None


class StaffReportOut(ReportOut):
    candidate_id: int
    candidate_name: str
    dossier_id: int
    details: list[dict] = Field(description="Détail par question : réponse, notes par critère, retour, méthode")
    method: dict
    reviewed_by: str | None = None


class ReportSummaryOut(BaseModel):
    id: int
    session_id: int
    version: int
    status: CompetencyReportStatus
    candidate_name: str
    formation: str
    overall_score: float
    overall_level: str
    created_at: datetime
