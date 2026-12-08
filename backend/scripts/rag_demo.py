"""SA-46 — documents de test et vérification de la recherche dans la base vectorielle.

1. Importe un petit corpus FICTIF (DEMO) par les services de l'API, dans tous les états possibles :
   publié (IIT, ISB), interne aux équipes, brouillon, retiré, ancienne version remplacée par une nouvelle ;
2. indexe chaque document (texte -> passages -> embeddings -> pgvector) ;
3. pose des questions de candidats et affiche les passages trouvés.

Le script échoue (code 1) si un passage d'un document non publié ou non autorisé ressort.
Ré-exécutable : un document déjà importé (même titre + version) est réutilisé.

Usage (depuis backend/, base migrée + seed) :
    python -m scripts.rag_demo                      # embeddings du serveur configuré (Ollama + bge-m3)
    python -m scripts.rag_demo --fake-embeddings    # sans serveur (vecteurs factices)
    python -m scripts.rag_demo --question "Combien coûte la licence ?"
"""

import argparse
import sys
from dataclasses import dataclass, field

from sqlalchemy import create_engine, func, select, update
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.storage import get_document_storage
from app.models import DocumentChunk, Institution, Program, SourceDocument, User
from app.models.catalog import DocumentVisibility, SourceDocumentStatus, SourceDocumentType
from app.rag.embeddings import EmbeddingClient
from app.rag.vector_store import Audience, search_chunks
from app.services import documents as docs
from app.services.document_indexing import index_document
from scripts.index_documents import embedder_from_args
from scripts.sample_documents import build_docx, build_pdf

ADMIN_EMAIL = "admin@demo.smartcampus.invalid"


@dataclass
class DemoDoc:
    key: str
    title: str
    version: str
    doc_type: SourceDocumentType
    institution: str
    blocks: list
    pdf: bool = False
    visibility: DocumentVisibility = DocumentVisibility.public
    program_code: str | None = None
    final: str = "published"  # published | draft | withdrawn | superseded
    allowed: bool = True      # peut-il être renvoyé au candidat ?
    ids: list[int] = field(default_factory=list)


