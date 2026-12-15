"""SA-62 — Interface commune des outils de l'agent.

Un outil (``AgentTool``) décrit une capacité **réelle** du backend :

* ``name`` / ``description`` : ce que le Supervisor (règles ou LLM) peut sélectionner ;
* ``args_model`` : arguments validés par Pydantic (types, bornes, aucun champ inconnu) **avant** l'exécution ;
* ``kind`` : ``read`` (lecture) ou ``write`` (crée une donnée : recommandation en attente, proposition d'action) ;
* ``agent`` : l'agent spécialisé qui l'exécute ;
* ``handler`` : fonction Python appelant les services existants ; elle reçoit le contexte (session, utilisateur,
  conversation) fourni par le backend, jamais par le LLM ;
* SA-67 : ``title`` (nom affiché), ``sources`` (sources de données **nécessaires** à l'outil, parmi ``SOURCES``) et
  ``configurable`` (un responsable peut le désactiver ; les outils indispensables au parcours ne le sont pas).

Le résultat est toujours un ``ToolResult`` structuré : c'est le backend, et non le LLM, qui dit si l'opération a
réussi (``status``).
"""

import enum
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.agents.state import AgentContext

ToolStatus = Literal["ok", "not_found", "unavailable", "needs_confirmation", "refused", "invalid_arguments",
                     "unknown_tool", "timeout", "error", "disabled"]


@dataclass(frozen=True)
class DataSource:
    """SA-67 — Source de données consultée par les outils de l'agent (liste fermée, définie dans le code)."""

    code: str
    name: str
    description: str
    configurable: bool = True


SOURCES: dict[str, DataSource] = {s.code: s for s in (
    DataSource("catalogue", "Catalogue officiel des formations",
               "Formations publiées, conditions d'admission, prérequis, frais, débouchés et établissements."),
    DataSource("documents_officiels", "Documents officiels (RAG)",
               "Brochures, FAQ et procédures publiées, indexées pour la recherche documentaire."),
    DataSource("profil_enregistre", "Profil enregistré du candidat",
               "Profil saisi par le candidat connecté (niveau, bac, moyenne, intérêts) ; sans lui, l'agent "
               "n'utilise que les informations données dans la conversation."),
    DataSource("memoire_conversation", "Mémoire de la conversation",
               "Profil et contexte de la conversation en cours : indispensable au parcours, non désactivable.",
               configurable=False),
)}


class ToolKind(str, enum.Enum):
    read = "read"
    write = "write"


class ToolArgs(BaseModel):
    """Base des arguments : aucun champ inconnu, valeurs immuables."""

    model_config = ConfigDict(extra="forbid", frozen=True)


class NoArgs(ToolArgs):
    pass


class FollowUp(BaseModel):
    """Appel d'outil suivant proposé par un outil (appel séquentiel), revalidé comme tout appel."""

    tool: str
    args: dict[str, Any] = Field(default_factory=dict)


class ToolResult(BaseModel):
    status: ToolStatus = "ok"
    facts: list[str] = Field(default_factory=list, description="Faits vérifiés transmis au LLM pour la réponse")
    sources: list[dict[str, Any]] = Field(default_factory=list)
    data: dict[str, Any] = Field(default_factory=dict, description="Résultat structuré (identifiants, montants...)")
    notices: list[str] = Field(default_factory=list, description="Messages du backend affichés tels quels")
    recommendations: list[dict[str, Any]] = Field(default_factory=list)
    actions: list[dict[str, Any]] = Field(default_factory=list)
    follow_up: list[FollowUp] = Field(default_factory=list)
    rag_answer: str | None = None
    options: list[str] | None = None
    model: str | None = None
    missing_fields: list[str] | None = None
    next_question: str | None = None


Handler = Callable[[AgentContext, Any], ToolResult]


@dataclass(frozen=True)
class AgentTool:
    name: str
    description: str
    agent: str
    kind: ToolKind
    args_model: type[ToolArgs]
    handler: Handler
    title: str = ""
    sources: tuple[str, ...] = ()
    configurable: bool = True

    def __post_init__(self) -> None:
        unknown = set(self.sources) - set(SOURCES)
        if unknown:
            raise ValueError(f"Source inconnue pour l'outil {self.name} : {sorted(unknown)}")

    def schema(self) -> dict[str, Any]:
        """Description publiée (prompt du planificateur et ``GET /agent/outils``)."""
        params = self.args_model.model_json_schema()
        return {"name": self.name, "description": self.description, "agent": self.agent, "kind": self.kind.value,
                "parameters": {"type": "object", "properties": params.get("properties", {}),
                               "required": params.get("required", [])}}


def tool(name: str, description: str, *, agent: str, kind: ToolKind = ToolKind.read,
         args: type[ToolArgs] = NoArgs, title: str = "", sources: tuple[str, ...] = (),
         configurable: bool = True) -> Callable[[Handler], AgentTool]:
    """Décorateur : transforme une fonction ``handler(ctx, args)`` en ``AgentTool``."""

    def wrap(handler: Handler) -> AgentTool:
        return AgentTool(name=name, description=description, agent=agent, kind=kind, args_model=args,
                         handler=handler, title=title or name, sources=sources, configurable=configurable)

    return wrap
