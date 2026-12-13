"""SA-46 — base de données vectorielle (PostgreSQL + pgvector) : enregistrement des passages et recherche filtrée.

Configuration :
- ``document_chunks.embedding`` est un ``vector(1024)`` (= dimension de bge-m3, ``EMBEDDING_DIM``) indexé en HNSW
  cosinus (m = 16, ef_construction = 64) ; chaque passage garde son texte, sa section, sa page, son nombre de tokens,
  le modèle qui l'a vectorisé et ses informations de source (``metadata``) ;
- à la recherche : ``hnsw.ef_search = 100`` (meilleur rappel) et, avec pgvector >= 0.8, ``hnsw.iterative_scan``
  pour que les filtres SQL ne fassent jamais perdre de résultats ;
- vecteurs normalisés : score de similarité = 1 - distance cosinus (1 = identique).

Règle de sécurité, vérifiée par les tests : la recherche ne renvoie QUE des passages
- de documents **publiés** (``status = 'active'``) : jamais un brouillon, une version remplacée ou un document retiré ;
- **autorisés** pour le public visé : pour l'agent candidat (audience ``public``), documents de visibilité ``public``
  uniquement et jamais un passage rattaché à une formation non publiée ; l'audience ``staff`` (équipes) voit aussi
  les documents internes ;
- vectorisés avec le **modèle courant** (des vecteurs de modèles différents ne sont pas comparables).
La recherche complète pour l'agent (seuils, réponse avec sources) est l'objet de SA-53 / SA-55, qui s'appuient ici.
"""

import enum
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import ColumnElement, delete, func, or_, select, text
from sqlalchemy.orm import Session

from app.models import DocumentChunk, Institution, Program, SourceDocument
from app.models.catalog import DocumentVisibility, ProgramStatus, SourceDocumentStatus, SourceDocumentType
from app.rag.chunking import Chunk

HNSW_EF_SEARCH = 100
_pgvector_version: tuple[int, ...] | None = None


class Audience(str, enum.Enum):
    public = "public"  # agent IA face aux candidats
    staff = "staff"    # équipes (responsables, direction, admin)


@dataclass(frozen=True)
class ChunkHit:
    chunk_id: int
    document_id: int
    document_title: str
    document_version: str
    doc_type: str
    institution_code: str | None
    program_id: int | None
    section_title: str | None
    page_number: int | None
    content: str
    score: float
    metadata: dict[str, Any] | None


def searchable_conditions(*, model: str, audience: Audience = Audience.public) -> list[ColumnElement[bool]]:
    """Conditions qu'un passage doit remplir pour pouvoir être renvoyé (documents publiés et autorisés)."""
    conditions: list[ColumnElement[bool]] = [
        SourceDocument.status == SourceDocumentStatus.active,
        DocumentChunk.embedding.is_not(None),
        DocumentChunk.embedding_model == model,
    ]
    if audience is Audience.public:
        conditions.append(SourceDocument.visibility == DocumentVisibility.public)
        conditions.append(or_(DocumentChunk.program_id.is_(None), Program.status == ProgramStatus.published))
    return conditions


def replace_document_chunks(
    db: Session,
    document: SourceDocument,
    chunks: Sequence[Chunk],
    vectors: Sequence[Sequence[float]],
    *,
    model: str,
) -> int:
    """Remplace tous les passages du document (ré-indexation idempotente : jamais de doublon)."""
    if len(chunks) != len(vectors):
        raise ValueError("Autant de vecteurs que de passages sont attendus.")
    db.execute(delete(DocumentChunk).where(DocumentChunk.source_document_id == document.id))
    db.add_all([
        DocumentChunk(
            source_document_id=document.id,
            program_id=document.program_id,
            chunk_index=chunk.index,
            content=chunk.content,
            section_title=chunk.section_title,
            page_number=chunk.page_start,
            token_count=chunk.token_count,
            embedding=list(vector),
            embedding_model=model,
            chunk_metadata=chunk.metadata(),
            is_demo=document.is_demo,
        )
        for chunk, vector in zip(chunks, vectors, strict=True)
    ])
    db.flush()
    return len(chunks)


def pgvector_version(db: Session) -> tuple[int, ...]:
    global _pgvector_version
    if _pgvector_version is None:
        raw = db.scalar(text("SELECT extversion FROM pg_extension WHERE extname = 'vector'")) or "0"
        _pgvector_version = tuple(int(part) for part in raw.split(".") if part.isdigit())
    return _pgvector_version


def _tune_hnsw(db: Session) -> None:
    """Paramètres de recherche HNSW, limités à la transaction courante."""
    db.execute(text("SELECT set_config('hnsw.ef_search', :value, true)"), {"value": str(HNSW_EF_SEARCH)})
    if pgvector_version(db) >= (0, 8):
        db.execute(text("SELECT set_config('hnsw.iterative_scan', 'relaxed_order', true)"))


