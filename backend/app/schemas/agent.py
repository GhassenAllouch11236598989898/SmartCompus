"""SA-62 — Schémas de l'API de l'agent (``/agent``). Champs JSON en anglais snake_case, comme le reste de l'API."""

from datetime import datetime
from typing import Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.models.applications import AppointmentMode, MessageLanguage
from app.schemas.chat import CandidateMemory, ChatMessageOut


class AgentMessageIn(BaseModel):
    content: str = Field(min_length=1, max_length=10_000, examples=["9adech el flous mta3 el licence info ?"])


class AgentSourceOut(BaseModel):
    """Source d'une information : fiche du catalogue officiel ou passage d'un document officiel publié."""

    kind: Literal["catalogue", "document"]
    title: str | None = None
    formation_id: int | None = None
    code: str | None = None
    document_id: int | None = None
    document_title: str | None = None
    document_version: str | None = None
    institution: str | None = None
    section: str | None = None
    page: int | None = None
    number: int | None = Field(default=None, description="Numéro [n] cité dans la réponse (documents)")
    cited: bool | None = None
    excerpt: str | None = None


class ToolCallOut(BaseModel):
    """Trace d'un appel d'outil : ce que le backend a réellement exécuté et son résultat."""

    tool: str
    agent: str | None
    kind: Literal["read", "write"] | None
    origin: Literal["rules", "llm", "follow_up"]
    status: str = Field(description="ok, not_found, unavailable, needs_confirmation, refused, invalid_arguments, "
                                    "unknown_tool, limit_reached, error, "
                                    "disabled (outil ou source désactivé par un responsable, SA-67)")
    duration_ms: float
    argument_names: list[str] | None = None
    error: str | None = None


class RecommendationOut(BaseModel):
    rank: int
    program_id: int
    code: str
    title: str
    institution: str
    score: int = Field(ge=0, le=100)
    reasons: list[str]
    warnings: list[str]
    recommendation_id: int | None = Field(description="Enregistrée pour relecture humaine (null : profil trop "
                                                      "incomplet, suggestion non enregistrée)")
    review_status: Literal["pending"] | None
    # SA-66 : explication détaillée (catalogue officiel comparé au profil)
    status: Literal["compatible", "potentiel", "incompatible"] = "compatible"
    matches: list[str] = Field(default_factory=list, description="Correspondances avec le profil (domaine, objectif…)")
    satisfied: list[str] = Field(default_factory=list, description="Conditions obligatoires remplies")
    unknown: list[str] = Field(default_factory=list,
                               description="Conditions obligatoires impossibles à vérifier (information manquante)")
    unmet: list[str] = Field(default_factory=list, description="Conditions obligatoires non remplies")
    to_check: list[str] = Field(default_factory=list, description="Prérequis appréciés par l'établissement")
    steps: list[str] = Field(default_factory=list, description="Étapes de sélection (QCM, entretien…)")
    outcomes: list[str] = Field(default_factory=list, description="Débouchés du catalogue officiel")


class ActionOut(BaseModel):
    action_id: int | None
    type: Literal["preinscription", "appointment"]
    status: str
    institution: str
    formation_id: int | None
    formation: str | None
    requires: list[str] = Field(description="Étapes humaines restantes avant toute exécution par le backend")
    expires_at: str | None = None


class AgentReply(BaseModel):
    conversation_id: int
    user_message: ChatMessageOut
    reply: ChatMessageOut
    language: MessageLanguage
    intent: str
    intent_source: Literal["rules", "llm", "default"]
    plan_source: Literal["rules", "llm", "none"]
    answer_source: Literal["llm", "template", "rag", "error"]
    sources: list[AgentSourceOut]
    tool_calls: list[ToolCallOut]
    recommendations: list[RecommendationOut]
    actions: list[ActionOut]
    missing_profile_fields: list[str]
    next_question: str | None
    trace: list[str] = Field(description="Nœuds du graphe parcourus")
    memory: CandidateMemory
    model: str | None
    latency_ms: float


class ToolDescription(BaseModel):
    name: str
    description: str
    agent: str
    kind: Literal["read", "write"]
    parameters: dict[str, Any]


# --- SA-67 : configuration des outils et des sources (API du Dashboard responsable) ----------------------------

class ToolConfigOut(BaseModel):
    """Outil métier prédéfini de l'agent et son état."""

    id: str = Field(description="Identifiant de l'outil (liste blanche)", examples=["get_tuition_fees"])
    name: str = Field(examples=["Frais de scolarité"])
    description: str
    category: Literal["information", "profile", "orientation", "action"] = Field(
        description="Agent spécialisé qui exécute l'outil")
    category_label: str = Field(examples=["Information"])
    kind: Literal["read", "write"]
    sources: list[str] = Field(description="Sources de données nécessaires à l'outil")
    configurable: bool = Field(description="Faux pour les outils indispensables au parcours (non désactivables)")
    enabled: bool = Field(description="État choisi pour l'outil lui-même")
    available: bool = Field(description="Utilisable par l'agent : outil activé et toutes ses sources activées")
    unavailable_reason: Literal["tool_disabled", "source_disabled"] | None = None
    updated_at: datetime | None = Field(default=None, description="Dernière modification (None : état par défaut)")
    updated_by: int | None = None


class SourceConfigOut(BaseModel):
    """Source de données consultée par l'agent et son état."""

    id: str = Field(examples=["documents_officiels"])
    name: str
    description: str
    configurable: bool
    enabled: bool
    tools: list[str] = Field(description="Outils qui ont besoin de cette source (indisponibles si elle est désactivée)")
    updated_at: datetime | None = None
    updated_by: int | None = None


class AgentConfigurationOut(BaseModel):
    tools: list[ToolConfigOut]
    sources: list[SourceConfigOut]


class CapabilityUpdateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = Field(description="true : activer ; false : désactiver", examples=[False])


# --- SA-63 : demandes d'action et validation humaine ------------------------------------------------------------

class AgentActionOut(BaseModel):
    id: int
    type: str
    status: str = Field(description="proposed, confirmed, approved, rejected, executed, failed, cancelled, expired")
    institution: str
    formation_id: int | None
    formation: str | None
    candidate_id: int | None
    payload: dict[str, Any]
    expires_at: datetime
    confirmed_at: datetime | None
    reviewed_at: datetime | None
    review_comment: str | None
    executed_at: datetime | None
    result_entity_type: str | None = Field(description="Entité créée par le backend (preinscriptions, appointments)")
    result_entity_id: int | None
    failure_reason: str | None
    created_at: datetime


class ActionReviewIn(BaseModel):
    """Validation par un responsable. Pour un rendez-vous : date (future), mode et lieu ou lien sont obligatoires."""

    model_config = ConfigDict(extra="forbid")

    comment: str | None = Field(default=None, max_length=1000)
    scheduled_at: datetime | None = None
    duration_minutes: int = Field(default=30, ge=5, le=240)
    mode: AppointmentMode | None = None
    location: str | None = Field(default=None, max_length=255)
    meeting_url: str | None = Field(default=None, max_length=1024, pattern=r"^https://")

    @model_validator(mode="after")
    def _schedule(self) -> Self:
        if (self.scheduled_at is None) != (self.mode is None):
            raise ValueError("scheduled_at et mode vont ensemble")
        if self.scheduled_at is not None and self.scheduled_at.tzinfo is None:
            raise ValueError("scheduled_at doit préciser le fuseau horaire")
        return self


class ActionRejectIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    comment: str = Field(min_length=3, max_length=1000)
