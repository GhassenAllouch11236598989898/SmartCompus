"""SA-80 — rapport de compétences issu de l'entretien intelligent, revu par un responsable humain.

* ``competency_reports`` : instantané FIGÉ (``content``) des évaluations d'une session (scores par compétence,
  points forts, axes de progrès, détail par question, méthode), note globale indicative /20, version (une
  réévaluation crée une nouvelle version). Statut ``pending_review`` -> ``reviewed`` (avis et commentaire du
  responsable, définitifs).

Garanties en base : ``assert_human_responsable`` sur ``reviewed_by`` ; ``guard_competency_report`` (contenu, session
et version immuables ; revue définitive) ; ``log_status_change`` ; aucune suppression physique.

Revision ID: 0015_competency_reports
Revises: 0014_interview_sessions
Create Date: 2026-12-15
"""
from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0015_competency_reports"
down_revision: str | None = "0014_interview_sessions"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

T = "competency_reports"

GUARD_SQL = r"""
CREATE OR REPLACE FUNCTION guard_competency_report() RETURNS trigger
LANGUAGE plpgsql SET search_path = public AS $$
BEGIN
    IF NEW.content IS DISTINCT FROM OLD.content OR NEW.session_id IS DISTINCT FROM OLD.session_id
       OR NEW.version IS DISTINCT FROM OLD.version OR NEW.overall_score IS DISTINCT FROM OLD.overall_score THEN
        RAISE EXCEPTION 'competency_reports : le contenu d''un rapport est figé (réévaluer = nouvelle version).'
            USING ERRCODE = 'restrict_violation';
    END IF;
    IF OLD.status = 'reviewed' AND (NEW.status IS DISTINCT FROM OLD.status
       OR NEW.reviewed_by IS DISTINCT FROM OLD.reviewed_by OR NEW.reviewer_opinion IS DISTINCT FROM OLD.reviewer_opinion
       OR NEW.reviewer_comment IS DISTINCT FROM OLD.reviewer_comment) THEN
        RAISE EXCEPTION 'competency_reports : rapport déjà revu, avis non modifiable.'
            USING ERRCODE = 'restrict_violation';
    END IF;
    RETURN NEW;
END $$;
"""


def upgrade() -> None:
    postgresql.ENUM("pending_review", "reviewed", name="competency_report_status").create(op.get_bind(),
                                                                                           checkfirst=True)
    op.create_table(
        T,
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("session_id", sa.BigInteger(), nullable=False),
        sa.Column("dossier_id", sa.BigInteger(), nullable=False),
        sa.Column("program_id", sa.BigInteger(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("status", postgresql.ENUM(name="competency_report_status", create_type=False),
                  server_default="pending_review", nullable=False),
        sa.Column("content", postgresql.JSONB(), nullable=False),
        sa.Column("overall_score", sa.Numeric(4, 2), nullable=False),
        sa.Column("reviewed_by", sa.BigInteger(), nullable=True),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reviewer_opinion", postgresql.ENUM(name="interview_opinion", create_type=False), nullable=True),
        sa.Column("reviewer_comment", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("version > 0", name=op.f(f"ck_{T}_version_positive")),
        sa.CheckConstraint("overall_score BETWEEN 0 AND 20", name=op.f(f"ck_{T}_score_range")),
        sa.CheckConstraint("jsonb_typeof(content) = 'object'", name=op.f(f"ck_{T}_content_object")),
        sa.CheckConstraint(
            "(status = 'reviewed') = (reviewed_by IS NOT NULL AND reviewed_at IS NOT NULL "
            "AND reviewer_opinion IS NOT NULL AND length(btrim(coalesce(reviewer_comment, ''))) >= 10)",
            name=op.f(f"ck_{T}_review_complete")),
        sa.ForeignKeyConstraint(["session_id"], ["interview_sessions.id"], ondelete="RESTRICT",
                                name=op.f(f"fk_{T}_session_id_interview_sessions")),
        sa.ForeignKeyConstraint(["dossier_id"], ["dossiers.id"], ondelete="RESTRICT",
                                name=op.f(f"fk_{T}_dossier_id_dossiers")),
        sa.ForeignKeyConstraint(["program_id"], ["programs.id"], ondelete="RESTRICT",
                                name=op.f(f"fk_{T}_program_id_programs")),
        sa.ForeignKeyConstraint(["reviewed_by"], ["users.id"], ondelete="RESTRICT",
                                name=op.f(f"fk_{T}_reviewed_by_users")),
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{T}")),
        sa.UniqueConstraint("session_id", "version", name=op.f(f"uq_{T}_session_id_version")),
    )
    op.create_index(op.f(f"ix_{T}_dossier_id"), T, ["dossier_id"])
    op.create_index(op.f(f"ix_{T}_reviewed_by"), T, ["reviewed_by"])
    op.create_index(f"ix_{T}_status", T, ["status"])

    op.execute(GUARD_SQL)
    op.execute(f"CREATE TRIGGER trg_{T}_updated_at BEFORE UPDATE ON {T} FOR EACH ROW EXECUTE FUNCTION set_updated_at()")
    op.execute(f"CREATE TRIGGER trg_{T}_no_delete BEFORE DELETE ON {T} FOR EACH ROW EXECUTE FUNCTION prevent_delete()")
    op.execute(f"CREATE TRIGGER trg_{T}_guard BEFORE UPDATE ON {T} FOR EACH ROW EXECUTE FUNCTION guard_competency_report()")
    op.execute(f"CREATE TRIGGER trg_{T}_status_history AFTER INSERT OR UPDATE OF status ON {T} "
               "FOR EACH ROW EXECUTE FUNCTION log_status_change('status')")
    op.execute(f"CREATE TRIGGER trg_{T}_reviewed_by_human BEFORE INSERT OR UPDATE OF reviewed_by ON {T} "
               "FOR EACH ROW EXECUTE FUNCTION assert_human_responsable('reviewed_by')")


def downgrade() -> None:
    for trigger in ("reviewed_by_human", "status_history", "guard", "no_delete", "updated_at"):
        op.execute(f"DROP TRIGGER IF EXISTS trg_{T}_{trigger} ON {T}")
    op.drop_table(T)
    op.execute("DROP FUNCTION IF EXISTS guard_competency_report()")
    postgresql.ENUM(name="competency_report_status").drop(op.get_bind(), checkfirst=True)
