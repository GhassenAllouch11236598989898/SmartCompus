"""SA-71 — API des analyses de correspondance (candidat) : déclenchement, consultation, relance, sécurité.

Base de test réelle (transaction annulée). Programme officiel : matières de DÉMONSTRATION (FICTIVES) seedées pour
IIT-ING-GI. Embeddings SIMULÉS (FakeEmbeddings) et LLM SIMULÉ (FakeLLMClient), sauf le dernier test (marqué
``llm_live``, lancé seulement avec ``LLM_LIVE_TESTS=1``) qui utilise le vrai modèle d'embeddings (bge-m3) et le vrai
LLM.
"""

import os
from decimal import Decimal as D

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import AuditLog, EquivalenceAnalysis, EquivalenceCourseMatch, ProgramCourse
from app.rag.embeddings import FakeEmbeddings, get_embedding_client
from app.services import agent_config
from test_equivalence_api import API, api, audit_actions, llm, new_request, storage  # noqa: F401 (fixtures)

ALGO_DESC = ("Complexité des algorithmes, listes, piles, files, arbres binaires de recherche, tas, tables de hachage, "
             "parcours de graphes, tri et recherche.")
BD_DESC = ("Modèle relationnel, algèbre relationnelle, langage SQL, normalisation, transactions et contrôle de "
           "concurrence.")


@pytest.fixture
def embedder() -> FakeEmbeddings:
    return FakeEmbeddings()


@pytest.fixture
def analysis_api(api, embedder):
    api.app.dependency_overrides[get_embedding_client] = lambda: embedder
    return api


@pytest.fixture
def validated_request(new_request, analysis_api, auth):
    """Demande IIT-ING-GI avec des matières saisies puis validées par le candidat."""
    def _make(who: str = "amine.candidat", subjects: list[dict] | None = None) -> int:
        rid = new_request(who)["id"]
        headers = auth(who)
        for body in subjects if subjects is not None else [
            {"name": "Structures de données et algorithmes", "code": "INF201", "description": ALGO_DESC,
             "credits": 6, "hours": 63},
            {"name": "Bases de données relationnelles", "code": "INF202", "description": BD_DESC, "credits": 5,
             "hours": 42, "competencies": ["Écrire des requêtes SQL"]},
            {"name": "Anglais technique", "description": "Compréhension écrite, rédaction de rapports techniques.",
             "credits": 2, "hours": 21},
        ]:
            r = analysis_api.post(f"{API}/{rid}/matieres", json=body, headers=headers)
            assert r.status_code == 201, r.text
        assert analysis_api.post(f"{API}/{rid}/matieres/validation", headers=headers).status_code == 200
        return rid

    return _make


def analyse(api, auth, rid: int, who: str = "amine.candidat"):
    return api.post(f"{API}/{rid}/correspondances", headers=auth(who))


# ------------------------------------------------------------------------- déclenchement et résultats
def test_analysis_of_validated_subjects_against_official_program(validated_request, analysis_api, auth,
                                                                 db: Session):
    rid = validated_request()
    r = analyse(analysis_api, auth, rid)
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["method_version"] == "sa71-v1" and body["request_id"] == rid and body["stale"] is False
    assert body["target_program"]["code"] == "IIT-ING-GI" and body["academic_year"] == "2026-2027"
    assert body["demo_data"] is True and "DÉMONSTRATION" in body["warnings"][0]
    assert "décision" in body["disclaimer"]
    courses = {c["course"]["code"]: c for c in body["courses"]}
    assert list(courses) == ["GI101", "GI102", "GI103", "GI201", "GI202", "GI203"]
    algo, bd = courses["GI101"], courses["GI102"]
    assert algo["category"] == "strong" and algo["matched_subjects"][0]["name"].startswith("Structures")
    assert bd["category"] in ("strong", "partial") and bd["credit_gap"] == 0 and bd["hours_gap"] == 0
    for code in ("GI103", "GI201", "GI202", "GI203"):  # aucune matière du candidat : manquantes
        assert courses[code]["category"] == "missing" and courses[code]["score"] == 0
        assert courses[code]["needs_complement"] is True and courses[code]["justification"]
    assert body["categories"]["missing"] == 4 and body["weighting"] == "credits"
    assert 0 < body["coverage_rate"] < 50 and body["evaluated_share"] == 100
    assert body["parameters"]["weights"] == {"content": 0.4, "competencies": 0.3, "credits": 0.15, "hours": 0.15}
    assert body["parameters"]["embedding_model"] and body["inputs"]["subjects_validated_at"]

    # Persistance : analyse, correspondances, références des données utilisées, audit.
    analysis = db.get(EquivalenceAnalysis, body["id"])
    assert analysis.equivalence_request_id == rid and len(analysis.matches) == 6
    used = {s["id"] for s in analysis.inputs["subjects"]}
    assert len(used) == 3 and len(analysis.inputs["program_courses"]) == 6
    assert analysis.inputs["source_documents"] and analysis.inputs["origin_country"] == "TN"
    assert audit_actions(db, rid)[-1] == "equivalence.analysis"
    entry = db.scalars(select(AuditLog).where(AuditLog.action == "equivalence.analysis")
                       .order_by(AuditLog.id.desc())).first()
    assert entry.details["analysis_id"] == body["id"] and "coverage_rate" in entry.details


