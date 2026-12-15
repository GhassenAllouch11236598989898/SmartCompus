"""SA-72 — rapports d'équivalence et décision humaine du responsable pédagogique.

* ``equivalence_reports`` : rapport versionné d'une demande, instantané FIGÉ d'une analyse SA-71 (``content``), état
  ``pending_review`` -> ``validated`` | ``rejected``, décision motivée (responsable, date, justification).
* ``equivalence_report_observations`` : observations des responsables (ajout seul).

Garanties en base (en plus des contrôles du service) :

* ``assert_human_responsable`` (0001) sur ``decided_by`` et ``author_id`` : responsable HUMAIN actif uniquement
  (jamais un compte de service / agent IA) ;
* ``log_status_change`` (0001) : chaque changement d'état est historisé dans ``status_history`` ;
* ``guard_equivalence_report`` : contenu, analyse, version et auteur immuables ; seule transition permise
  ``pending_review`` -> ``validated`` | ``rejected`` ; un rapport décidé ne change plus ;
* index unique partiel : une seule décision par demande (pas de décisions concurrentes ou contradictoires).

Revision ID: 0010_equivalence_reports
Revises: 0009_equivalence_analyses
Create Date: 2026-12-15
"""
from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0010_equivalence_reports"
down_revision: str | None = "0009_equivalence_analyses"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

STATUSES = ("pending_review", "validated", "rejected")

GUARD_SQL = r"""
CREATE OR REPLACE FUNCTION guard_equivalence_report() RETURNS trigger
LANGUAGE plpgsql SET search_path = public AS $$
BEGIN
    IF NEW.content IS DISTINCT FROM OLD.content OR NEW.analysis_id IS DISTINCT FROM OLD.analysis_id
       OR NEW.version IS DISTINCT FROM OLD.version OR NEW.generated_by IS DISTINCT FROM OLD.generated_by
       OR NEW.equivalence_request_id IS DISTINCT FROM OLD.equivalence_request_id THEN
        RAISE EXCEPTION 'equivalence_reports : le contenu d''un rapport est figé (générer une nouvelle version).'
            USING ERRCODE = 'restrict_violation';
    END IF;
    IF OLD.status <> 'pending_review' AND (NEW.status IS DISTINCT FROM OLD.status
       OR NEW.decided_by IS DISTINCT FROM OLD.decided_by OR NEW.decided_at IS DISTINCT FROM OLD.decided_at
       OR NEW.decision_justification IS DISTINCT FROM OLD.decision_justification) THEN
        RAISE EXCEPTION 'equivalence_reports : rapport déjà décidé (%), décision non modifiable.', OLD.status
            USING ERRCODE = 'restrict_violation';
    END IF;
    RETURN NEW;
END $$;
"""


