"""SA-58 — Banc d'évaluation reproductible de la recherche documentaire RAG.

Pour chaque découpage testé, le corpus FICTIF SA-57 est importé et indexé **dans une transaction annulée à la fin**
(aucune donnée laissée en base, aucun document existant modifié), puis les 93 questions sont posées à
``app.rag.retrieval.retrieve`` — exactement la fonction utilisée par l'API — avec plusieurs configurations :

- découpage : 1200/150 (actuel), 300/60 (fin), 2000/200 (large) caractères ;
- K = 1, 3, 5, 10 ; seuil de similarité actuel ou nul ;
- recherche vectorielle seule ou hybride (vecteurs + plein texte, fusion RRF) ;
- avec ou sans enrichissement des questions en dialecte (``app/rag/query_rewrite.py``).

Embeddings :
- ``--embeddings fake`` : vecteurs factices par hachage des mots (sans serveur). Résultat = **test fonctionnel
  lexical**, jamais présenté comme une évaluation sémantique ;
- ``--embeddings configured`` : le serveur configuré (Ollama + bge-m3) — évaluation sémantique réelle.

Usage (dans Docker : ``docker compose exec api python -m evaluation.rag.run_rag_eval ...``) :

    python -m evaluation.rag.run_rag_eval --embeddings fake
    python -m evaluation.rag.run_rag_eval --embeddings configured          # nécessite ollama pull bge-m3
    python -m evaluation.rag.run_rag_eval --embeddings fake --quick        # configuration actuelle seulement

Résultats : ``evaluation/rag/results/<horodatage>_<modèle>/`` (``rapport.md`` + ``summary.json``).
"""

import argparse
import json
import os
import sys
import tempfile
import time
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.storage import LocalDocumentStorage
from app.models import User
from app.rag.chunking import ChunkingConfig
from app.rag.embeddings import EmbeddingClient, FakeEmbeddings
from app.rag.retrieval import retrieve
from evaluation.rag.corpus import CORPUS_VERSION, FORBIDDEN_KEYS
from evaluation.rag.dataset import RagQuestion, load_questions
from evaluation.rag.metrics import QuestionScore, Summary, score_question, summarize, summarize_by
from scripts.load_rag_corpus import ADMIN_EMAIL, load_corpus

RESULTS_DIR = Path(__file__).parent / "results"
FAKE_WARNING = ("TEST FONCTIONNEL LEXICAL — embeddings factices (hachage des mots, sans serveur). Ces chiffres "
                "valident le banc et comparent les stratégies sur le vocabulaire commun ; ils ne mesurent PAS la "
                "qualité sémantique de bge-m3.")


@dataclass(frozen=True)
class RetrievalConfig:
    name: str
    top_k: int = 5
    min_score: float | None = None  # None = seuil de la configuration (RAG_MIN_SCORE)
    search_mode: str = "vector"
    query_expansion: bool = False


@dataclass(frozen=True)
class ChunkingVariant:
    name: str
    config: ChunkingConfig


@dataclass
class ConfigResult:
    chunking: str
    retrieval: RetrievalConfig
    chunks_indexed: int
    summary: Summary
    by_language: dict[str, Summary]
    by_category: dict[str, Summary]
    scores: list[QuestionScore]

    @property
    def label(self) -> str:
        return f"{self.chunking} · {self.retrieval.name}"


BASELINE = RetrievalConfig("actuel : vecteurs, K=5, seuil actuel")
RETRIEVAL_CONFIGS = [
    BASELINE,
    RetrievalConfig("vecteurs, K=1", top_k=1),
    RetrievalConfig("vecteurs, K=3", top_k=3),
    RetrievalConfig("vecteurs, K=10", top_k=10),
    RetrievalConfig("vecteurs, K=5, sans seuil", min_score=0.0),
    RetrievalConfig("hybride, K=5", search_mode="hybrid"),
    RetrievalConfig("vecteurs + enrichissement dialecte, K=5", query_expansion=True),
    RetrievalConfig("hybride + enrichissement dialecte, K=5", search_mode="hybrid", query_expansion=True),
    RetrievalConfig("hybride + enrichissement dialecte, K=5, sans seuil", min_score=0.0, search_mode="hybrid",
                    query_expansion=True),
]
CHUNKING_VARIANTS = [
    ChunkingVariant("passages 1200/150 (actuel)", ChunkingConfig(1200, 150, 200)),
    ChunkingVariant("passages 300/60 (fin)", ChunkingConfig(300, 60, 100)),
    ChunkingVariant("passages 2000/200", ChunkingConfig(2000, 200, 300)),
]
# Sur les découpages alternatifs, on compare la configuration actuelle et la plus complète.
ALT_CHUNKING_CONFIGS = [BASELINE, RETRIEVAL_CONFIGS[-2]]


def last_section(section_title: str | None) -> str | None:
    return section_title.split(" > ")[-1] if section_title else None


