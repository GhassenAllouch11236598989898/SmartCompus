"""SA-71 — moteur de correspondance des matières (sans base de données).

Embeddings SIMULÉS (``FakeEmbeddings`` : un vecteur par mot, similarité = mots communs) et LLM SIMULÉ
(``FakeLLMClient``). Les textes sans rapport ayant ici une similarité proche de 0 (et non 0,45-0,63 comme avec
bge-m3), la calibration est adaptée à ces vecteurs factices ; la calibration par défaut (bge-m3) est vérifiée par le
test ``llm_live`` de tests/test_equivalence_analysis_api.py.
"""

import json
from dataclasses import replace
from decimal import Decimal as D

import pytest

from app.llm.client import FakeLLMClient
from app.rag.embeddings import EmbeddingError, FakeEmbeddings
from app.services.equivalence_matching import METHOD_VERSION, Course, Params, Subject, analyse, title_similarity

ALGO = ("Complexité des algorithmes, listes chaînées, piles, files, arbres binaires de recherche, tas, tables de "
        "hachage, parcours de graphes, algorithmes de tri et de recherche.")
BD = "Modèle relationnel, algèbre relationnelle, langage SQL, normalisation, transactions, contrôle de concurrence."
BIO = "Séquences ADN, banques génomiques, alignement BLAST, annotation des gènes, phylogénie moléculaire."
RESEAUX = "Modèle OSI, protocoles TCP et UDP, adressage IP, routage statique et dynamique, commutation Ethernet."
STATS = "Variables aléatoires, lois usuelles, estimation ponctuelle, intervalles de confiance, tests d'hypothèses."

ALGO_COURSE = Course(1, "Algorithmique et structures de données", "GI101", "S1", ALGO,
                     ("Analyser la complexité des algorithmes", "Utiliser des tables de hachage et des tas",
                      "Parcourir des graphes"), D(6), D(63))
BD_COURSE = Course(2, "Bases de données", "GI102", "S1", BD,
                   ("Concevoir un modèle relationnel normalisé", "Écrire des requêtes SQL",
                    "Gérer des transactions et la concurrence"), D(5), D(42))
RESEAUX_COURSE = Course(3, "Réseaux informatiques", "GI201", "S2", RESEAUX,
                        ("Configurer l'adressage IP et le routage", "Expliquer les protocoles TCP et UDP"),
                        D(5), D(42))
STATS_COURSE = Course(4, "Probabilités et statistiques", "GI203", "S2", STATS,
                      ("Construire des intervalles de confiance", "Réaliser des tests d'hypothèses"), D(4), D(42))


@pytest.fixture
def params() -> Params:
    return replace(Params.from_settings("TN"), similarity_floor=0.15, similarity_ceiling=0.75,
                   competency_floor=0.15, competency_ceiling=0.6, llm_review=False)


def by_course(result) -> dict[int, object]:
    return {r.course.id: r for r in result.courses}


def run(subjects, courses, params, **kwargs):
    return analyse(subjects, courses, params, FakeEmbeddings(), **kwargs)


# ------------------------------------------------------------------------- scénarios de correspondance
def test_identical_subjects_match_strongly(params):
    subject = Subject(10, ALGO_COURSE.name, "INF1", ALGO, ALGO_COURSE.competencies, D(6), D(63))
    (result,) = run([subject], [ALGO_COURSE], params).courses
    assert result.category == "strong" and result.score == 1.0 and result.information_coverage == 1.0
    assert result.uncertainty == "low" and not result.needs_complement
    assert len(result.details["covered_competencies"]) == 3 and result.details["missing_competencies"] == []
    assert result.details["credit_gap"] == 0 and result.details["hours_gap"] == 0


def test_different_titles_with_similar_content_match(params):
    subject = Subject(11, "Algorithmique avancée", "INF201", ALGO.replace("listes chaînées, ", ""),
                      ("Analyser la complexité des algorithmes",), D(6), D(60))
    (result,) = run([subject], [ALGO_COURSE], params).courses
    assert title_similarity(subject.name, ALGO_COURSE.name) < 0.3  # intitulés différents
    assert result.category in ("strong", "partial")
    (matched,) = result.details["matched_subjects"]
    assert matched["paired_by"] == "content" and matched["content_similarity"] > 0.8


def test_similar_titles_with_different_content_do_not_match(params):
    subject = Subject(12, "Base de données biologiques", "BIO210", BIO, (), D(5), D(42))
    result = run([subject], [BD_COURSE], params)
    (course,) = result.courses
    assert title_similarity(subject.name, BD_COURSE.name) >= 0.5  # intitulés proches
    assert course.category == "missing" and course.score == 0 and course.details["matched_subjects"] == []
    assert course.details["close_titles_not_retained"][0]["subject_id"] == 12
    assert "Intitulé proche mais contenu différent" in course.justification
    assert result.summary["unused_subjects"] == [{"subject_id": 12, "name": "Base de données biologiques"}]


