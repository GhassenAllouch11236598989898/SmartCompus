"""SA-72 — rapport d'équivalence et décision humaine (candidat, responsable, agent, base de données).

Base de test réelle (transaction annulée). Les analyses SA-71 utilisées ici reposent sur des embeddings SIMULÉS
(FakeEmbeddings) et un LLM SIMULÉ (FakeLLMClient) ; le rapport ne fait appel à aucun modèle (simple instantané).
"""

import pytest
from psycopg import errors as pg
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Session

from app.agents.tools.registry import REGISTRY
from app.core.errors import ForbiddenError
from app.models import (
    AuditLog,
    EquivalenceReport,
    EquivalenceRequest,
    ProgramCourse,
    Role,
    StatusHistory,
    User,
    UserRole,
)
from app.models.agent import AgentActionType
from app.models.applications import EquivalenceReportStatus
from app.models.identity import RoleCode
from app.services import equivalence_reports as reports
from test_equivalence_analysis_api import (  # noqa: F401 (fixtures)
    BD_DESC,
    analyse,
    analysis_api,
    embedder,
    validated_request,
)
from test_equivalence_api import (  # noqa: F401 (fixtures)
    API,
    DOCX_MIME,
    PDF_MIME,
    api,
    extract,
    llm,
    new_request,
    storage,
    syllabus_docx,
    transcript_pdf,
    upload,
)

REVIEW = "/api/v1/equivalences/rapports"
JUSTIFICATION = "Contenus et compétences du programme couverts ; écarts mineurs acceptables."


@pytest.fixture
def ready(validated_request, analysis_api, auth):
    """Demande validée et analysée ; renvoie son identifiant."""
    def _make(who: str = "amine.candidat") -> int:
        rid = validated_request(who)
        assert analyse(analysis_api, auth, rid, who).status_code == 201
        return rid

    return _make


def generate(api, auth, rid: int, who: str = "amine.candidat"):
    return api.post(f"{API}/{rid}/rapports", headers=auth(who))


def decide(api, auth, report_id: int, action: str = "validation", who: str = "responsable.iit",
           justification: str = JUSTIFICATION):
    return api.post(f"{REVIEW}/{report_id}/{action}", json={"justification": justification}, headers=auth(who))


def history_of(db: Session, entity_type: str, entity_id: int) -> list[tuple[str | None, str, int | None]]:
    rows = db.scalars(select(StatusHistory).where(StatusHistory.entity_type == entity_type,
                                                  StatusHistory.entity_id == entity_id).order_by(StatusHistory.id))
    return [(r.old_status, r.new_status, r.changed_by) for r in rows]


def report_actions(db: Session, report_id: int) -> list[str]:
    return list(db.scalars(select(AuditLog.action).where(AuditLog.entity_type == "equivalence_reports",
                                                         AuditLog.entity_id == report_id).order_by(AuditLog.id)))


# ------------------------------------------------------------------------- génération
def test_report_generated_from_valid_analysis(ready, analysis_api, auth, db: Session, user_by_email):
    rid = ready()
    headers = auth("amine.candidat")
    analysis = analysis_api.get(f"{API}/{rid}/correspondances", headers=headers).json()
    r = generate(analysis_api, auth, rid)
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["status"] == "pending_review" and body["status_label"] == "À examiner"
    assert body["version"] == 1 and body["analysis_id"] == analysis["id"] and body["obsolete"] is False
    assert body["decision"] is None and "décision" in body["nature"]
    content = body["content"]

    # Scores repris de SA-71 sans recalcul.
    assert content["courses"] == analysis["courses"]
    assert content["global"]["coverage_rate"] == analysis["coverage_rate"] == body["coverage_rate"]
    assert content["global"]["categories"] == analysis["categories"]
    assert content["analysis"]["id"] == analysis["id"]
    assert content["analysis"]["method_version"] == "sa71-v1" and content["analysis"]["created_at"]
    assert content["analysis"]["parameters"] == analysis["parameters"]

    # Contenu demandé : dossier, origine, cible, matières, écarts, compléments, incertitudes, justifications.
    assert content["origin"] == {"diploma": "Licence (L2) Informatique", "specialty": "Informatique",
                                 "institution": "Faculté des sciences (FICTIF)", "country": "TN",
                                 "level": "bac_plus_2"}
    assert content["target"]["program"]["code"] == "IIT-ING-GI"
    assert content["target"]["requested_entry_level"] == "1ère année cycle ingénieur"
    assert {s["name"] for s in content["candidate_academic"]["subjects"]} == {
        "Structures de données et algorithmes", "Bases de données relationnelles", "Anglais technique"}
    assert {c["code"] for c in content["missing_courses"]} == {"GI103", "GI201", "GI202", "GI203"}
    assert content["complement_courses"] and content["competencies"]["missing"]
    assert content["uncertainties"]["warnings"][0].startswith("Programme officiel de DÉMONSTRATION")
    assert len(content["justifications"]) == 6 and all(j["justification"] for j in content["justifications"])
    assert content["documents"] == []  # matières saisies : aucune pièce

    # Persistance, audit, historique d'état (créateur = candidat).
    report = db.get(EquivalenceReport, body["id"])
    assert report.equivalence_request_id == rid and report.content == content
    assert report_actions(db, body["id"]) == ["equivalence.report_generate"]
    assert history_of(db, "equivalence_reports", body["id"]) == [
        (None, "pending_review", user_by_email("amine.candidat").id)]
    latest = analysis_api.get(f"{API}/{rid}/rapports", headers=headers).json()
    assert latest["id"] == body["id"] and latest["content"] == content
    assert analysis_api.get(f"{API}/{rid}/rapports/{body['id']}", headers=headers).json()["id"] == body["id"]


