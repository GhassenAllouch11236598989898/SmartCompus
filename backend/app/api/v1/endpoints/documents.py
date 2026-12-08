"""SA-41 / SA-42 — API des documents officiels : import, consultation, modification, publication, versions, retrait.

Accès : admin et responsables IIT / ISB (écriture dans leur établissement) ; direction en lecture seule.
Les fichiers (PDF / DOCX) sont envoyés en multipart/form-data, le reste en JSON.
Aucun DELETE : un document se retire (POST /documents/{id}/retirer) et reste consultable (traçabilité).
"""

import math
import unicodedata
from datetime import date
from enum import Enum
from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, Path, Query, UploadFile, status
from fastapi.responses import Response

from app.api.deps import CatalogManager, DbSession, require_roles
from app.core.config import get_settings
from app.core.errors import AppError
from app.core.storage import LocalDocumentStorage, get_document_storage
from app.models import User
from app.models.catalog import DocumentVisibility, SourceDocumentStatus, SourceDocumentType
from app.models.identity import RoleCode
from app.schemas.common import ERROR_RESPONSES, Page
from app.rag.embeddings import EmbeddingClient, get_embedding_client
from app.schemas.documents import (
    LANGUAGE_PATTERN,
    ChunkOut,
    DocumentDetail,
    DocumentPatch,
    DocumentSummary,
    DocumentVersions,
    IndexingReport,
)
from app.services import document_indexing as indexing
from app.services import documents as service

router = APIRouter()

DocumentReader = Annotated[
    User,
    Depends(require_roles(RoleCode.admin, RoleCode.direction, RoleCode.responsable_iit, RoleCode.responsable_isb)),
]
DocumentManager = CatalogManager  # admin, responsable IIT, responsable ISB
Storage = Annotated[LocalDocumentStorage, Depends(get_document_storage)]
Embedder = Annotated[EmbeddingClient, Depends(get_embedding_client)]
DocumentId = Annotated[int, Path(ge=1, description="Identifiant du document")]

UploadField = Annotated[UploadFile, File(description="Fichier PDF ou DOCX (20 Mo maximum par défaut)")]
DateField = Annotated[date | None, Form(description="Date d'édition du document (AAAA-MM-JJ)")]
PublishField = Annotated[bool, Form(description="true : publier immédiatement ; false : rester en brouillon")]


class SortOption(str, Enum):
    recent = "recent"
    titre = "titre"


class MethodNotAllowedError(AppError):
    status_code, code = 405, "method_not_allowed"


def _responses(*codes: int) -> dict:
    return {c: ERROR_RESPONSES[c] for c in codes}


def _read_upload(file: UploadFile) -> service.UploadedFile:
    limit = get_settings().documents_max_upload_mb * 1024 * 1024
    data = file.file.read(limit + 1)  # au-delà de la limite, inutile de lire la suite
    return service.UploadedFile(data=data, filename=file.filename, content_type=file.content_type)


def _content_disposition(filename: str) -> str:
    # Nom ASCII de secours (accents translittérés) + nom exact encodé UTF-8 (RFC 6266 / 5987).
    ascii_name = unicodedata.normalize("NFKD", filename).encode("ascii", "ignore").decode()
    fallback = ascii_name.replace('"', "").replace("\\", "").strip() or "document"
    return f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(filename)}"


@router.post(
    "",
    response_model=DocumentDetail,
    status_code=status.HTTP_201_CREATED,
    summary="Importer un document officiel (PDF ou DOCX)",
    description="Le fichier est vérifié (type réel, taille), stocké sous son empreinte SHA-256, et ses informations "
    "sont enregistrées dans PostgreSQL. Le document est créé en **brouillon** sauf si `publish=true`. "
    "Un responsable importe pour son établissement ; les documents transverses sont réservés à l'admin.",
    responses=_responses(401, 403, 409, 422),
)
def upload_document(
    db: DbSession,
    user: DocumentManager,
    storage: Storage,
    file: UploadField,
    title: Annotated[str, Form(min_length=3, max_length=255, description="Titre du document")],
    doc_type: Annotated[SourceDocumentType, Form(description="Catégorie : brochure, faq, procedure, programme")],
    version: Annotated[str, Form(min_length=1, max_length=50, description="Libellé de version, ex. 2026-2027")],
    institution_id: Annotated[int | None, Form(ge=1, description="Établissement (défaut : celui du responsable)")]
    = None,
    program_id: Annotated[int | None, Form(ge=1, description="Formation associée (facultatif)")] = None,
    language: Annotated[str, Form(pattern=LANGUAGE_PATTERN, description="Langue du document")] = "fr",
    document_date: DateField = None,
    visibility: Annotated[
        DocumentVisibility, Form(description="public : utilisable avec les candidats ; internal : équipes seulement")
    ] = DocumentVisibility.public,
    publish: PublishField = False,
) -> DocumentDetail:
    data = service.DocumentInput(
        title=title, doc_type=doc_type, version=version, institution_id=institution_id, program_id=program_id,
        language=language, document_date=document_date, visibility=visibility,
    )
    return service.create_document(db, user, storage, data, _read_upload(file), publish=publish)


