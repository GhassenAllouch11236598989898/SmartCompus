"""SA-62 — Outils d'orientation (agent Orientation).

Le classement vient de ``app.agents.orientation`` (règles lisibles sur les données officielles du catalogue).
Dès que le profil contient au moins deux informations utiles, les suggestions sont enregistrées dans
``recommendations`` avec ``review_status = pending`` : un responsable humain les relit. Une suggestion déjà en
attente pour la même conversation et la même formation est mise à jour au lieu d'être dupliquée.

``recommend_formations(include_fees=true)`` illustre l'appel **séquentiel** : il demande ensuite les frais des
formations recommandées (``follow_up``), appels revalidés comme tous les autres.

SA-66 : seules les formations **accessibles** (compatibles ou potentiellement compatibles) sont recommandées, en
priorité celles liées au domaine souhaité (mots-clés et recherche plein texte du catalogue, SA-65). Chaque
recommandation détaille les correspondances avec le profil, les conditions remplies, inconnues ou non remplies, les
prérequis et étapes de sélection et les débouchés officiels. Sans formation accessible, l'outil le dit et explique
pourquoi, sans rien enregistrer.
"""

from decimal import Decimal
from typing import Any

from pydantic import Field
from sqlalchemy import select

from app.agents.orientation import (
    PROFILE_FIELDS,
    ProgramMatch,
    evaluate_programs,
    matching_interests,
    published_programs,
    score_program,
)
from app.agents.programs import topic_words
from app.agents.state import AgentContext
from app.agents.tools.base import FollowUp, ToolArgs, ToolKind, ToolResult, tool
from app.agents.tools.information import FormationId
from app.agents.tools.profile import effective_profile, own_candidate
from app.core.errors import NotFoundError
from app.models import Recommendation
from app.models.applications import ReviewStatus
from app.services import formations as catalogue

AGENT = "orientation"
MODEL_NAME = "smartcampus-agent/regles-v1"
MIN_KNOWN_FIELDS = 2


class RecommendArgs(ToolArgs):
    limit: int = Field(default=3, ge=1, le=3)
    include_fees: bool = False


class ExplainArgs(ToolArgs):
    formation_id: FormationId


STATUS_LABELS = {"compatible": "compatible avec votre profil",
                 "potentiel": "potentiellement compatible (informations à confirmer)",
                 "incompatible": "non accessible en l'état"}
DISCLAIMER = ("Ces suggestions sont indicatives : elles ne garantissent pas l'admission, qui est décidée par "
              "l'établissement.")


def _fact(rank: int | None, m: ProgramMatch) -> str:
    """Explication complète d'une formation (SA-66), uniquement à partir du catalogue et du profil."""
    parts = [f"{f'{rank}. ' if rank else ''}{m.title} [{m.code}] ({m.institution}) — {STATUS_LABELS[m.status]}, "
             f"compatibilité {m.score}/100"]
    for label, items in (("pourquoi", m.matches), ("conditions remplies", m.satisfied),
                         ("à confirmer (information manquante)", m.unknown), ("conditions non remplies", m.unmet),
                         ("prérequis indiqués par l'établissement", m.to_check), ("étapes de sélection", m.steps),
                         ("débouchés (catalogue officiel)", m.outcomes)):
        if items:
            parts.append(f"{label} : {', '.join(items)}")
    other = [w for w in m.warnings if not w.startswith(("condition non remplie", "à vérifier"))]
    if other:
        parts.append("points d'attention : " + ", ".join(other))
    return " ; ".join(parts) + "."


def _why_not(m: ProgramMatch) -> str:
    return f"{m.title} [{m.code}] ({m.institution}) — conditions non remplies : {', '.join(m.unmet)}."


def _domain_ids(ctx: AgentContext, profile: dict[str, Any]) -> set[int]:
    """Formations publiées trouvées par la recherche plein texte du catalogue sur le domaine (service SA-65)."""
    domaine = profile.get("domaine")
    if not domaine or not topic_words(domaine):
        return set()
    items, _ = catalogue.list_formations(ctx.db, ctx.user, status=None, page=1, page_size=50, search=domaine[:100])
    return {f.id for f in items}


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