def search_chunks(
    db: Session,
    query_vector: Sequence[float],
    *,
    model: str,
    limit: int = 5,
    audience: Audience = Audience.public,
    institution_ids: Sequence[int] | None = None,
    program_id: int | None = None,
    doc_types: Sequence[SourceDocumentType] | None = None,
    min_score: float | None = None,
) -> list[ChunkHit]:
    """Passages les plus proches de la question, parmi les documents publiés et autorisés uniquement.

    ``institution_ids`` et ``program_id`` restreignent aux documents de ces établissements / à cette formation,
    documents transverses (sans établissement / sans formation) compris.
    """
    _tune_hnsw(db)
    distance = DocumentChunk.embedding.cosine_distance(list(query_vector)).label("distance")
    stmt = _filtered_select(distance, model=model, audience=audience, institution_ids=institution_ids,
                            program_id=program_id, doc_types=doc_types).order_by(distance).limit(limit)
    hits = [_hit(row) for row in db.execute(stmt).all()]
    hits.sort(key=lambda hit: hit.score, reverse=True)  # « relaxed_order » peut légèrement désordonner
    if min_score is not None:
        hits = [hit for hit in hits if hit.score >= min_score]
    return hits


def _filtered_select(
    distance: Any,
    *,
    model: str,
    audience: Audience,
    institution_ids: Sequence[int] | None,
    program_id: int | None,
    doc_types: Sequence[SourceDocumentType] | None,
) -> Any:
    """Requête commune aux recherches vectorielle et lexicale : MÊMES règles de publication et d'autorisation."""
    stmt = (
        select(
            DocumentChunk.id, DocumentChunk.source_document_id, SourceDocument.title, SourceDocument.version,
            SourceDocument.doc_type, Institution.code, DocumentChunk.program_id, DocumentChunk.section_title,
            DocumentChunk.page_number, DocumentChunk.content, DocumentChunk.chunk_metadata, distance,
        )
        .join(SourceDocument, DocumentChunk.source_document_id == SourceDocument.id)
        .outerjoin(Program, DocumentChunk.program_id == Program.id)
        .outerjoin(Institution, SourceDocument.institution_id == Institution.id)
        .where(*searchable_conditions(model=model, audience=audience))
    )
    if institution_ids is not None:
        stmt = stmt.where(or_(SourceDocument.institution_id.is_(None),
                              SourceDocument.institution_id.in_(list(institution_ids))))
    if program_id is not None:
        stmt = stmt.where(or_(DocumentChunk.program_id.is_(None), DocumentChunk.program_id == program_id))
    if doc_types:
        stmt = stmt.where(SourceDocument.doc_type.in_(list(doc_types)))
    return stmt


def _hit(row: Any) -> ChunkHit:
    return ChunkHit(chunk_id=row[0], document_id=row[1], document_title=row[2], document_version=row[3],
                    doc_type=row[4].value, institution_code=row[5], program_id=row[6], section_title=row[7],
                    page_number=row[8], content=row[9], metadata=row[10], score=round(1.0 - float(row[11]), 6))


# --------------------------------------------------------------------------------------------- recherche lexicale
_TS_WORD = re.compile(r"\w+", re.UNICODE)
MAX_LEXICAL_TERMS = 32


def lexical_terms(text: str) -> list[str]:
    """Mots de la question utilisables dans un ``to_tsquery`` (lettres/chiffres uniquement : aucune injection)."""
    seen: list[str] = []
    for word in _TS_WORD.findall(text.lower()):
        word = word.replace("_", "")
        if len(word) >= 2 and word not in seen:
            seen.append(word)
    return seen[:MAX_LEXICAL_TERMS]


def search_chunks_lexical(
    db: Session,
    question: str,
    query_vector: Sequence[float],
    *,
    model: str,
    limit: int = 20,
    audience: Audience = Audience.public,
    institution_ids: Sequence[int] | None = None,
    program_id: int | None = None,
    doc_types: Sequence[SourceDocumentType] | None = None,
) -> list[ChunkHit]:
    """SA-58 — passages qui partagent des mots avec la question (recherche plein texte PostgreSQL, config french).

    Le classement suit ``ts_rank_cd`` ; le score renvoyé reste la similarité VECTORIELLE (même échelle que
    ``search_chunks``), pour que le seuil de pertinence s'applique de la même façon en mode hybride.
    Calcul à la volée (pas d'index GIN) : adapté au volume du corpus ; voir docs/rag_evaluation.md.
    """
    terms = lexical_terms(question)
    if not terms:
        return []
    query = func.to_tsquery("french", " | ".join(terms))
    document = func.to_tsvector("french", DocumentChunk.content)
    rank = func.ts_rank_cd(document, query)
    distance = DocumentChunk.embedding.cosine_distance(list(query_vector)).label("distance")
    stmt = (_filtered_select(distance, model=model, audience=audience, institution_ids=institution_ids,
                             program_id=program_id, doc_types=doc_types)
            .where(document.op("@@")(query))
            .order_by(rank.desc(), DocumentChunk.id)
            .limit(limit))
    return [_hit(row) for row in db.execute(stmt).all()]