@router.get(
    "",
    response_model=Page[DocumentSummary],
    summary="Lister les documents officiels",
    description="Documents du périmètre de l'utilisateur. Par défaut : versions courantes (brouillons, publiés, "
    "retirés) ; `statut=superseded` liste les anciennes versions remplacées.",
    responses=_responses(401, 403, 422),
)
def list_documents(
    db: DbSession,
    user: DocumentReader,
    etablissement: Annotated[str | None, Query(max_length=20, description="Code établissement (IIT, ISB)")] = None,
    formation: Annotated[int | None, Query(ge=1, description="Identifiant de la formation associée")] = None,
    categorie: Annotated[SourceDocumentType | None, Query(description="brochure, faq, procedure, programme")] = None,
    statut: Annotated[SourceDocumentStatus | None, Query(description="draft, active, superseded, archived")] = None,
    visibilite: Annotated[DocumentVisibility | None, Query(description="public, internal")] = None,
    q: Annotated[str | None, Query(min_length=2, max_length=100, description="Recherche dans le titre")] = None,
    tri: SortOption = SortOption.recent,
    page: Annotated[int, Query(ge=1)] = 1,
    taille: Annotated[int, Query(ge=1, le=100, description="Éléments par page")] = 20,
) -> Page[DocumentSummary]:
    items, total = service.list_documents(
        db, user, page=page, page_size=taille, institution_code=etablissement, program_id=formation,
        doc_type=categorie, status=statut, visibility=visibilite, search=q, sort=tri.value,
    )
    return Page(items=items, page=page, page_size=taille, total=total, pages=math.ceil(total / taille))


@router.get(
    "/{document_id}",
    response_model=DocumentDetail,
    summary="Consulter les informations d'un document",
    responses=_responses(401, 403, 404, 422),
)
def get_document(db: DbSession, user: DocumentReader, document_id: DocumentId) -> DocumentDetail:
    return service.document_detail(db, user, document_id)


@router.get(
    "/{document_id}/fichier",
    response_class=Response,
    summary="Télécharger le fichier d'origine",
    description="L'empreinte SHA-256 du fichier est recontrôlée à chaque téléchargement.",
    responses={
        200: {"description": "Fichier d'origine", "content": {"application/pdf": {}, "application/octet-stream": {}}},
        **_responses(401, 403, 404),
    },
)
def download_document_file(db: DbSession, user: DocumentReader, storage: Storage, document_id: DocumentId) -> Response:
    data, filename, mime_type = service.document_file(db, user, storage, document_id)
    return Response(
        content=data,
        media_type=mime_type,
        headers={"Content-Disposition": _content_disposition(filename), "X-Content-Type-Options": "nosniff"},
    )


@router.get(
    "/{document_id}/versions",
    response_model=DocumentVersions,
    summary="Historique des versions d'un document",
    responses=_responses(401, 403, 404, 422),
)
def get_document_versions(db: DbSession, user: DocumentReader, document_id: DocumentId) -> DocumentVersions:
    return service.document_versions(db, user, document_id)


@router.patch(
    "/{document_id}",
    response_model=DocumentDetail,
    summary="Modifier les informations d'un document",
    description="Titre, catégorie, établissement, formation, langue, date, visibilité. La version ne change que "
    "pour un brouillon ; pour changer le fichier, publier une nouvelle version. Les versions remplacées ou retirées "
    "sont figées.",
    responses=_responses(401, 403, 404, 409, 422),
)
def patch_document(
    db: DbSession, user: DocumentManager, document_id: DocumentId, payload: DocumentPatch
) -> DocumentDetail:
    return service.update_document(db, user, document_id, payload)


