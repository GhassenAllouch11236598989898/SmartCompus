"""SA-61 — Composition de la réponse finale et nœud d'erreur.

Ordre de la réponse :

1. question de précision si la demande est ambiguë (liste des formations visibles) ;
2. reformulation par le LLM des faits vérifiés — ou, si le LLM est indisponible, liste de ces faits ;
3. réponse fondée sur les documents officiels (avec ses citations), si l'agent Information l'a produite ;
4. messages du backend (état des demandes d'action, service indisponible, information non trouvée) ;
5. prochaine question de l'agent Profil (orientation / profil incomplet).

Le LLM ne voit jamais l'état des actions et ne peut donc pas annoncer qu'une démarche a réussi.
"""

import logging
from typing import Any

from langchain_core.runnables import RunnableConfig

from app.agents.intents import Intent
from app.agents.messages import text
from app.agents.prompts import AGENT_ANSWER_SYSTEM, AGENT_ANSWER_USER
from app.agents.sanitize import as_data
from app.agents.state import AgentContext, AgentState, ctx_of
from app.llm.client import ChatMessage, LLMError
from app.llm.language import language_label
from app.models.applications import MessageLanguage

logger = logging.getLogger("smartcampus.agent")

ASK_NEXT = {Intent.orientation.value, Intent.profile_update.value}


def _language(state: AgentState) -> MessageLanguage:
    try:
        return MessageLanguage(state.get("language") or "fr")
    except ValueError:
        return MessageLanguage.fr


def facts_block(facts: list[str]) -> str:
    return "\n".join(f"- {f}" for f in facts)


def compose_with_llm(ctx: AgentContext, message: str, facts: list[str],
                     language: MessageLanguage) -> tuple[str, str] | None:
    """(réponse, modèle) rédigée par le LLM à partir des faits ; None si le LLM est indisponible."""
    prompt = [ChatMessage("system", AGENT_ANSWER_SYSTEM.format(language=language_label(language))),
              ChatMessage("user", AGENT_ANSWER_USER.format(message=as_data(message), facts=as_data(facts_block(facts))))]
    try:
        response = ctx.llm.chat(prompt, temperature=0.2)
    except LLMError:
        logger.warning("Conversation %s : LLM indisponible, réponse construite à partir des faits",
                       ctx.conversation.id)
        return None
    content = response.content.strip()
    return (content, response.model) if content else None


def respond(state: AgentState, config: RunnableConfig) -> dict[str, Any]:
    ctx = ctx_of(config)
    language = _language(state)
    intent = state.get("intent")
    facts = list(state.get("facts") or [])
    notices = list(state.get("notices") or [])
    rag_answer = state.get("rag_answer")
    model = state.get("model")
    if state.get("plan"):  # limite d'étapes atteinte avant la fin du plan
        notices.append(text("step_limit", language))

    options = state.get("options") or []
    if not (facts or notices or rag_answer or state.get("clarification") or options):
        if intent == Intent.greeting.value:
            return {"answer": text("greeting", language), "answer_source": "template", "trace": ["respond"]}
        if intent == Intent.out_of_scope.value:
            return {"answer": text("out_of_scope", language), "answer_source": "template", "trace": ["respond"]}

    parts: list[str] = []
    source = "template"
    if clarification := state.get("clarification"):
        key = "clarify_two_programs" if clarification == "two_programs" else "clarify_program"
        parts.append("\n".join([text(key, language), *(f"- {o}" for o in options)]))
    elif options:  # SA-65 : liste du catalogue demandée par le planificateur LLM (list_formations), sans précision
        parts.append("\n".join([text("formations_list", language), *(f"- {o}" for o in options)]))
    if facts:
        composed = compose_with_llm(ctx, state["message"], facts, language)
        if composed is not None:
            parts.append(composed[0])
            source, model = "llm", composed[1]
        else:
            parts.append("\n".join([text("facts_intro", language), facts_block(facts)]))
    if rag_answer:
        parts.append(rag_answer)
        source = "rag" if source == "template" else source
    parts += notices
    if intent in ASK_NEXT and (question := state.get("next_question")):
        parts.append(question)
    if not parts:
        parts.append(text("not_found", language))
    return {"answer": "\n\n".join(parts), "answer_source": source, "model": model, "trace": ["respond"]}


def error_node(state: AgentState, config: RunnableConfig) -> dict[str, Any]:
    """Erreur imprévue : réponse générique, sans aucun détail technique pour le candidat."""
    del config
    return {"answer": text("error", _language(state)), "answer_source": "error", "trace": ["error"]}
