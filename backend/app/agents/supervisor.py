"""SA-61 — Supervisor : comprend la demande, planifie les étapes et coordonne les agents spécialisés.

Deux nœuds du graphe :

* ``understand`` (une fois par tour) : langue, informations de profil présentes dans le message, formations citées
  (uniquement celles visibles par l'utilisateur), intention (règles puis LLM en repli) et **plan** d'étapes ;
* ``supervisor`` (après chaque agent) : choisit l'agent qui exécute la prochaine étape du plan ; plan terminé,
  erreur ou nombre maximal d'étapes atteint → nœud de réponse.

Le plan est construit par des **règles** à partir de l'intention : il est déterministe, explicable et testable.
Chaque étape nomme un outil de la liste blanche (``tools.registry``) et l'agent qui le possède. Si l'intention n'a
pas été reconnue par les règles, le LLM peut sélectionner les outils (SA-62, ``tool_calling.plan_with_llm``) :
ses propositions sont validées avant d'entrer dans le plan.
"""

import re
from typing import Any

from langchain_core.runnables import RunnableConfig

from app.agents import guard
from app.agents.intents import Intent, classify
from app.agents.programs import resolve_programs
from app.agents.sanitize import find_injections
from app.agents.state import AgentState, PlanStep, ctx_of
from app.agents.tool_calling import ToolCallRecord, plan_with_llm
from app.agents.tools.registry import REGISTRY
from app.core.config import get_settings
from app.models import AuditLog
from app.models.applications import ActorType
from app.llm.language import detect_language
from app.llm.memory import extract_profile
from app.llm.text import normalize

# Agents spécialisés (nœuds du graphe).
INFORMATION, PROFILE, ORIENTATION, ACTION = "information", "profile", "orientation", "action"
RESPOND, ERROR = "respond", "error"
AGENTS = (INFORMATION, PROFILE, ORIENTATION, ACTION)

# Intentions qui portent sur une formation précise : sans formation citée, on reprend celle du tour précédent.
_NEEDS_PROGRAM = {Intent.program_info, Intent.preinscription, Intent.appointment, Intent.quiz,
                  Intent.comparison}
_W, _E = r"(?<![\w])", r"(?![\w])"
_FEES = re.compile(_W + r"(?:frais|prix|cout\w*|tarifs?|combien|9adech|9adeh|qadech|flous\w*|scolarite|payer|"
                   r"قداش|فلوس|ثمن|بقداش)" + _E)
_CONDITIONS = re.compile(_W + r"(?:conditions?|admission|admis|moyenne|prerequis|chourout|nod5ol|nodkhol|"
                         r"accept\w*|شروط|ندخل|نتقبل)" + _E)
_INSTITUTIONS = re.compile(_W + r"(iit|isb)" + _E)


def step(tool: str, **args: Any) -> PlanStep:
    """Étape de plan pour un outil de la liste blanche (KeyError impossible : noms écrits dans le code)."""
    return PlanStep(tool=tool, agent=REGISTRY.get(tool).agent, args=args, origin="rules")


def _program_steps(message: str, program_ids: list[int]) -> list[PlanStep]:
    text = normalize(message)
    wants_fees, wants_conditions = bool(_FEES.search(text)), bool(_CONDITIONS.search(text))
    steps: list[PlanStep] = []
    for pid in program_ids[:3]:
        if wants_fees:
            steps.append(step("get_tuition_fees", formation_id=pid))
        if wants_conditions:
            steps.append(step("get_admission_conditions", formation_id=pid))
        if not (wants_fees or wants_conditions):
            steps.append(step("get_formation_details", formation_id=pid))
    return steps


