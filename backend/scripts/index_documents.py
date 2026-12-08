"""SA-46 — (ré)indexation des documents officiels dans la base vectorielle, en ligne de commande.

Usage (depuis backend/, ou dans Docker : ``docker compose exec api python -m scripts.index_documents ...``) :

    python -m scripts.index_documents --document-id 12   # (ré)indexe un document (brouillon ou publié)
    python -m scripts.index_documents --all              # tous les brouillons / documents publiés ayant un fichier
    python -m scripts.index_documents --reembed          # recalcule les vecteurs des passages faits avec un autre
                                                         # modèle (ex. passages DEMO du seed) : texte inchangé
    python -m scripts.index_documents --file guide.pdf   # aperçu d'un fichier local : extraction + découpage,
                                                         # rien n'est écrit en base

Option ``--fake-embeddings`` : vecteurs factices, sans serveur (démonstration hors ligne uniquement).
Par défaut, le serveur d'embeddings de la configuration est utilisé (Ollama + bge-m3 : ``ollama pull bge-m3``).
"""

import argparse
import sys
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.errors import AppError
from app.core.storage import get_document_storage
from app.models import DocumentChunk, SourceDocument, SyncJob, SyncLog
from app.models.catalog import SourceDocumentStatus
from app.models.documents import SyncJobType, SyncLogLevel, SyncStatus
from app.rag.chunking import Chunk, SourceInfo, chunk_blocks
from app.rag.embeddings import EmbeddingClient, EmbeddingError, FakeEmbeddings, get_embedding_client
from app.rag.extraction import extract_text
from app.services.document_indexing import chunking_config, index_document, source_info

INDEXABLE = (SourceDocumentStatus.draft, SourceDocumentStatus.active)


def embedder_from_args(fake: bool) -> EmbeddingClient:
    settings = get_settings()
    if fake:
        if settings.environment == "production":
            sys.exit("Refusé : --fake-embeddings est réservé au développement.")
        return FakeEmbeddings(dimension=settings.embedding_dim)
    client = get_embedding_client()
    try:
        client.embed_query("test de connexion")
    except EmbeddingError as exc:
        sys.exit(f"Service d'embeddings injoignable ({settings.embedding_base_url}, modèle {settings.embedding_model})"
                 f" : {exc}\nLancer Ollama puis « ollama pull {settings.embedding_model} », "
                 "ou utiliser --fake-embeddings pour une démonstration.")
    return client


def preview_file(path: Path) -> None:
    result = extract_text(path.read_bytes())
    print(f"{path.name} : extraction {result.status.value} — {result.page_count or '?'} page(s), "
          f"{result.characters} caractères, {result.headings} titre(s), {result.tables} tableau(x)")
    for issue in result.issues:
        page = f" (page {issue.page})" if issue.page else ""
        print(f"  [{issue.severity}] {issue.code}{page} : {issue.message}")
    chunks = chunk_blocks(result.blocks, SourceInfo(title=path.stem, version="aperçu", doc_type="?"),
                          chunking_config())
    print(f"\n{len(chunks)} passage(s) :")
    for chunk in chunks:
        pages = f"p.{chunk.page_start}" if chunk.page_start else "-"
        excerpt = chunk.content[:90].replace("\n", " / ")
        print(f"  #{chunk.index:<3} {pages:<5} {len(chunk.content):>5} car. | {chunk.section_title or '(sans titre)'}")
        print(f"        {excerpt}…")


def index_many(db: Session, embedder: EmbeddingClient, documents: list[SourceDocument]) -> int:
    storage, failures = get_document_storage(), 0
    for document in documents:
        try:
            report = index_document(db, document, storage=storage, embedder=embedder)
        except AppError as exc:
            db.rollback()
            failures += 1
            print(f"[ERREUR] document {document.id} « {document.title} » : {exc.message}")
            continue
        warnings = [i for i in report.issues if i.severity == "warning"]
        flag = "OK" if report.status == "succeeded" else report.status.upper()
        print(f"[{flag}] document {document.id} « {document.title} » ({document.version}) : "
              f"{report.chunks} passage(s), extraction {report.extraction_status.value}, "
              f"{report.duration_ms:.0f} ms")
        for issue in warnings:
            print(f"        ! {issue.message}")
        failures += report.status == "failed"
    return failures


