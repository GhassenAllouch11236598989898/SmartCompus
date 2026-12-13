"""SA-58 — Recherche hybride, enrichissement et banc d'évaluation sur le corpus FICTIF (base de test, annulé)."""

import pytest
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.storage import LocalDocumentStorage
from app.rag.chunking import ChunkingConfig
from app.rag.embeddings import FakeEmbeddings
from app.rag.retrieval import retrieve
from app.rag.vector_store import Audience, search_chunks_lexical
from evaluation.rag import corpus as c
from evaluation.rag.dataset import load_questions
from evaluation.rag.run_rag_eval import (
    BASELINE,
    FAKE_WARNING,
    ChunkingVariant,
    RetrievalConfig,
    best_result,
    evaluate_chunking,
    render_report,
    write_results,
)
from scripts.load_rag_corpus import load_corpus

HYBRID = RetrievalConfig("hybride + enrichissement", search_mode="hybrid", query_expansion=True)


@pytest.fixture
def corpus(db: Session, tmp_path, user_by_email):
    embedder = FakeEmbeddings(dimension=get_settings().embedding_dim)
    loaded = load_corpus(db, user_by_email("admin"), LocalDocumentStorage(tmp_path / "docs"), embedder)
    return loaded, embedder


def test_lexical_search_respects_access_rules(corpus, db: Session):
    loaded, embedder = corpus
    forbidden = {loaded[k].document_id for k in c.FORBIDDEN_KEYS}
    for question in ("frais licence informatique 2025-2026 brouillon génie civil",
                     "note interne revue des recommandations"):
        hits = search_chunks_lexical(db, question, embedder.embed_query(question), model=embedder.model,
                                     limit=50, audience=Audience.public)
        assert hits, question
        assert not forbidden & {h.document_id for h in hits}
    staff = search_chunks_lexical(db, "note interne recommandations", embedder.embed_query("note interne"),
                                  model=embedder.model, limit=50, audience=Audience.staff)
    assert loaded["internal_note"].document_id in {h.document_id for h in staff}
    # Caractères spéciaux : aucune erreur de syntaxe tsquery, aucun résultat parasite.
    assert search_chunks_lexical(db, "' & | ! ( ) :*", [0.0] * embedder.dimension, model=embedder.model) == []


def test_hybrid_and_expansion_never_return_control_documents(corpus, db: Session):
    loaded, embedder = corpus
    forbidden = {loaded[k].document_id for k in c.FORBIDDEN_KEYS}
    for q in load_questions():
        result = retrieve(db, q.question, embedder=embedder, top_k=10, min_score=0.0, search_mode="hybrid",
                          query_expansion=True)
        assert result.search_mode == "hybrid"
        assert not forbidden & {p.document_id for p in result.passages}, q.question_id


def test_hybrid_keeps_the_similarity_threshold(corpus, db: Session):
    _, embedder = corpus
    result = retrieve(db, "frais de la licence en informatique", embedder=embedder, min_score=0.99,
                      search_mode="hybrid")
    assert result.passages == []  # la fusion ne rajoute jamais de passage sous le seuil


def test_retrieve_defaults_come_from_settings(corpus, db: Session):
    _, embedder = corpus
    settings = get_settings()
    result = retrieve(db, "frais de la licence en informatique", embedder=embedder)
    assert result.search_mode == settings.rag_search_mode == "vector"
    assert not settings.rag_query_expansion


def test_evaluation_bench_end_to_end(db: Session, tmp_path, user_by_email):
    embedder = FakeEmbeddings(dimension=get_settings().embedding_dim)
    questions = load_questions()
    variant = ChunkingVariant("passages 1200/150 (actuel)", ChunkingConfig())
    results = evaluate_chunking(db, user_by_email("admin"), embedder, questions, variant, [BASELINE, HYBRID],
                                LocalDocumentStorage(tmp_path / "docs"))
    assert len(results) == 2
    for r in results:
        assert r.summary.questions == len(questions) and r.summary.answerable == 81
        assert r.summary.leaks == 0
        assert 0 <= r.summary.ndcg <= 1 and 0 <= r.summary.hit <= 1
        assert set(r.by_language) == {"fr", "arabizi", "tn_darija", "mixed"}
        assert r.chunks_indexed > 0
    # Avec les embeddings factices, l'enrichissement des questions en dialecte améliore le classement.
    base, hybrid = results
    assert hybrid.summary.hit >= base.summary.hit and hybrid.summary.ndcg >= base.summary.ndcg
    assert best_result(results) is hybrid
    assert best_result(results).summary.correct_abstention >= base.summary.correct_abstention

    report = render_report(results, model=embedder.model, fake=True, questions=len(questions), min_score=0.45)
    assert FAKE_WARNING in report and "| Configuration |" in report
    write_results(results, tmp_path / "out", report, {"model": embedder.model})
    assert (tmp_path / "out" / "rapport.md").read_text(encoding="utf-8") == report
    assert '"configs"' in (tmp_path / "out" / "summary.json").read_text(encoding="utf-8")