def evaluate_chunking(
    db: Session,
    admin: User,
    embedder: EmbeddingClient,
    questions: list[RagQuestion],
    variant: ChunkingVariant,
    configs: list[RetrievalConfig],
    storage: LocalDocumentStorage,
) -> list[ConfigResult]:
    """Charge le corpus avec ce découpage (dans la transaction de ``db``) et évalue chaque configuration."""
    loaded = load_corpus(db, admin, storage, embedder, chunking=variant.config)
    key_of = {doc.document_id: key for key, doc in loaded.items()}
    chunks = sum(doc.chunks for doc in loaded.values())
    results = []
    for config in configs:
        scores = []
        for q in questions:
            started = time.perf_counter()
            result = retrieve(db, q.question, embedder=embedder, top_k=config.top_k, min_score=config.min_score,
                              search_mode=config.search_mode, query_expansion=config.query_expansion)  # type: ignore[arg-type]
            latency = (time.perf_counter() - started) * 1000
            passages = [(key_of.get(h.document_id), last_section(h.section_title)) for h in result.passages]
            scores.append(score_question(q.question_id, q.language, q.category, q.answerable, passages,
                                         q.relevance(), FORBIDDEN_KEYS, config.top_k, latency))
        results.append(ConfigResult(variant.name, config, chunks, summarize(scores), summarize_by(scores, "language"),
                                    summarize_by(scores, "category"), scores))
    return results


# ============================================================================ rapport
def _pct(value: float) -> str:
    return f"{value * 100:.1f}"


def _row(label: str, s: Summary, k: int | str = "") -> str:
    return (f"| {label} | {k} | {_pct(s.precision)} | {_pct(s.recall)} | {_pct(s.hit)} | {s.mrr:.3f} | {s.ndcg:.3f} "
            f"| {_pct(s.false_abstention)} | {_pct(s.correct_abstention)} | {s.leaks} | {s.latency_mean_ms:.1f} "
            f"| {s.latency_p95_ms:.1f} |")


HEADER = ("| Configuration | K | P@K % | R@K % | Hit@K % | MRR | NDCG@K | Abst. à tort % | Abst. correcte % | "
          "Fuites | Lat. moy. ms | Lat. p95 ms |\n|---|---|---|---|---|---|---|---|---|---|---|---|")


def best_result(results: list[ConfigResult]) -> ConfigResult:
    """Meilleure configuration à K=5 : NDCG puis rappel, sans aucune fuite et sans dégrader l'abstention.

    Une configuration « sans seuil » renvoie toujours des passages : elle classe mieux mais ne sait plus répondre
    « information non trouvée » ; elle sert à comparer le classement, pas à être retenue.
    """
    floor = results[0].summary.correct_abstention
    candidates = [r for r in results if r.retrieval.top_k == 5 and r.summary.leaks == 0
                  and r.summary.correct_abstention >= floor] or results[:1]
    return max(candidates, key=lambda r: (r.summary.ndcg, r.summary.recall, r.summary.correct_abstention))


def render_report(results: list[ConfigResult], *, model: str, fake: bool, questions: int, min_score: float) -> str:
    baseline, best = results[0], best_result(results)
    lines = [f"# SA-58 — Évaluation de la recherche RAG ({model})", ""]
    if fake:
        lines += [f"> ⚠ **{FAKE_WARNING}**", ""]
    lines += [
        f"- Date : {datetime.now():%Y-%m-%d %H:%M} — corpus `{CORPUS_VERSION}` (FICTIF) — {questions} questions",
        f"- Seuil de similarité actuel (`RAG_MIN_SCORE`) : {min_score}",
        "- Métriques sur les questions avec réponse ; abstention correcte et fuites sur toutes les questions.",
        "", "## Comparaison des configurations", "", HEADER,
    ]
    lines += [_row(f"{r.chunking} · {r.retrieval.name} ({r.chunks_indexed} passages)", r.summary, r.retrieval.top_k)
              for r in results]
    lines += ["", f"**Configuration actuelle** : {baseline.label}", f"**Meilleure (K=5, NDCG)** : {best.label}", ""]
    for title, attr in (("Par langue", "by_language"), ("Par catégorie", "by_category")):
        lines += [f"## {title} — actuelle → meilleure", "",
                  "| Groupe | Questions | Hit@5 % actuel | Hit@5 % meilleur | NDCG actuel | NDCG meilleur |",
                  "|---|---|---|---|---|---|"]
        base_groups, best_groups = getattr(baseline, attr), getattr(best, attr)
        for group, s in base_groups.items():
            b = best_groups[group]
            if s.answerable:
                lines.append(f"| {group} | {s.questions} | {_pct(s.hit)} | {_pct(b.hit)} | {s.ndcg:.3f} | {b.ndcg:.3f} |")
            else:
                lines.append(f"| {group} | {s.questions} | abst. {_pct(s.correct_abstention)} | "
                             f"abst. {_pct(b.correct_abstention)} | — | — |")
        lines.append("")
    unthresholded = [r for r in results if r.retrieval.min_score == 0.0 and r.chunking == baseline.chunking]
    if len(unthresholded) >= 2:
        first, last = unthresholded[0], unthresholded[-1]
        lines += [f"## Classement seul (sans seuil) par langue — {first.retrieval.name} → {last.retrieval.name}", "",
                  "| Langue | Hit@5 % | Hit@5 % | MRR | MRR | NDCG | NDCG |", "|---|---|---|---|---|---|---|"]
        for group, s in first.by_language.items():
            b = last.by_language[group]
            lines.append(f"| {group} | {_pct(s.hit)} | {_pct(b.hit)} | {s.mrr:.3f} | {b.mrr:.3f} | {s.ndcg:.3f} "
                         f"| {b.ndcg:.3f} |")
        lines.append("")
    misses = [s.question_id for s in best.scores if s.answerable and not s.hit]
    lines += ["## Questions sans section essentielle trouvée (meilleure configuration)", "",
              ", ".join(misses) or "aucune", ""]
    return "\n".join(lines)


