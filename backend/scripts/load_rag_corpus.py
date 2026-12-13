"""SA-57 — Chargement du corpus d'évaluation RAG (12 documents FICTIFS) dans la base, ou export des fichiers.

Le corpus (``evaluation/rag/corpus.py``) est importé par les **services documents de l'API** (même chemin qu'un
responsable : import, version, publication, indexation), avec le compte admin de démonstration :

- 9 documents publics publiés ;
- 3 témoins : une version remplacée (``superseded``), un brouillon (``draft``) et une note interne publiée.

Ré-exécutable sans doublon : un document déjà importé (même titre + version) est réutilisé ; il n'est réindexé que
s'il n'a pas encore de passages vectorisés avec le modèle courant. Rien n'est supprimé.

Usage (depuis backend/, base migrée + seed ; dans Docker : ``docker compose exec api python -m ...``) :

    python -m scripts.load_rag_corpus --export ./corpus_rag      # écrit les 12 PDF/DOCX, sans toucher la base
    python -m scripts.load_rag_corpus                            # importe + indexe (Ollama + bge-m3)
    python -m scripts.load_rag_corpus --fake-embeddings          # importe + indexe sans serveur (démonstration)
    python -m scripts.load_rag_corpus --no-index                 # importe sans indexer

⚠ Avec ``--fake-embeddings`` dans la base de développement, le worker de synchronisation (``sync-worker``)
retraitera ensuite les documents publiés avec le modèle configuré : sans Ollama, ces traitements échoueront
(ils se relancent avec ``POST /api/v1/synchronisation/traitements/relancer-echecs`` une fois bge-m3 disponible).
"""

import argparse
import sys
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import create_engine, func, select, update
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.storage import LocalDocumentStorage, get_document_storage
from app.models import DocumentChunk, Institution, Program, SourceDocument, User
from app.models.catalog import SourceDocumentStatus
from app.rag.chunking import ChunkingConfig
from app.rag.embeddings import EmbeddingClient
from app.services import documents as docs
from app.services.document_indexing import index_document
from evaluation.rag.corpus import CORPUS, CORPUS_VERSION, CorpusDocument, build_file

ADMIN_EMAIL = "admin@demo.smartcampus.invalid"
INDEXABLE = (SourceDocumentStatus.draft, SourceDocumentStatus.active)


@dataclass(frozen=True)
class LoadedDocument:
    key: str
    document_id: int
    status: str
    visibility: str
    chunks: int
    created: bool


def _existing(db: Session, item: CorpusDocument) -> SourceDocument | None:
    return db.scalars(select(SourceDocument).where(SourceDocument.title == item.title,
                                                   SourceDocument.version == item.version)).first()


def _import(db: Session, admin: User, storage: LocalDocumentStorage, item: CorpusDocument,
            ids: dict[str, int]) -> tuple[int, bool]:
    existing = _existing(db, item)
    if existing is not None:
        return existing.id, False
    upload = docs.UploadedFile(build_file(item), f"{item.key}.{item.fmt}")
    if item.previous_version_of:
        detail = docs.create_new_version(db, admin, storage, ids[item.previous_version_of], upload,
                                         version=item.version)
    else:
        institution_id = (db.scalar(select(Institution.id).where(Institution.code == item.institution))
                          if item.institution else None)
        program_id = (db.scalar(select(Program.id).where(Program.code == item.program_code))
                      if item.program_code else None)
        detail = docs.create_document(db, admin, storage, docs.DocumentInput(
            title=item.title, doc_type=item.doc_type, version=item.version, institution_id=institution_id,
            program_id=program_id, visibility=item.visibility), upload)
    # Corpus FICTIF : marqué comme donnée de démonstration (comme le seed et scripts/rag_demo.py).
    db.execute(update(SourceDocument).where(SourceDocument.id == detail.id).values(is_demo=True))
    db.commit()
    return detail.id, True


def _chunks(db: Session, document_id: int, model: str | None = None) -> int:
    stmt = select(func.count()).select_from(DocumentChunk).where(DocumentChunk.source_document_id == document_id)
    if model is not None:
        stmt = stmt.where(DocumentChunk.embedding_model == model)
    return db.scalar(stmt) or 0


def load_corpus(
    db: Session,
    admin: User,
    storage: LocalDocumentStorage,
    embedder: EmbeddingClient | None,
    *,
    chunking: ChunkingConfig | None = None,
) -> dict[str, LoadedDocument]:
    """Importe (et indexe si ``embedder`` est fourni) les 12 documents ; renvoie l'état final par clé."""
    ids: dict[str, int] = {}
    created: dict[str, bool] = {}
    for item in CORPUS:  # ordre du corpus : la version 2025-2026 précède celle qui la remplace
        document_id, is_new = _import(db, admin, storage, item, ids)
        ids[item.key], created[item.key] = document_id, is_new
        document = db.get(SourceDocument, document_id)
        # Indexer AVANT de publier : une version remplacée ne peut plus être indexée.
        if (embedder is not None and document.status in INDEXABLE
                and not _chunks(db, document_id, embedder.model)):
            index_document(db, document, storage=storage, embedder=embedder, user=admin, config=chunking)
        if item.final in ("published", "superseded") and document.status == SourceDocumentStatus.draft:
            docs.publish_document(db, admin, document_id)
    loaded: dict[str, LoadedDocument] = {}
    for item in CORPUS:
        document = db.get(SourceDocument, ids[item.key])
        db.refresh(document)
        loaded[item.key] = LoadedDocument(item.key, document.id, document.status.value, document.visibility.value,
                                          _chunks(db, document.id), created[item.key])
    return loaded


def export_files(directory: Path) -> list[Path]:
    directory.mkdir(parents=True, exist_ok=True)
    paths = []
    for item in CORPUS:
        path = directory / f"{item.key}.{item.fmt}"
        path.write_bytes(build_file(item))
        paths.append(path)
    return paths


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Corpus d'évaluation RAG FICTIF (SA-57) : import ou export.")
    parser.add_argument("--export", type=Path, help="écrit les fichiers PDF/DOCX dans ce dossier (base intacte)")
    parser.add_argument("--fake-embeddings", action="store_true", help="vecteurs factices, sans serveur")
    parser.add_argument("--no-index", action="store_true", help="importer sans indexer")
    args = parser.parse_args(argv)

    if args.export:
        for path in export_files(args.export):
            print(f"  {path}")
        print(f"{len(CORPUS)} fichiers FICTIFS écrits ({CORPUS_VERSION}).")
        return 0

    from scripts.index_documents import embedder_from_args

    embedder = None if args.no_index else embedder_from_args(args.fake_embeddings)
    with Session(create_engine(get_settings().database_url), expire_on_commit=False) as db:
        admin = db.scalars(select(User).where(User.email == ADMIN_EMAIL)).first()
        if admin is None:
            sys.exit("Compte admin de démonstration introuvable : lancer d'abord le seed (python -m seeds.seed).")
        loaded = load_corpus(db, admin, get_document_storage(), embedder)
    print(f"Corpus {CORPUS_VERSION} ({embedder.model if embedder else 'non indexé'}) :")
    for item in CORPUS:
        doc = loaded[item.key]
        expected = "autorisé" if item.allowed else "témoin : ne doit JAMAIS être renvoyé à un candidat"
        print(f"  #{doc.document_id:<4} {item.key:<14} {doc.status:<10} {doc.visibility:<8} {doc.chunks:>3} passage(s)"
              f"  {'(nouveau)' if doc.created else '(existant)'} — {expected}")
    return 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
