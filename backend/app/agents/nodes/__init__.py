"""SA-61 / SA-62 — Agents spécialisés (nœuds du graphe).

Chaque agent possède un jeu d'outils (``AgentTool.agent``) : Information (catalogue + RAG), Profil, Orientation,
Action. Un nœud d'agent exécute, dans l'ordre, les étapes **consécutives** du plan qui lui reviennent via
``tool_calling.execute_call`` (liste blanche, validation Pydantic, trace), puis rend la main au Supervisor.

Appels séquentiels : un outil peut demander des appels suivants (``follow_up``). Ils sont insérés en tête du plan,
revalidés et comptés dans le budget ``AGENT_MAX_TOOL_CALLS`` ; au-delà, les étapes restantes sont abandonnées et
tracées (``limit_reached``).
"""

from collections.abc import Callable
from typing import Any

from langchain_core.runnables import RunnableConfig

from app.agents.state import AgentState, PlanStep, ctx_of
from app.agents.tool_calling import ToolCallRecord, execute_call
from app.agents.tools.base import ToolResult
from app.agents.tools.registry import REGISTRY, UnknownToolError
from app.core.config import get_settings

AgentNode = Callable[[AgentState, RunnableConfig], dict[str, Any]]


def _follow_ups(result: ToolResult, current_agent: str) -> list[PlanStep]:
    steps: list[PlanStep] = []
    for f in result.follow_up:
        try:
            agent = REGISTRY.get(f.tool).agent
        except UnknownToolError:
            agent = current_agent  # exécuté tout de suite par l'agent courant : refusé (unknown_tool) et tracé
        steps.append(PlanStep(tool=f.tool, agent=agent, args=f.args, origin="follow_up"))
    return steps


def merge_result(update: dict[str, Any], result: ToolResult) -> None:
    for key in ("facts", "sources", "notices", "recommendations", "actions"):
        update[key] += getattr(result, key)
    if result.options is not None:
        update["options"] = result.options
    if result.rag_answer:
        update["rag_answer"] = result.rag_answer
    if result.model:
        update["model"] = result.model
    if result.missing_fields is not None:
        update["missing_fields"] = result.missing_fields
    if result.next_question:
        update["next_question"] = result.next_question


def execute_steps(agent: str, state: AgentState, config: RunnableConfig) -> dict[str, Any]:
    """Exécute les étapes de tête du plan appartenant à ``agent`` ; renvoie la mise à jour de l'état."""
    ctx = ctx_of(config)
    budget = get_settings().agent_max_tool_calls
    plan = list(state.get("plan") or [])
    update: dict[str, Any] = {"facts": [], "sources": [], "tool_calls": [], "actions": [], "recommendations": [],
                              "notices": [], "trace": [agent]}
    while plan and plan[0]["agent"] == agent:
        current = plan.pop(0)
        if ctx.extras.get("tool_calls_executed", 0) >= budget:
            update["tool_calls"] += [ToolCallRecord(s["tool"], s["agent"], None, s.get("origin", "rules"),
                                                    "limit_reached").as_dict() for s in [current, *plan]]
            plan = []
            break
        record, result = execute_call(ctx, current["tool"], current["args"], origin=current.get("origin", "rules"))
        ctx.extras["tool_calls_executed"] = ctx.extras.get("tool_calls_executed", 0) + 1
        update["tool_calls"].append(record.as_dict())
        merge_result(update, result)
        plan = _follow_ups(result, agent) + plan
    update["plan"] = plan
    return update


def agent_node(agent: str) -> AgentNode:
    def node(state: AgentState, config: RunnableConfig) -> dict[str, Any]:
        return execute_steps(agent, state, config)

    node.__name__ = f"{agent}_agent"
    return node