def test_generation_refused_without_analysis(validated_request, analysis_api, auth):
    rid = validated_request()
    r = generate(analysis_api, auth, rid)
    assert r.status_code == 409 and r.json()["error"]["code"] == "no_analysis"
    r = analysis_api.get(f"{API}/{rid}/rapports", headers=auth("amine.candidat"))
    assert r.status_code == 404 and r.json()["error"]["code"] == "no_report"
    decision = analysis_api.get(f"{API}/{rid}/decision", headers=auth("amine.candidat")).json()
    assert decision["decided"] is False and decision["decision"] is None


def test_generation_refused_for_stale_analysis_or_twice(ready, analysis_api, auth):
    rid = ready()
    assert generate(analysis_api, auth, rid).status_code == 201
    r = generate(analysis_api, auth, rid)
    assert r.status_code == 409 and r.json()["error"]["code"] == "report_already_generated"
    analysis_api.post(f"{API}/{rid}/matieres", json={"name": "Physique"}, headers=auth("amine.candidat"))
    r = generate(analysis_api, auth, rid)
    assert r.status_code == 409 and r.json()["error"]["code"] == "analysis_stale"


# ------------------------------------------------------------------------- examen par le responsable
def test_pending_reports_listed_for_authorized_reviewers_only(ready, analysis_api, auth):
    rid = ready()
    report_id = generate(analysis_api, auth, rid).json()["id"]
    items = analysis_api.get(REVIEW, headers=auth("responsable.iit")).json()
    item = next(i for i in items if i["id"] == report_id)
    assert item["status"] == "pending_review" and item["target_program"]["code"] == "IIT-ING-GI"
    assert item["origin_institution"] == "Faculté des sciences (FICTIF)" and item["categories"]["missing"] == 4
    assert all(i["status"] == "pending_review" for i in items)
    assert report_id not in [i["id"] for i in analysis_api.get(REVIEW, params={"statut": "validated"},
                                                               headers=auth("responsable.iit")).json()]
    # Hors périmètre (ISB) : liste vide, rapport introuvable.
    assert report_id not in [i["id"] for i in analysis_api.get(REVIEW, headers=auth("responsable.isb")).json()]
    assert analysis_api.get(f"{REVIEW}/{report_id}", headers=auth("responsable.isb")).status_code == 404
    assert decide(analysis_api, auth, report_id, who="responsable.isb").status_code == 404
    # Autres rôles.
    assert analysis_api.get(REVIEW).status_code == 401
    for who in ("amine.candidat", "admin", "direction", "responsable.entretien"):
        assert analysis_api.get(REVIEW, headers=auth(who)).status_code == 403, who


