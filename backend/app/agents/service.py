"""SA-61 — Un tour de conversation avec l'agent (route ``POST /agent/messages``).

1. Vérifie le message et la session visiteur (même règles que ``/chat/messages``, qui reste inchangé).
2. Charge la mémoire de la conversation (profil SA-37 + contexte agent : dernières formations évoquées).
3. Exécute le graphe LangGraph (Supervisor → agents spécialisés → réponse).
4. Enregistre le message du candidat, la réponse et la mémoire dans la même transaction que les écritures des
   agents (recommandations en attente de revue) : tout ou rien.

Le contenu des messages n'est jamais journalisé : seuls l'intention, le nombre d'étapes et la durée le sont.
"""

import logging
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from langgraph.errors import GraphRecursionError
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.agents import guard
from app.agents.graph import agent_graph, recursion_limit
from app.agents.messages import text
from app.agents.nodes.respond import ASK_NEXT
from app.agents.state import AgentContext, AgentState
from app.core.config import get_settings
from app.core.errors import ConflictError, ForbiddenError, UnprocessableError
from app.llm.client import LLMClient
from app.llm.language import detect_language
from app.llm.memory import MAX_QUESTIONS, ConversationMemory
from app.models import Candidate, Conversation, Message, User
from app.models.applications import ConversationStatus, MessageLanguage, MessageSender
from app.rag.embeddings import EmbeddingClient
from app.schemas.agent import AgentReply
from app.schemas.chat import ChatMessageOut
from app.services.chat import memory_of

logger = logging.getLogger("smartcampus.agent")

AGENT_MEMORY_KEY = "agent"


@dataclass
class AgentTurn:
    conversation: Conversation
    user_message: Message
    reply: Message
    state: dict[str, Any]
    memory: ConversationMemory
    latency_ms: float


def validate_message(content: str, conversation: Conversation) -> str:
    settings = get_settings()
    content = (content or "").strip()
    if not content:
        raise UnprocessableError("Le message est vide.")
    if len(content) > settings.chat_message_max_chars:
        raise UnprocessableError(f"Message trop long (maximum {settings.chat_message_max_chars} caractères).")
    if conversation.status != ConversationStatus.active:
        raise ConflictError("Cette conversation est clôturée.")
    return content


def run_graph(ctx: AgentContext, message: str) -> dict[str, Any]:
    initial: AgentState = {"message": message, "authenticated": ctx.user is not None, "trace": []}
    config = {"configurable": {"ctx": ctx}, "recursion_limit": recursion_limit()}
    try:
        return dict(agent_graph().invoke(initial, config=config))
    except GraphRecursionError:  # dernier rempart contre une boucle (la limite d'étapes agit avant)
        logger.error("Conversation %s : limite de récursion du graphe atteinte", ctx.conversation.id)
        ctx.db.rollback()
        language = detect_language(message).language.value
        return {**initial, "answer": text("error", language), "answer_source": "error", "error": "recursion_limit"}


def asked_field(state: dict[str, Any]) -> str | None:
    """SA-66 : champ du profil sur lequel porte la question affichée au candidat (même règle que ``respond``)."""
    if state.get("next_question") and state.get("intent") in ASK_NEXT and state.get("missing_fields"):
        return state["missing_fields"][0]
    return None


def _note_question(memory: ConversationMemory, content: str, language: str) -> None:
    """Mémoire courte du tour (question posée, langue) ; le profil est mis à jour par l'agent Profil."""
    memory.questions.append(content[:200])
    del memory.questions[:-MAX_QUESTIONS]
    memory.language = language
    memory.turns += 1


def assert_conversation_owner(db: Session, conversation: Conversation, user: User | None) -> None:
    """Une conversation rattachée à un candidat n'est utilisable avec un JWT que par ce candidat (SA-63)."""
    if user is None or conversation.candidate_id is None:
        return
    candidate_id = db.scalar(select(Candidate.id).where(Candidate.user_id == user.id))
    if candidate_id != conversation.candidate_id:
        raise ForbiddenError("Cette conversation appartient à un autre compte.")


