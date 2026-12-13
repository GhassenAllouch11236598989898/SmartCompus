"""SA-61 — Agent Action / Admission : prépare les démarches, ne les exécute jamais.

* Préinscription et rendez-vous : l'agent vérifie les règles métier (formation publiée et visible, campagne
  d'admission ouverte) puis **propose** une demande. Elle exige une confirmation explicite du candidat authentifié
  puis la validation d'un responsable avant toute exécution par le backend.
* QCM : aucun générateur n'existe dans le backend ; l'agent le dit explicitement au lieu de simuler un QCM.
"""

from datetime import UTC, datetime
from typing import Any

from langchain_core.runnables import RunnableConfig
from sqlalchemy import select

from app.agents.messages import text
from app.agents.nodes import Handler, StepOutput, execute_steps
from app.agents.state import AgentContext, AgentState
from app.core.errors import NotFoundError
from app.models import AdmissionCampaign, Institution, Program
from app.models.catalog import CampaignStatus, ProgramStatus
from app.services.formations import get_visible_program


def open_campaign(ctx: AgentContext, institution_id: int) -> AdmissionCampaign | None:
    now = datetime.now(UTC)
    return ctx.db.scalars(select(AdmissionCampaign).where(
        AdmissionCampaign.institution_id == institution_id, AdmissionCampaign.status == CampaignStatus.open,
        AdmissionCampaign.opens_at <= now, AdmissionCampaign.closes_at >= now,
    ).order_by(AdmissionCampaign.closes_at)).first()


def published_program(ctx: AgentContext, formation_id: int) -> Program:
    program = get_visible_program(ctx.db, ctx.user, formation_id)
    if program.status != ProgramStatus.published:
        raise NotFoundError(f"Formation {formation_id} introuvable.")  # pas de démarche sur un brouillon
    return program


def _language(ctx: AgentContext) -> str | None:
    return ctx.extras.get("language")


def propose(ctx: AgentContext, action_type: str, *, institution: Institution, program: Program | None,
            payload: dict[str, Any]) -> dict[str, Any]:
    """Proposition de démarche (non persistée à ce stade ; voir SA-63 pour la validation humaine)."""
    return {"action_id": None, "type": action_type, "status": "proposed", "institution": institution.code,
            "formation_id": program.id if program else None, "formation": program.title if program else None,
            "payload": payload, "requires": ["candidate_confirmation", "staff_validation"]}


def prepare_preinscription(ctx: AgentContext, formation_id: int) -> StepOutput:
    program = published_program(ctx, formation_id)
    if open_campaign(ctx, program.institution_id) is None:
        return StepOutput(status="refused", notices=[text("campaign_closed", _language(ctx))])
    action = propose(ctx, "preinscription", institution=program.institution, program=program, payload={})
    return StepOutput(status="needs_confirmation", actions=[action],
                      notices=[text("action_pending_preinscription", _language(ctx), program=program.title)])


def prepare_appointment(ctx: AgentContext, formation_id: int | None = None,
                        institution: str | None = None) -> StepOutput:
    program = published_program(ctx, formation_id) if formation_id else None
    if program is not None:
        inst = program.institution
    else:
        inst = ctx.db.scalars(select(Institution).where(Institution.code == (institution or ""))).one_or_none()
        if inst is None:
            raise NotFoundError("Établissement introuvable.")
    if open_campaign(ctx, inst.id) is None:
        return StepOutput(status="refused", notices=[text("campaign_closed", _language(ctx))])
    action = propose(ctx, "appointment", institution=inst, program=program, payload={})
    target = program.title if program else inst.code
    return StepOutput(status="needs_confirmation", actions=[action],
                      notices=[text("action_pending_appointment", _language(ctx), target=target)])


def generate_candidate_quiz(ctx: AgentContext, formation_id: int | None = None) -> StepOutput:
    del formation_id
    return StepOutput(status="unavailable", notices=[text("quiz_unavailable", _language(ctx))],
                      data={"reason": "no_quiz_generator"})


HANDLERS: dict[str, Handler] = {
    "prepare_preinscription": prepare_preinscription,
    "prepare_appointment": prepare_appointment,
    "generate_candidate_quiz": generate_candidate_quiz,
}


def action_agent(state: AgentState, config: RunnableConfig) -> dict[str, Any]:
    return execute_steps("action", state, config, HANDLERS)
