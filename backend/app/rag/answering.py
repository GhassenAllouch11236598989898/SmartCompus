"""SA-54 — Transmettre au LLM la question, le contexte utile de la conversation et les passages retrouvés.

Le prompt sépare clairement :
- les PASSAGES numérotés [1], [2]... (documents officiels publiés, SA-53) : SEULE source d'information autorisée ;
- le CONTEXTE de la conversation (mémoire du candidat SA-37 + derniers messages) : sert uniquement à comprendre
  la question (« et pour le master ? »), jamais comme source d'un montant, d'une date ou d'une condition.

Le LLM doit citer les numéros des passages utilisés ; s'il ne trouve pas la réponse dans les passages, il
répond par le marqueur ``NO_ANSWER`` (sans rien inventer) et l'API renvoie une réponse explicite (SA-55).
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass

from app.llm.client import ChatMessage, LLMClient
from app.llm.language import language_label
from app.models.applications import MessageLanguage
from app.rag.vector_store import ChunkHit

NO_ANSWER = "NO_ANSWER"
_CITATION = re.compile(r"\[(\d{1,2})\]")
MAX_PASSAGE_CHARS = 1500  # garde le prompt borné même si un passage est long

RAG_SYSTEM = """Tu es SmartCampus AI, l'assistant officiel d'orientation des candidats de l'IIT et de l'ISB (Tunisie).
Tu réponds à la question du candidat À PARTIR DES SEULS PASSAGES ci-dessous, extraits des documents officiels publiés par les établissements.

Règles obligatoires :
1. Utilise UNIQUEMENT les informations des PASSAGES. N'ajoute aucune connaissance extérieure : n'invente jamais de formation, de montant, de date, de condition ou de procédure.
2. Après chaque information, cite le numéro du passage utilisé entre crochets, par exemple [1] ou [2][3].
3. Si les passages ne permettent pas de répondre à la question, réponds uniquement : {no_answer}
4. Si les passages se contredisent, signale-le et cite les deux.
5. Le CONTEXTE DE LA CONVERSATION sert seulement à comprendre la question du candidat (de quoi il parle, son profil) ; ce n'est jamais une source d'information.
6. Réponds en {language}, de façon claire et brève (5 phrases maximum).

CONTEXTE DE LA CONVERSATION :
{context}

PASSAGES :
{passages}"""


@dataclass(frozen=True)
class GeneratedAnswer:
    text: str                 # réponse sans le marqueur NO_ANSWER
    found: bool               # False : le LLM n'a pas trouvé la réponse dans les passages
    cited: list[int]          # numéros [n] cités (1 = premier passage), dans l'ordre d'apparition
    model: str
    latency_ms: float


def format_passage(number: int, hit: ChunkHit) -> str:
    where = [hit.document_title, f"version {hit.document_version}"]
    if hit.institution_code:
        where.append(hit.institution_code)
    if hit.section_title:
        where.append(f"section « {hit.section_title} »")
    if hit.page_number:
        where.append(f"page {hit.page_number}")
    content = " ".join(hit.content.split())
    if len(content) > MAX_PASSAGE_CHARS:
        content = content[:MAX_PASSAGE_CHARS].rsplit(" ", 1)[0] + " […]"
    return f"[{number}] ({' — '.join(where)})\n{content}"


def build_rag_messages(
    question: str,
    passages: Sequence[ChunkHit],
    *,
    language: MessageLanguage = MessageLanguage.fr,
    memory_prompt: str | None = None,
    history: Sequence[ChatMessage] = (),
) -> list[ChatMessage]:
    """Prompt complet : règles + contexte de conversation + passages numérotés, historique récent, question."""
    system = RAG_SYSTEM.format(
        no_answer=NO_ANSWER,
        language=language_label(language),
        context=memory_prompt or "Aucun (première question du candidat).",
        passages="\n\n".join(format_passage(i, hit) for i, hit in enumerate(passages, start=1)),
    )
    return [ChatMessage("system", system), *history, ChatMessage("user", question)]


def cited_numbers(text: str, passage_count: int) -> list[int]:
    """Numéros de passages cités dans la réponse, sans doublon et uniquement s'ils existent."""
    seen: list[int] = []
    for match in _CITATION.finditer(text):
        number = int(match.group(1))
        if 1 <= number <= passage_count and number not in seen:
            seen.append(number)
    return seen


def generate_answer(llm: LLMClient, messages: Sequence[ChatMessage], passage_count: int) -> GeneratedAnswer:
    """Appelle le LLM (température basse : on veut des faits, pas de créativité). Lève LLMError si indisponible."""
    response = llm.chat(messages, temperature=0.1)
    text = response.content.strip()
    found = bool(text) and NO_ANSWER not in text.upper().replace(" ", "_")
    if not found:
        text = ""
    return GeneratedAnswer(text=text, found=found, cited=cited_numbers(text, passage_count) if found else [],
                           model=response.model, latency_ms=response.latency_ms)