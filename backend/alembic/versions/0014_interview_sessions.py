"""SA-79 — entretien interactif : sessions et réponses du candidat (évaluation par réponse : SA-80).

* ``interview_sessions`` : entretien d'un candidat pour une formation (préinscription soumise exigée par le service).
  Le plan de questions est FIGÉ au démarrage (``question_ids``) ; ``current_position`` avance à chaque réponse ;
  relances limitées (``followups_used``) ; durée limitée (``expires_at``). Statuts : ``in_progress`` ->
  ``completed`` | ``abandoned`` | ``expired`` (définitifs).
* ``interview_answers`` : une réponse par question du plan (``is_followup`` = réponse à une relance), texte ou choix ;
  colonnes d'évaluation renseignées à la fin (score 0-100, notes par critère, retour, méthode).

Garanties en base : un seul entretien en cours par dossier et formation (index unique partiel) ; transitions de
statut contrôlées (``guard_interview_session``) ; une réponse par position et type ; réponses en ajout seul côté
contenu (le texte et le choix ne changent plus une fois enregistrés : ``guard_interview_answer``).

Revision ID: 0014_interview_sessions
Revises: 0013_interview_question_bank
Create Date: 2026-12-15
"""
from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0014_interview_sessions"
down_revision: str | None = "0013_interview_question_bank"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

S, A = "interview_sessions", "interview_answers"

GUARD_SQL = r"""
CREATE OR REPLACE FUNCTION guard_interview_session() RETURNS trigger
LANGUAGE plpgsql SET search_path = public AS $$
BEGIN
    IF NEW.question_ids IS DISTINCT FROM OLD.question_ids OR NEW.dossier_id IS DISTINCT FROM OLD.dossier_id
       OR NEW.program_id IS DISTINCT FROM OLD.program_id THEN
        RAISE EXCEPTION 'interview_sessions : le plan d''entretien est figé.' USING ERRCODE = 'restrict_violation';
    END IF;
    IF NEW.status IS DISTINCT FROM OLD.status AND OLD.status <> 'in_progress' THEN
        RAISE EXCEPTION 'interview_sessions : entretien déjà terminé (%).', OLD.status
            USING ERRCODE = 'restrict_violation';
    END IF;
    RETURN NEW;
END $$;

CREATE OR REPLACE FUNCTION guard_interview_answer() RETURNS trigger
LANGUAGE plpgsql SET search_path = public AS $$
BEGIN
    IF NEW.answer_text IS DISTINCT FROM OLD.answer_text OR NEW.choice_index IS DISTINCT FROM OLD.choice_index
       OR NEW.question_id IS DISTINCT FROM OLD.question_id OR NEW.session_id IS DISTINCT FROM OLD.session_id
       OR NEW.followup_prompt IS DISTINCT FROM OLD.followup_prompt THEN
        RAISE EXCEPTION 'interview_answers : une réponse enregistrée ne se modifie pas.'
            USING ERRCODE = 'restrict_violation';
    END IF;
    RETURN NEW;
END $$;
"""


