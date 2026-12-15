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

SA-67 : les étapes dont l'outil est indisponible (désactivé par un responsable, ou source désactivée) sont retirées du
plan, tracées (``disabled``) et le candidat est informé ; si le catalogue est désactivé, il n'est pas lu pour
reconnaître les formations citées.
"""

import re
from typing import Any

from langchain_core.runnables import RunnableConfig

from app.agents import capabilities, guard
from app.agents.intents import ACTION_INTENTS, Intent, IntentDecision, classify
from app.agents.messages import text as backend_text
from app.agents.orientation import profile_ready
from app.agents.profiling import answer_updates, is_declined
from app.agents.programs import resolve_programs, search_criteria
from app.agents.tools.profile import effective_profile
from app.agents.sanitize import find_injections
from app.agents.state import AgentState, PlanStep, ctx_of
from app.agents.tool_calling import ToolCallRecord, plan_with_llm
from app.agents.tools.registry import REGISTRY
from app.core.config import get_settings
from app.models import AuditLog
from app.models.applications import ActorType
from app.llm.language import detect_language
from app.llm.memory import extract_profile, is_revision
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
_INTERVIEW = re.compile(_W + r"(?:entretien|interview|مقابله)" + _E)


def step(tool: str, **args: Any) -> PlanStep:
    """Étape de plan pour un outil de la liste blanche (KeyError impossible : noms écrits dans le code)."""
    return PlanStep(tool=tool, agent=REGISTRY.get(tool).agent, args=args, origin="rules")


def _requested_info(message: str) -> list[str]:
    """SA-65 : informations à enchaîner après une recherche dans le catalogue (``search_formations.include``)."""
    text = normalize(message)
    return [info for info, wanted in (("admission_conditions", _CONDITIONS.search(text)),
                                      ("tuition_fees", _FEES.search(text))) if wanted]


def _search_step(message: str, include: list[str]) -> PlanStep:
    criteria = search_criteria(message)
    return step("search_formations", query=criteria.query, institution=criteria.institution,
                program_type=criteria.program_type, include=include)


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
               program_ids: list[int], profile_updates: dict[str, Any], profile_replace: list[str] | None = None,
               ready_to_recommend: bool = True, authenticated: bool = False
               ) -> tuple[list[PlanStep], str | None]:
    """Plan d'étapes pour l'intention principale puis les intentions secondaires.

    Renvoie ``(étapes, précision_demandée)`` : ``"program"`` quand une formation précise est nécessaire mais
    absente, ``"two_programs"`` pour une comparaison à moins de deux formations.

    SA-66 : ``profile_replace`` = listes du profil remplacées (le candidat change d'avis) ; sans niveau d'études ni
    domaine connus (``ready_to_recommend`` faux), l'orientation pose d'abord la question manquante.

    SA-76 : un candidat connecté voit son éligibilité avant la préparation d'une préinscription ; une demande de
    rendez-vous présente d'abord les créneaux disponibles ; « où en est mon dossier ? » lit son suivi.
    """
    steps: list[PlanStep] = []
    clarification: str | None = None
    if profile_updates:
        extra = {"replace": list(profile_replace)} if profile_replace else {}
        steps.append(step("update_candidate_profile", updates=profile_updates, **extra))
    single = program_ids[0] if len(program_ids) == 1 else None
    text = normalize(message)
    institution = m.group(1).upper() if (m := _INSTITUTIONS.search(text)) else None
    intents = list(dict.fromkeys([intent, *secondary]))
    wants_fees = bool(_FEES.search(text))
    topic = search_criteria(message).query

    for current in intents:
        if current == Intent.program_info:
            if program_ids:
                steps += _program_steps(message, program_ids)
            elif Intent.orientation in intents or Intent.program_search in intents:
                pass  # frais des formations recommandées / trouvées : appels suivants de ces outils
            elif topic:  # SA-65 : « frais du master en médecine » -> le catalogue dit si la formation existe
                steps.append(_search_step(message, _requested_info(message) or ["details"]))
            elif _requested_info(message) and Intent.document_question not in intents:
                # frais / conditions d'une formation non précisée : laquelle ? (le catalogue fait foi, pas le RAG)
                steps.append(step("list_formations", institution=institution))
                clarification = clarification or "program"
            else:
                steps.append(step("search_official_documents", question=message))
        elif current == Intent.program_search and Intent.orientation not in intents:
            # SA-65 : formations du catalogue selon les critères du candidat (l'orientation a son propre classement)
            steps.append(_search_step(message, _requested_info(message)))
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
            if single is None and not ready_to_recommend:
                continue  # SA-66 : profil incomplet -> la question ciblée de l'agent Profil, pas de classement
            steps.append(step("analyze_candidate_interests"))
            if single is not None:
                steps.append(step("explain_recommendation", formation_id=single))
            else:
                # appel séquentiel : « chnowa ynesbni w 9adech ? » -> recommandations PUIS leurs frais
                steps.append(step("recommend_formations", limit=3, include_fees=wants_fees))
        elif current == Intent.profile_update:
            steps.append(step("get_candidate_profile"))
        elif current == Intent.application_status:
            steps.append(step("get_application_status"))
        elif current == Intent.preinscription:
            if single is not None:
                if authenticated:
                    steps.append(step("check_preinscription_eligibility", formation_id=single))
                steps.append(step("prepare_preinscription", formation_id=single))
            else:
                steps.append(step("list_formations", institution=institution))
                clarification = clarification or "program"
        elif current == Intent.appointment:
            if single is not None or institution:
                purpose = "interview" if _INTERVIEW.search(text) else None
                steps.append(step("list_appointment_slots", formation_id=single, institution=institution,
                                  purpose=purpose))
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


def _profile_updates(ctx: Any, message: str) -> tuple[dict[str, Any], list[str]]:
    """SA-66 : informations de profil du message (phrases complètes + réponse à la question posée) et listes à
    remplacer quand le candidat change d'avis."""
    asked = ctx.extras.get("asked_field")
    updates = extract_profile(message)
    answered = answer_updates(asked, message)
    if asked and not answered and asked not in updates and is_declined(message):
        skipped = ctx.extras.setdefault("skipped_fields", [])
        if asked not in skipped:
            skipped.append(asked)  # « je ne sais pas » : la question n'est plus posée
    for key, value in answered.items():  # une phrase complète l'emporte sur l'interprétation de la réponse
        if isinstance(value, list):
            updates[key] = list(dict.fromkeys([*value, *(updates.get(key) or [])]))
        else:
            updates.setdefault(key, value)
    current = effective_profile(ctx)
    replace: list[str] = []
    new_domain = updates.get("domaine")
    if (new_domain and current.get("domaine") and normalize(new_domain) != normalize(current["domaine"])) \
            or ((new_domain or updates.get("interets")) and is_revision(message) and current.get("interets")):
        replace.append("interets")  # nouveau domaine : les anciens intérêts ne pèsent plus sur le classement
    institution = [p for p in updates.get("preferences") or [] if p.startswith("établissement : ")]
    previous = [p for p in current.get("preferences") or [] if p.startswith("établissement : ")]
    if institution and previous and previous != institution:
        replace.append("preferences")
        updates["preferences"] = [*(p for p in current.get("preferences") or [] if p not in previous),
                                  *updates["preferences"]]
    return updates, replace


def _continues_orientation(ctx: Any, message: str, decision: IntentDecision) -> bool:
    """SA-66 : pendant le parcours d'orientation, une réponse à la question posée ou une correction du profil
    (sans autre demande) relance le classement au lieu d'être un simple enregistrement."""
    in_flow = ctx.extras.get("asked_field") or ctx.extras.get("last_intent") == Intent.orientation.value
    if not in_flow or decision.intent in ACTION_INTENTS or decision.intent == Intent.orientation:
        return False
    asked = ctx.extras.get("asked_field")
    plain = "?" not in message and "؟" not in message
    if asked and plain and is_declined(message):
        return True  # « je ne sais pas » : on passe à la question suivante sans quitter le parcours
    answered = bool(answer_updates(asked, message))
    return decision.intent == Intent.profile_update or (answered and plain)


def _available_steps(ctx: Any, plan: list[PlanStep]) -> tuple[list[PlanStep], list[dict[str, Any]]]:
    """SA-67 : (étapes dont l'outil est disponible, étapes retirées tracées avec le statut ``disabled``)."""
    kept, removed = [], []
    for s in plan:
        tool = REGISTRY.get(s["tool"])
        if reason := capabilities.blocked(ctx, tool):
            removed.append(ToolCallRecord(tool.name, tool.agent, tool.kind.value, s.get("origin", "rules"),
                                          "disabled", error=reason).as_dict())
        else:
            kept.append(s)
    return kept, removed


def understand(state: AgentState, config: RunnableConfig) -> dict[str, Any]:
    ctx = ctx_of(config)
    message = state["message"]
    language = detect_language(message).language.value
    ctx.extras["language"] = language
    updates, replace = _profile_updates(ctx, message)
    catalogue_on = capabilities.source_enabled(ctx, "catalogue")  # SA-67 : source désactivée -> jamais lue

    def resolve(text_: str, **kwargs: Any) -> list[int]:
        return resolve_programs(ctx.db, ctx.user, text_, **kwargs) if catalogue_on else []

    program_ids = resolve(message)
    if updates.get("diplome"):  # SA-66 : « j'ai une licence en informatique » = diplôme, pas formation visée
        own = set(resolve(updates["diplome"]))
        program_ids = [p for p in program_ids if p not in own]
    asked = ctx.extras.get("asked_field")
    if asked in ("objectif", "domaine") and asked in answer_updates(asked, message):
        program_ids = []  # « devenir ingénieur en IA » répond à la question : un projet, pas une formation citée
    decision = classify(message, ctx.llm if get_settings().agent_intent_llm_fallback else None,
                        profile_updates=updates, program_count=len(program_ids))
    if _continues_orientation(ctx, message, decision):
        decision = IntentDecision(Intent.orientation, decision.confidence, decision.source)
    if decision.intent == Intent.orientation and program_ids:
        program_ids = resolve(message, require_type=True)
    # SA-65 : une formation précisée mais introuvable (« master en médecine ») n'est pas celle du tour précédent.
    topic = search_criteria(message).query
    if not program_ids and decision.intent in _NEEDS_PROGRAM and not topic:
        last = [int(i) for i in ctx.extras.get("last_program_ids", [])]
        if (decision.intent == Intent.comparison and len(last) >= 2) or len(last) == 1:
            program_ids = last  # « combien elle coûte ? » après avoir parlé de la licence
    known = effective_profile(ctx)
    for key in replace:
        known.pop(key, None)
    plan, clarification = build_plan(decision.intent, decision.secondary, message=message,
                                     program_ids=program_ids, profile_updates=updates, profile_replace=replace,
                                     ready_to_recommend=profile_ready({**known, **updates},
                                                                      ctx.extras.get("skipped_fields") or ()),
                                     authenticated=ctx.user is not None)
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
    plan, disabled = _available_steps(ctx, plan)
    rejected += disabled
    if any(r["tool"] == "list_formations" for r in disabled):
        clarification = None  # pas de liste de formations à proposer : seul l'avis d'indisponibilité est affiché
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
        # SA-67 : fonctionnalité nécessaire désactivée -> le candidat est prévenu (message du backend)
        "notices": ([backend_text("feature_disabled", language)]
                    if any(r["status"] == "disabled" for r in rejected) else []),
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
