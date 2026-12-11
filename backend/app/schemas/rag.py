"""SA-53 / SA-55 — Schémas de la recherche documentaire (RAG) et des réponses avec sources."""

from typing import Literal

from pydantic import BaseModel, Field

from app.models.applications import MessageLanguage
from app.models.catalog import SourceDocumentType


class RagFilters(BaseModel):
    etablissements: list[str] | None = Field(default=None, description="Codes établissement, ex. [\"IIT\"]")
    formation_id: int | None = Field(default=None, ge=1, description="Restreindre à une formation (et aux "
                                                                       "documents transverses)")
    categories: list[SourceDocumentType] | None = Field(default=None, description="brochure, faq, procedure, "
                                                                                    "programme")


class SearchRequest(RagFilters):
    question: str = Field(min_length=3, max_length=2000, examples=["Quels sont les frais d'inscription en licence ?"])
    top_k: int | None = Field(default=None, ge=1, le=20, description="Nombre de passages (défaut : RAG_TOP_K)")
    min_score: float | None = Field(default=None, ge=0, le=1, description="Score minimal (défaut : RAG_MIN_SCORE)")


class PassageOut(BaseModel):
    chunk_id: int
    document_id: int
    document_title: str
    document_version: str
    doc_type: str
    institution: str | None
    section: str | None
    page: int | None
    score: float = Field(description="Similarité avec la question (1 = identique)")
    content: str


class SearchResponse(BaseModel):
    question: str
    passages: list[PassageOut]
    candidates: int = Field(description="Passages trouvés au-dessus du seuil, avant suppression des doublons")
    duplicates_removed: int
    min_score: float
    

# --- SA-55 : réponse avec sources ---------------------------------------------------------------------------------

class AskRequest(RagFilters):
    question: str = Field(min_length=3, max_length=2000, examples=["Quels sont les frais d'inscription en licence ?"])


class SourceOut(BaseModel):
    number: int = Field(description="Numéro [n] utilisé dans la réponse")
    cited: bool = Field(description="true : passage cité par la réponse")
    document_id: int
    document_title: str
    document_version: str
    doc_type: str
    institution: str | None
    section: str | None
    page: int | None
    score: float
    excerpt: str


class RagAnswer(BaseModel):
    question: str
    found: bool = Field(description="false : aucune information fiable trouvée dans les documents officiels")
    reason: Literal["answered", "no_relevant_passage", "not_in_documents"] = Field(
        description="answered ; no_relevant_passage : aucun passage assez proche (le LLM n'est pas appelé) ; "
                    "not_in_documents : les passages ne contiennent pas la réponse"
    )
    answer: str
    language: MessageLanguage
    sources: list[SourceOut]
    passages_considered: int
    model: str | None = None
    latency_ms: float | None = None