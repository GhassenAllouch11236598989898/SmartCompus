"""Schémas de l'API documents officiels (SA-41 / SA-42)."""

from datetime import date, datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app.models.catalog import DocumentVisibility, ExtractionStatus, SourceDocumentStatus, SourceDocumentType
from app.schemas.common import ORMModel

LANGUAGE_PATTERN = r"^[a-z]{2}(-[A-Za-z]{2,4})?$"


class InstitutionRef(ORMModel):
    id: int
    code: str
    name: str


class ProgramRef(ORMModel):
    id: int
    code: str
    title: str


class DocumentFile(BaseModel):
    """Fichier importé (SA-42) : le lien fichier <-> informations est l'empreinte SHA-256."""

    has_file: bool = Field(description="false pour les documents de démonstration sans fichier (seed)")
    original_filename: str | None = None
    mime_type: str | None = None
    size_bytes: int | None = None
    sha256: str
    download_url: str | None = None


class DocumentSummary(ORMModel):
    id: int
    title: str
    doc_type: SourceDocumentType = Field(description="Catégorie : brochure, faq, procedure, programme")
    version: str
    status: SourceDocumentStatus = Field(
        description="draft (brouillon), active (publié), superseded (remplacé), archived (retiré)"
    )
    visibility: DocumentVisibility
    language: str
    document_date: date | None = None
    institution: InstitutionRef | None = None
    program: ProgramRef | None = None
    extraction_status: ExtractionStatus
    published_at: datetime | None = None
    archived_at: datetime | None = None
    last_synced_at: datetime | None = Field(default=None, description="Dernière indexation RAG réussie")
    is_demo: bool
    created_at: datetime
    updated_at: datetime


class DocumentDetail(DocumentSummary):
    file: DocumentFile
    previous_version_id: int | None = None
    next_version_id: int | None = None
    uploaded_by: int | None = None
    extraction_report: dict[str, Any] | None = None
    chunk_count: int = Field(ge=0, description="Nombre de passages indexés dans la base vectorielle")


class DocumentVersion(ORMModel):
    id: int
    title: str
    version: str
    status: SourceDocumentStatus
    published_at: datetime | None = None
    archived_at: datetime | None = None
    created_at: datetime


class DocumentVersions(BaseModel):
    document_id: int
    current_version_id: int | None = Field(description="Version publiée (active) de la lignée, s'il y en a une")
    versions: list[DocumentVersion] = Field(description="De la plus ancienne à la plus récente")


class DocumentPatch(BaseModel):
    """Modification des informations d'un document (le fichier, lui, ne change pas : nouvelle version)."""

    model_config = ConfigDict(extra="forbid")

    title: str | None = Field(default=None, min_length=3, max_length=255)
    doc_type: SourceDocumentType | None = None
    version: str | None = Field(default=None, min_length=1, max_length=50,
                                description="Modifiable seulement tant que le document est un brouillon")
    institution_id: int | None = Field(default=None, ge=1)
    program_id: int | None = Field(default=None, ge=1, description="null pour dissocier la formation")
    language: str | None = Field(default=None, pattern=LANGUAGE_PATTERN)
    document_date: date | None = None
    visibility: DocumentVisibility | None = None