def test_reviewer_examines_details_documents_and_observations(new_request, upload, analysis_api, auth, db: Session):
    # Parcours complet SA-70 -> SA-71 -> SA-72 avec de vraies pièces (FICTIVES).
    rid = new_request()["id"]
    headers = auth("amine.candidat")
    assert upload(rid, [("releve.pdf", transcript_pdf(), PDF_MIME)]).status_code == 201
    assert upload(rid, [("descriptif.docx", syllabus_docx(), DOCX_MIME)], document_type="syllabus").status_code == 201
    extract(analysis_api, auth, rid)
    subjects = analysis_api.get(f"{API}/{rid}/matieres", headers=headers).json()["items"]
    bd = next(s for s in subjects if s["name"] == "Bases de données")
    analysis_api.patch(f"{API}/{rid}/matieres/{bd['id']}", json={"description": BD_DESC}, headers=headers)
    assert analysis_api.post(f"{API}/{rid}/matieres/validation", headers=headers).status_code == 200
    analysis = analyse(analysis_api, auth, rid).json()
    report = generate(analysis_api, auth, rid).json()

    content = report["content"]
    assert {s["id"] for s in content["candidate_academic"]["subjects"]} == \
        {s["id"] for s in analysis["inputs"]["subjects"]}  # mêmes matières que l'analyse
    assert {d["file_name"] for d in content["documents"]} == {"releve.pdf", "descriptif.docx"}
    assert all(d["used_for_subjects"] for d in content["documents"])
    assert "storage_key" not in str(content)  # aucun chemin de stockage exposé
    gi102 = next(c for c in content["courses"] if c["course"]["code"] == "GI102")
    assert gi102["category"] != "missing" and gi102["matched_subjects"][0]["subject_id"] == bd["id"]

    detail = analysis_api.get(f"{REVIEW}/{report['id']}", headers=auth("responsable.iit")).json()
    assert detail["candidate_name"] == "Amine Démo" and detail["request_status"] == "submitted"
    assert detail["content"] == content and len(detail["documents"]) == 2
    assert [v["id"] for v in detail["versions"]] == [report["id"]]
    document = detail["documents"][0]
    r = analysis_api.get(f"{REVIEW}/{report['id']}/documents/{document['id']}/fichier",
                         headers=auth("responsable.iit"))
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    assert r.content[:4] in (b"%PDF", b"PK\x03\x04")
    assert db.scalars(select(AuditLog.action).where(AuditLog.entity_type == "equivalence_documents",
                                                    AuditLog.entity_id == document["id"])).all() == \
        ["equivalence.document_view"]
    assert analysis_api.get(f"{REVIEW}/{report['id']}/documents/{document['id']}/fichier",
                            headers=auth("responsable.isb")).status_code == 404

    r = analysis_api.post(f"{REVIEW}/{report['id']}/observations", json={"content": "Vérifier le volume de TP."},
                          headers=auth("responsable.iit"))
    assert r.status_code == 201 and r.json()["author"]["full_name"] == "Responsable IIT Démo"
    assert analysis_api.post(f"{REVIEW}/{report['id']}/observations", json={"content": "  "},
                             headers=auth("responsable.iit")).status_code == 422
    detail = analysis_api.get(f"{REVIEW}/{report['id']}", headers=auth("responsable.iit")).json()
    assert [o["content"] for o in detail["observations"]] == ["Vérifier le volume de TP."]
    own = analysis_api.get(f"{API}/{rid}/rapports", headers=headers).json()
    assert "observations" not in own  # observations internes non visibles du candidat

    # Décision et cohérence finale du parcours.
    assert decide(analysis_api, auth, report["id"]).status_code == 200
    final = analysis_api.get(f"{API}/{rid}", headers=headers).json()
    assert final["status"] == "accepted" and final["editable"] is False and final["review_comment"] == JUSTIFICATION


