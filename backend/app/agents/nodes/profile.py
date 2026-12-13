"""SA-61 — Agent Profil : extrait, structure et complète le profil du candidat.

Le profil vit dans la mémoire de **la conversation courante** (``conversations.memory``, SA-37). Si l'utilisateur
est un candidat authentifié, son profil enregistré (``candidate_profiles``) complète les champs encore inconnus :
uniquement le sien, retrouvé à partir de son propre compte — jamais celui d'un autre candidat.
L'agent signale les informations manquantes et propose la prochaine question à poser.
"""

from typing import Any

from langchain_core.runnables import RunnableConfig
from sqlalchemy import select

from app.agents.messages import next_question
from app.agents.nodes import Handler, StepOutput, execute_steps
from app.agents.orientation import missing_fields
from app.agents.state import AgentContext, AgentState
from app.llm.memory import LIST_FIELDS, PROFILE_LABELS, SCALAR_FIELDS, extract_profile
from app.models import Candidate, CandidateProfile, User
from app.models.identity import RoleCode

ALLOWED_FIELDS = frozenset((*LIST_FIELDS, *SCALAR_FIELDS))
EDUCATION_LEVELS = {"lycee": "terminale", "bac": "bachelier", "bac_plus_1": "bac+1", "bac_plus_2": "bac+2",
                    "bac_plus_3": "bac+3", "bac_plus_4": "bac+4", "bac_plus_5": "bac+5"}


def own_candidate(ctx: AgentContext) -> Candidate | None:
    """Le dossier candidat de l'utilisateur authentifié (lui-même uniquement), ou None."""
    user: User | None = ctx.user
    if user is None or RoleCode.candidate not in user.role_codes:
        return None
    return ctx.db.scalars(select(Candidate).where(Candidate.user_id == user.id)).one_or_none()


def stored_profile(ctx: AgentContext) -> dict[str, Any]:
    candidate = own_candidate(ctx)
    if candidate is None:
        return {}
    p = ctx.db.scalars(select(CandidateProfile).where(CandidateProfile.candidate_id == candidate.id)).one_or_none()
    if p is None:
        return {}
    found: dict[str, Any] = {}
    if p.education_level:
        found["niveau"] = EDUCATION_LEVELS.get(p.education_level.value, p.education_level.value)
    if p.bac_section:
        found["section_bac"] = p.bac_section.lower()
    if p.bac_average is not None:
        found["moyenne"] = f"{p.bac_average:g}"
    if p.interests:
        found["interets"] = list(p.interests)
    if p.goals:
        found["objectif"] = p.goals
    return found


def effective_profile(ctx: AgentContext) -> dict[str, Any]:
    """Profil de la conversation, complété par le profil enregistré du candidat authentifié."""
    profile = dict(stored_profile(ctx))
    profile.update({k: v for k, v in ctx.memory.profile.items() if v})
    return profile


def profile_fact(profile: dict[str, Any]) -> str | None:
    known = [f"{PROFILE_LABELS[k]} : {', '.join(v) if isinstance(v, list) else v}"
             for k, v in profile.items() if k in PROFILE_LABELS and v]
    return "Profil connu du candidat — " + " ; ".join(known) + "." if known else None


def extract_candidate_profile(ctx: AgentContext, message: str) -> StepOutput:
    del ctx
    return StepOutput(data={"profile": extract_profile(message)})


def update_candidate_profile(ctx: AgentContext, updates: dict[str, Any]) -> StepOutput:
    accepted = {k: v for k, v in updates.items() if k in ALLOWED_FIELDS and v not in (None, "", [])}
    ctx.memory.merge(accepted)
    return StepOutput(data={"updated_fields": sorted(accepted)})


def get_candidate_profile(ctx: AgentContext) -> StepOutput:
    profile = effective_profile(ctx)
    missing = missing_fields(profile)
    language = ctx.extras.get("language")
    fact = profile_fact(profile)
    return StepOutput(facts=[fact] if fact else [], missing_fields=missing,
                      next_question=next_question(missing[0], language) if missing else None,
                      data={"known_fields": sorted(profile), "missing_fields": missing})


HANDLERS: dict[str, Handler] = {
    "extract_candidate_profile": extract_candidate_profile,
    "update_candidate_profile": update_candidate_profile,
    "get_candidate_profile": get_candidate_profile,
}


def profile_agent(state: AgentState, config: RunnableConfig) -> dict[str, Any]:
    return execute_steps("profile", state, config, HANDLERS)