CORPUS = [
    DemoDoc("guide", "Guide d'admission IIT (DEMO)", "2026-2027", SourceDocumentType.procedure, "IIT", [
        ("h1", "Guide d'admission IIT 2026-2027 (DEMO)"),
        ("p", "Ce guide fictif présente les étapes d'admission à l'Institut International de Technologie."),
        ("h2", "Conditions d'admission"),
        ("p", "Licence : baccalauréat toutes sections scientifiques. Cycle préparatoire : baccalauréat "
              "mathématiques, sciences expérimentales ou technique avec une moyenne d'au moins 12. Cycle ingénieur : "
              "réussite du concours d'entrée ou licence avec mention."),
        ("h2", "Pièces à fournir"),
        ("li", "Relevés de notes du baccalauréat"), ("li", "Copie de la carte d'identité nationale"),
        ("li", "Une photo d'identité récente"), ("li", "Le formulaire de préinscription signé"),
        ("h2", "Calendrier"),
        ("table", [["Étape", "Période"], ["Dépôt des dossiers", "du 1er juillet au 31 août"],
                   ["Entretiens", "septembre"], ["Résultats", "fin septembre"]]),
        ("h2", "Entretien d'admission"),
        ("p", "Chaque candidat passe un entretien de motivation d'une vingtaine de minutes avec un responsable "
              "pédagogique, après un QCM en ligne lié au parcours choisi."),
    ]),
    DemoDoc("brochure_v1", "Brochure Licence en Informatique IIT (DEMO)", "2025-2026",
            SourceDocumentType.programme, "IIT", [
                ("h1", "Licence en Informatique (DEMO)"),
                ("h2", "Frais de scolarité"),
                ("p", "Les frais de scolarité de la licence en informatique s'élèvent à 5 500 TND par an, "
                      "payables en trois tranches."),
            ], pdf=True, program_code="IIT-LIC-INFO", final="superseded", allowed=False),
    DemoDoc("brochure_v2", "Brochure Licence en Informatique IIT (DEMO)", "2026-2027",
            SourceDocumentType.programme, "IIT", [
                ("h1", "Licence en Informatique (DEMO)"),
                ("h2", "Frais de scolarité"),
                ("p", "Les frais de scolarité de la licence en informatique s'élèvent à 5 900 TND par an, "
                      "payables en trois tranches."),
                ("h2", "Débouchés"),
                ("p", "Développeur logiciel, administrateur de bases de données, analyste de données."),
            ], pdf=True, program_code="IIT-LIC-INFO"),
    DemoDoc("faq_isb", "FAQ admissions ISB (DEMO)", "2026-2027", SourceDocumentType.faq, "ISB", [
        ("h1", "Questions fréquentes ISB (DEMO)"),
        ("h2", "Puis-je payer en plusieurs fois ?"),
        ("p", "Oui, les frais de scolarité de l'ISB peuvent être payés en trois tranches."),
        ("h2", "Les stages sont-ils obligatoires ?"),
        ("p", "Oui, un stage de fin d'études de deux mois est obligatoire en licence de gestion."),
    ]),
    DemoDoc("grille_interne", "Grille interne d'évaluation des entretiens IIT (DEMO)", "2026-2027",
            SourceDocumentType.procedure, "IIT", [
                ("h1", "Grille d'évaluation des entretiens (DEMO, usage interne)"),
                ("p", "Barème interne de l'entretien d'admission : motivation 40 %, projet 30 %, "
                      "communication 30 %. Seuil d'admission confidentiel : 12 sur 20."),
            ], pdf=True, visibility=DocumentVisibility.internal, allowed=False),
    DemoDoc("tarifs_brouillon", "Projet de tarifs IIT 2027-2028 (DEMO)", "brouillon",
            SourceDocumentType.programme, "IIT", [
                ("h1", "Projet de tarifs 2027-2028 (DEMO, non validé)"),
                ("p", "Les frais de scolarité de la licence en informatique passeraient à 6 500 TND par an."),
            ], final="draft", allowed=False),
    DemoDoc("stages_retire", "Ancien règlement des stages ISB (DEMO)", "2020", SourceDocumentType.procedure, "ISB", [
        ("h1", "Règlement des stages (DEMO, abrogé)"),
        ("p", "Les stages de l'ISB duraient un mois et n'étaient pas obligatoires."),
    ], pdf=True, final="withdrawn", allowed=False),
]

QUESTIONS = [
    "Combien coûtent les frais de scolarité de la licence en informatique ?",
    "Quelles pièces faut-il fournir pour la préinscription ?",
    "Comment se passe l'entretien d'admission ?",
    "Les stages sont-ils obligatoires à l'ISB ?",
]


def _upload(db: Session, admin: User, item: DemoDoc, *, previous_id: int | None) -> int:
    existing = db.scalars(select(SourceDocument).where(SourceDocument.title == item.title,
                                                       SourceDocument.version == item.version)).first()
    if existing is not None:
        return existing.id
    storage = get_document_storage()
    content = build_pdf(item.blocks) if item.pdf else build_docx(item.blocks)
    upload = docs.UploadedFile(content, f"{item.key}.{'pdf' if item.pdf else 'docx'}")
    if previous_id is not None:
        detail = docs.create_new_version(db, admin, storage, previous_id, upload, version=item.version)
    else:
        institution_id = db.scalar(select(Institution.id).where(Institution.code == item.institution))
        program_id = db.scalar(select(Program.id).where(Program.code == item.program_code)) \
            if item.program_code else None
        detail = docs.create_document(db, admin, storage, docs.DocumentInput(
            title=item.title, doc_type=item.doc_type, version=item.version, institution_id=institution_id,
            program_id=program_id, visibility=item.visibility), upload)
    db.execute(update(SourceDocument).where(SourceDocument.id == detail.id).values(is_demo=True))  # corpus fictif
    db.commit()
    return detail.id


