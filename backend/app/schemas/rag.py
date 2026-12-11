"""SA-53 / SA-55 — Schémas de la recherche documentaire (RAG) et des réponses avec sources."""

from pydantic import BaseModel, Field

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