def test_validation_by_authorized_reviewer(ready, analysis_api, auth, db: Session, user_by_email):
    rid = ready()
    report_id = generate(analysis_api, auth, rid).json()["id"]
    reviewer = user_by_email("responsable.iit")
    r = decide(analysis_api, auth, report_id)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "validated" and body["status_label"] == "Validé" and body["request_status"] == "accepted"
    decision = body["decision"]
    assert decision["kind"] == "human_decision" and decision["decision"] == "validated"
    assert decision["justification"] == JUSTIFICATION and decision["decided_at"]
    assert decision["decided_by"] == {"id": reviewer.id, "full_name": "Responsable IIT Démo"}
    assert body["content"]["global"]["coverage_rate"] == body["coverage_rate"]  # résultat indicatif inchangé

    request = db.get(EquivalenceRequest, rid)
    db.refresh(request)
    assert request.status.value == "accepted" and request.reviewed_by == reviewer.id
    assert request.reviewed_at is not None and request.review_comment == JUSTIFICATION
    report = db.get(EquivalenceReport, report_id)
    db.refresh(report)
    assert report.decided_by == reviewer.id and report.decision_justification == JUSTIFICATION

    # Le candidat voit la décision et sa motivation, sans l'identité du responsable.
    seen = analysis_api.get(f"{API}/{rid}/decision", headers=auth("amine.candidat")).json()
    assert seen["decided"] is True and seen["request_status"] == "accepted"
    assert seen["decision"]["justification"] == JUSTIFICATION and seen["decision"]["decided_by"] is None
    by_reviewer = analysis_api.get(f"{REVIEW}/{report_id}/decision", headers=auth("responsable.iit")).json()
    assert by_reviewer["decision"]["decided_by"]["id"] == reviewer.id

    # Traçabilité : audit et historique des statuts (rapport et demande) au nom du responsable.
    assert report_actions(db, report_id) == ["equivalence.report_generate", "equivalence.report_validate"]
    assert history_of(db, "equivalence_reports", report_id)[-1] == ("pending_review", "validated", reviewer.id)
    assert history_of(db, "equivalence_requests", rid)[-1] == ("submitted", "accepted", reviewer.id)

    # Décision définitive : ni seconde décision, ni nouveau rapport, ni modification du dossier.
    again = decide(analysis_api, auth, report_id, "refus")
    assert again.status_code == 409 and again.json()["error"]["code"] == "report_already_decided"
    assert generate(analysis_api, auth, rid).json()["error"]["code"] == "request_already_decided"
    r = analysis_api.post(f"{API}/{rid}/matieres", json={"name": "Physique"}, headers=auth("amine.candidat"))
    assert r.status_code == 409


def test_rejection_requires_justification(ready, analysis_api, auth, db: Session):
    rid = ready()
    report_id = generate(analysis_api, auth, rid).json()["id"]
    assert analysis_api.post(f"{REVIEW}/{report_id}/refus", json={}, headers=auth("responsable.iit")).status_code == 422
    assert decide(analysis_api, auth, report_id, "refus", justification="Non.").status_code == 422
    assert analysis_api.post(f"{REVIEW}/{report_id}/refus", headers=auth("responsable.iit"),
                             json={"justification": JUSTIFICATION, "score": 1}).status_code == 422
    reason = "Quatre matières fondamentales du programme ne sont couvertes par aucune matière du candidat."
    r = decide(analysis_api, auth, report_id, "refus", justification=reason)
    assert r.status_code == 200
    assert r.json()["status"] == "rejected" and r.json()["request_status"] == "rejected"
    seen = analysis_api.get(f"{API}/{rid}/decision", headers=auth("amine.candidat")).json()
    assert seen["decision"]["decision"] == "rejected" and seen["decision"]["justification"] == reason
    assert report_actions(db, report_id)[-1] == "equivalence.report_reject"


def test_candidate_cannot_decide_or_change_scores(ready, analysis_api, auth):
    rid = ready()
    report_id = generate(analysis_api, auth, rid).json()["id"]
    for action in ("validation", "refus"):
        r = decide(analysis_api, auth, report_id, action, who="amine.candidat")
        assert r.status_code == 403 and r.json()["error"]["code"] == "forbidden"
    assert analysis_api.post(f"{REVIEW}/{report_id}/observations", json={"content": "x"},
                             headers=auth("amine.candidat")).status_code == 403
    for method in ("patch", "put", "delete"):  # aucune route de modification du rapport ou des scores
        r = getattr(analysis_api, method)(f"{API}/{rid}/rapports/{report_id}", headers=auth("amine.candidat"))
        assert r.status_code == 405, method
    assert analysis_api.get(f"{API}/{rid}/rapports", headers=auth("amine.candidat")).json()["status"] == \
        "pending_review"