def build_corpus(db: Session, admin: User, embedder: EmbeddingClient) -> dict[int, DemoDoc]:
    by_id: dict[int, DemoDoc] = {}
    previous: int | None = None
    for item in CORPUS:
        document_id = _upload(db, admin, item, previous_id=previous if item.key == "brochure_v2" else None)
        by_id[document_id] = item
        document = db.get(SourceDocument, document_id)
        indexed = db.scalar(select(func.count()).select_from(DocumentChunk).where(
            DocumentChunk.source_document_id == document_id, DocumentChunk.embedding_model == embedder.model))
        if not indexed and document.status in (SourceDocumentStatus.draft, SourceDocumentStatus.active):
            index_document(db, document, storage=get_document_storage(), embedder=embedder)
        if item.final in ("published", "superseded", "withdrawn") and document.status == SourceDocumentStatus.draft:
            docs.publish_document(db, admin, document_id)
        if item.final == "withdrawn":
            docs.withdraw_document(db, admin, document_id)
        previous = document_id if item.key == "brochure_v1" else previous
    return by_id


def show(db: Session, embedder: EmbeddingClient, corpus: dict[int, DemoDoc], question: str,
         audience: Audience) -> bool:
    hits = search_chunks(db, embedder.embed_query(question), model=embedder.model, limit=3, audience=audience)
    print(f"\nQuestion ({audience.value}) : {question}")
    ok = True
    for rank, hit in enumerate(hits, start=1):
        document = db.get(SourceDocument, hit.document_id)
        item = corpus.get(hit.document_id)
        allowed = (document.status == SourceDocumentStatus.active
                   and (audience is Audience.staff or document.visibility == DocumentVisibility.public))
        ok &= allowed
        tag = "OK" if allowed else "INTERDIT"
        print(f"  {rank}. [{tag}] score {hit.score:.3f} | {hit.document_title} ({hit.document_version}, "
              f"{document.status.value}, {document.visibility.value}){' [corpus démo]' if item else ''}")
        print(f"     {hit.section_title or '-'} : {hit.content[:110].replace(chr(10), ' / ')}")
    if not hits:
        print("  (aucun passage)")
    return ok


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Documents de test + vérification de la recherche RAG (SA-46).")
    parser.add_argument("--fake-embeddings", action="store_true", help="vecteurs factices, sans serveur")
    parser.add_argument("--question", action="append", help="question à poser (répétable)")
    args = parser.parse_args(argv)
    embedder = embedder_from_args(args.fake_embeddings)
    with Session(create_engine(get_settings().database_url), expire_on_commit=False) as db:
        admin = db.scalars(select(User).where(User.email == ADMIN_EMAIL)).first()
        if admin is None:
            sys.exit("Compte admin de démonstration introuvable : lancer d'abord le seed (python -m seeds.seed).")
        corpus = build_corpus(db, admin, embedder)
        print(f"Corpus de test ({embedder.model}) :")
        for document_id, item in corpus.items():
            document = db.get(SourceDocument, document_id)
            chunks = db.scalar(select(func.count()).select_from(DocumentChunk)
                               .where(DocumentChunk.source_document_id == document_id))
            expected = ("autorisé" if item.allowed else
                        "équipes seulement, jamais pour un candidat" if item.visibility is DocumentVisibility.internal
                        else "ne doit JAMAIS sortir")
            print(f"  #{document_id:<4} {document.title} ({document.version}) — {document.status.value}, "
                  f"{document.visibility.value}, {chunks} passage(s) : {expected}")
        ok = True
        for question in args.question or QUESTIONS:
            ok &= show(db, embedder, corpus, question, Audience.public)
        ok &= show(db, embedder, corpus, "Comment se passe l'entretien d'admission ?", Audience.staff)
    print("\nRésultat :", "[OK] seuls des documents publiés et autorisés ont été renvoyés." if ok
          else "[ERREUR] un document non autorisé a été renvoyé.")
    return 0 if ok else 1


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