def upgrade() -> None:
    bind = op.get_bind()
    postgresql.ENUM("in_progress", "completed", "abandoned", "expired",
                    name="interview_session_status").create(bind, checkfirst=True)

    op.create_table(
        S,
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("dossier_id", sa.BigInteger(), nullable=False),
        sa.Column("program_id", sa.BigInteger(), nullable=False),
        sa.Column("preinscription_id", sa.BigInteger(), nullable=False),
        sa.Column("status", postgresql.ENUM(name="interview_session_status", create_type=False),
                  server_default="in_progress", nullable=False),
        sa.Column("question_ids", postgresql.JSONB(), nullable=False),
        sa.Column("current_position", sa.SmallInteger(), server_default="0", nullable=False),
        sa.Column("followups_used", sa.SmallInteger(), server_default="0", nullable=False),
        sa.Column("pending_followup", sa.Text(), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_activity_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("jsonb_typeof(question_ids) = 'array' AND jsonb_array_length(question_ids) >= 1",
                           name=op.f(f"ck_{S}_plan_not_empty")),
        sa.CheckConstraint("current_position >= 0 AND current_position <= jsonb_array_length(question_ids)",
                           name=op.f(f"ck_{S}_position_range")),
        sa.CheckConstraint("followups_used >= 0", name=op.f(f"ck_{S}_followups_positive")),
        sa.CheckConstraint("expires_at > started_at", name=op.f(f"ck_{S}_expires_after_start")),
        sa.CheckConstraint("(status = 'completed') = (completed_at IS NOT NULL)", name=op.f(f"ck_{S}_completed_date")),
        sa.ForeignKeyConstraint(["dossier_id"], ["dossiers.id"], ondelete="RESTRICT",
                                name=op.f(f"fk_{S}_dossier_id_dossiers")),
        sa.ForeignKeyConstraint(["program_id"], ["programs.id"], ondelete="RESTRICT",
                                name=op.f(f"fk_{S}_program_id_programs")),
        sa.ForeignKeyConstraint(["preinscription_id"], ["preinscriptions.id"], ondelete="RESTRICT",
                                name=op.f(f"fk_{S}_preinscription_id_preinscriptions")),
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{S}")),
    )
    op.create_index(op.f(f"ix_{S}_dossier_id"), S, ["dossier_id"])
    op.create_index(op.f(f"ix_{S}_program_id"), S, ["program_id"])
    op.create_index(f"uq_{S}_one_in_progress", S, ["dossier_id", "program_id"], unique=True,
                    postgresql_where=sa.text("status = 'in_progress'"))

    op.create_table(
        A,
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("session_id", sa.BigInteger(), nullable=False),
        sa.Column("question_id", sa.BigInteger(), nullable=False),
        sa.Column("position", sa.SmallInteger(), nullable=False),
        sa.Column("is_followup", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("followup_prompt", sa.Text(), nullable=True),
        sa.Column("answer_text", sa.Text(), nullable=True),
        sa.Column("choice_index", sa.SmallInteger(), nullable=True),
        sa.Column("response_time_s", sa.Integer(), nullable=True),
        sa.Column("answered_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("score", sa.Numeric(5, 2), nullable=True),
        sa.Column("criteria_scores", postgresql.JSONB(), nullable=True),
        sa.Column("feedback", sa.Text(), nullable=True),
        sa.Column("evaluated_by", sa.String(20), nullable=True),
        sa.Column("model_name", sa.String(100), nullable=True),
        sa.Column("evaluated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("position >= 0", name=op.f(f"ck_{A}_position_positive")),
        sa.CheckConstraint("answer_text IS NOT NULL OR choice_index IS NOT NULL", name=op.f(f"ck_{A}_has_answer")),
        sa.CheckConstraint("is_followup = (followup_prompt IS NOT NULL)", name=op.f(f"ck_{A}_followup_prompt")),
        sa.CheckConstraint("score IS NULL OR score BETWEEN 0 AND 100", name=op.f(f"ck_{A}_score_range")),
        sa.CheckConstraint("evaluated_by IS NULL OR evaluated_by IN ('llm', 'rules', 'auto')",
                           name=op.f(f"ck_{A}_evaluated_by_values")),
        sa.CheckConstraint("response_time_s IS NULL OR response_time_s >= 0", name=op.f(f"ck_{A}_time_positive")),
        sa.ForeignKeyConstraint(["session_id"], [f"{S}.id"], ondelete="RESTRICT",
                                name=op.f(f"fk_{A}_session_id_{S}")),
        sa.ForeignKeyConstraint(["question_id"], ["interview_questions.id"], ondelete="RESTRICT",
                                name=op.f(f"fk_{A}_question_id_interview_questions")),
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{A}")),
        sa.UniqueConstraint("session_id", "position", "is_followup",
                            name=op.f(f"uq_{A}_session_id_position_is_followup")),
    )
    op.create_index(op.f(f"ix_{A}_question_id"), A, ["question_id"])

    op.execute(GUARD_SQL)
    for t in (S, A):
        op.execute(f"CREATE TRIGGER trg_{t}_updated_at BEFORE UPDATE ON {t} "
                   "FOR EACH ROW EXECUTE FUNCTION set_updated_at()")
        op.execute(f"CREATE TRIGGER trg_{t}_no_delete BEFORE DELETE ON {t} FOR EACH ROW EXECUTE FUNCTION prevent_delete()")
    op.execute(f"CREATE TRIGGER trg_{S}_guard BEFORE UPDATE ON {S} FOR EACH ROW EXECUTE FUNCTION guard_interview_session()")
    op.execute(f"CREATE TRIGGER trg_{A}_guard BEFORE UPDATE ON {A} FOR EACH ROW EXECUTE FUNCTION guard_interview_answer()")
    op.execute(f"CREATE TRIGGER trg_{S}_status_history AFTER INSERT OR UPDATE OF status ON {S} "
               "FOR EACH ROW EXECUTE FUNCTION log_status_change('status')")


def downgrade() -> None:
    for t, triggers in ((A, ("guard", "no_delete", "updated_at")),
                        (S, ("status_history", "guard", "no_delete", "updated_at"))):
        for trigger in triggers:
            op.execute(f"DROP TRIGGER IF EXISTS trg_{t}_{trigger} ON {t}")
        op.drop_table(t)
    op.execute("DROP FUNCTION IF EXISTS guard_interview_answer()")
    op.execute("DROP FUNCTION IF EXISTS guard_interview_session()")
    postgresql.ENUM(name="interview_session_status").drop(op.get_bind(), checkfirst=True)