def upgrade() -> None:
    postgresql.ENUM(*STATUSES, name="equivalence_report_status").create(op.get_bind(), checkfirst=True)

    t = "equivalence_reports"
    op.create_table(
        t,
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("equivalence_request_id", sa.BigInteger(), nullable=False),
        sa.Column("analysis_id", sa.BigInteger(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("status", postgresql.ENUM(name="equivalence_report_status", create_type=False),
                  server_default="pending_review", nullable=False),
        sa.Column("content", postgresql.JSONB(), nullable=False),
        sa.Column("generated_by", sa.BigInteger(), nullable=False),
        sa.Column("decided_by", sa.BigInteger(), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("decision_justification", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("version > 0", name=op.f(f"ck_{t}_version_positive")),
        sa.CheckConstraint("jsonb_typeof(content) = 'object'", name=op.f(f"ck_{t}_content_object")),
        sa.CheckConstraint(
            "(status = 'pending_review') = "
            "(decided_by IS NULL AND decided_at IS NULL AND decision_justification IS NULL)",
            name=op.f(f"ck_{t}_decision_complete"),
        ),
        sa.CheckConstraint("decision_justification IS NULL OR length(btrim(decision_justification)) >= 10",
                           name=op.f(f"ck_{t}_justification_length")),
        sa.ForeignKeyConstraint(["equivalence_request_id"], ["equivalence_requests.id"], ondelete="RESTRICT",
                                name=op.f(f"fk_{t}_equivalence_request_id_equivalence_requests")),
        sa.ForeignKeyConstraint(["analysis_id"], ["equivalence_analyses.id"], ondelete="RESTRICT",
                                name=op.f(f"fk_{t}_analysis_id_equivalence_analyses")),
        sa.ForeignKeyConstraint(["generated_by"], ["users.id"], ondelete="RESTRICT",
                                name=op.f(f"fk_{t}_generated_by_users")),
        sa.ForeignKeyConstraint(["decided_by"], ["users.id"], ondelete="RESTRICT",
                                name=op.f(f"fk_{t}_decided_by_users")),
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{t}")),
        sa.UniqueConstraint("equivalence_request_id", "version",
                            name=op.f(f"uq_{t}_equivalence_request_id_version")),
        sa.UniqueConstraint("analysis_id", name=op.f(f"uq_{t}_analysis_id")),
    )
    op.create_index(op.f(f"ix_{t}_equivalence_request_id"), t, ["equivalence_request_id"])
    op.create_index(op.f(f"ix_{t}_generated_by"), t, ["generated_by"])
    op.create_index(op.f(f"ix_{t}_decided_by"), t, ["decided_by"])
    op.create_index(f"ix_{t}_status", t, ["status"])
    op.create_index(f"uq_{t}_one_decision", t, ["equivalence_request_id"], unique=True,
                    postgresql_where=sa.text("status <> 'pending_review'"))

    o = "equivalence_report_observations"
    op.create_table(
        o,
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("report_id", sa.BigInteger(), nullable=False),
        sa.Column("author_id", sa.BigInteger(), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("length(btrim(content)) > 0", name=op.f(f"ck_{o}_content_not_blank")),
        sa.ForeignKeyConstraint(["report_id"], ["equivalence_reports.id"], ondelete="RESTRICT",
                                name=op.f(f"fk_{o}_report_id_equivalence_reports")),
        sa.ForeignKeyConstraint(["author_id"], ["users.id"], ondelete="RESTRICT",
                                name=op.f(f"fk_{o}_author_id_users")),
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{o}")),
    )
    op.create_index(op.f(f"ix_{o}_report_id"), o, ["report_id"])
    op.create_index(op.f(f"ix_{o}_author_id"), o, ["author_id"])

    op.execute(GUARD_SQL)
    op.execute(f"CREATE TRIGGER trg_{t}_updated_at BEFORE UPDATE ON {t} FOR EACH ROW EXECUTE FUNCTION set_updated_at()")
    op.execute(f"CREATE TRIGGER trg_{t}_no_delete BEFORE DELETE ON {t} FOR EACH ROW EXECUTE FUNCTION prevent_delete()")
    op.execute(f"CREATE TRIGGER trg_{t}_guard BEFORE UPDATE ON {t} "
               "FOR EACH ROW EXECUTE FUNCTION guard_equivalence_report()")
    op.execute(f"CREATE TRIGGER trg_{t}_status_history AFTER INSERT OR UPDATE OF status ON {t} "
               "FOR EACH ROW EXECUTE FUNCTION log_status_change('status')")
    op.execute(f"CREATE TRIGGER trg_{t}_decided_by_human BEFORE INSERT OR UPDATE OF decided_by ON {t} "
               "FOR EACH ROW EXECUTE FUNCTION assert_human_responsable('decided_by')")
    op.execute(f"CREATE TRIGGER trg_{o}_append_only BEFORE UPDATE OR DELETE ON {o} "
               "FOR EACH ROW EXECUTE FUNCTION prevent_update_delete()")
    op.execute(f"CREATE TRIGGER trg_{o}_author_id_human BEFORE INSERT OR UPDATE OF author_id ON {o} "
               "FOR EACH ROW EXECUTE FUNCTION assert_human_responsable('author_id')")


def downgrade() -> None:
    o, t = "equivalence_report_observations", "equivalence_reports"
    for trigger in ("author_id_human", "append_only"):
        op.execute(f"DROP TRIGGER IF EXISTS trg_{o}_{trigger} ON {o}")
    op.drop_table(o)
    for trigger in ("decided_by_human", "status_history", "guard", "no_delete", "updated_at"):
        op.execute(f"DROP TRIGGER IF EXISTS trg_{t}_{trigger} ON {t}")
    op.drop_table(t)
    op.execute("DROP FUNCTION IF EXISTS guard_equivalence_report()")
    postgresql.ENUM(name="equivalence_report_status").drop(op.get_bind(), checkfirst=True)
