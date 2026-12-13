"""SA-61 — Agents spécialisés (nœuds du graphe) et exécution de leurs étapes.

Chaque agent exécute les étapes **consécutives** du plan qui lui reviennent, puis rend la main au Supervisor.
Une étape produit un ``StepOutput`` : faits vérifiés (pour la réponse), sources, et éventuellement
recommandations, demandes d'action ou messages du backend. Les erreurs métier attendues (formation introuvable,
service indisponible, accès refusé) deviennent un statut d'étape ; seules les erreurs imprévues remontent au
nœud d'erreur du graphe.
"""

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from langchain_core.runnables import RunnableConfig

from app.agents.state import AgentContext, AgentState, ctx_of
from app.core.errors import AppError, ForbiddenError, NotFoundError, ServiceUnavailableError

logger = logging.getLogger("smartcampus.agent")


@dataclass
class StepOutput:
    status: str = "ok"  # ok | not_found | unavailable | needs_confirmation | refused | error
    facts: list[str] = field(default_factory=list)
    sources: list[dict[str, Any]] = field(default_factory=list)
    data: dict[str, Any] = field(default_factory=dict)
    notices: list[str] = field(default_factory=list)
    recommendations: list[dict[str, Any]] = field(default_factory=list)
    actions: list[dict[str, Any]] = field(default_factory=list)
    rag_answer: str | None = None
    options: list[str] | None = None
    model: str | None = None
    missing_fields: list[str] | None = None
    next_question: str | None = None


Handler = Callable[..., StepOutput]


def _status_of(exc: AppError) -> str:
    if isinstance(exc, ServiceUnavailableError):
        return "unavailable"
    if isinstance(exc, NotFoundError):
        return "not_found"
    if isinstance(exc, ForbiddenError):
        return "refused"
    return "error"


def run_handler(ctx: AgentContext, handlers: dict[str, Handler], tool: str, args: dict[str, Any]) -> StepOutput:
    handler = handlers.get(tool)
    if handler is None:
        return StepOutput(status="error", data={"reason": "unknown_operation"})
    try:
        return handler(ctx, **args)
    except AppError as exc:
        return StepOutput(status=_status_of(exc), data={"reason": exc.code})


def execute_steps(agent: str, state: AgentState, config: RunnableConfig,
                  handlers: dict[str, Handler]) -> dict[str, Any]:
    """Exécute les étapes de tête du plan appartenant à ``agent`` ; renvoie la mise à jour de l'état."""
    ctx = ctx_of(config)
    plan = list(state.get("plan") or [])
    update: dict[str, Any] = {"facts": [], "sources": [], "tool_calls": [], "actions": [], "recommendations": [],
                              "notices": [], "trace": [agent]}
    while plan and plan[0]["agent"] == agent:
        current = plan.pop(0)
        start = time.perf_counter()
        out = run_handler(ctx, handlers, current["tool"], current["args"])
        update["tool_calls"].append({"tool": current["tool"], "agent": agent, "status": out.status,
                                     "duration_ms": round((time.perf_counter() - start) * 1000, 1)})
        merge_output(update, out)
    update["plan"] = plan
    return update


def merge_output(update: dict[str, Any], out: StepOutput) -> None:
    for key in ("facts", "sources", "notices", "recommendations", "actions"):
        update[key] += getattr(out, key)
    if out.options is not None:
        update["options"] = out.options
    if out.rag_answer:
        update["rag_answer"] = out.rag_answer
    if out.model:
        update["model"] = out.model
    if out.missing_fields is not None:
        update["missing_fields"] = out.missing_fields
    if out.next_question:
        update["next_question"] = out.next_question
