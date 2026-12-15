"""SA-67 — configuration des outils et des sources de l'agent IA.

Crée la table ``agent_capability_settings`` : état (activé / désactivé) choisi par un responsable pour un outil de la
liste blanche ou une source de données de l'agent. Sans ligne, l'outil ou la source reste **activé** : le
comportement de l'agent est inchangé tant que personne ne modifie la configuration.

* Contraintes : un seul état par (portée, code) ; code au format des identifiants d'outils (minuscules et ``_``).
  La validité du code (outil ou source prédéfini) est vérifiée par l'API : aucun outil ne peut être ajouté.
* Triggers réutilisés (migration 0001) : ``set_updated_at`` et ``prevent_delete`` (on réactive, on ne supprime pas).
* Droits : hérités des privilèges par défaut de la migration 0002 (``smartcampus_app`` : SELECT, INSERT, UPDATE,
  sans DELETE ; ``ai_readonly`` : aucun accès à la table).
* Historique : chaque modification est journalisée dans ``audit_log`` par le service.

Les migrations 0001 à 0006 ne sont pas modifiées.

Revision ID: 0007_agent_capability_settings
Revises: 0006_agent_action_requests
Create Date: 2026-12-15
"""
from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0007_agent_capability_settings"
down_revision: str | None = "0006_agent_action_requests"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = "agent_capability_settings"
SCOPES = ("tool", "source")


def upgrade() -> None:
    bind = op.get_bind()
    postgresql.ENUM(*SCOPES, name="agent_capability_scope").create(bind, checkfirst=True)
    op.create_table(
        TABLE,
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("scope", postgresql.ENUM(name="agent_capability_scope", create_type=False), nullable=False),
        sa.Column("code", sa.String(length=64), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("updated_by", sa.BigInteger(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("code ~ '^[a-z][a-z_]{0,63}$'", name=op.f(f"ck_{TABLE}_code_format")),
        sa.ForeignKeyConstraint(["updated_by"], ["users.id"], ondelete="RESTRICT",
                                name=op.f(f"fk_{TABLE}_updated_by_users")),
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{TABLE}")),
        sa.UniqueConstraint("scope", "code", name=op.f(f"uq_{TABLE}_scope_code")),
    )
    op.create_index(op.f(f"ix_{TABLE}_updated_by"), TABLE, ["updated_by"])
    op.execute(f"CREATE TRIGGER trg_{TABLE}_updated_at BEFORE UPDATE ON {TABLE} "
               "FOR EACH ROW EXECUTE FUNCTION set_updated_at()")
    op.execute(f"CREATE TRIGGER trg_{TABLE}_no_delete BEFORE DELETE ON {TABLE} "
               "FOR EACH ROW EXECUTE FUNCTION prevent_delete()")


def downgrade() -> None:
    for trigger in ("no_delete", "updated_at"):
        op.execute(f"DROP TRIGGER IF EXISTS trg_{TABLE}_{trigger} ON {TABLE}")
    op.drop_table(TABLE)
    postgresql.ENUM(name="agent_capability_scope").drop(bind=op.get_bind(), checkfirst=True)
