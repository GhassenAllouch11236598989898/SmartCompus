"""SA-55 — Réponse de l'agent fondée sur les documents officiels, avec ses sources.

    question (+ session visiteur facultative)
      -> SA-53 : passages pertinents (documents publiés et autorisés, sans doublon)
      -> aucun passage fiable ? réponse explicite « information non trouvée » (le LLM n'est PAS appelé)
      -> SA-54 : prompt (règles + contexte de la conversation + passages numérotés) -> LLM
      -> le LLM ne trouve pas la réponse dans les passages ? même réponse explicite
      -> sinon : réponse + références des documents cités (titre, version, établissement, section, page)

Le contexte de la conversation (mémoire du candidat et derniers messages, SA-37) n'est que LU : il aide le
LLM à comprendre la question mais n'est jamais présenté comme une source.
"""

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.errors import ServiceUnavailableError
from app.llm.client import ChatMessage, LLMClient, LLMError
from app.llm.language import detect_language
from app.llm.memory import ConversationMemory, HistoryItem, build_history
from app.models import Conversation, Message
from app.models.applications import MessageLanguage, MessageSender
from app.models.catalog import SourceDocumentType
from app.rag.answering import build_rag_messages, generate_answer
from app.rag.embeddings import EmbeddingClient
from app.rag.retrieval import institution_ids_for, retrieve
from app.rag.vector_store import ChunkHit
from app.schemas.rag import RagAnswer, SourceOut

EXCERPT_CHARS = 300

NOT_FOUND = {
    MessageLanguage.fr: "Je n'ai pas trouvé cette information dans les documents officiels publiés par l'IIT et "
                        "l'ISB. Vous pouvez reformuler votre question ou contacter le service des admissions.",
    MessageLanguage.arabizi: "Ma l9itech el ma3louma hedhi fel documents officiels mta3 l'IIT w l'ISB. Tnajem "
                             "t3awed tsa2el b tari9a okhra walla tkallem service des admissions.",
    MessageLanguage.tn_darija: "ما لقيتش المعلومة هذي في الوثائق الرسمية متاع IIT و ISB. تنجم تعاود تسأل بطريقة "
                               "أخرى ولا تكلم مصلحة القبول.",
    MessageLanguage.ar: "لم أجد هذه المعلومة في الوثائق الرسمية المنشورة من طرف IIT و ISB. يمكنك إعادة صياغة "
                        "سؤالك أو الاتصال بمصلحة القبول.",
    MessageLanguage.en: "I could not find this information in the official documents published by IIT and ISB. "
                        "Please rephrase your question or contact the admissions office.",
}


@dataclass(frozen=True)
class ConversationContext:
    memory_prompt: str | None
    history: list[ChatMessage]


def not_found_message(language: MessageLanguage) -> str:
    return NOT_FOUND.get(language, NOT_FOUND[MessageLanguage.fr])


def conversation_context(db: Session, conversation: Conversation | None) -> ConversationContext:
    """Mémoire du candidat + fenêtre des derniers messages (lecture seule)."""
    if conversation is None:
        return ConversationContext(memory_prompt=None, history=[])
    settings = get_settings()
    rows = db.scalars(
        select(Message).where(Message.conversation_id == conversation.id, Message.sender != MessageSender.system)
        .order_by(Message.sequence.desc()).limit(settings.llm_memory_max_messages)
    ).all()
    items = [HistoryItem(m.sender.value, m.content) for m in reversed(rows)]
    history = build_history(items, max_messages=settings.llm_memory_max_messages,
                            max_chars=settings.llm_memory_max_chars)
    return ConversationContext(memory_prompt=ConversationMemory.from_json(conversation.memory).to_prompt(),
                               history=history)


def source_out(number: int, hit: ChunkHit, cited: bool) -> SourceOut:
    excerpt = " ".join(hit.content.split())
    if len(excerpt) > EXCERPT_CHARS:
        excerpt = excerpt[:EXCERPT_CHARS].rsplit(" ", 1)[0] + " […]"
    return SourceOut(
        number=number, cited=cited, document_id=hit.document_id, document_title=hit.document_title,
        document_version=hit.document_version, doc_type=hit.doc_type, institution=hit.institution_code,
        section=hit.section_title, page=hit.page_number, score=hit.score, excerpt=excerpt,
    )


def answer_question(
    db: Session,
    question: str,
    *,
    embedder: EmbeddingClient,
    llm: LLMClient,
    conversation: Conversation | None = None,
    institution_codes: list[str] | None = None,
    program_id: int | None = None,
    doc_types: list[SourceDocumentType] | None = None,
) -> RagAnswer:
    retrieval = retrieve(db, question, embedder=embedder, institution_ids=institution_ids_for(db, institution_codes),
                         program_id=program_id, doc_types=doc_types)
    language = detect_language(retrieval.question).language
    if not retrieval.passages:
        return RagAnswer(question=retrieval.question, found=False, reason="no_relevant_passage",
                         answer=not_found_message(language), language=language, sources=[], passages_considered=0)

    context = conversation_context(db, conversation)
    messages = build_rag_messages(retrieval.question, retrieval.passages, language=language,
                                  memory_prompt=context.memory_prompt, history=context.history)
    try:
        generated = generate_answer(llm, messages, len(retrieval.passages))
    except LLMError:
        raise ServiceUnavailableError("L'assistant est momentanément indisponible. Réessayez dans un instant.") from None

    if not generated.found:
        return RagAnswer(question=retrieval.question, found=False, reason="not_in_documents",
                         answer=not_found_message(language), language=language, sources=[],
                         passages_considered=len(retrieval.passages), model=generated.model,
                         latency_ms=generated.latency_ms)

    if generated.cited:
        sources = [source_out(n, retrieval.passages[n - 1], cited=True) for n in generated.cited]
    else:  # réponse sans citation : on indique tous les passages fournis au LLM
        sources = [source_out(n, hit, cited=False) for n, hit in enumerate(retrieval.passages, start=1)]
    return RagAnswer(question=retrieval.question, found=True, reason="answered", answer=generated.text,
                     language=language, sources=sources, passages_considered=len(retrieval.passages),
                     model=generated.model, latency_ms=generated.latency_ms)