"""SA-63 — Demandes d'action proposées par l'agent IA (human-in-the-loop).

Cycle de vie (``status``) :

    proposed ──(candidat authentifié propriétaire confirme)──> confirmed ──(responsable valide)──> approved
        │                                                         │                                  │
        ├──> cancelled (candidat)        rejected (responsable) <─┘         backend exécute ─> executed | failed
        └──> expired (délai AGENT_ACTION_TTL_HOURS dépassé avant validation)

L'agent ne fait que créer des demandes ``proposed`` ; il n'a accès à aucune autre transition. L'exécution (création
du dossier, de la préinscription ou du rendez-vous) est faite par le backend, après validation humaine, et son
résultat (``result_entity_*``) est confirmé par la base. Aucune suppression physique (trigger ``prevent_delete``) ;
chaque changement de statut est historisé (``status_history``).
"""

import enum
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, DemoMixin, IdMixin, TimestampMixin, pg_enum


class AgentActionType(str, enum.Enum):
    preinscription = "preinscription"
    appointment = "appointment"


class AgentActionStatus(str, enum.Enum):
    proposed = "proposed"
    confirmed = "confirmed"
    approved = "approved"
    rejected = "rejected"
    executed = "executed"
    failed = "failed"
    cancelled = "cancelled"
    expired = "expired"


OPEN_STATUSES = (AgentActionStatus.proposed, AgentActionStatus.confirmed, AgentActionStatus.approved)
REVIEWED_STATUSES = (AgentActionStatus.approved, AgentActionStatus.rejected, AgentActionStatus.executed,
                     AgentActionStatus.failed)


class AgentActionRequest(IdMixin, TimestampMixin, DemoMixin, Base):
    __tablename__ = "agent_action_requests"
    __table_args__ = (
        CheckConstraint("action_type <> 'preinscription' OR program_id IS NOT NULL", name="preinscription_has_program"),
        CheckConstraint("expires_at > created_at", name="expires_after_creation"),
        CheckConstraint(
            "status IN ('proposed', 'expired', 'cancelled') OR (candidate_id IS NOT NULL AND confirmed_at IS NOT NULL)",
            name="confirmed_by_candidate",
        ),
        CheckConstraint(
            "status NOT IN ('approved', 'rejected', 'executed', 'failed') OR (reviewed_by IS NOT NULL AND reviewed_at IS NOT NULL)",
            name="reviewed_by_human",
        ),
        CheckConstraint("status <> 'rejected' OR review_comment IS NOT NULL", name="rejection_has_comment"),
        CheckConstraint(
            "status <> 'executed' OR (executed_at IS NOT NULL AND result_entity_type IS NOT NULL AND result_entity_id IS NOT NULL)",
            name="execution_has_result",
        ),
        CheckConstraint("status <> 'failed' OR failure_reason IS NOT NULL", name="failure_has_reason"),
        # Une seule demande ouverte par conversation, type et cible (pas de doublon si le candidat insiste).
        Index("uq_agent_action_requests_open", "conversation_id", "action_type", "institution_id",
              text("COALESCE(program_id, 0)"), unique=True,
              postgresql_where=text("status IN ('proposed', 'confirmed', 'approved')")),
        Index("ix_agent_action_requests_institution_status", "institution_id", "status"),
    )

    conversation_id: Mapped[int] = mapped_column(
        ForeignKey("conversations.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    candidate_id: Mapped[int | None] = mapped_column(ForeignKey("candidates.id", ondelete="RESTRICT"), index=True)
    action_type: Mapped[AgentActionType] = mapped_column(pg_enum(AgentActionType, "agent_action_type"), nullable=False)
    status: Mapped[AgentActionStatus] = mapped_column(
        pg_enum(AgentActionStatus, "agent_action_status"), nullable=False, server_default="proposed"
    )
    institution_id: Mapped[int] = mapped_column(ForeignKey("institutions.id", ondelete="RESTRICT"), nullable=False)
    program_id: Mapped[int | None] = mapped_column(ForeignKey("programs.id", ondelete="RESTRICT"), index=True)
    # Paramètres validés par le backend (ex. mode de rendez-vous souhaité) : jamais de texte libre du LLM.
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reviewed_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), index=True)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    review_comment: Mapped[str | None] = mapped_column(Text)
    executed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    result_entity_type: Mapped[str | None] = mapped_column(String(50))
    result_entity_id: Mapped[int | None] = mapped_column(BigInteger)
    failure_reason: Mapped[str | None] = mapped_column(String(255))

    institution = relationship("Institution")
    program = relationship("Program")


# ---------------------------------------------------------------- SA-67 : configuration des outils et des sources
class AgentCapabilityScope(str, enum.Enum):
    tool = "tool"
    source = "source"


class AgentCapabilitySetting(IdMixin, TimestampMixin, Base):
    """État choisi par un responsable pour un outil ou une source de l'agent (SA-67).

    Seuls les écarts au comportement par défaut sont enregistrés : sans ligne, l'outil ou la source est **activé**.
    ``code`` désigne un outil de la liste blanche (``agents.tools.registry``) ou une source de ``tools.base.SOURCES`` :
    l'API refuse tout autre code, aucun outil ne peut être ajouté depuis la base. Aucune suppression physique
    (trigger ``prevent_delete``) : on réactive en repassant ``enabled`` à vrai ; chaque modification est journalisée
    dans ``audit_log``.
    """

    __tablename__ = "agent_capability_settings"
    __table_args__ = (
        UniqueConstraint("scope", "code"),
        CheckConstraint("code ~ '^[a-z][a-z_]{0,63}$'", name="code_format"),
    )

    scope: Mapped[AgentCapabilityScope] = mapped_column(pg_enum(AgentCapabilityScope, "agent_capability_scope"),
                                                        nullable=False)
    code: Mapped[str] = mapped_column(String(64), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False)
    updated_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), index=True)