def test_read_endpoints(validated_request, analysis_api, auth):
    rid = validated_request()
    headers = auth("amine.candidat")
    assert analysis_api.get(f"{API}/{rid}/correspondances", headers=headers).json()["error"]["code"] == "no_analysis"
    created = analyse(analysis_api, auth, rid).json()

    latest = analysis_api.get(f"{API}/{rid}/correspondances", headers=headers).json()
    assert latest["id"] == created["id"] and latest["courses"] == created["courses"]
    rate = analysis_api.get(f"{API}/{rid}/correspondances/taux", headers=headers).json()
    assert rate["analysis_id"] == created["id"] and rate["coverage_rate"] == created["coverage_rate"]
    assert rate["coverage_low"] <= rate["coverage_rate"] <= rate["coverage_high"]
    missing = analysis_api.get(f"{API}/{rid}/correspondances/manquantes", headers=headers).json()
    assert {c["code"] for c in missing["missing_courses"]} == {"GI103", "GI201", "GI202", "GI203"}
    assert missing["unused_subjects"] == [{"subject_id": missing["unused_subjects"][0]["subject_id"],
                                           "name": "Anglais technique"}]
    assert any(c["competencies"] for c in missing["missing_competencies"])
    only_missing = analysis_api.get(f"{API}/{rid}/correspondances/matieres", params={"categorie": "missing"},
                                    headers=headers).json()
    assert len(only_missing) == 4 and {c["category"] for c in only_missing} == {"missing"}
    assert analysis_api.get(f"{API}/{rid}/correspondances/matieres", params={"categorie": "excellent"},
                            headers=headers).status_code == 422
    detail = analysis_api.get(f"{API}/{rid}/correspondances/{created['id']}", headers=headers).json()
    assert detail["id"] == created["id"]
    assert analysis_api.get(f"{API}/{rid}/correspondances/999999", headers=headers).status_code == 404


def test_subjects_must_be_validated_first(new_request, analysis_api, auth):
    rid = new_request()["id"]
    headers = auth("amine.candidat")
    analysis_api.post(f"{API}/{rid}/matieres", json={"name": "Bases de données", "description": BD_DESC},
                      headers=headers)
    r = analyse(analysis_api, auth, rid)
    assert r.status_code == 409 and r.json()["error"]["code"] == "subjects_not_validated"


def test_other_candidate_and_other_roles_cannot_access(validated_request, analysis_api, auth):
    rid = validated_request()
    analyse(analysis_api, auth, rid)
    for path in ("", "/taux", "/manquantes", "/matieres", "/historique"):
        r = analysis_api.get(f"{API}/{rid}/correspondances{path}", headers=auth("yasmine.candidat"))
        assert r.status_code == 404, path
    assert analyse(analysis_api, auth, rid, "yasmine.candidat").status_code == 404
    assert analysis_api.post(f"{API}/{rid}/correspondances").status_code == 401
    assert analyse(analysis_api, auth, rid, "responsable.iit").status_code == 403