def write_results(results: list[ConfigResult], out_dir: Path, report: str, meta: dict) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "rapport.md").write_text(report, encoding="utf-8")
    payload = {"meta": meta, "configs": [
        {"chunking": r.chunking, "retrieval": asdict(r.retrieval), "chunks_indexed": r.chunks_indexed,
         "summary": asdict(r.summary), "by_language": {k: asdict(v) for k, v in r.by_language.items()},
         "by_category": {k: asdict(v) for k, v in r.by_category.items()},
         "scores": [asdict(s) for s in r.scores]} for r in results]}
    (out_dir / "summary.json").write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")


# ============================================================================ exécution
def run(database_url: str, embedder: EmbeddingClient, questions: list[RagQuestion], *, quick: bool) -> list[ConfigResult]:
    engine = create_engine(database_url)
    variants = CHUNKING_VARIANTS[:1] if quick else CHUNKING_VARIANTS
    results: list[ConfigResult] = []
    try:
        for index, variant in enumerate(variants):
            configs = ([BASELINE] if quick else RETRIEVAL_CONFIGS) if index == 0 else ALT_CHUNKING_CONFIGS
            with engine.connect() as conn, tempfile.TemporaryDirectory() as tmp:
                trans = conn.begin()
                db = Session(bind=conn, join_transaction_mode="create_savepoint", expire_on_commit=False)
                try:
                    admin = db.scalars(select(User).where(User.email == ADMIN_EMAIL)).first()
                    if admin is None:
                        sys.exit("Compte admin de démonstration introuvable : lancer le seed.")
                    print(f"- {variant.name} : chargement + {len(configs)} configuration(s)...", flush=True)
                    results += evaluate_chunking(db, admin, embedder, questions, variant, configs,
                                                 LocalDocumentStorage(Path(tmp)))
                finally:
                    db.close()
                    trans.rollback()  # rien n'est conservé en base
    finally:
        engine.dispose()
    return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Banc d'évaluation de la recherche RAG (SA-58).")
    parser.add_argument("--embeddings", choices=["fake", "configured"], required=True)
    parser.add_argument("--database-url", default=os.environ.get("TEST_DATABASE_URL") or get_settings().database_url,
                        help="base migrée + seed (défaut : TEST_DATABASE_URL) ; tout est annulé à la fin")
    parser.add_argument("--output", type=Path, default=RESULTS_DIR)
    parser.add_argument("--limit", type=int, help="nombre de questions (essai rapide)")
    parser.add_argument("--quick", action="store_true", help="configuration actuelle seulement")
    args = parser.parse_args(argv)

    settings = get_settings()
    if args.embeddings == "fake":
        embedder: EmbeddingClient = FakeEmbeddings(dimension=settings.embedding_dim)
    else:
        from scripts.index_documents import embedder_from_args

        embedder = embedder_from_args(False)
    questions = load_questions()[: args.limit] if args.limit else load_questions()
    results = run(args.database_url, embedder, questions, quick=args.quick)
    fake = args.embeddings == "fake"
    report = render_report(results, model=embedder.model, fake=fake, questions=len(questions),
                           min_score=settings.rag_min_score)
    out_dir = args.output / f"{datetime.now():%Y%m%d-%H%M%S}_{embedder.model.replace(':', '-')}"
    write_results(results, out_dir, report, {"model": embedder.model, "fake_embeddings": fake,
                                             "corpus": CORPUS_VERSION, "questions": len(questions),
                                             "min_score": settings.rag_min_score,
                                             "warning": FAKE_WARNING if fake else None})
    print(report)
    print(f"\nRésultats : {out_dir}")
    return 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
