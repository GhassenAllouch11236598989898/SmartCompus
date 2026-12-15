"""SA-78 / SA-79 / SA-80 — entretien intelligent : banque de questions, sessions, réponses, rapport de compétences.

* SA-78 (migration 0013) : ``InterviewCompetency`` et ``InterviewQuestion`` (critères d'évaluation pondérés,
  éléments attendus, mots-clés ; statut ``draft`` / ``active`` / ``archived``).
* SA-79 (migration 0014) : ``InterviewSession`` (plan figé, position, relances, expiration) et ``InterviewAnswer``
  (contenu non modifiable une fois enregistré).
* SA-80 (migration 0015) : ``CompetencyReport`` (instantané figé, note indicative /20, revue humaine définitive).
"""

import enum
from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.applications import InterviewOpinion
from app.models.base import Base, DemoMixin, IdMixin, TimestampMixin, pg_enum


class InterviewQuestionType(str, enum.Enum):
    open = "open"  # réponse rédigée, évaluée selon les critères de la question
    mcq = "mcq"    # choix unique, correction automatique


class InterviewQuestionStatus(str, enum.Enum):
    draft = "draft"
    active = "active"
    archived = "archived"


class InterviewSessionStatus(str, enum.Enum):
    in_progress = "in_progress"
    completed = "completed"
    abandoned = "abandoned"
    expired = "expired"


class CompetencyReportStatus(str, enum.Enum):
    pending_review = "pending_review"
    reviewed = "reviewed"


# --------------------------------------------------------------------------- SA-78
class InterviewCompetency(IdMixin, TimestampMixin, DemoMixin, Base):
    __tablename__ = "interview_competencies"
    __table_args__ = (
        UniqueConstraint("code"),
        CheckConstraint("code ~ '^[a-z][a-z0-9_]{1,49}$'", name="code_format"),
    )

    code: Mapped[str] = mapped_column(String(50), nullable=False)
    name: Mapped[str] = mapped_column(String(150), nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    institution_id: Mapped[int | None] = mapped_column(ForeignKey("institutions.id", ondelete="RESTRICT"))
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))

    institution = relationship("Institution")


class InterviewQuestion(IdMixin, TimestampMixin, DemoMixin, Base):
    __tablename__ = "interview_questions"
    __table_args__ = (
        CheckConstraint("difficulty BETWEEN 1 AND 3", name="difficulty_range"),
        CheckConstraint("length(btrim(prompt)) >= 10", name="prompt_length"),
        CheckConstraint("max_answer_chars BETWEEN 100 AND 5000", name="answer_chars_range"),
        CheckConstraint("jsonb_typeof(expected_points) = 'array' AND jsonb_typeof(keywords) = 'array' "
                        "AND jsonb_typeof(criteria) = 'array'", name="json_arrays"),
        CheckConstraint(
            "question_type <> 'mcq' OR (jsonb_typeof(choices) = 'array' AND jsonb_array_length(choices) >= 2 "
            "AND correct_choice_index >= 0 AND correct_choice_index < jsonb_array_length(choices))",
            name="mcq_consistency"),
        CheckConstraint(
            "question_type <> 'open' OR (choices IS NULL AND correct_choice_index IS NULL "
            "AND jsonb_array_length(criteria) >= 1 AND jsonb_array_length(expected_points) >= 1)",
            name="open_has_rubric"),
        Index("ix_interview_questions_status", "status"),
    )

    competency_id: Mapped[int] = mapped_column(ForeignKey("interview_competencies.id", ondelete="RESTRICT"),
                                               nullable=False, index=True)
    program_id: Mapped[int | None] = mapped_column(ForeignKey("programs.id", ondelete="RESTRICT"), index=True)
    question_type: Mapped[InterviewQuestionType] = mapped_column(
        pg_enum(InterviewQuestionType, "interview_question_type"), nullable=False)
    prompt: Mapped[str] = mapped_column(Text, nullable=False)
    choices: Mapped[list | None] = mapped_column(JSONB(none_as_null=True))
    correct_choice_index: Mapped[int | None] = mapped_column(SmallInteger)
    difficulty: Mapped[int] = mapped_column(SmallInteger, nullable=False, server_default="2")
    expected_points: Mapped[list] = mapped_column(JSONB, nullable=False, server_default=text("'[]'::jsonb"))
    keywords: Mapped[list] = mapped_column(JSONB, nullable=False, server_default=text("'[]'::jsonb"))
    # [{"code": "pertinence", "label": "...", "weight": 0.4, "description": "..."}] — échelle commune 0 à 4
    criteria: Mapped[list] = mapped_column(JSONB, nullable=False, server_default=text("'[]'::jsonb"))
    max_answer_chars: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1500")
    status: Mapped[InterviewQuestionStatus] = mapped_column(
        pg_enum(InterviewQuestionStatus, "interview_question_status"), nullable=False, server_default="draft")
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    updated_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))

    competency: Mapped[InterviewCompetency] = relationship()
    program = relationship("Program")