def test_ai_agent_can_never_take_the_decision(ready, analysis_api, auth, db: Session):
    rid = ready()
    report_id = generate(analysis_api, auth, rid).json()["id"]
    # 1. Aucun outil ni action de l'agent ne vise les rapports ou décisions d'équivalence.
    assert not [name for name in REGISTRY.names if "equivalence" in name or "rapport" in name]
    assert {t.value for t in AgentActionType} == {"preinscription", "appointment"}
    # 2. Service : un compte de service (agent IA), même doté d'un rôle de responsable, est refusé.
    role = db.scalars(select(Role).where(Role.code == RoleCode.responsable_iit)).one()
    bot = User(email="agent-ia-sa72@demo.smartcampus.invalid", full_name="Agent IA", is_service_account=True,
               is_demo=True)
    db.add(bot)
    db.flush()
    db.add(UserRole(user_id=bot.id, role_id=role.id))
    db.flush()
    db.refresh(bot)
    with pytest.raises(ForbiddenError):
        reports.decide(db, bot, report_id, EquivalenceReportStatus.validated, JUSTIFICATION)
    # 3. Base : le trigger refuse toute décision dont l'auteur n'est pas un responsable humain actif.
    with pytest.raises(DBAPIError) as exc:
        with db.begin_nested():
            db.execute(text("UPDATE equivalence_reports SET status = 'validated', decided_by = :bot, "
                            "decided_at = now(), decision_justification = :j WHERE id = :id"),
                       {"bot": bot.id, "j": JUSTIFICATION, "id": report_id})
    assert isinstance(exc.value.orig, pg.CheckViolation)
    db.expire_all()
    assert db.get(EquivalenceReport, report_id).status == EquivalenceReportStatus.pending_review


def test_other_candidate_cannot_access_reports(ready, analysis_api, auth):
    rid = ready()
    report_id = generate(analysis_api, auth, rid).json()["id"]
    for path in ("/rapports", "/rapports/historique", f"/rapports/{report_id}", "/decision"):
        assert analysis_api.get(f"{API}/{rid}{path}", headers=auth("yasmine.candidat")).status_code == 404, path
    assert generate(analysis_api, auth, rid, "yasmine.candidat").status_code == 404
    assert analysis_api.get(f"{API}/{rid}/rapports").status_code == 401
    assert analysis_api.get(f"{API}/{rid}/rapports", headers=auth("responsable.iit")).status_code == 403


# ------------------------------------------------------------------------- versions et obsolescence
def test_new_version_after_correction_and_obsolete_report(ready, analysis_api, auth, db: Session):
    rid = ready()
    headers = auth("amine.candidat")
    first = generate(analysis_api, auth, rid).json()

    # Correction du dossier : la version 1 devient obsolète et ne peut plus être décidée.
    r = analysis_api.post(f"{API}/{rid}/matieres", headers=headers, json={
        "name": "Programmation Java", "description": "Classes, objets, encapsulation, héritage, polymorphisme, "
        "interfaces, exceptions, collections.", "credits": 5, "hours": 42})
    assert r.status_code == 201
    stale = analysis_api.get(f"{API}/{rid}/rapports", headers=headers).json()
    assert stale["obsolete"] is True and any("matières" in m for m in stale["obsolete_reasons"])
    r = decide(analysis_api, auth, first["id"])
    assert r.status_code == 409 and r.json()["error"]["code"] == "report_obsolete"
    assert r.json()["error"]["details"]["reasons"]

    # Nouvelle validation, nouvelle analyse, nouvelle version.
    analysis_api.post(f"{API}/{rid}/matieres/validation", headers=headers)
    analyse(analysis_api, auth, rid)
    second = generate(analysis_api, auth, rid).json()
    assert second["version"] == 2 and second["obsolete"] is False and second["analysis_id"] != first["analysis_id"]
    assert second["coverage_rate"] > first["coverage_rate"]
    history = analysis_api.get(f"{API}/{rid}/rapports/historique", headers=headers).json()
    assert [(h["version"], h["obsolete"]) for h in history] == [(2, False), (1, True)]
    reasons = history[1]["obsolete_reasons"]
    assert "Une version plus récente du rapport existe." in reasons
    old = analysis_api.get(f"{API}/{rid}/rapports/{first['id']}", headers=headers).json()
    assert old["content"] == first["content"]  # version précédente conservée intacte
    listed = [i["id"] for i in analysis_api.get(REVIEW, headers=auth("responsable.iit")).json()]
    assert first["id"] in listed and second["id"] in listed

    assert decide(analysis_api, auth, second["id"]).status_code == 200
    r = decide(analysis_api, auth, first["id"], "refus")  # décision contradictoire sur l'ancienne version
    assert r.status_code == 409 and r.json()["error"]["code"] == "request_already_decided"


