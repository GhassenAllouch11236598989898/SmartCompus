"""SA-67 — Outils et sources autorisés pour l'agent (configuration choisie par un responsable).

La configuration est lue en base (``agent_capability_settings``) **une fois par tour**, au premier besoin, puis
gardée dans le contexte du tour : une modification s'applique au message suivant, sans redémarrage, et un même tour
reste cohérent.

Un outil est **indisponible** si :

* il est configurable et désactivé (``tool_disabled``) ;
* ou l'une des sources dont il a besoin (``AgentTool.sources``) est désactivée (``source_disabled``).

Elle est appliquée à trois niveaux :

1. sélection : les règles du Supervisor et le planificateur LLM ne retiennent que les outils disponibles ;
2. exécution : ``tool_calling.execute_call`` revérifie chaque appel, y compris les appels successifs ;
3. accès indirects : le Supervisor ne lit pas le catalogue pour reconnaître les formations si cette source est
   désactivée, et le profil enregistré du candidat n'est pas lu si ``profil_enregistre`` l'est.

Les mécanismes de sécurité (liste blanche, validation des arguments, autorisation, budget, audit) et la validation
humaine des démarches (SA-63) ne sont pas des outils : la configuration ne peut pas les désactiver. Les outils et
sources marqués ``configurable=False`` (mémoire de la conversation) ne peuvent pas non plus l'être.
"""

from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.agents.state import AgentContext
from app.agents.tools.base import SOURCES, AgentTool
from app.models import AgentCapabilitySetting
from app.models.agent import AgentCapabilityScope

CONTEXT_KEY = "capabilities"
CATEGORIES = {"information": "Information", "profile": "Profil", "orientation": "Orientation",
              "action": "Démarches"}


@dataclass(frozen=True)
class CapabilityState:
    disabled_tools: frozenset[str] = field(default_factory=frozenset)
    disabled_sources: frozenset[str] = field(default_factory=frozenset)

    def source_enabled(self, code: str) -> bool:
        return code not in self.disabled_sources

    def blocked(self, tool: AgentTool) -> str | None:
        """Motif d'indisponibilité de l'outil (``tool_disabled`` / ``source_disabled``), ou None."""
        if tool.configurable and tool.name in self.disabled_tools:
            return "tool_disabled"
        if any(s in self.disabled_sources for s in tool.sources):
            return "source_disabled"
        return None


def load_settings(db: Session) -> list[AgentCapabilitySetting]:
    return list(db.scalars(select(AgentCapabilitySetting)))


def load_state(db: Session) -> CapabilityState:
    """État courant ; une ligne visant un élément non configurable (ou retiré du code) est ignorée."""
    from app.agents.tools.registry import REGISTRY  # import tardif : le registre importe les outils

    tools, sources = set(), set()
    for s in load_settings(db):
        if s.enabled:
            continue
        if s.scope == AgentCapabilityScope.tool and s.code in REGISTRY and REGISTRY.get(s.code).configurable:
            tools.add(s.code)
        elif s.scope == AgentCapabilityScope.source and s.code in SOURCES and SOURCES[s.code].configurable:
            sources.add(s.code)
    return CapabilityState(frozenset(tools), frozenset(sources))


def state_of(ctx: AgentContext) -> CapabilityState:
    state = ctx.extras.get(CONTEXT_KEY)
    if not isinstance(state, CapabilityState):
        state = ctx.extras[CONTEXT_KEY] = load_state(ctx.db)
    return state


def source_enabled(ctx: AgentContext, code: str) -> bool:
    return state_of(ctx).source_enabled(code)


def blocked(ctx: AgentContext, tool: AgentTool) -> str | None:
    return state_of(ctx).blocked(tool)
