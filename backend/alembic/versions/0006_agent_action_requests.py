"""SA-63 — demandes d'action de l'agent IA soumises à validation humaine.

Crée la table ``agent_action_requests`` : une préinscription ou un rendez-vous **proposé** par l'agent, confirmé par
le candidat authentifié, validé (ou rejeté) par un responsable humain, puis exécuté par le backend.

* Contraintes : statut cohérent avec les dates et les acteurs (confirmation par un candidat, relecture par un humain,
  résultat d'exécution, motif de rejet ou d'échec), préinscription liée à une formation, une seule demande ouverte
  par conversation / type / cible.
* Triggers réutilisés (migration 0001) : ``set_updated_at``, ``prevent_delete`` (aucune suppression physique),
  ``log_status_change`` (historique des statuts dans ``status_history``), ``assert_human_responsable`` sur
  ``reviewed_by`` (un compte de service / l'agent IA ne peut jamais valider).
* Droits : hérités des privilèges par défaut de la migration 0002 (``smartcampus_app`` : SELECT, INSERT, UPDATE,
  sans DELETE ; ``ai_readonly`` : aucun accès à la table).

Les migrations 0001 à 0005 ne sont pas modifiées.

Revision ID: 0006_agent_action_requests
Revises: 0005_document_changes
Create Date: 2026-12-13
"""
from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0006_agent_action_requests"
down_revision: str | None = "0005_document_changes"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = "agent_action_requests"
ACTION_TYPES = ("preinscription", "appointment")
ACTION_STATUSES = ("proposed", "confirmed", "approved", "rejected", "executed", "failed", "cancelled", "expired")


def _fk(column: str, target: str) -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint([column], [f"{target}.id"], ondelete="RESTRICT",
                                   name=op.f(f"fk_{TABLE}_{column}_{target}"))


def _ck(name: str, condition: str) -> sa.CheckConstraint:
    return sa.CheckConstraint(condition, name=op.f(f"ck_{TABLE}_{name}"))


def upgrade() -> None:
    bind = op.get_bind()
    postgresql.ENUM(*ACTION_TYPES, name="agent_action_type").create(bind, checkfirst=True)
    postgresql.ENUM(*ACTION_STATUSES, name="agent_action_status").create(bind, checkfirst=True)
    op.create_table(
        TABLE,
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("conversation_id", sa.BigInteger(), nullable=False),
        sa.Column("candidate_id", sa.BigInteger(), nullable=True),
        sa.Column("action_type", postgresql.ENUM(name="agent_action_type", create_type=False), nullable=False),
        sa.Column("status", postgresql.ENUM(name="agent_action_status", create_type=False),
                  server_default="proposed", nullable=False),
        sa.Column("institution_id", sa.BigInteger(), nullable=False),
        sa.Column("program_id", sa.BigInteger(), nullable=True),
        sa.Column("payload", postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'{}'::jsonb"),
                  nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("confirmed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reviewed_by", sa.BigInteger(), nullable=True),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("review_comment", sa.Text(), nullable=True),
        sa.Column("executed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("result_entity_type", sa.String(length=50), nullable=True),
        sa.Column("result_entity_id", sa.BigInteger(), nullable=True),
        sa.Column("failure_reason", sa.String(length=255), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("is_demo", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        _ck("preinscription_has_program", "action_type <> 'preinscription' OR program_id IS NOT NULL"),
        _ck("expires_after_creation", "expires_at > created_at"),
        _ck("confirmed_by_candidate", "status IN ('proposed', 'expired', 'cancelled') "
                                      "OR (candidate_id IS NOT NULL AND confirmed_at IS NOT NULL)"),
        _ck("reviewed_by_human", "status NOT IN ('approved', 'rejected', 'executed', 'failed') "
                                 "OR (reviewed_by IS NOT NULL AND reviewed_at IS NOT NULL)"),
        _ck("rejection_has_comment", "status <> 'rejected' OR review_comment IS NOT NULL"),
        _ck("execution_has_result", "status <> 'executed' OR (executed_at IS NOT NULL AND result_entity_type "
                                    "IS NOT NULL AND result_entity_id IS NOT NULL)"),
        _ck("failure_has_reason", "status <> 'failed' OR failure_reason IS NOT NULL"),
        _fk("conversation_id", "conversations"),
        _fk("candidate_id", "candidates"),
        _fk("institution_id", "institutions"),
        _fk("program_id", "programs"),
        _fk("reviewed_by", "users"),
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{TABLE}")),
    )
    for column in ("conversation_id", "candidate_id", "program_id", "reviewed_by"):
        op.create_index(op.f(f"ix_{TABLE}_{column}"), TABLE, [column])
    op.create_index("ix_agent_action_requests_institution_status", TABLE, ["institution_id", "status"])
    op.create_index("uq_agent_action_requests_open", TABLE,
                    ["conversation_id", "action_type", "institution_id", sa.text("COALESCE(program_id, 0)")],
                    unique=True, postgresql_where=sa.text("status IN ('proposed', 'confirmed', 'approved')"))

    op.execute(f"CREATE TRIGGER trg_{TABLE}_updated_at BEFORE UPDATE ON {TABLE} "
               "FOR EACH ROW EXECUTE FUNCTION set_updated_at()")
    op.execute(f"CREATE TRIGGER trg_{TABLE}_no_delete BEFORE DELETE ON {TABLE} "
               "FOR EACH ROW EXECUTE FUNCTION prevent_delete()")
    op.execute(f"CREATE TRIGGER trg_{TABLE}_status_history AFTER INSERT OR UPDATE OF status ON {TABLE} "
               "FOR EACH ROW EXECUTE FUNCTION log_status_change('status')")
    op.execute(f"CREATE TRIGGER trg_{TABLE}_reviewed_by_human BEFORE INSERT OR UPDATE OF reviewed_by ON {TABLE} "
               "FOR EACH ROW EXECUTE FUNCTION assert_human_responsable('reviewed_by')")


def downgrade() -> None:
    for trigger in ("reviewed_by_human", "status_history", "no_delete", "updated_at"):
        op.execute(f"DROP TRIGGER IF EXISTS trg_{TABLE}_{trigger} ON {TABLE}")
    op.drop_table(TABLE)  # index et contraintes supprimés avec la table
    bind = op.get_bind()
    postgresql.ENUM(name="agent_action_status").drop(bind, checkfirst=True)
    postgresql.ENUM(name="agent_action_type").drop(bind, checkfirst=True)
