"""Épique SA-51 — Recherche documentaire RAG et réponses fondées sur les documents officiels.

SA-53 : POST /rag/recherche — passages les plus pertinents (documents publiés et autorisés uniquement).
Accessible sans compte : seuls des documents publics et publiés peuvent être renvoyés.
"""

from typing import Annotated

from fastapi import APIRouter, Depends

from app.api.deps import DbSession
from app.rag.embeddings import EmbeddingClient, get_embedding_client
from app.rag.retrieval import institution_ids_for, retrieve
from app.rag.vector_store import ChunkHit
from app.schemas.common import ERROR_RESPONSES
from app.schemas.rag import PassageOut, SearchRequest, SearchResponse

router = APIRouter()

Embedder = Annotated[EmbeddingClient, Depends(get_embedding_client)]


def passage_out(hit: ChunkHit) -> PassageOut:
    return PassageOut(
        chunk_id=hit.chunk_id, document_id=hit.document_id, document_title=hit.document_title,
        document_version=hit.document_version, doc_type=hit.doc_type, institution=hit.institution_code,
        section=hit.section_title, page=hit.page_number, score=hit.score, content=hit.content,
    )


@router.post(
    "/recherche",
    response_model=SearchResponse,
    summary="Rechercher les passages des documents officiels les plus pertinents pour une question",
    description="Recherche sémantique (pgvector) limitée aux documents publiés et publics ; doublons écartés.",
    responses={code: ERROR_RESPONSES[code] for code in (422, 503)},
)
def search(payload: SearchRequest, db: DbSession, embedder: Embedder) -> SearchResponse:
    result = retrieve(
        db, payload.question, embedder=embedder, top_k=payload.top_k, min_score=payload.min_score,
        institution_ids=institution_ids_for(db, payload.etablissements), program_id=payload.formation_id,
        doc_types=payload.categories,
    )
    return SearchResponse(
        question=result.question, passages=[passage_out(hit) for hit in result.passages],
        candidates=result.candidates, duplicates_removed=result.duplicates_removed, min_score=result.min_score,
    )