"""SA-61 — État partagé du graphe et contexte d'exécution.

``AgentState`` ne contient que des données sérialisables (texte, nombres, listes, dictionnaires) : il est lisible
dans la trace et testable. Les dépendances (session SQL, LLM, embeddings, utilisateur, mémoire) passent par
``AgentContext``, transmis à chaque nœud dans ``config["configurable"]["ctx"]`` : elles ne sont jamais copiées
dans l'état ni exposées au LLM.

Les listes produites par plusieurs agents (faits, sources, appels d'outils...) sont **cumulées** par LangGraph
(réducteur ``operator.add``) : chaque nœud ne renvoie que ses nouveaux éléments.
"""

import operator
from dataclasses import dataclass, field
from typing import Annotated, Any, NotRequired, TypedDict

from langchain_core.runnables import RunnableConfig
from sqlalchemy.orm import Session

from app.llm.client import LLMClient
from app.llm.memory import ConversationMemory
from app.models import Conversation, User
from app.rag.embeddings import EmbeddingClient


@dataclass
class AgentContext:
    db: Session
    llm: LLMClient
    embedder: EmbeddingClient
    conversation: Conversation
    memory: ConversationMemory
    user: User | None = None  # compte authentifié (JWT) ; None = visiteur
    extras: dict[str, Any] = field(default_factory=dict)  # objets non sérialisables produits pendant le tour


class PlanStep(TypedDict):
    tool: str                 # nom de l'outil (liste blanche du registre, SA-62)
    agent: str                # agent spécialisé qui l'exécute
    args: dict[str, Any]
    origin: NotRequired[str]  # "rules" | "llm" | "follow_up"


class AgentState(TypedDict, total=False):
    # --- entrée
    message: str
    language: str
    authenticated: bool
    # --- compréhension (Supervisor)
    profile_updates: dict[str, Any]       # informations de profil trouvées dans le message
    intent: str
    secondary_intents: list[str]
    intent_source: str                    # "rules" | "llm" | "default"
    intent_confidence: float
    program_ids: list[int]                # formations visibles reconnues dans le message (ou la mémoire)
    plan: list[PlanStep]                  # étapes restant à exécuter (remplacé à chaque passage)
    plan_source: str                      # "rules" | "llm" | "none"
    route: str                            # dernier nœud choisi par le Supervisor
    steps: int                            # passages par le Supervisor (protection contre les boucles)
    security_flags: list[str]             # SA-63 : catégories d'injection détectées dans le message
    # --- résultats des agents (cumulés)
    facts: Annotated[list[str], operator.add]
    sources: Annotated[list[dict[str, Any]], operator.add]
    tool_calls: Annotated[list[dict[str, Any]], operator.add]
    actions: Annotated[list[dict[str, Any]], operator.add]
    recommendations: Annotated[list[dict[str, Any]], operator.add]
    notices: Annotated[list[str], operator.add]   # messages produits par le backend (jamais par le LLM)
    rag_answer: str | None                # réponse déjà rédigée à partir des documents (avec citations)
    clarification: str | None             # question de précision (demande ambiguë)
    options: list[str]                    # formations proposées avec la question de précision
    missing_fields: list[str]
    next_question: str | None
    # --- sortie
    answer: str
    answer_source: str                    # "llm" | "template" | "rag" | "error"
    model: str | None
    error: str | None
    trace: Annotated[list[str], operator.add]  # nœuds parcourus


def ctx_of(config: RunnableConfig) -> AgentContext:
    return config["configurable"]["ctx"]
