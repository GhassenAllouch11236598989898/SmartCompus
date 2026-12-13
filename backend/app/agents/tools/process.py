"""SA-62 — Outils de processus (agent Action / Admission) : préparer, jamais exécuter.

* ``prepare_preinscription`` / ``prepare_appointment`` vérifient les règles métier (formation publiée et visible,
  campagne d'admission ouverte) puis **proposent** une demande. Rien n'est inscrit ni planifié : la demande exige
  la confirmation du candidat authentifié puis la validation d'un responsable (SA-63).
* ``generate_candidate_quiz`` : aucun générateur de QCM n'existe dans le backend ; l'outil le dit explicitement
  (``status = unavailable``) au lieu de simuler un QCM.
"""

from datetime import UTC, datetime
from typing import Any, Literal, Self

from pydantic import model_validator
from sqlalchemy import select

from app.agents.messages import text
from app.agents.state import AgentContext
from app.agents.tools.base import ToolArgs, ToolKind, ToolResult, tool
from app.agents.tools.information import FormationId, InstitutionCode
from app.core.errors import NotFoundError
from app.models import AdmissionCampaign, Institution, Program
from app.models.catalog import CampaignStatus, ProgramStatus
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


def open_campaign(ctx: AgentContext, institution_id: int) -> AdmissionCampaign | None:
    now = datetime.now(UTC)
    return ctx.db.scalars(select(AdmissionCampaign).where(
        AdmissionCampaign.institution_id == institution_id, AdmissionCampaign.status == CampaignStatus.open,
        AdmissionCampaign.opens_at <= now, AdmissionCampaign.closes_at >= now,
    ).order_by(AdmissionCampaign.closes_at)).first()


def published_program(ctx: AgentContext, formation_id: int) -> Program:
    program = get_visible_program(ctx.db, ctx.user, formation_id)
    if program.status != ProgramStatus.published:
        raise NotFoundError(f"Formation {formation_id} introuvable.")  # aucune démarche sur un brouillon
    return program


def propose(ctx: AgentContext, action_type: str, *, institution: Institution, program: Program | None,
            payload: dict[str, Any]) -> dict[str, Any]:
    """Proposition de démarche ; la persistance et la validation humaine sont ajoutées en SA-63."""
    del ctx
    return {"action_id": None, "type": action_type, "status": "proposed", "institution": institution.code,
            "formation_id": program.id if program else None, "formation": program.title if program else None,
            "payload": payload, "requires": ["candidate_confirmation", "staff_validation"]}


@tool("prepare_preinscription", "Prépare une demande de préinscription à une formation publiée (campagne ouverte). "
      "La demande reste en attente de la confirmation du candidat et de la validation d'un responsable.",
      agent=AGENT, kind=ToolKind.write, args=PreinscriptionArgs)
def prepare_preinscription(ctx: AgentContext, args: PreinscriptionArgs) -> ToolResult:
    program = published_program(ctx, args.formation_id)
    language = ctx.extras.get("language")
    if open_campaign(ctx, program.institution_id) is None:
        return ToolResult(status="refused", notices=[text("campaign_closed", language)])
    action = propose(ctx, "preinscription", institution=program.institution, program=program, payload={})
    return ToolResult(status="needs_confirmation", actions=[action], data={"action": action},
                      notices=[text("action_pending_preinscription", language, program=program.title)])


@tool("prepare_appointment", "Prépare une demande de rendez-vous d'orientation ou d'entretien avec un établissement. "
      "La date est fixée par un responsable après confirmation du candidat.", agent=AGENT, kind=ToolKind.write,
      args=AppointmentArgs)
def prepare_appointment(ctx: AgentContext, args: AppointmentArgs) -> ToolResult:
    program = published_program(ctx, args.formation_id) if args.formation_id else None
    if program is not None:
        institution = program.institution
    else:
        institution = ctx.db.scalars(select(Institution).where(Institution.code == args.institution)).one_or_none()
        if institution is None:
            raise NotFoundError("Établissement introuvable.")
    language = ctx.extras.get("language")
    if open_campaign(ctx, institution.id) is None:
        return ToolResult(status="refused", notices=[text("campaign_closed", language)])
    payload = {"preferred_mode": args.preferred_mode} if args.preferred_mode else {}
    action = propose(ctx, "appointment", institution=institution, program=program, payload=payload)
    target = program.title if program else institution.code
    return ToolResult(status="needs_confirmation", actions=[action], data={"action": action},
                      notices=[text("action_pending_appointment", language, target=target)])


@tool("generate_candidate_quiz", "QCM de positionnement : non disponible dans le backend (aucun générateur), "
      "l'établissement l'envoie après la préinscription.", agent=AGENT, args=QuizArgs)
def generate_candidate_quiz(ctx: AgentContext, args: QuizArgs) -> ToolResult:
    del args
    return ToolResult(status="unavailable", notices=[text("quiz_unavailable", ctx.extras.get("language"))],
                      data={"reason": "no_quiz_generator"})


TOOLS = [prepare_preinscription, prepare_appointment, generate_candidate_quiz]