def test_official_program_unavailable_is_reported(new_request, analysis_api, auth, db: Session, program_id):
    rid = new_request(program="IIT-LIC-INFO")["id"]
    headers = auth("amine.candidat")
    analysis_api.post(f"{API}/{rid}/matieres", json={"name": "Bases de données", "description": BD_DESC},
                      headers=headers)
    analysis_api.post(f"{API}/{rid}/matieres/validation", headers=headers)
    assert db.scalar(select(func.count()).select_from(ProgramCourse)
                     .where(ProgramCourse.program_id == program_id("IIT-LIC-INFO"))) == 0
    r = analyse(analysis_api, auth, rid)
    assert r.status_code == 409 and r.json()["error"]["code"] == "official_program_unavailable"
    assert db.scalar(select(func.count()).select_from(EquivalenceAnalysis)
                     .where(EquivalenceAnalysis.equivalence_request_id == rid)) == 0


def test_disabled_catalogue_source_blocks_analysis(validated_request, analysis_api, auth, db: Session,
                                                   user_by_email):
    rid = validated_request()
    agent_config.set_source(db, "catalogue", False, user_by_email("responsable.iit"))
    r = analyse(analysis_api, auth, rid)
    assert r.status_code == 409 and r.json()["error"]["code"] == "source_disabled"
    agent_config.set_source(db, "catalogue", True, user_by_email("responsable.iit"))
    assert analyse(analysis_api, auth, rid).status_code == 201


def test_embeddings_unavailable(validated_request, analysis_api, auth, embedder, db: Session):
    rid = validated_request()
    embedder.fail = True
    r = analyse(analysis_api, auth, rid)
    assert r.status_code == 503 and r.json()["error"]["code"] == "embeddings_unavailable"
    assert db.scalar(select(func.count()).select_from(EquivalenceAnalysis)
                     .where(EquivalenceAnalysis.equivalence_request_id == rid)) == 0


def test_llm_unavailable_keeps_deterministic_result(validated_request, analysis_api, auth, llm):
    rid = validated_request()
    reference = analyse(analysis_api, auth, rid).json()
    llm.fail = True
    r = analyse(analysis_api, auth, rid)
    assert r.status_code == 201
    body = r.json()
    assert [(c["category"], c["score"]) for c in body["courses"]] == \
        [(c["category"], c["score"]) for c in reference["courses"]]
    assert all(c["llm_review"] in (None, {"status": "unavailable"}) for c in body["courses"])


def test_rerun_after_correction_keeps_history(validated_request, analysis_api, auth, db: Session):
    rid = validated_request()
    headers = auth("amine.candidat")
    first = analyse(analysis_api, auth, rid).json()
    assert {c["course"]["code"]: c["category"] for c in first["courses"]}["GI103"] == "missing"

    # Correction : ajout d'une matière oubliée -> l'analyse devient obsolète tant qu'elle n'est pas relancée.
    r = analysis_api.post(f"{API}/{rid}/matieres", headers=headers, json={
        "name": "Programmation Java", "description": "Classes, objets, encapsulation, héritage, polymorphisme, "
        "interfaces, exceptions, collections.", "credits": 5, "hours": 42})
    assert r.status_code == 201
    assert analysis_api.get(f"{API}/{rid}/correspondances", headers=headers).json()["stale"] is True
    assert analyse(analysis_api, auth, rid).json()["error"]["code"] == "subjects_not_validated"
    analysis_api.post(f"{API}/{rid}/matieres/validation", headers=headers)

    second = analyse(analysis_api, auth, rid).json()
    assert second["id"] != first["id"] and second["stale"] is False
    assert {c["course"]["code"]: c["category"] for c in second["courses"]}["GI103"] != "missing"
    assert second["coverage_rate"] > first["coverage_rate"]
    history = analysis_api.get(f"{API}/{rid}/correspondances/historique", headers=headers).json()
    assert [h["id"] for h in history] == [second["id"], first["id"]]
    assert [h["stale"] for h in history] == [False, True]
    old = analysis_api.get(f"{API}/{rid}/correspondances/{first['id']}", headers=headers).json()
    assert old["coverage_rate"] == first["coverage_rate"] and old["stale"] is True  # ancienne analyse conservée
    assert db.scalar(select(func.count()).select_from(EquivalenceCourseMatch)
                     .join(EquivalenceAnalysis).where(EquivalenceAnalysis.equivalence_request_id == rid)) == 12


