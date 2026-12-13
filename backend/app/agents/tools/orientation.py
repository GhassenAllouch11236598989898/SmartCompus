"""SA-62 — Outils d'orientation (agent Orientation).

Le classement vient de ``app.agents.orientation`` (règles lisibles sur les données officielles du catalogue).
Dès que le profil contient au moins deux informations utiles, les suggestions sont enregistrées dans
``recommendations`` avec ``review_status = pending`` : un responsable humain les relit. Une suggestion déjà en
attente pour la même conversation et la même formation est mise à jour au lieu d'être dupliquée.

``recommend_formations(include_fees=true)`` illustre l'appel **séquentiel** : il demande ensuite les frais des
formations recommandées (``follow_up``), appels revalidés comme tous les autres.
"""

from decimal import Decimal
from typing import Any

from pydantic import Field
from sqlalchemy import select

from app.agents.orientation import (
    PROFILE_FIELDS,
    ProgramMatch,
    matching_interests,
    published_programs,
    rank_programs,
    score_program,
)
from app.agents.state import AgentContext
from app.agents.tools.base import FollowUp, ToolArgs, ToolKind, ToolResult, tool
from app.agents.tools.information import FormationId
from app.agents.tools.profile import effective_profile, own_candidate
from app.core.errors import NotFoundError
from app.models import Recommendation
from app.models.applications import ReviewStatus

AGENT = "orientation"
MODEL_NAME = "smartcampus-agent/regles-v1"
MIN_KNOWN_FIELDS = 2


class RecommendArgs(ToolArgs):
    limit: int = Field(default=3, ge=1, le=3)
    include_fees: bool = False


class ExplainArgs(ToolArgs):
    formation_id: FormationId


def _fact(rank: int | None, m: ProgramMatch) -> str:
    fact = f"{f'{rank}. ' if rank else ''}{m.title} ({m.institution}) — compatibilité {m.score}/100"
    if m.reasons:
        fact += " ; points forts : " + ", ".join(m.reasons)
    if m.warnings:
        fact += " ; points d'attention : " + ", ".join(m.warnings)
    return fact + "."


def _source(m: ProgramMatch) -> dict[str, Any]:
    return {"kind": "catalogue", "formation_id": m.program_id, "code": m.code, "title": m.title}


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


@tool("recommend_formations", "Classe les formations publiées selon le profil du candidat (score 0-100 justifié) "
      "et enregistre les suggestions pour relecture par un responsable.", agent=AGENT, kind=ToolKind.write,
      args=RecommendArgs)
def recommend_formations(ctx: AgentContext, args: RecommendArgs) -> ToolResult:
    profile = effective_profile(ctx)
    matches = rank_programs(ctx.db, ctx.user, profile, limit=args.limit)
    if not matches:
        return ToolResult(status="not_found", facts=["Aucune formation publiée ne correspond au profil indiqué."])
    known = sum(1 for f in PROFILE_FIELDS if profile.get(f))
    if known >= MIN_KNOWN_FIELDS:
        recommendations = _save(ctx, matches)
    else:  # profil trop incomplet : suggestions indicatives, non enregistrées
        recommendations = [{**m.as_dict(), "rank": r, "recommendation_id": None, "review_status": None}
                           for r, m in enumerate(matches, start=1)]
    facts = [_fact(r, m) for r, m in enumerate(matches, start=1)]
    facts.append("Ces suggestions sont indicatives : la décision d'admission appartient à l'établissement.")
    follow_up = [FollowUp(tool="get_tuition_fees", args={"formation_id": m.program_id})
                 for m in matches] if args.include_fees else []
    return ToolResult(facts=facts, sources=[_source(m) for m in matches], recommendations=recommendations,
                      follow_up=follow_up, data={"saved": known >= MIN_KNOWN_FIELDS, "known_fields": known,
                                                 "formation_ids": [m.program_id for m in matches]})


@tool("explain_recommendation", "Explique la compatibilité entre le profil du candidat et une formation publiée "
      "(points forts et points d'attention).", agent=AGENT, args=ExplainArgs)
def explain_recommendation(ctx: AgentContext, args: ExplainArgs) -> ToolResult:
    programs = published_programs(ctx.db, [args.formation_id])
    if not programs:
        raise NotFoundError(f"Formation {args.formation_id} introuvable.")
    match = score_program(programs[0], effective_profile(ctx))
    return ToolResult(facts=[_fact(None, match)], sources=[_source(match)], data={"score": match.score})


@tool("analyze_candidate_interests", "Relie les centres d'intérêt du candidat aux formations publiées.",
      agent=AGENT)
def analyze_candidate_interests(ctx: AgentContext, args: ToolArgs) -> ToolResult:
    del args
    interests = effective_profile(ctx).get("interets") or []
    if not interests:
        return ToolResult(status="not_found", data={"interests": []})
    programs = published_programs(ctx.db)
    links = {i: [p.title for p in programs if matching_interests(p, [i])] for i in interests}
    facts = [f"Intérêt « {i} » : " + (", ".join(t) if t else "aucune formation publiée directement liée") + "."
             for i, t in links.items()]
    return ToolResult(facts=facts, data={"interests": interests})


TOOLS = [analyze_candidate_interests, recommend_formations, explain_recommendation]
