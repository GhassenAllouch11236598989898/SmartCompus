"""SA-62 — Registre des outils : **liste blanche** fermée.

Seuls les outils enregistrés ici peuvent être planifiés ou exécutés ; un nom inconnu est refusé (``unknown_tool``)
et tracé. Le registre ne contient aucun outil d'exécution de SQL, de code Python ou de commande système : le LLM ne
peut sélectionner que des opérations métier écrites et testées dans le backend.
"""

from collections.abc import Iterable
from typing import Any

from app.agents.tools import admission, information, orientation, process, profile
from app.agents.tools.base import AgentTool


class UnknownToolError(LookupError):
    pass


class ToolRegistry:
    def __init__(self, tools: Iterable[AgentTool]):
        self._tools: dict[str, AgentTool] = {}
        for t in tools:
            if t.name in self._tools:
                raise ValueError(f"Outil en double : {t.name}")
            self._tools[t.name] = t

    def get(self, name: str) -> AgentTool:
        try:
            return self._tools[name]
        except (KeyError, TypeError):
            raise UnknownToolError(name) from None

    def __contains__(self, name: object) -> bool:
        return name in self._tools

    @property
    def names(self) -> list[str]:
        return list(self._tools)

    @property
    def tools(self) -> list[AgentTool]:
        return list(self._tools.values())

    def for_agent(self, agent: str) -> list[AgentTool]:
        return [t for t in self._tools.values() if t.agent == agent]

    def describe(self) -> list[dict[str, Any]]:
        return [t.schema() for t in self._tools.values()]


REGISTRY = ToolRegistry([*information.TOOLS, *profile.TOOLS, *orientation.TOOLS, *process.TOOLS,
                         *admission.TOOLS])
