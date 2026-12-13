"""SA-62 — Schémas de l'API de l'agent (``/agent``). Champs JSON en anglais snake_case, comme le reste de l'API."""

from typing import Any, Literal

from pydantic import BaseModel, Field

from app.models.applications import MessageLanguage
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
                                    "unknown_tool, limit_reached, error")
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