def build_plan(intent: Intent, secondary: tuple[Intent, ...] | list[Intent], *, message: str,
               program_ids: list[int], profile_updates: dict[str, Any]) -> tuple[list[PlanStep], str | None]:
    """Plan d'étapes pour l'intention principale puis les intentions secondaires.

    Renvoie ``(étapes, précision_demandée)`` : ``"program"`` quand une formation précise est nécessaire mais
    absente, ``"two_programs"`` pour une comparaison à moins de deux formations.
    """
    steps: list[PlanStep] = []
    clarification: str | None = None
    if profile_updates:
        steps.append(step("update_candidate_profile", updates=profile_updates))
    single = program_ids[0] if len(program_ids) == 1 else None
    text = normalize(message)
    institution = m.group(1).upper() if (m := _INSTITUTIONS.search(text)) else None
    intents = list(dict.fromkeys([intent, *secondary]))
    wants_fees = bool(_FEES.search(text))

    for current in intents:
        if current == Intent.program_info:
            if program_ids:
                steps += _program_steps(message, program_ids)
            elif Intent.orientation not in intents:  # avec l'orientation : frais des formations recommandées
                steps.append(step("search_official_documents", question=message))
        elif current == Intent.comparison:
            if len(program_ids) >= 2:
                steps.append(step("compare_formations", formation_ids=program_ids[:4]))
            else:
                steps.append(step("list_formations", institution=institution))
                clarification = clarification or "two_programs"
        elif current == Intent.document_question:
            steps.append(step("search_official_documents", question=message, formation_id=single))
        elif current == Intent.orientation:
            steps.append(step("get_candidate_profile"))
            steps.append(step("analyze_candidate_interests"))
            if single is not None:
                steps.append(step("explain_recommendation", formation_id=single))
            else:
                # appel séquentiel : « chnowa ynesbni w 9adech ? » -> recommandations PUIS leurs frais
                steps.append(step("recommend_formations", limit=3, include_fees=wants_fees))
        elif current == Intent.profile_update:
            steps.append(step("get_candidate_profile"))
        elif current == Intent.preinscription:
            if single is not None:
                steps.append(step("prepare_preinscription", formation_id=single))
            else:
                steps.append(step("list_formations", institution=institution))
                clarification = clarification or "program"
        elif current == Intent.appointment:
            if single is not None or institution:
                steps.append(step("prepare_appointment", formation_id=single, institution=institution))
            else:
                steps.append(step("list_formations", institution=None))
                clarification = clarification or "program"
        elif current == Intent.quiz:
            steps.append(step("generate_candidate_quiz", formation_id=single))
    unique: dict[str, PlanStep] = {}
    for s in steps:  # une même opération avec les mêmes arguments n'est exécutée qu'une fois
        unique.setdefault(f"{s['tool']}:{sorted(s['args'].items(), key=str)}", s)
    return list(unique.values()), clarification


def understand(state: AgentState, config: RunnableConfig) -> dict[str, Any]:
    ctx = ctx_of(config)
    message = state["message"]
    language = detect_language(message).language.value
    ctx.extras["language"] = language
    updates = extract_profile(message)
    program_ids = resolve_programs(ctx.db, ctx.user, message)
    decision = classify(message, ctx.llm if get_settings().agent_intent_llm_fallback else None,
                        profile_updates=updates, program_count=len(program_ids))
    if decision.intent == Intent.orientation and program_ids:
        program_ids = resolve_programs(ctx.db, ctx.user, message, require_type=True)
    if not program_ids and decision.intent in _NEEDS_PROGRAM:
        last = [int(i) for i in ctx.extras.get("last_program_ids", [])]
        if (decision.intent == Intent.comparison and len(last) >= 2) or len(last) == 1:
            program_ids = last  # « combien elle coûte ? » après avoir parlé de la licence
    plan, clarification = build_plan(decision.intent, decision.secondary, message=message,
                                     program_ids=program_ids, profile_updates=updates)
    settings = get_settings()
    plan_source, rejected = "rules" if plan else "none", []
    flags = find_injections(message)
    if flags:  # SA-63 : jamais de sélection d'outils par le LLM sur un message suspect ; trace sans contenu
        ctx.db.add(AuditLog(actor_type=ActorType.ai_agent, actor_user_id=ctx.user.id if ctx.user else None,
                            action="agent.injection_suspected", entity_type="conversations",
                            entity_id=ctx.conversation.id, details={"categories": flags}))
    if decision.source != "rules" and settings.agent_llm_tool_selection and not flags:
        llm_plan, rejected = plan_with_llm(ctx, message, max_calls=settings.agent_max_tool_calls)
        if llm_plan:
            plan = [s for s in plan if s["tool"] == "update_candidate_profile"] + llm_plan
            plan_source, clarification = "llm", None
    plan, dropped = plan[:settings.agent_max_tool_calls], plan[settings.agent_max_tool_calls:]
    rejected += [ToolCallRecord(s["tool"], s["agent"], None, s.get("origin", "rules"), "limit_reached").as_dict()
                 for s in dropped]
    for record in rejected:
        guard.audit(ctx, record)
    return {
        "language": language,
        "profile_updates": updates,
        "program_ids": program_ids,
        "intent": decision.intent.value,
        "secondary_intents": [i.value for i in decision.secondary],
        "intent_source": decision.source,
        "intent_confidence": decision.confidence,
        "plan": plan,
        "plan_source": plan_source,
        "tool_calls": rejected,
        "security_flags": flags,
        "clarification": clarification,
        "steps": 0,
        "trace": ["understand"],
    }


def supervisor(state: AgentState, config: RunnableConfig) -> dict[str, Any]:
    del config
    steps = state.get("steps", 0) + 1
    return {"steps": steps, "route": next_route({**state, "steps": steps}), "trace": ["supervisor"]}


def next_route(state: AgentState) -> str:
    """Prochain nœud : erreur, agent de la prochaine étape, ou réponse (plan terminé / limite atteinte)."""
    if state.get("error"):
        return ERROR
    plan = state.get("plan") or []
    if not plan:
        return RESPOND
    if state.get("steps", 0) > get_settings().agent_max_steps:
        return RESPOND  # protection contre les boucles : on répond avec ce qui a déjà été obtenu
    agent = plan[0]["agent"]
    return agent if agent in AGENTS else ERROR


def route_from_supervisor(state: AgentState) -> str:
    return state["route"]
