"""SA-62 / SA-63 — API de l'agent SmartCampus (orchestration LangGraph, appel d'outils, validation humaine).

``POST /agent/messages`` : nouvelle route, distincte de ``/chat/messages`` (inchangée). Elle exige la session visiteur
(``X-Session-Token``, SA-25) ; le JWT est facultatif : un candidat connecté voit son profil enregistré compléter
celui de la conversation. Aucune action officielle n'est exécutée par cette route.

``/agent/actions`` (SA-63) : la démarche proposée par l'agent est confirmée par le candidat authentifié (avec la
session d'origine), puis validée ou rejetée par un responsable humain de son périmètre ; seul le backend l'exécute.
Voir docs/agent_security.md.

``/agent/configuration`` (SA-67) : outils et sources autorisés pour l'agent (API du futur Dashboard responsable).
Consultation par le personnel, modification par un administrateur ou un responsable d'établissement ; chaque
modification est journalisée et s'applique dès le message suivant. Voir docs/agent_configuration.md.
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Path

from app.agents import service
from app.agents.tools.registry import REGISTRY
from app.api.deps import CatalogManager, DbSession, OptionalUser, get_current_user, require_roles
from app.api.v1.endpoints.sessions import GuestSession, _session_header
from app.core.errors import UnauthorizedError
from app.llm.client import LLMClient, get_llm_client
from app.models import AgentActionRequest, Conversation, User
from app.models.agent import AgentActionStatus
from app.models.identity import RoleCode
from app.rag.embeddings import EmbeddingClient, get_embedding_client
from app.schemas.agent import (
    ActionRejectIn,
    ActionReviewIn,
    AgentActionOut,
    AgentConfigurationOut,
    AgentMessageIn,
    AgentReply,
    CapabilityUpdateIn,
    SourceConfigOut,
    ToolConfigOut,
    ToolDescription,
)
from app.schemas.common import ERROR_RESPONSES
from app.services import agent_actions, agent_config
from app.services.sessions import get_active_guest_session

router = APIRouter()

LLM = Annotated[LLMClient, Depends(get_llm_client)]
Embedder = Annotated[EmbeddingClient, Depends(get_embedding_client)]
CurrentUser = Annotated[User, Depends(get_current_user)]
Reviewer = Annotated[User, Depends(require_roles(RoleCode.responsable_iit, RoleCode.responsable_isb,
                                                 RoleCode.responsable_entretien))]
SessionToken = Annotated[str | None, Depends(_session_header)]
# SA-67 : consultation par le personnel ; modification par les gestionnaires (même périmètre que le catalogue)
ConfigViewer = Annotated[User, Depends(require_roles(RoleCode.admin, RoleCode.direction, RoleCode.responsable_iit,
                                                     RoleCode.responsable_isb, RoleCode.responsable_entretien))]
CapabilityId = Annotated[str, Path(min_length=1, max_length=64, pattern=r"^[a-z][a-z_]{0,63}$",
                                   description="Identifiant prédéfini (voir la consultation de la configuration)")]


def _responses(*codes: int) -> dict:
    return {c: ERROR_RESPONSES[c] for c in codes}


def optional_session(db: DbSession, token: SessionToken) -> Conversation | None:
    """Session visiteur si l'en-tête est fourni (401 s'il est invalide), sinon None."""
    return get_active_guest_session(db, token) if token else None


OptionalSession = Annotated[Conversation | None, Depends(optional_session)]


def action_out(action: AgentActionRequest) -> AgentActionOut:
    return AgentActionOut(
        id=action.id, type=action.action_type.value, status=action.status.value,
        institution=action.institution.code, formation_id=action.program_id,
        formation=action.program.title if action.program else None, candidate_id=action.candidate_id,
        payload=action.payload or {}, expires_at=action.expires_at, confirmed_at=action.confirmed_at,
        reviewed_at=action.reviewed_at, review_comment=action.review_comment, executed_at=action.executed_at,
        result_entity_type=action.result_entity_type, result_entity_id=action.result_entity_id,
        failure_reason=action.failure_reason, created_at=action.created_at,
    )


@router.post(
    "/messages",
    response_model=AgentReply,
    summary="Envoyer un message à l'agent SmartCampus",
    description="Le Supervisor comprend la demande (FR, tunisien, Arabizi), sélectionne les outils (catalogue, "
    "documents officiels, profil, orientation, préparation de démarches), les exécute puis répond avec les sources. "
    "Les démarches (préinscription, rendez-vous) ne sont que **proposées** : elles exigent la confirmation du candidat "
    "et la validation d'un responsable.",
    responses=_responses(401, 403, 409, 422),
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


# ------------------------------------------------------------------ SA-63 : demandes d'action (human-in-the-loop)
@router.get(
    "/actions",
    response_model=list[AgentActionOut],
    summary="Demandes d'action proposées par l'agent",
    description="Responsable : demandes de son périmètre (établissement ; rendez-vous pour le responsable d'entretien). "
    "Candidat (JWT) : ses demandes. Visiteur : celles de sa session (`X-Session-Token`).",
    responses=_responses(401, 403),
)
def list_actions(db: DbSession, user: OptionalUser, conversation: OptionalSession,
                 statut: AgentActionStatus | None = None) -> list[AgentActionOut]:
    return [action_out(a) for a in agent_actions.list_actions(db, user=user, conversation=conversation,
                                                              status=statut)]


@router.post(
    "/actions/{action_id}/confirmer",
    response_model=AgentActionOut,
    summary="Le candidat confirme la demande préparée par l'agent",
    description="Exige le compte candidat (JWT) ET la session de la conversation d'origine (`X-Session-Token`). "
    "La conversation est rattachée au candidat. La demande attend ensuite la validation d'un responsable.",
    responses=_responses(401, 403, 404, 409),
)
def confirm_action(action_id: int, db: DbSession, conversation: GuestSession, user: CurrentUser) -> AgentActionOut:
    return action_out(agent_actions.confirm(db, action_id, conversation=conversation, user=user))


@router.post(
    "/actions/{action_id}/annuler",
    response_model=AgentActionOut,
    summary="Le candidat annule sa demande (avant validation)",
    responses=_responses(401, 404, 409),
)
def cancel_action(action_id: int, db: DbSession, user: OptionalUser, conversation: OptionalSession) -> AgentActionOut:
    if user is None and conversation is None:
        raise UnauthorizedError("Session visiteur ou authentification requise.")
    return action_out(agent_actions.cancel(db, action_id, conversation=conversation, user=user))


@router.post(
    "/actions/{action_id}/valider",
    response_model=AgentActionOut,
    summary="Un responsable valide la demande ; le backend l'exécute",
    description="Responsable de l'établissement (ou responsable d'entretien pour un rendez-vous). La demande doit avoir "
    "été confirmée par le candidat. Le backend crée alors le dossier et la préinscription, ou le rendez-vous, et "
    "renvoie le résultat (`executed` + entité créée, ou `failed` + motif).",
    responses=_responses(401, 403, 404, 409, 422),
)
def approve_action(action_id: int, payload: ActionReviewIn, db: DbSession, reviewer: Reviewer) -> AgentActionOut:
    schedule = None
    if payload.scheduled_at is not None and payload.mode is not None:
        schedule = agent_actions.AppointmentSchedule(
            scheduled_at=payload.scheduled_at, mode=payload.mode, duration_minutes=payload.duration_minutes,
            location=payload.location, meeting_url=payload.meeting_url)
    return action_out(agent_actions.review(db, action_id, reviewer=reviewer, approve=True, comment=payload.comment,
                                           schedule=schedule))


@router.post(
    "/actions/{action_id}/rejeter",
    response_model=AgentActionOut,
    summary="Un responsable rejette la demande (motif obligatoire)",
    responses=_responses(401, 403, 404, 409, 422),
)
def reject_action(action_id: int, payload: ActionRejectIn, db: DbSession, reviewer: Reviewer) -> AgentActionOut:
    return action_out(agent_actions.review(db, action_id, reviewer=reviewer, approve=False, comment=payload.comment))


# ------------------------------------------------------------------ SA-67 : configuration des outils et des sources
_CONFIG_NOTE = ("Sans modification, tout est activé (comportement d'origine). Un outil est indisponible pour l'agent "
                "s'il est désactivé ou si l'une de ses sources l'est ; l'agent prévient alors le candidat. "
                "Les changements s'appliquent dès le message suivant, sans redémarrage.")


@router.get(
    "/configuration",
    response_model=AgentConfigurationOut,
    summary="Configuration de l'agent : outils et sources",
    description="Personnel (admin, direction, responsables). " + _CONFIG_NOTE,
    responses=_responses(401, 403),
)
def get_configuration(db: DbSession, _: ConfigViewer) -> AgentConfigurationOut:
    return AgentConfigurationOut(tools=agent_config.tool_views(db), sources=agent_config.source_views(db))


@router.get(
    "/configuration/outils",
    response_model=list[ToolConfigOut],
    summary="Outils métier prédéfinis et leur état",
    description="Identifiant, nom, description, catégorie, sources nécessaires, état choisi (`enabled`) et "
    "disponibilité réelle (`available`). " + _CONFIG_NOTE,
    responses=_responses(401, 403),
)
def list_tool_settings(db: DbSession, _: ConfigViewer) -> list[ToolConfigOut]:
    return [ToolConfigOut.model_validate(v) for v in agent_config.tool_views(db)]


@router.patch(
    "/configuration/outils/{tool_id}",
    response_model=ToolConfigOut,
    summary="Activer ou désactiver un outil de l'agent",
    description="Administrateur ou responsable d'établissement. Seuls les outils prédéfinis existent (404 sinon) ; "
    "les outils indispensables (`configurable = false`) ne peuvent pas être désactivés (409). "
    "Modification journalisée.",
    responses=_responses(401, 403, 404, 409, 422),
)
def update_tool_setting(tool_id: CapabilityId, payload: CapabilityUpdateIn, db: DbSession,
                        user: CatalogManager) -> ToolConfigOut:
    return ToolConfigOut.model_validate(agent_config.set_tool(db, tool_id, payload.enabled, user))


@router.get(
    "/configuration/sources",
    response_model=list[SourceConfigOut],
    summary="Sources de données de l'agent et leur état",
    description="Catalogue officiel, documents officiels (RAG), profil enregistré du candidat, mémoire de la "
    "conversation ; avec les outils qui en dépendent. " + _CONFIG_NOTE,
    responses=_responses(401, 403),
)
def list_source_settings(db: DbSession, _: ConfigViewer) -> list[SourceConfigOut]:
    return [SourceConfigOut.model_validate(v) for v in agent_config.source_views(db)]


@router.patch(
    "/configuration/sources/{source_id}",
    response_model=SourceConfigOut,
    summary="Autoriser ou désactiver une source de données de l'agent",
    description="Administrateur ou responsable d'établissement. Désactiver une source rend indisponibles tous les "
    "outils qui la consultent, y compris indirectement. Source inconnue : 404 ; source indispensable : 409. "
    "Modification journalisée.",
    responses=_responses(401, 403, 404, 409, 422),
)
def update_source_setting(source_id: CapabilityId, payload: CapabilityUpdateIn, db: DbSession,
                          user: CatalogManager) -> SourceConfigOut:
    return SourceConfigOut.model_validate(agent_config.set_source(db, source_id, payload.enabled, user))