def test_openapi_documents_correspondence_routes(analysis_api):
    paths = analysis_api.get("/openapi.json").json()["paths"]
    base = "/api/v1/dossiers/me/equivalences/{request_id}/correspondances"
    for suffix in ("", "/historique", "/matieres", "/taux", "/manquantes", "/{analysis_id}"):
        assert base + suffix in paths
    assert "409" in paths[base]["post"]["responses"] and "503" in paths[base]["post"]["responses"]


# ------------------------------------------------------------------------- vrais modèles
@pytest.mark.llm_live
@pytest.mark.skipif(os.environ.get("LLM_LIVE_TESTS") != "1", reason="LLM_LIVE_TESTS=1 requis (serveur LLM réel)")
def test_real_embeddings_and_llm_review():
    """bge-m3 réel + LLM réel : calibration par défaut, intitulés trompeurs, regroupement, avis LLM consultatif."""
    from app.llm.client import get_llm_client
    from app.services.equivalence_matching import Course, Params, Subject
    from app.services.equivalence_matching import analyse as run_engine

    get_llm_client.cache_clear()
    courses = [
        Course(1, "Algorithmique et structures de données", "GI101", "S1", ALGO_DESC,
               ("Analyser la complexité d'un algorithme", "Choisir une structure de données adaptée"), D(6), D(63)),
        Course(2, "Bases de données", "GI102", "S1", BD_DESC,
               ("Concevoir un schéma relationnel normalisé", "Écrire des requêtes SQL"), D(5), D(42)),
        Course(3, "Programmation orientée objet", "GI103", "S1", "Classes, objets, encapsulation, héritage, "
               "polymorphisme, interfaces, exceptions, collections.",
               ("Concevoir des classes et des interfaces", "Utiliser l'héritage et le polymorphisme"), D(5), D(42)),
        Course(4, "Systèmes d'exploitation", "GI202", "S2", "Processus et threads, ordonnancement, synchronisation, "
               "gestion de la mémoire, mémoire virtuelle, systèmes de fichiers.", (), D(5), D(42)),
    ]
    subjects = [
        Subject(11, "Algorithmique avancée", "INF201", "Complexité des algorithmes, structures de données avancées : "
                "arbres, tas, tables de hachage, graphes ; algorithmes de tri et de recherche.", (), D(6), D(56)),
        Subject(12, "Base de données biologiques", "BIO210", "Recherche de séquences ADN dans les banques "
                "génomiques, alignement BLAST, annotation des gènes.", (), D(4), D(42)),
        Subject(13, "Programmation Java", "INF202", "Syntaxe du langage Java, classes et objets, héritage, "
                "collections, gestion des exceptions.", (), D(5), D(45)),
        Subject(15, "Systèmes d'exploitation 1", "INF203", "Processus, ordonnancement des processus, appels système.",
                (), D(3), D(21)),
        Subject(16, "Systèmes d'exploitation 2", "INF204", "Threads, synchronisation, sémaphores, gestion de la "
                "mémoire et mémoire virtuelle.", (), D(3), D(21)),
    ]
    result = run_engine(subjects, courses, Params.from_settings("TN"), get_embedding_client(), get_llm_client())
    by_code = {r.course.code: r for r in result.courses}
    assert by_code["GI101"].category == "strong"  # intitulés différents, contenu proche
    assert by_code["GI102"].category == "missing"  # intitulé proche, contenu différent
    assert by_code["GI102"].details["close_titles_not_retained"]
    assert by_code["GI103"].category in ("partial", "strong")
    assert {m["subject_id"] for m in by_code["GI202"].details["matched_subjects"]} == {15, 16}
    reviews = [r.details["llm_review"] for r in result.courses if r.details.get("llm_review")]
    assert reviews and all(r["status"] in ("ok", "unavailable") for r in reviews)
