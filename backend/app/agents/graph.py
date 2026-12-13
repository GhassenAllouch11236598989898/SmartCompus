"""SA-61 — Graphe d'orchestration LangGraph (Supervisor + agents spécialisés).

    START → understand → supervisor ─┬→ information ─┐
                             ▲        ├→ profile     ─┤
                             │        ├→ orientation ─┤ (retour au supervisor après chaque agent)
                             └────────┼→ action      ─┘
                                      ├→ respond → END
                                      └→ error   → END

* ``StateGraph`` sur ``AgentState`` (TypedDict) ; les listes de résultats sont cumulées par réducteur.
* Transitions conditionnelles : le Supervisor choisit l'agent de la prochaine étape du plan.
* Erreurs : toute exception imprévue d'un nœud est interceptée (journalisée sans contenu), la transaction est
  annulée et le Supervisor oriente vers le nœud ``error`` (réponse générique).
* Boucles : ``AGENT_MAX_STEPS`` passages par le Supervisor, et ``recursion_limit`` de LangGraph en dernier rempart.
* Mémoire : le profil et le contexte sont persistés dans ``conversations.memory`` par ``service.run_agent`` ; la
  validation humaine des actions est durable (en base), voir docs/agentic_architecture.md.
"""

import logging
from collections.abc import Callable
from functools import lru_cache
from typing import Any

from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph

from app.agents.nodes.action import action_agent
from app.agents.nodes.information import information_agent
from app.agents.nodes.orientation import orientation_agent
from app.agents.nodes.profile import profile_agent
from app.agents.nodes.respond import error_node, respond
from app.agents.state import AgentState, ctx_of
from app.agents.supervisor import (
    ACTION,
    AGENTS,
    ERROR,
    INFORMATION,
    ORIENTATION,
    PROFILE,
    RESPOND,
    route_from_supervisor,
    supervisor,
    understand,
)
from app.core.config import get_settings

logger = logging.getLogger("smartcampus.agent")

Node = Callable[[AgentState, RunnableConfig], dict[str, Any]]

AGENT_NODES: dict[str, Node] = {
    INFORMATION: information_agent,
    PROFILE: profile_agent,
    ORIENTATION: orientation_agent,
    ACTION: action_agent,
}


def guarded(name: str, node: Node) -> Node:
    """Intercepte les erreurs imprévues : aucun détail technique ne sort du graphe."""

    def run(state: AgentState, config: RunnableConfig) -> dict[str, Any]:
        try:
            return node(state, config)
        except Exception as exc:  # noqa: BLE001 - frontière du graphe : on journalise le type, jamais le contenu
            logger.exception("Agent : erreur dans le nœud %s (%s)", name, type(exc).__name__)
            ctx_of(config).db.rollback()
            return {"error": "internal_error", "plan": [], "trace": [f"{name}:error"]}

    return run


def build_graph() -> Any:
    graph = StateGraph(AgentState)
    graph.add_node("understand", guarded("understand", understand))
    graph.add_node("supervisor", supervisor)
    for name, node in AGENT_NODES.items():
        graph.add_node(name, guarded(name, node))
    graph.add_node(RESPOND, guarded(RESPOND, respond))
    graph.add_node(ERROR, error_node)

    graph.add_edge(START, "understand")
    graph.add_edge("understand", "supervisor")
    graph.add_conditional_edges("supervisor", route_from_supervisor, {n: n for n in (*AGENTS, RESPOND, ERROR)})
    for name in AGENTS:
        graph.add_edge(name, "supervisor")
    graph.add_conditional_edges(RESPOND, lambda s: ERROR if s.get("error") else END, {ERROR: ERROR, END: END})
    graph.add_edge(ERROR, END)
    return graph.compile()


@lru_cache
def agent_graph() -> Any:
    return build_graph()


def recursion_limit() -> int:
    # understand + (supervisor + agent) par étape + supervisor + respond/error, avec une marge.
    return 2 * get_settings().agent_max_steps + 6


def mermaid() -> str:
    """Diagramme Mermaid généré à partir du graphe compilé (documentation)."""
    return agent_graph().get_graph().draw_mermaid()
