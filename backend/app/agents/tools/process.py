"""SA-62 — Outils de processus (agent Action / Admission) : préparer, jamais exécuter.

* ``prepare_preinscription`` / ``prepare_appointment`` vérifient les règles métier (formation publiée et visible,
  campagne d'admission ouverte) puis **proposent** une demande (SA-63 : enregistrée dans ``agent_action_requests``
  avec le statut ``proposed``, via ``services.agent_actions.propose``, seul point d'entrée accessible à l'agent).
  Rien n'est inscrit ni planifié : la demande exige la confirmation du candidat authentifié puis la validation d'un
  responsable ; seul le backend l'exécute ensuite. SA-76 : ``prepare_appointment`` accepte un ``slot_id`` (créneau
  disponible) ; à la validation, le backend réserve ce créneau s'il est toujours libre.
* ``generate_candidate_quiz`` (SA-79) : l'agent ne fait pas passer l'entretien lui-même. Il oriente le candidat vers
  l'entretien en ligne (banque de questions validée, plan figé, rapport revu par un responsable) : formations pour
  lesquelles il est ouvert, ou rappel qu'une préinscription soumise est requise ; visiteur : invitation à se connecter.
"""

from typing import Any, Literal, Self

from pydantic import Field, model_validator
from sqlalchemy import select

from app.agents.messages import text
from app.agents.state import AgentContext
from app.agents.tools.base import FollowUp, ToolArgs, ToolKind, ToolResult, tool
from app.agents.tools.information import FormationId, InstitutionCode
from app.core.errors import ConflictError, NotFoundError
from app.models import AppointmentSlot, Institution, Program
from app.models.agent import AgentActionType
from app.models.catalog import ProgramStatus
from app.models.identity import RoleCode
from app.services import agent_actions
from app.services import appointments as appointment_service
from app.services import interviews as interview_service
from app.services.formations import get_visible_program

AGENT = "action"


class PreinscriptionArgs(ToolArgs):
    formation_id: FormationId


class AppointmentArgs(ToolArgs):
    formation_id: FormationId | None = None
    institution: InstitutionCode | None = None
    preferred_mode: Literal["on_site", "online", "phone"] | None = None
    # SA-76 : créneau choisi parmi ceux de ``list_appointment_slots``
    slot_id: int | None = Field(default=None, ge=1, le=2_147_483_647)

    @model_validator(mode="after")
    def _target(self) -> Self:
        if self.formation_id is None and self.institution is None and self.slot_id is None:
            raise ValueError("formation_id, institution ou slot_id est requis")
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
    language = ctx.extras.get("language")
    slot: AppointmentSlot | None = None
    if args.slot_id is not None:  # SA-76 : le créneau doit être réellement disponible
        slot = next((s for s in appointment_service.available_slots(ctx.db, limit=500) if s.id == args.slot_id), None)
        if slot is None:
            return ToolResult(status="refused", notices=[text("slot_unavailable", language)],
                              follow_up=[FollowUp(tool="list_appointment_slots",
                                                  args={"institution": args.institution} if args.institution else {})])
    program = published_program(ctx, args.formation_id) if args.formation_id else None
    if slot is not None:
        if slot.program_id is not None:
            program = slot.program
        elif program is not None and program.institution_id != slot.institution_id:
            program = None
    if program is not None and args.institution and program.institution.code != args.institution:
        program = None  # établissement nommé explicitement : la formation en mémoire ne s'y rapporte pas
    if slot is not None:
        institution = slot.institution
    elif program is not None:
        institution = program.institution
    else:
        institution = ctx.db.scalars(select(Institution).where(Institution.code == args.institution)).one_or_none()
        if institution is None:
            raise NotFoundError("Établissement introuvable.")
    if agent_actions.open_campaign(ctx.db, institution.id) is None:
        return ToolResult(status="refused", notices=[text("campaign_closed", language)])
    payload = {"preferred_mode": args.preferred_mode} if args.preferred_mode else {}
    if slot is not None:
        payload["slot_id"] = slot.id
    action = propose(ctx, AgentActionType.appointment, institution=institution, program=program, payload=payload)
    target = program.title if program else institution.code
    if slot is not None:
        notice = text("action_pending_appointment_slot", language, target=target, slot=str(slot.id),
                      ref=str(action["action_id"]))
    else:
        notice = text("action_pending_appointment", language, target=target, ref=str(action["action_id"]))
    return ToolResult(status="needs_confirmation", actions=[action], data={"action": action}, notices=[notice])


@tool("generate_candidate_quiz", "Entretien en ligne / QCM de positionnement : indique au candidat connecté les "
      "formations pour lesquelles il peut passer l'entretien (préinscription soumise requise).", agent=AGENT,
      title="Entretien en ligne", sources=("profil_enregistre",), args=QuizArgs)
def generate_candidate_quiz(ctx: AgentContext, args: QuizArgs) -> ToolResult:
    language = ctx.extras.get("language")
    if ctx.user is None or RoleCode.candidate not in ctx.user.role_codes:
        return ToolResult(status="refused", notices=[text("login_required_status", language)])
    try:
        eligible = interview_service.eligible_programs(ctx.db, ctx.user)
    except ConflictError:
        eligible = []
    if args.formation_id is not None:
        eligible = [e for e in eligible if e.formation_id == args.formation_id]
    if not eligible:
        return ToolResult(status="not_found", notices=[text("quiz_unavailable", language)],
                          data={"reason": "preinscription_required"})
    facts = [f"Entretien en ligne ouvert pour « {e.formation} » ({e.institution_code})"
             + (f" : entretien en cours n° {e.in_progress_session_id}." if e.in_progress_session_id else
                f" : {e.completed_sessions} entretien(s) déjà terminé(s).") for e in eligible]
    return ToolResult(status="ok", facts=facts, data={"programs": [e.model_dump() for e in eligible]},
                      notices=[text("interview_available", language,
                                    programs=", ".join(e.formation for e in eligible))])


TOOLS = [prepare_preinscription, prepare_appointment, generate_candidate_quiz]
