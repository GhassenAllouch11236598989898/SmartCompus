"""SA-61 — Agent Orientation : analyse le profil, compare les formations publiées et justifie ses suggestions.

Le classement vient de ``app.agents.orientation`` (règles lisibles sur les données officielles). Dès que le profil
contient au moins deux informations utiles, les suggestions sont enregistrées dans ``recommendations`` avec le
statut ``pending`` : un responsable humain les relit (aucune décision automatique). Une suggestion déjà en attente
pour la même conversation et la même formation est mise à jour au lieu d'être dupliquée.
"""

from decimal import Decimal
from typing import Any

from langchain_core.runnables import RunnableConfig
from sqlalchemy import select

from app.agents.nodes import Handler, StepOutput, execute_steps
from app.agents.nodes.profile import effective_profile, own_candidate
from app.agents.orientation import (
    PROFILE_FIELDS,
    ProgramMatch,
    matching_interests,
    published_programs,
    rank_programs,
    score_program,
)
from app.agents.state import AgentContext, AgentState
from app.core.errors import NotFoundError
from app.models import Recommendation
from app.models.applications import ReviewStatus

MODEL_NAME = "smartcampus-agent/regles-v1"
MIN_KNOWN_FIELDS = 2


def _fact(rank: int | None, m: ProgramMatch) -> str:
    head = f"{rank}. " if rank else ""
    fact = f"{head}{m.title} ({m.institution}) — compatibilité {m.score}/100"
    if m.reasons:
        fact += " ; points forts : " + ", ".join(m.reasons)
    if m.warnings:
        fact += " ; points d'attention : " + ", ".join(m.warnings)
    return fact + "."


def _save(ctx: AgentContext, matches: list[ProgramMatch]) -> list[dict[str, Any]]:
    candidate = own_candidate(ctx)
    saved = []
    for rank, m in enumerate(matches, start=1):
        rec = ctx.db.scalars(select(Recommendation).where(
            Recommendation.conversation_id == ctx.conversation.id, Recommendation.program_id == m.program_id,
            Recommendation.review_status == ReviewStatus.pending)).first()
        if rec is None:
            rec = Recommendation(conversation_id=ctx.conversation.id, program_id=m.program_id,
                                 review_status=ReviewStatus.pending)
            ctx.db.add(rec)
        rec.candidate_id = candidate.id if candidate else rec.candidate_id
        rec.rank = rank
        rec.compatibility_score = Decimal(m.score)
        rec.justification = "; ".join([*m.reasons, *(f"attention : {w}" for w in m.warnings)]) or "profil partiel"
        rec.model_name = MODEL_NAME
        ctx.db.flush()
        saved.append({**m.as_dict(), "rank": rank, "recommendation_id": rec.id, "review_status": "pending"})
    return saved


def recommend_formations(ctx: AgentContext, limit: int = 3) -> StepOutput:
    profile = effective_profile(ctx)
    matches = rank_programs(ctx.db, ctx.user, profile, limit=limit)
    if not matches:
        return StepOutput(status="not_found", facts=["Aucune formation publiée ne correspond au profil indiqué."])
    known = sum(1 for f in PROFILE_FIELDS if profile.get(f))
    if known >= MIN_KNOWN_FIELDS:
        recommendations = _save(ctx, matches)
    else:  # profil trop incomplet : suggestions indicatives, non enregistrées
        recommendations = [{**m.as_dict(), "rank": r, "recommendation_id": None, "review_status": None}
                           for r, m in enumerate(matches, start=1)]
    facts = [_fact(r, m) for r, m in enumerate(matches, start=1)]
    facts.append("Ces suggestions sont indicatives : la décision d'admission appartient à l'établissement.")
    sources = [{"kind": "catalogue", "formation_id": m.program_id, "code": m.code, "title": m.title}
               for m in matches]
    return StepOutput(facts=facts, sources=sources, recommendations=recommendations,
                      data={"saved": known >= MIN_KNOWN_FIELDS, "known_fields": known})


def explain_recommendation(ctx: AgentContext, formation_id: int) -> StepOutput:
    programs = published_programs(ctx.db, [formation_id])
    if not programs:
        raise NotFoundError(f"Formation {formation_id} introuvable.")
    match = score_program(programs[0], effective_profile(ctx))
    return StepOutput(facts=[_fact(None, match)],
                      sources=[{"kind": "catalogue", "formation_id": match.program_id, "code": match.code,
                                "title": match.title}],
                      data={"score": match.score})


def analyze_candidate_interests(ctx: AgentContext) -> StepOutput:
    interests = effective_profile(ctx).get("interets") or []
    if not interests:
        return StepOutput(status="not_found", data={"interests": []})
    programs = published_programs(ctx.db)
    links = {i: [p.title for p in programs if matching_interests(p, [i])] for i in interests}
    facts = [f"Intérêt « {i} » : " + (", ".join(t) if t else "aucune formation publiée directement liée") + "."
             for i, t in links.items()]
    return StepOutput(facts=facts, data={"interests": interests})


HANDLERS: dict[str, Handler] = {
    "analyze_candidate_interests": analyze_candidate_interests,
    "recommend_formations": recommend_formations,
    "explain_recommendation": explain_recommendation,
}


def orientation_agent(state: AgentState, config: RunnableConfig) -> dict[str, Any]:
    return execute_steps("orientation", state, config, HANDLERS)
