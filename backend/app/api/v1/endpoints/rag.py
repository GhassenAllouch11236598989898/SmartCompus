"""Épique SA-51 — Recherche documentaire RAG et réponses fondées sur les documents officiels.

SA-53 : POST /rag/recherche — passages les plus pertinents (documents publiés et autorisés uniquement).
SA-55 : POST /rag/repondre — réponse de l'agent + références des documents utilisés.
Accessibles sans compte : seuls des documents publics et publiés peuvent être utilisés.
"""

from typing import Annotated

from fastapi import APIRouter, Depends

from app.api.deps import DbSession
from app.api.v1.endpoints.sessions import _session_header
from app.llm.client import LLMClient, get_llm_client
from app.rag.embeddings import EmbeddingClient, get_embedding_client
from app.rag.retrieval import institution_ids_for, retrieve
from app.rag.vector_store import ChunkHit
from app.schemas.common import ERROR_RESPONSES
from app.schemas.rag import AskRequest, PassageOut, RagAnswer, SearchRequest, SearchResponse
from app.services import rag as rag_service
from app.services.sessions import get_active_guest_session

router = APIRouter()

Embedder = Annotated[EmbeddingClient, Depends(get_embedding_client)]
LLM = Annotated[LLMClient, Depends(get_llm_client)]
SessionToken = Annotated[str | None, Depends(_session_header)]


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


@router.post(
    "/repondre",
    response_model=RagAnswer,
    summary="Répondre à un candidat à partir des documents officiels, avec les sources",
    description="Recherche les passages pertinents (SA-53), les transmet au LLM avec le contexte de la conversation "
    "(SA-54) et renvoie la réponse avec les références des documents cités. Si aucun passage fiable n'est trouvé, "
    "`found = false` et une réponse explicite est renvoyée (le LLM n'invente rien). En-tête `X-Session-Token` "
    "facultatif : la mémoire et les derniers messages de la conversation aident à comprendre la question.",
    responses={code: ERROR_RESPONSES[code] for code in (401, 422, 503)},
)
def answer(payload: AskRequest, db: DbSession, embedder: Embedder, llm: LLM, session_token: SessionToken) -> RagAnswer:
    conversation = get_active_guest_session(db, session_token) if session_token else None
    return rag_service.answer_question(
        db, payload.question, embedder=embedder, llm=llm, conversation=conversation,
        institution_codes=payload.etablissements, program_id=payload.formation_id, doc_types=payload.categories,
    )