def test_partial_pedagogical_match(params):
    partial = ("Modèle relationnel, algèbre relationnelle, langage SQL, tableurs, bureautique, traitement de texte, "
               "présentation assistée.")
    subject = Subject(13, "Informatique de gestion", "GES1", partial, ("Écrire des requêtes SQL",), D(5), D(42))
    (result,) = run([subject], [BD_COURSE], params).courses
    assert result.category == "partial", (result.score, result.details["criteria"])
    assert 0.5 <= result.score < 0.75 and result.needs_complement
    assert "Écrire des requêtes SQL" in [c["competency"] for c in result.details["covered_competencies"]]
    assert "Gérer des transactions et la concurrence" in result.details["missing_competencies"]


def test_completely_missing_course(params):
    subjects = [Subject(14, "Algorithmique", "A1", ALGO, (), D(6), D(63))]
    result = run(subjects, [ALGO_COURSE, STATS_COURSE], params)
    stats = by_course(result)[4]
    assert stats.category == "missing" and stats.counted and stats.needs_complement
    assert stats.details["missing_competencies"] == list(STATS_COURSE.competencies)
    assert result.summary["missing_courses"] == [{"course_id": 4, "code": "GI203",
                                                  "name": "Probabilités et statistiques"}]
    assert "Aucune matière du candidat" in stats.justification


def test_several_subjects_cover_one_target_without_double_counting(params):
    first = Subject(15, "Algorithmique 1", "A1", "Complexité des algorithmes, listes chaînées, piles, files, "
                    "algorithmes de tri et de recherche.", ("Analyser la complexité des algorithmes",), D(3), D(30))
    second = Subject(16, "Algorithmique 2", "A2", "Arbres binaires de recherche, tas, tables de hachage, parcours de "
                     "graphes.", ("Utiliser des tables de hachage et des tas", "Parcourir des graphes"), D(3), D(30))
    (result,) = run([first, second], [ALGO_COURSE], params).courses
    content = result.details["criteria"]["content"]
    assert content["subjects"] == 2 and content["combined"] > content["best_single"]
    assert {m["subject_id"] for m in result.details["matched_subjects"]} == {15, 16}
    assert result.details["criteria"]["credits"]["candidate"] == 6  # 3 + 3
    assert len(result.details["covered_competencies"]) == 3  # chaque compétence comptée une fois
    assert result.category == "strong"


def test_one_subject_shared_between_targets_is_not_counted_twice(params):
    broad = Subject(17, "Informatique fondamentale", "INF0", ALGO + " " + BD, (), D(6), D(60))
    result = run([broad], [ALGO_COURSE, BD_COURSE], params)
    shares = [r.details["matched_subjects"][0] for r in result.courses]
    assert sum(m["share"] for m in shares) == pytest.approx(1.0, abs=1e-3)
    assert sum(m["credits_allocated"] for m in shares) == pytest.approx(6.0, abs=0.02)  # 6 crédits, pas 12
    assert sum(m["hours_allocated"] for m in shares) == pytest.approx(60.0, abs=0.02)


def test_large_credit_and_hour_differences(params):
    subject = Subject(18, ALGO_COURSE.name, "INF1", ALGO, ALGO_COURSE.competencies, D(2), D(14))
    (result,) = run([subject], [ALGO_COURSE], params).courses
    credits, hours = result.details["criteria"]["credits"], result.details["criteria"]["hours"]
    assert credits["ratio"] == pytest.approx(2 / 6, abs=1e-3) and result.details["credit_gap"] == -4
    assert hours["ratio"] == pytest.approx(14 / 63, abs=1e-3) and result.details["hours_gap"] == -49
    assert result.needs_complement and result.score < 1.0
    assert "Crédits : 2 apportés pour 6 attendus" in result.justification


def test_incomplete_information_is_not_scored_zero_or_full(params):
    # Matière du candidat sans contenu : associée par l'intitulé seulement -> informations insuffisantes.
    no_content = Subject(19, "Architecture des réseaux", "R1", None, (), D(4), D(30))
    result = run([no_content], [RESEAUX_COURSE], params)
    (course,) = result.courses
    assert course.category == "insufficient" and course.score is None and not course.counted
    assert course.uncertainty == "high"
    assert any("contenu pédagogique des matières du candidat" in u for u in course.details["unavailable"])
    assert result.coverage_rate is None and result.coverage_low == 0 and result.coverage_high == 100
    # Matière officielle sans compétences ni heures : score calculé sur les seuls critères disponibles.
    bare = replace(BD_COURSE, competencies=(), hours=None)
    subject = Subject(20, "Bases de données", "BD", BD, (), D(5), None)
    (course,) = run([subject], [bare], params).courses
    assert course.details["criteria"]["competencies"]["available"] is False
    assert course.details["criteria"]["hours"]["available"] is False
    assert course.information_coverage == pytest.approx(0.55) and course.uncertainty == "medium"
    assert course.score == 1.0 and course.category == "strong"