def run_agent(db: Session, llm: LLMClient, embedder: EmbeddingClient, conversation: Conversation, content: str,
              *, user: User | None = None) -> AgentTurn:
    content = validate_message(content, conversation)
    assert_conversation_owner(db, conversation, user)
    start = time.perf_counter()
    stored = dict(conversation.memory or {})
    agent_memory = dict(stored.get(AGENT_MEMORY_KEY) or {})
    memory = ConversationMemory.from_json(stored)
    guess = detect_language(content)
    _note_question(memory, content, guess.language.value)
    ctx = AgentContext(db=db, llm=llm, embedder=embedder, conversation=conversation, memory=memory, user=user,
                       extras={"last_program_ids": agent_memory.get("last_program_ids") or [],
                               # SA-66 : parcours d'orientation (question posée, questions refusées)
                               "asked_field": agent_memory.get("asked_field"),
                               "skipped_fields": list(agent_memory.get("skipped_fields") or []),
                               "last_intent": agent_memory.get("last_intent")})
    guard.start_turn(ctx)

    state = run_graph(ctx, content)
    answer = (state.get("answer") or "").strip() or text("error", guess.language.value)

    last = db.scalar(select(func.max(Message.sequence)).where(Message.conversation_id == conversation.id)) or 0
    reply_lang = detect_language(answer)
    user_msg = Message(conversation_id=conversation.id, sequence=last + 1, sender=MessageSender.user,
                       content=content, detected_language=guess.language, language_confidence=guess.confidence)
    bot_msg = Message(conversation_id=conversation.id, sequence=last + 2, sender=MessageSender.assistant,
                      content=answer, detected_language=reply_lang.language,
                      language_confidence=reply_lang.confidence)
    db.add_all([user_msg, bot_msg])
    # SA-65 : formations citées, sinon trouvées par search_formations (« cette formation » au tour suivant)
    # (recherche sans résultat : plus de formation courante, pour ne pas répondre ensuite sur une autre)
    found = ctx.extras.get("found_program_ids")
    last_programs = state.get("program_ids") or (found if found is not None
                                                 else agent_memory.get("last_program_ids") or [])
    agent_memory.update({"last_program_ids": last_programs, "last_intent": state.get("intent"),
                         "asked_field": asked_field(state), "skipped_fields": ctx.extras.get("skipped_fields") or []})
    conversation.memory = {**memory.to_json(), AGENT_MEMORY_KEY: agent_memory}
    conversation.last_message_at = datetime.now(UTC)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise ConflictError("Un autre message est en cours de traitement pour cette conversation. Réessayez.") from None
    latency = round((time.perf_counter() - start) * 1000, 1)
    logger.info("Conversation %s : agent, intention %s (%s), %d étape(s), réponse %s, %.0f ms", conversation.id,
                state.get("intent"), state.get("intent_source"), len(state.get("tool_calls") or []),
                state.get("answer_source"), latency)
    return AgentTurn(conversation=conversation, user_message=user_msg, reply=bot_msg, state=state, memory=memory,
                     latency_ms=latency)


def _message_out(m: Message) -> ChatMessageOut:
    return ChatMessageOut(sequence=m.sequence, sender=m.sender, content=m.content,
                          detected_language=m.detected_language, created_at=m.created_at)


def to_reply(turn: AgentTurn) -> AgentReply:
    """Réponse de l'API : la réponse, ses sources et la trace de ce que le backend a réellement exécuté."""
    state = turn.state
    try:
        language = MessageLanguage(state.get("language") or turn.user_message.detected_language)
    except ValueError:
        language = MessageLanguage.unknown
    return AgentReply(
        conversation_id=turn.conversation.id,
        user_message=_message_out(turn.user_message),
        reply=_message_out(turn.reply),
        language=language,
        intent=state.get("intent") or "unknown",
        intent_source=state.get("intent_source") or "default",
        plan_source=state.get("plan_source") or "none",
        answer_source=state.get("answer_source") or "error",
        sources=state.get("sources") or [],
        tool_calls=state.get("tool_calls") or [],
        recommendations=state.get("recommendations") or [],
        actions=state.get("actions") or [],
        missing_profile_fields=state.get("missing_fields") or [],
        next_question=state.get("next_question"),
        trace=state.get("trace") or [],
        memory=memory_of(turn.conversation),
        model=state.get("model"),
        latency_ms=turn.latency_ms,
    )
