"""SA-74 — service de préinscription : motivation, contrôle d'éligibilité figé à la soumission, examen humain.

Colonnes ajoutées à ``preinscriptions`` :

* ``motivation`` : texte libre du candidat (facultatif, borné) ;
* ``eligibility`` : instantané JSON des contrôles d'éligibilité calculés à la SOUMISSION (indicatif : la décision reste
  humaine) ;
* ``reviewed_by`` / ``reviewed_at`` / ``review_comment`` : examen par un responsable humain de l'établissement ;
* ``cancelled_at`` / ``cancellation_reason`` : annulation par le candidat (aucune suppression physique).

Garanties en base :

* ``assert_human_responsable`` (0001) sur ``reviewed_by`` : responsable humain actif (jamais un agent IA) ;
* cohérence (contrôlée pour toute nouvelle écriture, ``NOT VALID`` pour l'existant) : une décision (``validated`` / ``rejected``) porte un responsable et une date ; un refus est motivé ;
  une annulation porte une date et un motif ;
* ``guard_preinscription_transition`` : transitions autorisées uniquement
  ``draft -> submitted | cancelled``, ``submitted -> under_review | validated | rejected | cancelled``,
  ``under_review -> validated | rejected`` ; ``validated``, ``rejected`` et ``cancelled`` sont définitifs.

Revision ID: 0011_preinscription_review
Revises: 0010_equivalence_reports
Create Date: 2026-12-15
"""
from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0011_preinscription_review"
down_revision: str | None = "0010_equivalence_reports"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

T = "preinscriptions"

GUARD_SQL = r"""
CREATE OR REPLACE FUNCTION guard_preinscription_transition() RETURNS trigger
LANGUAGE plpgsql SET search_path = public AS $$
BEGIN
    IF NEW.status IS NOT DISTINCT FROM OLD.status THEN
        RETURN NEW;
    END IF;
    IF NOT (
        (OLD.status = 'draft' AND NEW.status IN ('submitted', 'cancelled'))
        OR (OLD.status = 'submitted' AND NEW.status IN ('under_review', 'validated', 'rejected', 'cancelled'))
        OR (OLD.status = 'under_review' AND NEW.status IN ('validated', 'rejected'))
    ) THEN
        RAISE EXCEPTION 'preinscriptions : transition % -> % interdite.', OLD.status, NEW.status
            USING ERRCODE = 'restrict_violation';
    END IF;
    RETURN NEW;
END $$;
"""


def upgrade() -> None:
    op.add_column(T, sa.Column("motivation", sa.Text(), nullable=True))
    op.add_column(T, sa.Column("eligibility", postgresql.JSONB(), nullable=True))
    op.add_column(T, sa.Column("reviewed_by", sa.BigInteger(), nullable=True))
    op.add_column(T, sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(T, sa.Column("review_comment", sa.Text(), nullable=True))
    op.add_column(T, sa.Column("cancelled_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(T, sa.Column("cancellation_reason", sa.Text(), nullable=True))
    op.create_foreign_key(op.f(f"fk_{T}_reviewed_by_users"), T, "users", ["reviewed_by"], ["id"],
                          ondelete="RESTRICT")
    op.create_index(op.f(f"ix_{T}_reviewed_by"), T, ["reviewed_by"])
    op.create_check_constraint(op.f(f"ck_{T}_motivation_length"), T,
                               "motivation IS NULL OR length(motivation) <= 2000")
    op.create_check_constraint(op.f(f"ck_{T}_eligibility_object"), T,
                               "eligibility IS NULL OR jsonb_typeof(eligibility) = 'object'")
    # NOT VALID : les décisions antérieures à SA-74 (sans responsable enregistré) restent lisibles ; toute nouvelle
    # écriture est contrôlée.
    op.execute(f"ALTER TABLE {T} ADD CONSTRAINT ck_{T}_decision_reviewed CHECK (status NOT IN ('validated', "
               "'rejected') OR (reviewed_by IS NOT NULL AND reviewed_at IS NOT NULL)) NOT VALID")
    op.execute(f"ALTER TABLE {T} ADD CONSTRAINT ck_{T}_rejection_has_comment CHECK (status <> 'rejected' OR "
               "length(btrim(coalesce(review_comment, ''))) >= 10) NOT VALID")
    op.create_check_constraint(
        op.f(f"ck_{T}_cancel_complete"), T,
        "(status = 'cancelled') = (cancelled_at IS NOT NULL AND cancellation_reason IS NOT NULL)")

    # Un brouillon annulé n'a jamais été soumis : il échappe aussi à « soumise => date de soumission ».
    op.drop_constraint(op.f(f"ck_{T}_submitted_has_date"), T, type_="check")
    op.create_check_constraint(op.f(f"ck_{T}_submitted_has_date"), T,
                               "status IN ('draft', 'cancelled') OR submitted_at IS NOT NULL")

    op.execute(GUARD_SQL)
    op.execute(f"CREATE TRIGGER trg_{T}_transition BEFORE UPDATE OF status ON {T} "
               "FOR EACH ROW EXECUTE FUNCTION guard_preinscription_transition()")
    op.execute(f"CREATE TRIGGER trg_{T}_reviewed_by_human BEFORE INSERT OR UPDATE OF reviewed_by ON {T} "
               "FOR EACH ROW EXECUTE FUNCTION assert_human_responsable('reviewed_by')")


def downgrade() -> None:
    op.execute(f"DROP TRIGGER IF EXISTS trg_{T}_reviewed_by_human ON {T}")
    op.execute(f"DROP TRIGGER IF EXISTS trg_{T}_transition ON {T}")
    op.execute("DROP FUNCTION IF EXISTS guard_preinscription_transition()")
    op.drop_constraint(op.f(f"ck_{T}_submitted_has_date"), T, type_="check")
    op.execute(f"ALTER TABLE {T} ADD CONSTRAINT ck_{T}_submitted_has_date CHECK (status = 'draft' OR "
               "submitted_at IS NOT NULL) NOT VALID")
    for ck in ("cancel_complete", "rejection_has_comment", "decision_reviewed", "eligibility_object",
               "motivation_length"):
        op.drop_constraint(op.f(f"ck_{T}_{ck}"), T, type_="check")
    op.drop_index(op.f(f"ix_{T}_reviewed_by"), table_name=T)
    op.drop_constraint(op.f(f"fk_{T}_reviewed_by_users"), T, type_="foreignkey")
    for col in ("cancellation_reason", "cancelled_at", "review_comment", "reviewed_at", "reviewed_by",
                "eligibility", "motivation"):
        op.drop_column(T, col)