def test_credits_from_another_system_are_not_compared(params):
    foreign = replace(params, credits_comparable=False, credits_note="Crédits non comparés : système différent.")
    subject = Subject(21, ALGO_COURSE.name, "INF1", ALGO, ALGO_COURSE.competencies, D(12), D(63))
    result = run([subject], [ALGO_COURSE], foreign)
    (course,) = result.courses
    assert course.details["criteria"]["credits"] == {"available": False, "score": None,
                                                     "reason": "Crédits non comparés : système différent."}
    assert course.information_coverage == pytest.approx(0.85) and result.warnings[0].startswith("Crédits non")
    assert Params.from_settings("FR").credits_comparable is False and Params.from_settings("TN").credits_comparable


def test_global_rate_weighted_by_credits_with_bounds(params):
    subjects = [Subject(22, ALGO_COURSE.name, "A", ALGO, ALGO_COURSE.competencies, D(6), D(63)),
                Subject(23, "Architecture des réseaux", "R", None, (), D(4), D(30))]
    result = run(subjects, [ALGO_COURSE, BD_COURSE, RESEAUX_COURSE, STATS_COURSE], params)
    categories = result.summary["categories"]
    assert categories == {"strong": 1, "partial": 0, "weak": 0, "missing": 2, "insufficient": 1}
    assert result.summary["weighting"] == "credits"
    # Évaluables : algo (6 cr, score 1), BD (5 cr, 0), stats (4 cr, 0) ; non évaluable : réseaux (5 cr).
    assert result.coverage_rate == pytest.approx(6 / 15 * 100, abs=0.01)
    assert result.coverage_low == pytest.approx(6 / 20 * 100, abs=0.01)
    assert result.coverage_high == pytest.approx(11 / 20 * 100, abs=0.01)
    assert result.evaluated_share == 75.0
    # BD et statistiques absentes ; réseaux : 30 h pour 42 attendues (ratio 0,71 < 0,75) même si non évaluable.
    assert {c["course_id"] for c in result.summary["complement_courses"]} == {2, 3, 4}
    assert "décision" in result.summary["disclaimer"]


def test_analysis_is_deterministic(params):
    subjects = [Subject(24, "Algorithmique avancée", "A", ALGO, (), D(6), D(63)),
                Subject(25, "SQL", "B", BD, ("Écrire des requêtes SQL",), D(5), D(40))]
    first = run(subjects, [ALGO_COURSE, BD_COURSE], params)
    second = run(subjects, [ALGO_COURSE, BD_COURSE], params)
    assert [(r.category, r.score, r.details) for r in first.courses] == \
        [(r.category, r.score, r.details) for r in second.courses]
    assert params.as_dict()["method_version"] == METHOD_VERSION


def test_embedding_service_unavailable(params):
    with pytest.raises(EmbeddingError):
        analyse([Subject(26, "A", None, ALGO)], [ALGO_COURSE], params, FakeEmbeddings(fail=True))


# ------------------------------------------------------------------------- avis LLM (simulé)
def _review(**fields) -> str:
    return json.dumps({"covered": [1], "missing": [2, 3], "overlap": "partielle",
                       "justification": "Le SQL est couvert ; les transactions ne le sont pas."} | fields)


def test_llm_review_is_advisory_and_validated(params):
    partial = ("Modèle relationnel, algèbre relationnelle, langage SQL, tableurs, bureautique, traitement de texte, "
               "présentation assistée.")
    subject = Subject(27, "Informatique de gestion", "GES1", partial, ("Écrire des requêtes SQL",), D(5), D(42))
    without = run([subject], [BD_COURSE], params).courses[0]
    llm = FakeLLMClient(responses=[_review(covered=[1, 9])])
    result = run([subject], [BD_COURSE], replace(params, llm_review=True), llm=llm)
    course = result.courses[0]
    assert course.score == without.score and course.category == without.category  # avis sans effet sur le score
    review = course.details["llm_review"]
    assert review["status"] == "ok" and review["overlap"] == "partielle" and review["model"] == "fake-llm"
    assert review["covered"] == ["Concevoir un modèle relationnel normalisé"]  # indice 9 hors limites ignoré
    assert result.llm_model == "fake-llm"
    system, user = llm.calls[0]
    assert "pas une décision" in system.content and "<<<DONNEES" in user.content
    assert "GES1" not in user.content and "5" not in user.content.split("CANDIDAT")[1]  # ni code ni crédits/notes


@pytest.mark.parametrize("llm", [FakeLLMClient(fail=True), FakeLLMClient(responses=["pas du JSON"]),
                                 FakeLLMClient(responses=[json.dumps({"overlap": "énorme", "justification": "x"})])])
def test_llm_unavailable_or_invalid_does_not_change_scores(params, llm):
    partial = "Modèle relationnel, langage SQL, tableurs, bureautique, traitement de texte, présentation assistée."
    subject = Subject(28, "Informatique de gestion", "GES1", partial, (), D(5), D(42))
    without = run([subject], [BD_COURSE], params).courses[0]
    result = run([subject], [BD_COURSE], replace(params, llm_review=True), llm=llm)
    assert result.courses[0].score == without.score
    assert result.courses[0].details["llm_review"] == {"status": "unavailable"}
    assert any("Avis pédagogique du LLM indisponible" in w for w in result.warnings)