@router.post(
    "/{document_id}/publier",
    response_model=DocumentDetail,
    summary="Publier un document",
    description="Le brouillon devient la version utilisée par l'agent IA ; la version publiée précédente de la "
    "même lignée passe automatiquement en « remplacée » (superseded).",
    responses=_responses(401, 403, 404, 409),
)
def publish_document(db: DbSession, user: DocumentManager, document_id: DocumentId) -> DocumentDetail:
    return service.publish_document(db, user, document_id)


@router.post(
    "/{document_id}/versions",
    response_model=DocumentDetail,
    status_code=status.HTTP_201_CREATED,
    summary="Importer une nouvelle version d'un document",
    description="Le nouveau fichier hérite de l'établissement, de la formation, de la catégorie et de la "
    "visibilité. Avec `publish=true`, il est publié tout de suite et l'ancienne version est remplacée.",
    responses=_responses(401, 403, 404, 409, 422),
)
def upload_new_version(
    db: DbSession,
    user: DocumentManager,
    storage: Storage,
    document_id: DocumentId,
    file: UploadField,
    version: Annotated[str, Form(min_length=1, max_length=50, description="Nouveau libellé de version")],
    title: Annotated[str | None, Form(min_length=3, max_length=255, description="Nouveau titre (facultatif)")]
    = None,
    language: Annotated[str | None, Form(pattern=LANGUAGE_PATTERN)] = None,
    document_date: DateField = None,
    publish: PublishField = False,
) -> DocumentDetail:
    return service.create_new_version(
        db, user, storage, document_id, _read_upload(file), version=version, title=title,
        document_date=document_date, language=language, publish=publish,
    )


@router.post(
    "/{document_id}/retirer",
    response_model=DocumentDetail,
    summary="Retirer un document (aucune suppression physique)",
    description="Le document n'est plus utilisé par l'agent IA mais reste consultable avec son historique.",
    responses=_responses(401, 403, 404),
)
def withdraw_document(db: DbSession, user: DocumentManager, document_id: DocumentId) -> DocumentDetail:
    return service.withdraw_document(db, user, document_id)


@router.post(
    "/{document_id}/indexer",
    response_model=IndexingReport,
    summary="Indexer le document dans la base vectorielle (RAG)",
    description="Extrait le texte (titres et sections conservés), le découpe en passages, calcule leurs embeddings "
    "et les enregistre dans pgvector. Ré-exécutable : les passages précédents sont remplacés (aucun doublon). "
    "Un document illisible est signalé (`status = failed`, `extraction_status = unreadable`). Un brouillon peut être "
    "indexé à l'avance : la recherche n'utilise que les documents publiés.",
    responses=_responses(401, 403, 404, 409, 503),
)
def index_document(
    db: DbSession, user: DocumentManager, storage: Storage, embedder: Embedder, document_id: DocumentId
) -> IndexingReport:
    document = service.get_managed_document(db, user, document_id)
    return indexing.index_document(db, document, storage=storage, embedder=embedder, user=user)


@router.get(
    "/{document_id}/passages",
    response_model=Page[ChunkOut],
    summary="Passages indexés d'un document",
    description="Contrôle de l'indexation : texte, section, page, nombre de tokens et modèle de chaque passage.",
    responses=_responses(401, 403, 404, 422),
)
def list_document_chunks(
    db: DbSession,
    user: DocumentReader,
    document_id: DocumentId,
    page: Annotated[int, Query(ge=1)] = 1,
    taille: Annotated[int, Query(ge=1, le=100, description="Éléments par page")] = 20,
) -> Page[ChunkOut]:
    service.get_visible_document(db, user, document_id)
    items, total = indexing.list_chunks(db, document_id, page=page, page_size=taille)
    return Page(items=items, page=page, page_size=taille, total=total, pages=math.ceil(total / taille))


@router.delete("/{document_id}", include_in_schema=False)
def delete_document(document_id: DocumentId) -> None:
    raise MethodNotAllowedError(
        "Suppression interdite : un document se retire (POST /documents/{id}/retirer) et reste tracé."
    )