# --------------------------------------------------------------------------- SA-79
class InterviewSession(IdMixin, TimestampMixin, Base):
    __tablename__ = "interview_sessions"
    __table_args__ = (
        CheckConstraint("jsonb_typeof(question_ids) = 'array' AND jsonb_array_length(question_ids) >= 1",
                        name="plan_not_empty"),
        CheckConstraint("current_position >= 0 AND current_position <= jsonb_array_length(question_ids)",
                        name="position_range"),
        CheckConstraint("followups_used >= 0", name="followups_positive"),
        CheckConstraint("expires_at > started_at", name="expires_after_start"),
        CheckConstraint("(status = 'completed') = (completed_at IS NOT NULL)", name="completed_date"),
        Index("uq_interview_sessions_one_in_progress", "dossier_id", "program_id", unique=True,
              postgresql_where=text("status = 'in_progress'")),
    )

    dossier_id: Mapped[int] = mapped_column(ForeignKey("dossiers.id", ondelete="RESTRICT"), nullable=False,
                                            index=True)
    program_id: Mapped[int] = mapped_column(ForeignKey("programs.id", ondelete="RESTRICT"), nullable=False,
                                            index=True)
    preinscription_id: Mapped[int] = mapped_column(ForeignKey("preinscriptions.id", ondelete="RESTRICT"),
                                                   nullable=False)
    status: Mapped[InterviewSessionStatus] = mapped_column(
        pg_enum(InterviewSessionStatus, "interview_session_status"), nullable=False, server_default="in_progress")
    question_ids: Mapped[list] = mapped_column(JSONB, nullable=False)
    current_position: Mapped[int] = mapped_column(SmallInteger, nullable=False, server_default="0")
    followups_used: Mapped[int] = mapped_column(SmallInteger, nullable=False, server_default="0")
    pending_followup: Mapped[str | None] = mapped_column(Text)  # relance posée, en attente de réponse
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_activity_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False,
                                                       server_default=func.now())

    dossier = relationship("Dossier")
    program = relationship("Program")
    answers: Mapped[list["InterviewAnswer"]] = relationship(
        back_populates="session", order_by=lambda: (InterviewAnswer.position, InterviewAnswer.is_followup))


class InterviewAnswer(IdMixin, TimestampMixin, Base):
    __tablename__ = "interview_answers"
    __table_args__ = (
        UniqueConstraint("session_id", "position", "is_followup"),
        CheckConstraint("position >= 0", name="position_positive"),
        CheckConstraint("answer_text IS NOT NULL OR choice_index IS NOT NULL", name="has_answer"),
        CheckConstraint("is_followup = (followup_prompt IS NOT NULL)", name="followup_prompt"),
        CheckConstraint("score IS NULL OR score BETWEEN 0 AND 100", name="score_range"),
        CheckConstraint("evaluated_by IS NULL OR evaluated_by IN ('llm', 'rules', 'auto')",
                        name="evaluated_by_values"),
        CheckConstraint("response_time_s IS NULL OR response_time_s >= 0", name="time_positive"),
    )

    session_id: Mapped[int] = mapped_column(ForeignKey("interview_sessions.id", ondelete="RESTRICT"),
                                            nullable=False)
    question_id: Mapped[int] = mapped_column(ForeignKey("interview_questions.id", ondelete="RESTRICT"),
                                             nullable=False, index=True)
    position: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    is_followup: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    followup_prompt: Mapped[str | None] = mapped_column(Text)
    answer_text: Mapped[str | None] = mapped_column(Text)
    choice_index: Mapped[int | None] = mapped_column(SmallInteger)
    response_time_s: Mapped[int | None] = mapped_column(Integer)
    answered_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    # SA-80 — évaluation
    score: Mapped[Decimal | None] = mapped_column(Numeric(5, 2))
    criteria_scores: Mapped[list | None] = mapped_column(JSONB(none_as_null=True))
    feedback: Mapped[str | None] = mapped_column(Text)
    evaluated_by: Mapped[str | None] = mapped_column(String(20))
    model_name: Mapped[str | None] = mapped_column(String(100))
    evaluated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    session: Mapped[InterviewSession] = relationship(back_populates="answers")
    question: Mapped[InterviewQuestion] = relationship()


# --------------------------------------------------------------------------- SA-80
class CompetencyReport(IdMixin, TimestampMixin, Base):
    __tablename__ = "competency_reports"
    __table_args__ = (
        UniqueConstraint("session_id", "version"),
        CheckConstraint("version > 0", name="version_positive"),
        CheckConstraint("overall_score BETWEEN 0 AND 20", name="score_range"),
        CheckConstraint("jsonb_typeof(content) = 'object'", name="content_object"),
        CheckConstraint(
            "(status = 'reviewed') = (reviewed_by IS NOT NULL AND reviewed_at IS NOT NULL "
            "AND reviewer_opinion IS NOT NULL AND length(btrim(coalesce(reviewer_comment, ''))) >= 10)",
            name="review_complete"),
        Index("ix_competency_reports_status", "status"),
    )

    session_id: Mapped[int] = mapped_column(ForeignKey("interview_sessions.id", ondelete="RESTRICT"),
                                            nullable=False)
    dossier_id: Mapped[int] = mapped_column(ForeignKey("dossiers.id", ondelete="RESTRICT"), nullable=False,
                                            index=True)
    program_id: Mapped[int] = mapped_column(ForeignKey("programs.id", ondelete="RESTRICT"), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[CompetencyReportStatus] = mapped_column(
        pg_enum(CompetencyReportStatus, "competency_report_status"), nullable=False, server_default="pending_review")
    content: Mapped[dict] = mapped_column(JSONB, nullable=False)
    overall_score: Mapped[Decimal] = mapped_column(Numeric(4, 2), nullable=False)
    reviewed_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), index=True)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reviewer_opinion: Mapped[InterviewOpinion | None] = mapped_column(pg_enum(InterviewOpinion, "interview_opinion"))
    reviewer_comment: Mapped[str | None] = mapped_column(Text)

    session: Mapped[InterviewSession] = relationship()
    program = relationship("Program")