def reembed(db: Session, embedder: EmbeddingClient) -> int:
    """Recalcule les vecteurs des passages existants calculés avec un autre modèle (ou sans vecteur)."""
    rows = db.scalars(
        select(DocumentChunk).join(SourceDocument, DocumentChunk.source_document_id == SourceDocument.id)
        .where(SourceDocument.status.in_(INDEXABLE),
               (DocumentChunk.embedding_model.is_(None)) | (DocumentChunk.embedding_model != embedder.model))
        .order_by(DocumentChunk.source_document_id, DocumentChunk.chunk_index)
    ).all()
    by_document: dict[int, list[DocumentChunk]] = {}
    for chunk in rows:
        by_document.setdefault(chunk.source_document_id, []).append(chunk)
    for document_id, chunks in by_document.items():
        document = db.get(SourceDocument, document_id)
        source = source_info(document)
        texts = [Chunk(index=c.chunk_index, content=c.content,
                       heading_path=tuple(c.section_title.split(" > ")) if c.section_title else (),
                       page_start=c.page_number, page_end=c.page_number, source=source).embedding_text()
                 for c in chunks]
        started_at = datetime.now(UTC)
        vectors = embedder.embed_documents(texts)
        for chunk, vector in zip(chunks, vectors, strict=True):
            chunk.embedding, chunk.embedding_model = vector, embedder.model
        job = SyncJob(source_document_id=document_id, job_type=SyncJobType.reindex, status=SyncStatus.succeeded,
                      started_at=started_at, finished_at=datetime.now(UTC), processed_count=len(chunks))
        db.add(job)
        db.add(SyncLog(job=job, level=SyncLogLevel.info,
                       message=f"{len(chunks)} passage(s) revectorisé(s) avec {embedder.model}.",
                       details={"chunks": len(chunks), "model": embedder.model}))
        db.commit()
        print(f"[OK] document {document_id} « {document.title} » : {len(chunks)} passage(s) revectorisé(s)")
    if not by_document:
        print(f"Rien à faire : tous les passages utilisent déjà {embedder.model}.")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="(Ré)indexation RAG des documents officiels (SA-46).")
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--document-id", type=int, help="identifiant du document à (ré)indexer")
    target.add_argument("--all", action="store_true", help="tous les brouillons et documents publiés avec fichier")
    target.add_argument("--reembed", action="store_true", help="revectoriser les passages d'un autre modèle")
    target.add_argument("--file", type=Path, help="aperçu extraction + découpage d'un fichier local (sans écriture)")
    parser.add_argument("--fake-embeddings", action="store_true", help="vecteurs factices (démonstration)")
    args = parser.parse_args(argv)

    if args.file:
        preview_file(args.file)
        return 0
    embedder = embedder_from_args(args.fake_embeddings)
    with Session(create_engine(get_settings().database_url)) as db:
        if args.reembed:
            return reembed(db, embedder)
        stmt = select(SourceDocument).where(SourceDocument.status.in_(INDEXABLE),
                                            SourceDocument.uri.like("storage://%"))
        if args.document_id:
            stmt = select(SourceDocument).where(SourceDocument.id == args.document_id)
        documents = db.scalars(stmt.order_by(SourceDocument.id)).all()
        if not documents:
            print("Aucun document à indexer.")
            return 1 if args.document_id else 0
        return 1 if index_many(db, embedder, list(documents)) else 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")  # accents lisibles dans la console Windows
    sys.exit(main())
