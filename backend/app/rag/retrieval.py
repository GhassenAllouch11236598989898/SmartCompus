"""SA-53 — Recherche sémantique dans la base vectorielle pour répondre aux candidats.

    question  ->  embedding (même modèle que les passages)  ->  pgvector (search_chunks, SA-46)
              ->  seuil de pertinence  ->  suppression des doublons  ->  diversité  ->  top-k passages

Garanties :
- seuls des passages de documents **publiés** et **autorisés** pour le public peuvent être renvoyés
  (filtre SQL de ``search_chunks`` avec ``Audience.public`` : jamais un brouillon, une version remplacée,
  un document retiré ou interne, ni une formation non publiée) ;
- **aucun passage en double** : texte identique (même passage présent dans deux documents, par exemple
  une FAQ reprise dans une brochure) ou quasi identique (chevauchement du découpage) n'est gardé qu'une fois ;
- au plus ``rag_max_passages_per_document`` passages par document, pour croiser plusieurs sources ;
- un score minimal (``rag_min_score``) écarte les passages trop éloignés de la question : mieux vaut
  « aucune information trouvée » qu'une réponse fondée sur un passage hors sujet (SA-55).
"""

import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.errors import ServiceUnavailableError, UnprocessableError
from app.models import Institution
from app.models.catalog import SourceDocumentType
from app.rag.embeddings import EmbeddingClient, EmbeddingError
from app.rag.vector_store import Audience, ChunkHit, search_chunks

# Au-delà de ce taux de mots communs, deux passages sont considérés comme des doublons.
NEAR_DUPLICATE_JACCARD = 0.85
# On demande plus de candidats à pgvector que nécessaire, pour pouvoir écarter doublons et excès par document.
CANDIDATE_FACTOR = 4
_WORDS = re.compile(r"\w+", re.UNICODE)


@dataclass(frozen=True)
class RetrievalResult:
    question: str
    passages: list[ChunkHit]
    candidates: int           # passages renvoyés par pgvector au-dessus du seuil
    duplicates_removed: int   # doublons écartés
    min_score: float
    top_k: int


def _normalize(text: str) -> str:
    ascii_text = unicodedata.normalize("NFKD", text.lower()).encode("ascii", "ignore").decode()
    return " ".join(_WORDS.findall(ascii_text))


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def deduplicate(hits: Sequence[ChunkHit], *, top_k: int, max_per_document: int) -> tuple[list[ChunkHit], int]:
    """Garde les meilleurs passages (déjà triés par score) sans doublon ni excès par document."""
    kept: list[ChunkHit] = []
    kept_words: list[set[str]] = []
    seen_texts: set[str] = set()
    per_document: dict[int, int] = {}
    duplicates = 0
    for hit in hits:
        normalized = _normalize(hit.content)
        words = set(normalized.split())
        if normalized in seen_texts or any(_jaccard(words, other) >= NEAR_DUPLICATE_JACCARD for other in kept_words):
            duplicates += 1
            continue
        if per_document.get(hit.document_id, 0) >= max_per_document:
            continue
        kept.append(hit)
        kept_words.append(words)
        seen_texts.add(normalized)
        per_document[hit.document_id] = per_document.get(hit.document_id, 0) + 1
        if len(kept) >= top_k:
            break
    return kept, duplicates


def institution_ids_for(db: Session, codes: Sequence[str] | None) -> list[int] | None:
    """Codes établissement (IIT, ISB) -> identifiants ; None = tous les établissements."""
    if not codes:
        return None
    wanted = {code.strip().upper() for code in codes if code.strip()}
    ids = list(db.scalars(select(Institution.id).where(Institution.code.in_(wanted))).all())
    if len(ids) != len(wanted):
        raise UnprocessableError("Établissement inconnu : codes attendus IIT ou ISB.")
    return ids


def retrieve(
    db: Session,
    question: str,
    *,
    embedder: EmbeddingClient,
    top_k: int | None = None,
    min_score: float | None = None,
    institution_ids: Sequence[int] | None = None,
    program_id: int | None = None,
    doc_types: Sequence[SourceDocumentType] | None = None,
    audience: Audience = Audience.public,
) -> RetrievalResult:
    """Passages les plus pertinents pour la question, issus uniquement de documents publiés et autorisés."""
    settings = get_settings()
    question = " ".join(question.split())
    if len(question) < 3:
        raise UnprocessableError("La question est trop courte.")
    if len(question) > settings.chat_message_max_chars:
        raise UnprocessableError(f"Question trop longue (maximum {settings.chat_message_max_chars} caractères).")
    top_k = top_k or settings.rag_top_k
    min_score = settings.rag_min_score if min_score is None else min_score

    try:
        query_vector = embedder.embed_query(question)
    except EmbeddingError as exc:
        raise ServiceUnavailableError("Service de recherche momentanément indisponible : réessayer plus tard.") from exc

    hits = search_chunks(
        db, query_vector, model=embedder.model, limit=top_k * CANDIDATE_FACTOR, audience=audience,
        institution_ids=institution_ids, program_id=program_id, doc_types=doc_types, min_score=min_score,
    )
    passages, duplicates = deduplicate(hits, top_k=top_k, max_per_document=settings.rag_max_passages_per_document)
    return RetrievalResult(question=question, passages=passages, candidates=len(hits),
                           duplicates_removed=duplicates, min_score=min_score, top_k=top_k)