def test_official_program_change_makes_report_obsolete(ready, analysis_api, auth, db: Session, program_id):
    rid = ready()
    report_id = generate(analysis_api, auth, rid).json()["id"]
    course = db.scalars(select(ProgramCourse).where(ProgramCourse.program_id == program_id("IIT-ING-GI"))
                        .order_by(ProgramCourse.id)).first()
    course.hours = course.hours + 1
    db.commit()
    r = decide(analysis_api, auth, report_id)
    assert r.status_code == 409 and r.json()["error"]["code"] == "report_obsolete"
    assert any("programme officiel" in m for m in r.json()["error"]["details"]["reasons"])


# ------------------------------------------------------------------------- garde-fous en base
def test_database_guards_on_reports(ready, analysis_api, auth, db: Session, user_by_email):
    rid = ready()
    report_id = generate(analysis_api, auth, rid).json()["id"]
    statements = [  # contenu figé ; transition directe vers un état inconnu ; observation modifiée
        ("UPDATE equivalence_reports SET content = '{\"courses\": []}' WHERE id = :id", pg.RestrictViolation),
        ("UPDATE equivalence_reports SET version = 7 WHERE id = :id", pg.RestrictViolation),
        ("UPDATE equivalence_reports SET status = 'validated' WHERE id = :id", pg.CheckViolation),
        # Suppression : refusée dès les droits du rôle applicatif (pas de DELETE), puis par trigger.
        ("DELETE FROM equivalence_reports WHERE id = :id", (pg.InsufficientPrivilege, pg.RestrictViolation)),
    ]
    for sql, error in statements:
        with pytest.raises(DBAPIError) as exc:
            with db.begin_nested():
                db.execute(text(sql), {"id": report_id})
        assert isinstance(exc.value.orig, error), sql

    analysis_api.post(f"{REVIEW}/{report_id}/observations", json={"content": "Note"}, headers=auth("responsable.iit"))
    with pytest.raises(DBAPIError) as exc:
        with db.begin_nested():
            db.execute(text("UPDATE equivalence_report_observations SET content = 'x' WHERE report_id = :id"),
                       {"id": report_id})
    assert isinstance(exc.value.orig, pg.RestrictViolation)

    assert decide(analysis_api, auth, report_id).status_code == 200
    with pytest.raises(DBAPIError) as exc:  # décision non modifiable
        with db.begin_nested():
            db.execute(text("UPDATE equivalence_reports SET status = 'rejected' WHERE id = :id"), {"id": report_id})
    assert isinstance(exc.value.orig, pg.RestrictViolation)

    # Une seule décision par demande, même en contournant le service (décisions concurrentes).
    report = db.get(EquivalenceReport, report_id)
    other = EquivalenceReport(equivalence_request_id=rid, analysis_id=_new_analysis(analysis_api, auth, rid),
                              version=2, status=EquivalenceReportStatus.rejected, content={"x": 1},
                              generated_by=report.generated_by, decided_by=user_by_email("responsable.iit").id,
                              decided_at=report.decided_at, decision_justification=JUSTIFICATION)
    with pytest.raises(IntegrityError):
        with db.begin_nested():
            db.add(other)
            db.flush()


def _new_analysis(api, auth, rid: int) -> int:
    r = analyse(api, auth, rid)
    assert r.status_code == 201
    return r.json()["id"]


def test_openapi_documents_report_routes(analysis_api):
    spec = analysis_api.get("/openapi.json").json()
    paths = spec["paths"]
    base = "/api/v1/dossiers/me/equivalences/{request_id}"
    for path in ("/rapports", "/rapports/historique", "/rapports/{report_id}", "/decision"):
        assert base + path in paths
    for path in ("", "/{report_id}", "/{report_id}/documents/{document_id}/fichier", "/{report_id}/observations",
                 "/{report_id}/validation", "/{report_id}/refus", "/{report_id}/decision"):
        assert REVIEW + path in paths, path
    validation = paths[REVIEW + "/{report_id}/validation"]["post"]
    assert validation["tags"] == ["Rapports d'équivalence (responsable)"] and "409" in validation["responses"]
