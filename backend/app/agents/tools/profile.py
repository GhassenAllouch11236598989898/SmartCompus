"""SA-62 — Outils de profil (agent Profil).

Le profil vit dans la mémoire de **la conversation courante** (``conversations.memory``, SA-37). Pour un candidat
authentifié, son profil enregistré (``candidate_profiles``) complète les champs inconnus : uniquement le sien,
retrouvé à partir de son propre compte. Aucun outil ne prend d'identifiant de candidat en argument : il est
impossible de demander le profil d'un autre candidat.
"""

from typing import Annotated, Any, Literal

from pydantic import Field
from sqlalchemy import select

from app.agents import capabilities
from app.agents.messages import next_question
from app.agents.orientation import missing_fields
from app.agents.state import AgentContext
from app.agents.tools.base import ToolArgs, ToolKind, ToolResult, tool
from app.llm.memory import PROFILE_LABELS, extract_profile
from app.models import Candidate, CandidateProfile
from app.models.identity import RoleCode

AGENT = "profile"
ShortText = Annotated[str, Field(min_length=1, max_length=80)]
EDUCATION_LEVELS = {"lycee": "terminale", "bac": "bachelier", "bac_plus_1": "bac+1", "bac_plus_2": "bac+2",
                    "bac_plus_3": "bac+3", "bac_plus_4": "bac+4", "bac_plus_5": "bac+5"}


class ProfileUpdates(ToolArgs):
    """Champs du profil modifiables (mêmes clés que la mémoire SA-37), longueurs bornées."""

    diplome: ShortText | None = None   # SA-66 : diplôme obtenu ou en cours
    niveau: ShortText | None = None
    domaine: ShortText | None = None   # SA-66 : domaine de spécialisation souhaité
    section_bac: ShortText | None = None
    moyenne: Annotated[str, Field(pattern=r"^\d{1,2}(?:[.,]\d{1,2})?$")] | None = None
    objectif: ShortText | None = None
    interets: list[ShortText] = Field(default_factory=list, max_length=10)
    preferences: list[ShortText] = Field(default_factory=list, max_length=10)
    contraintes: list[ShortText] = Field(default_factory=list, max_length=10)
    formations_evoquees: list[ShortText] = Field(default_factory=list, max_length=10)


class UpdateArgs(ToolArgs):
    updates: ProfileUpdates
    # SA-66 : le candidat change d'avis -> ces listes sont remplacées au lieu d'être complétées
    replace: list[Literal["interets", "preferences", "contraintes"]] = Field(default_factory=list, max_length=3)


class ExtractArgs(ToolArgs):
    message: str = Field(min_length=1, max_length=2000)


def own_candidate(ctx: AgentContext) -> Candidate | None:
    """Le dossier candidat de l'utilisateur authentifié (lui-même uniquement), ou None."""
    if ctx.user is None or RoleCode.candidate not in ctx.user.role_codes:
        return None
    return ctx.db.scalars(select(Candidate).where(Candidate.user_id == ctx.user.id)).one_or_none()


def stored_profile(ctx: AgentContext) -> dict[str, Any]:
    if not capabilities.source_enabled(ctx, "profil_enregistre"):
        return {}  # SA-67 : source désactivée -> seules les informations de la conversation sont utilisées
    candidate = own_candidate(ctx)
    if candidate is None:
        return {}
    p = ctx.db.scalars(select(CandidateProfile).where(CandidateProfile.candidate_id == candidate.id)).one_or_none()
    if p is None:
        return {}
    found: dict[str, Any] = {}
    if p.education_level:
        found["niveau"] = EDUCATION_LEVELS.get(p.education_level.value, p.education_level.value)
    if p.current_program:  # SA-66 : diplôme en cours (réorientation)
        found["diplome"] = p.current_program
    elif p.education_level and p.education_level.value == "bac":
        found["diplome"] = f"baccalauréat{f' {p.bac_section.lower()}' if p.bac_section else ''}"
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


@tool("extract_candidate_profile", "Extrait d'un message les informations de profil (niveau, section du bac, "
      "moyenne, intérêts, préférences, contraintes) sans les enregistrer.", agent=AGENT,
      title="Extraction du profil", sources=(), args=ExtractArgs)
def extract_candidate_profile(ctx: AgentContext, args: ExtractArgs) -> ToolResult:
    del ctx
    return ToolResult(data={"profile": extract_profile(args.message)})


@tool("update_candidate_profile", "Enregistre des informations de profil dans la mémoire de la conversation "
      "courante.", agent=AGENT,
      title="Mise à jour du profil", sources=("memoire_conversation",), configurable=False, kind=ToolKind.write,
      args=UpdateArgs)
def update_candidate_profile(ctx: AgentContext, args: UpdateArgs) -> ToolResult:
    accepted = args.updates.model_dump(exclude_defaults=True)
    for key in args.replace:  # SA-66 : préférences modifiées -> recommandations actualisées
        ctx.memory.profile.pop(key, None)
    ctx.memory.merge(accepted)
    return ToolResult(data={"updated_fields": sorted(accepted), "replaced": sorted(args.replace)})


@tool("get_candidate_profile", "Profil connu du candidat (conversation courante et, s'il est connecté, son profil "
      "enregistré), informations manquantes et prochaine question à poser.", agent=AGENT,
      title="Consultation du profil", sources=("memoire_conversation",), configurable=False)
def get_candidate_profile(ctx: AgentContext, args: ToolArgs) -> ToolResult:
    del args
    profile = effective_profile(ctx)
    missing = missing_fields(profile, ctx.extras.get("skipped_fields") or ())  # SA-66 : jamais redemandé
    fact = profile_fact(profile)
    return ToolResult(facts=[fact] if fact else [], missing_fields=missing,
                      next_question=next_question(missing[0], ctx.extras.get("language")) if missing else None,
                      data={"known_fields": sorted(profile), "missing_fields": missing})


TOOLS = [extract_candidate_profile, update_candidate_profile, get_candidate_profile]