@tool("recommend_formations", "Compare le profil du candidat (diplôme, niveau, domaine, objectifs) aux conditions "
      "d'admission des formations publiées, recommande les formations accessibles (score 0-100 justifié, "
      "conditions remplies ou manquantes, débouchés) et enregistre les suggestions pour relecture par un "
      "responsable.", agent=AGENT,
      title="Recommandation de formations", sources=("catalogue",), kind=ToolKind.write, args=RecommendArgs)
def recommend_formations(ctx: AgentContext, args: RecommendArgs) -> ToolResult:
    profile = effective_profile(ctx)
    evaluated = evaluate_programs(ctx.db, profile, domain_ids=_domain_ids(ctx, profile))
    accessible = [m for m in evaluated if m.status != "incompatible"]
    if not accessible:  # SA-66 : aucune formation compatible -> on explique pourquoi, rien n'est enregistré
        return ToolResult(status="not_found",
                          facts=["Aucune formation publiée n'est accessible avec le profil indiqué.",
                                 *(_why_not(m) for m in evaluated[:3]), DISCLAIMER],
                          sources=[_source(m) for m in evaluated[:3]],
                          data={"formation_ids": [], "incompatible_ids": [m.program_id for m in evaluated]})
    wanted = profile.get("domaine") or ", ".join(profile.get("interets") or [])
    relevant = [m for m in accessible if m.domain_match]
    intro = []
    if wanted and not relevant:
        intro = [f"Aucune formation publiée accessible ne correspond directement au domaine souhaité ({wanted}) ; "
                 "formations accessibles avec votre profil :"]
    matches = (relevant if wanted and relevant else accessible)[:args.limit]
    known = sum(1 for f in PROFILE_FIELDS if profile.get(f))
    if known >= MIN_KNOWN_FIELDS:
        recommendations = _save(ctx, matches)
    else:  # profil trop incomplet : suggestions indicatives, non enregistrées
        recommendations = [{**m.as_dict(), "rank": r, "recommendation_id": None, "review_status": None}
                           for r, m in enumerate(matches, start=1)]
    facts = [*intro, *(_fact(r, m) for r, m in enumerate(matches, start=1)), DISCLAIMER]
    follow_up = [FollowUp(tool="get_tuition_fees", args={"formation_id": m.program_id})
                 for m in matches] if args.include_fees else []
    return ToolResult(facts=facts, sources=[_source(m) for m in matches], recommendations=recommendations,
                      follow_up=follow_up, data={"saved": known >= MIN_KNOWN_FIELDS, "known_fields": known,
                                                 "formation_ids": [m.program_id for m in matches]})


@tool("explain_recommendation", "Explique la compatibilité entre le profil du candidat et une formation publiée "
      "(points forts et points d'attention).", agent=AGENT,
      title="Explication d'une recommandation", sources=("catalogue",), args=ExplainArgs)
def explain_recommendation(ctx: AgentContext, args: ExplainArgs) -> ToolResult:
    programs = published_programs(ctx.db, [args.formation_id])
    if not programs:
        raise NotFoundError(f"Formation {args.formation_id} introuvable.")
    profile = effective_profile(ctx)
    match = score_program(programs[0], profile, domain_ids=_domain_ids(ctx, profile))
    return ToolResult(facts=[_fact(None, match), DISCLAIMER], sources=[_source(match)],
                      data={"score": match.score, "status": match.status})


@tool("analyze_candidate_interests", "Relie le domaine souhaité et les centres d'intérêt du candidat aux "
      "formations publiées.", agent=AGENT, title="Analyse des centres d'intérêt", sources=("catalogue",))
def analyze_candidate_interests(ctx: AgentContext, args: ToolArgs) -> ToolResult:
    del args
    profile = effective_profile(ctx)
    interests = list(dict.fromkeys([*([profile["domaine"]] if profile.get("domaine") else []),
                                    *(profile.get("interets") or [])]))
    if not interests:
        return ToolResult(status="not_found", data={"interests": []})
    programs = published_programs(ctx.db)
    links = {i: [p.title for p in programs if matching_interests(p, [i])] for i in interests}
    facts = [f"Intérêt « {i} » : " + (", ".join(t) if t else "aucune formation publiée directement liée") + "."
             for i, t in links.items()]
    return ToolResult(facts=facts, data={"interests": interests})


TOOLS = [analyze_candidate_interests, recommend_formations, explain_recommendation]
