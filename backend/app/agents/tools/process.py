"""SA-62 — Outils de processus (agent Action / Admission) : préparer, jamais exécuter.

* ``prepare_preinscription`` / ``prepare_appointment`` vérifient les règles métier (formation publiée et visible,
  campagne d'admission ouverte) puis **proposent** une demande (SA-63 : enregistrée dans ``agent_action_requests``
  avec le statut ``proposed``, via ``services.agent_actions.propose``, seul point d'entrée accessible à l'agent).
  Rien n'est inscrit ni planifié : la demande exige la confirmation du candidat authentifié puis la validation d'un
  responsable ; seul le backend l'exécute ensuite.
* ``generate_candidate_quiz`` : aucun générateur de QCM n'existe dans le backend ; l'outil le dit explicitement
  (``status = unavailable``) au lieu de simuler un QCM.
"""

from typing import Any, Literal, Self

from pydantic import model_validator
from sqlalchemy import select

from app.agents.messages import text
from app.agents.state import AgentContext
from app.agents.tools.base import ToolArgs, ToolKind, ToolResult, tool
from app.agents.tools.information import FormationId, InstitutionCode
from app.core.errors import NotFoundError
from app.models import Institution, Program
from app.models.agent import AgentActionType
from app.models.catalog import ProgramStatus
from app.services import agent_actions
from app.services.formations import get_visible_program

AGENT = "action"


class PreinscriptionArgs(ToolArgs):
    formation_id: FormationId


class AppointmentArgs(ToolArgs):
    formation_id: FormationId | None = None
    institution: InstitutionCode | None = None
    preferred_mode: Literal["on_site", "online", "phone"] | None = None

    @model_validator(mode="after")
    def _target(self) -> Self:
        if self.formation_id is None and self.institution is None:
            raise ValueError("formation_id ou institution est requis")
        return self


class QuizArgs(ToolArgs):
    formation_id: FormationId | None = None


def published_program(ctx: AgentContext, formation_id: int) -> Program:
    program = get_visible_program(ctx.db, ctx.user, formation_id)
    if program.status != ProgramStatus.published:
        raise NotFoundError(f"Formation {formation_id} introuvable.")  # aucune démarche sur un brouillon
    return program


def propose(ctx: AgentContext, action_type: AgentActionType, *, institution: Institution, program: Program | None,
            payload: dict[str, Any]) -> dict[str, Any]:
    """Enregistre la demande ``proposed`` (ou retrouve celle déjà ouverte) et la décrit pour la réponse."""
    request = agent_actions.propose(ctx.db, conversation=ctx.conversation, user=ctx.user, action_type=action_type,
                                    institution=institution, program=program, payload=payload)
    requires = (["candidate_confirmation", "staff_validation"] if request.status.value == "proposed"
                else ["staff_validation"])
    return {"action_id": request.id, "type": action_type.value, "status": request.status.value,
            "institution": institution.code, "formation_id": program.id if program else None,
            "formation": program.title if program else None, "payload": payload, "requires": requires,
            "expires_at": request.expires_at.isoformat()}


@tool("prepare_preinscription", "Prépare une demande de préinscription à une formation publiée (campagne ouverte). "
      "La demande reste en attente de la confirmation du candidat et de la validation d'un responsable.",
      agent=AGENT, title="Préparation d'une préinscription", sources=("catalogue",), kind=ToolKind.write,
      args=PreinscriptionArgs)
def prepare_preinscription(ctx: AgentContext, args: PreinscriptionArgs) -> ToolResult:
    program = published_program(ctx, args.formation_id)
    language = ctx.extras.get("language")
    if agent_actions.open_campaign(ctx.db, program.institution_id) is None:
        return ToolResult(status="refused", notices=[text("campaign_closed", language)])
    action = propose(ctx, AgentActionType.preinscription, institution=program.institution, program=program,
                     payload={})
    return ToolResult(status="needs_confirmation", actions=[action], data={"action": action},
                      notices=[text("action_pending_preinscription", language, program=program.title,
                                    ref=str(action["action_id"]))])


@tool("prepare_appointment", "Prépare une demande de rendez-vous d'orientation ou d'entretien avec un établissement. "
      "La date est fixée par un responsable après confirmation du candidat.", agent=AGENT,
      title="Préparation d'un rendez-vous", sources=("catalogue",), kind=ToolKind.write,
      args=AppointmentArgs)
def prepare_appointment(ctx: AgentContext, args: AppointmentArgs) -> ToolResult:
    program = published_program(ctx, args.formation_id) if args.formation_id else None
    if program is not None and args.institution and program.institution.code != args.institution:
        program = None  # établissement nommé explicitement : la formation en mémoire ne s'y rapporte pas
    if program is not None:
        institution = program.institution
    else:
        institution = ctx.db.scalars(select(Institution).where(Institution.code == args.institution)).one_or_none()
        if institution is None:
            raise NotFoundError("Établissement introuvable.")
    language = ctx.extras.get("language")
    if agent_actions.open_campaign(ctx.db, institution.id) is None:
        return ToolResult(status="refused", notices=[text("campaign_closed", language)])
    payload = {"preferred_mode": args.preferred_mode} if args.preferred_mode else {}
    action = propose(ctx, AgentActionType.appointment, institution=institution, program=program, payload=payload)
    target = program.title if program else institution.code
    return ToolResult(status="needs_confirmation", actions=[action], data={"action": action},
                      notices=[text("action_pending_appointment", language, target=target,
                                    ref=str(action["action_id"]))])


@tool("generate_candidate_quiz", "QCM de positionnement : non disponible dans le backend (aucun générateur), "
      "l'établissement l'envoie après la préinscription.", agent=AGENT,
      title="QCM de positionnement", sources=(), args=QuizArgs)
def generate_candidate_quiz(ctx: AgentContext, args: QuizArgs) -> ToolResult:
    del args
    return ToolResult(status="unavailable", notices=[text("quiz_unavailable", ctx.extras.get("language"))],
                      data={"reason": "no_quiz_generator"})


TOOLS = [prepare_preinscription, prepare_appointment, generate_candidate_quiz]
