"""SA-78 — banque de questions d'entretien et critères d'évaluation.

* ``interview_competencies`` : compétences évaluées (code stable, libellé, établissement ou transverse si NULL).
* ``interview_questions`` : question rattachée à une compétence, à une formation (ou transverse), de type ``open``
  (réponse rédigée, évaluée selon une grille) ou ``mcq`` (choix unique, correction automatique). Chaque question
  ouverte porte ses **critères d'évaluation** pondérés (``criteria``), les **éléments attendus**
  (``expected_points``) et des mots-clés ; l'échelle de notation (0 à 4 par critère) est commune.
  Statut ``draft`` -> ``active`` -> ``archived`` ; aucune suppression physique.

Garanties en base : cohérence QCM (au moins deux choix, bonne réponse dans la liste), question ouverte avec au moins
un critère et un élément attendu, difficulté 1 à 3, poids strictement positifs (vérifiés par le service).

Revision ID: 0013_interview_question_bank
Revises: 0012_appointment_slots
Create Date: 2026-12-15
"""
from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0013_interview_question_bank"
down_revision: str | None = "0012_appointment_slots"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

C, Q = "interview_competencies", "interview_questions"


def _timestamps() -> list[sa.Column]:
    return [sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False)]


def upgrade() -> None:
    bind = op.get_bind()
    postgresql.ENUM("open", "mcq", name="interview_question_type").create(bind, checkfirst=True)
    postgresql.ENUM("draft", "active", "archived", name="interview_question_status").create(bind, checkfirst=True)

    op.create_table(
        C,
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("code", sa.String(50), nullable=False),
        sa.Column("name", sa.String(150), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("institution_id", sa.BigInteger(), nullable=True),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("is_demo", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        *_timestamps(),
        sa.CheckConstraint("code ~ '^[a-z][a-z0-9_]{1,49}$'", name=op.f(f"ck_{C}_code_format")),
        sa.ForeignKeyConstraint(["institution_id"], ["institutions.id"], ondelete="RESTRICT",
                                name=op.f(f"fk_{C}_institution_id_institutions")),
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{C}")),
        sa.UniqueConstraint("code", name=op.f(f"uq_{C}_code")),
    )

    op.create_table(
        Q,
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("competency_id", sa.BigInteger(), nullable=False),
        sa.Column("program_id", sa.BigInteger(), nullable=True),
        sa.Column("question_type", postgresql.ENUM(name="interview_question_type", create_type=False),
                  nullable=False),
        sa.Column("prompt", sa.Text(), nullable=False),
        sa.Column("choices", postgresql.JSONB(), nullable=True),
        sa.Column("correct_choice_index", sa.SmallInteger(), nullable=True),
        sa.Column("difficulty", sa.SmallInteger(), server_default="2", nullable=False),
        sa.Column("expected_points", postgresql.JSONB(), server_default=sa.text("'[]'::jsonb"), nullable=False),
        sa.Column("keywords", postgresql.JSONB(), server_default=sa.text("'[]'::jsonb"), nullable=False),
        sa.Column("criteria", postgresql.JSONB(), server_default=sa.text("'[]'::jsonb"), nullable=False),
        sa.Column("max_answer_chars", sa.Integer(), server_default="1500", nullable=False),
        sa.Column("status", postgresql.ENUM(name="interview_question_status", create_type=False),
                  server_default="draft", nullable=False),
        sa.Column("created_by", sa.BigInteger(), nullable=True),
        sa.Column("updated_by", sa.BigInteger(), nullable=True),
        sa.Column("is_demo", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        *_timestamps(),
        sa.CheckConstraint("difficulty BETWEEN 1 AND 3", name=op.f(f"ck_{Q}_difficulty_range")),
        sa.CheckConstraint("length(btrim(prompt)) >= 10", name=op.f(f"ck_{Q}_prompt_length")),
        sa.CheckConstraint("max_answer_chars BETWEEN 100 AND 5000", name=op.f(f"ck_{Q}_answer_chars_range")),
        sa.CheckConstraint(
            "jsonb_typeof(expected_points) = 'array' AND jsonb_typeof(keywords) = 'array' "
            "AND jsonb_typeof(criteria) = 'array'", name=op.f(f"ck_{Q}_json_arrays")),
        sa.CheckConstraint(
            "question_type <> 'mcq' OR (jsonb_typeof(choices) = 'array' AND jsonb_array_length(choices) >= 2 "
            "AND correct_choice_index >= 0 AND correct_choice_index < jsonb_array_length(choices))",
            name=op.f(f"ck_{Q}_mcq_consistency")),
        sa.CheckConstraint(
            "question_type <> 'open' OR (choices IS NULL AND correct_choice_index IS NULL "
            "AND jsonb_array_length(criteria) >= 1 AND jsonb_array_length(expected_points) >= 1)",
            name=op.f(f"ck_{Q}_open_has_rubric")),
        sa.ForeignKeyConstraint(["competency_id"], [f"{C}.id"], ondelete="RESTRICT",
                                name=op.f(f"fk_{Q}_competency_id_{C}")),
        sa.ForeignKeyConstraint(["program_id"], ["programs.id"], ondelete="RESTRICT",
                                name=op.f(f"fk_{Q}_program_id_programs")),
        sa.ForeignKeyConstraint(["created_by"], ["users.id"], ondelete="RESTRICT",
                                name=op.f(f"fk_{Q}_created_by_users")),
        sa.ForeignKeyConstraint(["updated_by"], ["users.id"], ondelete="RESTRICT",
                                name=op.f(f"fk_{Q}_updated_by_users")),
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{Q}")),
    )
    op.create_index(op.f(f"ix_{Q}_competency_id"), Q, ["competency_id"])
    op.create_index(op.f(f"ix_{Q}_program_id"), Q, ["program_id"])
    op.create_index(f"ix_{Q}_status", Q, ["status"])

    for t in (C, Q):
        op.execute(f"CREATE TRIGGER trg_{t}_updated_at BEFORE UPDATE ON {t} "
                   "FOR EACH ROW EXECUTE FUNCTION set_updated_at()")
        op.execute(f"CREATE TRIGGER trg_{t}_no_delete BEFORE DELETE ON {t} FOR EACH ROW EXECUTE FUNCTION prevent_delete()")
    op.execute(f"CREATE TRIGGER trg_{Q}_status_history AFTER INSERT OR UPDATE OF status ON {Q} "
               "FOR EACH ROW EXECUTE FUNCTION log_status_change('status')")


def downgrade() -> None:
    for t in (Q, C):
        for trigger in ("status_history", "no_delete", "updated_at"):
            op.execute(f"DROP TRIGGER IF EXISTS trg_{t}_{trigger} ON {t}")
        op.drop_table(t)
    bind = op.get_bind()
    postgresql.ENUM(name="interview_question_status").drop(bind, checkfirst=True)
    postgresql.ENUM(name="interview_question_type").drop(bind, checkfirst=True)
