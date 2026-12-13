"""SA-62 — API de l'agent SmartCampus (orchestration LangGraph + appel d'outils).

``POST /agent/messages`` : nouvelle route, distincte de ``/chat/messages`` (inchangée). Elle exige la session visiteur
(``X-Session-Token``, SA-25) ; le JWT est facultatif : un candidat connecté voit son profil enregistré compléter
celui de la conversation. Aucune action officielle n'est exécutée par cette route (voir docs/agent_security.md).
"""

from typing import Annotated

from fastapi import APIRouter, Depends

from app.agents import service
from app.agents.tools.registry import REGISTRY
from app.api.deps import DbSession, OptionalUser
from app.api.v1.endpoints.sessions import GuestSession
from app.llm.client import LLMClient, get_llm_client
from app.rag.embeddings import EmbeddingClient, get_embedding_client
from app.schemas.agent import AgentMessageIn, AgentReply, ToolDescription
from app.schemas.common import ERROR_RESPONSES

router = APIRouter()

LLM = Annotated[LLMClient, Depends(get_llm_client)]
Embedder = Annotated[EmbeddingClient, Depends(get_embedding_client)]


@router.post(
    "/messages",
    response_model=AgentReply,
    summary="Envoyer un message à l'agent SmartCampus",
    description="Le Supervisor comprend la demande (FR, tunisien, Arabizi), sélectionne les outils (catalogue, "
    "documents officiels, profil, orientation, préparation de démarches), les exécute puis répond avec les sources. "
    "Les démarches (préinscription, rendez-vous) ne sont que **proposées** : elles exigent la confirmation du candidat "
    "et la validation d'un responsable.",
    responses={c: ERROR_RESPONSES[c] for c in (401, 409, 422)},
)
def post_message(payload: AgentMessageIn, db: DbSession, llm: LLM, embedder: Embedder, conversation: GuestSession,
                 user: OptionalUser) -> AgentReply:
    turn = service.run_agent(db, llm, embedder, conversation, payload.content, user=user)
    return service.to_reply(turn)


@router.get(
    "/outils",
    response_model=list[ToolDescription],
    summary="Outils disponibles pour l'agent (liste blanche)",
    description="Nom, description, agent responsable, type (lecture / écriture) et paramètres validés de chaque outil.",
)
def list_tools() -> list[ToolDescription]:
    return [ToolDescription.model_validate(t) for t in REGISTRY.describe()]
