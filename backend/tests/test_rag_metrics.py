"""SA-58 — Métriques du banc RAG, fusion RRF et enrichissement des questions (sans base de données)."""

import math

import pytest

from app.rag.query_rewrite import expand_query, expansion_terms
from app.rag.retrieval import fuse_rrf
from app.rag.vector_store import ChunkHit, lexical_terms
from evaluation.rag.metrics import (
    hit_at_k,
    ndcg_at_k,
    precision_at_k,
    recall_at_k,
    reciprocal_rank,
    score_question,
    summarize,
    summarize_by,
)
from evaluation.rag.run_rag_eval import last_section

REL = {("a", "Frais"): 2, ("a", "Conditions"): 2, ("b", "Offre"): 1}


def test_precision_recall_hit():
    passages = [("a", "Frais"), ("c", "X"), ("b", "Offre"), (None, None), ("a", "Autre")]
    assert precision_at_k(passages, REL, 5) == pytest.approx(2 / 5)
    assert precision_at_k(passages, REL, 1) == 1.0
    assert recall_at_k(passages, REL, 5) == pytest.approx(1 / 2)
    assert recall_at_k(passages + [("a", "Conditions")], REL, 6) == 1.0
    assert hit_at_k(passages, REL, 1) == 1.0
    assert hit_at_k([("b", "Offre")], REL, 1) == 0.0  # une section « complément » ne suffit pas
    assert recall_at_k(passages, {("b", "Offre"): 1}, 5) == 0.0


def test_reciprocal_rank():
    assert reciprocal_rank([("c", "X"), ("b", "Offre")], REL) == 0.5
    assert reciprocal_rank([("c", "X")], REL) == 0.0
    assert reciprocal_rank([], REL) == 0.0


def test_ndcg_hand_computed():
    passages = [("b", "Offre"), ("a", "Frais"), ("a", "Frais")]
    dcg = 1 / math.log2(2) + 3 / math.log2(3) + 0  # doublon compté une seule fois
    idcg = 3 / math.log2(2) + 3 / math.log2(3) + 1 / math.log2(4)
    assert ndcg_at_k(passages, REL, 3) == pytest.approx(dcg / idcg)
    assert ndcg_at_k([("a", "Frais"), ("a", "Conditions"), ("b", "Offre")], REL, 3) == pytest.approx(1.0)
    assert ndcg_at_k([], REL, 3) == 0.0
    assert ndcg_at_k([("a", "Frais")], {}, 3) == 0.0


def test_score_question_and_summary():
    ok = score_question("Q1", "fr", "tuition_fees", True, [("a", "Frais")], REL, {"draft"}, 5, 10.0)
    miss = score_question("Q2", "arabizi", "tuition_fees", True, [], REL, {"draft"}, 5, 20.0)
    abstain = score_question("Q3", "fr", "unanswerable", False, [], {}, {"draft"}, 5, 30.0)
    leak = score_question("Q4", "fr", "restricted", False, [("draft", "S")], {}, {"draft"}, 5, 40.0)
    assert ok.hit == 1.0 and ok.mrr == 1.0 and not ok.abstained
    assert miss.abstained and miss.hit == 0.0
    assert abstain.abstained and abstain.precision is None
    assert leak.leaked == 1 and not leak.abstained

    s = summarize([ok, miss, abstain, leak])
    assert (s.questions, s.answerable) == (4, 2)
    assert s.hit == 0.5 and s.false_abstention == 0.5 and s.correct_abstention == 0.5
    assert s.leaks == 1
    assert s.latency_mean_ms == 25.0 and s.latency_p95_ms == 40.0

    by_lang = summarize_by([ok, miss, abstain, leak], "language")
    assert list(by_lang) == ["arabizi", "fr"]
    assert by_lang["fr"].questions == 3


def test_last_section():
    assert last_section("Licence > Frais de scolarité 2026-2027") == "Frais de scolarité 2026-2027"
    assert last_section("Présentation") == "Présentation"
    assert last_section(None) is None


# ------------------------------------------------------------------ fusion RRF
def _hit(chunk_id: int, score: float) -> ChunkHit:
    return ChunkHit(chunk_id=chunk_id, document_id=1, document_title="T", document_version="v", doc_type="other",
                    institution_code=None, program_id=None, section_title=None, page_number=None,
                    content=f"c{chunk_id}", score=score, metadata=None)


def test_fuse_rrf_rewards_agreement_and_keeps_only_given_hits():
    vector = [_hit(1, 0.9), _hit(2, 0.8), _hit(3, 0.7)]
    lexical = [_hit(2, 0.8), _hit(3, 0.7)]
    fused = fuse_rrf(vector, lexical, k=60)
    assert [h.chunk_id for h in fused] == [2, 3, 1]
    assert {h.chunk_id for h in fused} == {1, 2, 3}
    assert fuse_rrf([], []) == []
    # Égalité de score RRF : la similarité vectorielle départage.
    assert [h.chunk_id for h in fuse_rrf([_hit(5, 0.5)], [_hit(6, 0.6)])] == [6, 5]


# ------------------------------------------------------------------ enrichissement / termes lexicaux
@pytest.mark.parametrize(
    ("question", "expected"),
    [
        ("9adech flous el prépa ?", ["combien", "frais prix", "cycle préparatoire"]),
        ("chnowa chourout bech nod5ol l licence info", ["admission conditions", "conditions", "quoi",
                                                         "informatique"]),
        ("قداش تدوم البريبا ؟", ["combien", "durée", "cycle préparatoire"]),
        ("شنوة الشروط باش ندخل ليسانس انفو", ["admission conditions", "conditions", "licence", "informatique"]),
    ],
)
def test_expansion_terms(question, expected):
    terms = expansion_terms(question)
    assert set(expected) <= set(terms)


def test_expand_query_keeps_the_question_and_ignores_plain_french():
    question = "Quels sont les frais de la licence en informatique ?"
    assert expand_query(question) == question
    expanded = expand_query("9adech flous el prépa ?")
    assert expanded.startswith("9adech flous el prépa ?")
    assert "combien" in expanded and "préparatoire" in expanded
    assert expansion_terms("kif kif") == ["comment"]  # pas de doublon


def test_lexical_terms():
    terms = lexical_terms("Frais d'inscription : 5 900 TND, l'IIT_x & 2026 ; a b frais")
    assert terms == ["frais", "inscription", "900", "tnd", "iitx", "2026"]
    assert lexical_terms("? ! :") == []
    assert len(lexical_terms(" ".join(f"mot{i}" for i in range(100)))) == 32
