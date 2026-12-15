"""SA-78 / SA-79 / SA-80 — entretien intelligent : banque de questions, entretien interactif, rapport de compétences.

Base PostgreSQL réelle (transaction annulée) ; LLM factice (réponses scriptées, indisponibilité simulée).
Seed : yasmine.candidat a une préinscription SOUMISE en Licence Informatique (IIT) ; karim.candidat n'en a aucune.
"""

import json
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.llm.client import FakeLLMClient, get_llm_client
from app.main import create_app
from app.models import (
    AuditLog,
    CompetencyReport,
    InterviewAnswer,
    InterviewQuestion,
    InterviewSession,
    Notification,
    StatusHistory,
)
from app.services import interview_evaluation as evaluation

BANK = "/api/v1/entretiens/banque"
MINE = "/api/v1/dossiers/me/entretiens"
REPORTS = "/api/v1/entretiens/rapports"

GOOD_ANSWER = ("J'ai choisi cette formation car elle mène au métier de développeur, qui est mon projet. "
               "Le contenu de la formation, avec ses projets en équipe et son stage, m'a convaincu. Par exemple, "
               "j'ai déjà réalisé un petit site web pendant mes vacances et cette expérience m'a beaucoup motivé. "
               "Ensuite je souhaite poursuivre en master pour approfondir mes compétences en programmation.")


def llm_responder(messages) -> str:
    system = messages[0].content
    if "relance" in system:
        return json.dumps({"followup": "Pouvez-vous illustrer votre réponse par une situation vécue ?"})
    if "évalues la réponse" in system:
        codes = [line.split(" ")[1] for line in messages[1].content.splitlines() if line.startswith("- ")]
        return json.dumps({"criteria": [{"code": c, "score": 3, "justification": "Éléments présents."}
                                        for c in codes],
                           "covered_points": [1, 2], "feedback": "Bonne réponse, à illustrer davantage."})
    return "Réponse."


@pytest.fixture
def fake_llm() -> FakeLLMClient:
    return FakeLLMClient(responder=llm_responder)


@pytest.fixture
def api(db: Session, fake_llm) -> Iterator[TestClient]:
    app = create_app()
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_llm_client] = lambda: fake_llm
    with TestClient(app) as c:
        yield c


def start(api, auth, program_id, who="yasmine.candidat", code="IIT-LIC-INFO"):
    return api.post(MINE, json={"formation_id": program_id(code)}, headers=auth(who))


def run_interview(api, headers, session: dict, *, text_answer=GOOD_ANSWER) -> dict:
    """Répond à toutes les questions (bonne réponse aux QCM de la banque seed : indice 1)."""
    body = session
    for _ in range(40):
        current = body["current"]
        if current is None:
            return body
        payload = {"choice_index": 1} if current["question_type"] == "mcq" and current["kind"] == "question" \
            else {"answer_text": text_answer}
        r = api.post(f"{MINE}/{body['id']}/reponses", json=payload, headers=headers)
        assert r.status_code == 200, r.text
        body = r.json()
    raise AssertionError("entretien sans fin")


# ------------------------------------------------------------------ SA-78 banque
def test_bank_rubric_and_roles(api, auth):
    r = api.get(f"{BANK}/grille", headers=auth("responsable.entretien"))
    assert r.status_code == 200 and r.json()["scale"]["4"].startswith("excellent")
    assert api.get(f"{BANK}/questions", headers=auth("karim.candidat")).status_code == 403
    assert api.get(f"{BANK}/questions").status_code == 401
    questions = api.get(f"{BANK}/questions", params={"statut": "active"}, headers=auth("responsable.iit")).json()
    assert len(questions) >= 10
    open_q = next(q for q in questions if q["question_type"] == "open")
    assert open_q["expected_points"] and abs(sum(c["weight"] for c in open_q["criteria"]) - 1) < 1e-6
    comps = api.get(f"{BANK}/competences", headers=auth("responsable.isb")).json()
    assert {"motivation", "communication", "raisonnement", "informatique", "gestion"} <= {c["code"] for c in comps}


def test_create_open_question_lifecycle(api, auth, db, program_id):
    headers = auth("responsable.entretien")
    comp = api.get(f"{BANK}/competences", headers=headers).json()[0]
    body = {"competency_id": comp["id"], "formation_id": program_id("IIT-ING-GI"), "question_type": "open",
            "prompt": "Présentez un projet technique dont vous êtes fier.",
            "expected_points": ["Objectif du projet", "Votre contribution personnelle", "Résultat obtenu"],
            "keywords": ["projet", "objectif"]}
    r = api.post(f"{BANK}/questions", json=body, headers=headers)
    assert r.status_code == 201, r.text
    q = r.json()
    assert q["status"] == "draft" and [c["code"] for c in q["criteria"]] == ["pertinence", "justesse", "clarte"]
    r = api.patch(f"{BANK}/questions/{q['id']}", headers=headers, json={
        "criteria": [{"code": "contenu", "label": "Contenu", "weight": 0.6},
                     {"code": "argumentation", "label": "Argumentation", "weight": 0.2}]})
    assert r.status_code == 200 and [c["weight"] for c in r.json()["criteria"]] == [0.75, 0.25]
    assert api.post(f"{BANK}/questions/{q['id']}/activation", headers=headers).json()["status"] == "active"
    assert api.post(f"{BANK}/questions/{q['id']}/archivage", headers=headers).json()["status"] == "archived"
    assert api.patch(f"{BANK}/questions/{q['id']}", json={"difficulty": 3},
                     headers=headers).json()["error"]["code"] == "question_archived"
    statuses = db.scalars(select(StatusHistory.new_status).where(
        StatusHistory.entity_type == "interview_questions", StatusHistory.entity_id == q["id"])).all()
    assert statuses == ["draft", "active", "archived"]
    assert db.scalar(select(AuditLog.id).where(AuditLog.action == "interview_question.create",
                                              AuditLog.entity_id == q["id"]))


@pytest.mark.parametrize("patch", [
    {"question_type": "open", "prompt": "Question ouverte sans attendus ?"},
    {"question_type": "mcq", "prompt": "QCM sans bonne réponse ?", "choices": ["a", "b"]},
    {"question_type": "mcq", "prompt": "QCM avec indice hors liste ?", "choices": ["a", "b"], "correct_choice_index": 2},
    {"question_type": "open", "prompt": "Question ouverte avec choix ?", "expected_points": ["x"], "choices": ["a", "b"]},
    {"question_type": "open", "prompt": "Critères en double dans la grille ?", "expected_points": ["x"],
     "criteria": [{"code": "aa", "label": "A", "weight": 1}, {"code": "aa", "label": "B", "weight": 1}]},
])
def test_invalid_questions(api, auth, patch):
    comp = api.get(f"{BANK}/competences", headers=auth("admin")).json()[0]
    r = api.post(f"{BANK}/questions", json={"competency_id": comp["id"], **patch}, headers=auth("admin"))
    assert r.status_code == 422


def test_institution_scope_for_bank(api, auth, program_id):
    comps = {c["code"]: c for c in api.get(f"{BANK}/competences", headers=auth("admin")).json()}
    base = {"question_type": "open", "prompt": "Question de périmètre établissement ?", "expected_points": ["x"]}
    # responsable ISB : pas de question transverse, ni sur une formation IIT
    r = api.post(f"{BANK}/questions", json={**base, "competency_id": comps["motivation"]["id"]},
                 headers=auth("responsable.isb"))
    assert r.status_code == 403
    r = api.post(f"{BANK}/questions", json={**base, "competency_id": comps["gestion"]["id"],
                                            "formation_id": program_id("IIT-LIC-INFO")}, headers=auth("responsable.isb"))
    assert r.status_code == 422  # compétence ISB, formation IIT
    r = api.post(f"{BANK}/questions", json={**base, "competency_id": comps["gestion"]["id"],
                                            "formation_id": program_id("ISB-LIC-GEST")}, headers=auth("responsable.isb"))
    assert r.status_code == 201
    r = api.post(f"{BANK}/competences", json={"code": "anglais", "name": "Anglais"}, headers=auth("responsable.iit"))
    assert r.status_code == 403
    r = api.post(f"{BANK}/competences", json={"code": "anglais", "name": "Anglais", "institution": "IIT"},
                 headers=auth("responsable.iit"))
    assert r.status_code == 201 and r.json()["institution_code"] == "IIT"
    assert api.post(f"{BANK}/competences", json={"code": "anglais", "name": "Anglais"},
                    headers=auth("admin")).json()["error"]["code"] == "competency_exists"


# ------------------------------------------------------------------ SA-79 entretien
def test_access_rules(api, auth, program_id):
    assert start(api, auth, program_id, who="karim.candidat").json()["error"]["code"] == "preinscription_required"
    assert api.post(MINE, json={"formation_id": 1}).status_code == 401
    assert api.post(MINE, json={"formation_id": 1}, headers=auth("responsable.iit")).status_code == 403
    formations = api.get(f"{MINE}/formations", headers=auth("yasmine.candidat")).json()
    assert [f["formation_id"] for f in formations] == [program_id("IIT-LIC-INFO")]


def test_full_interview_with_followup_and_report(api, auth, db, program_id, fake_llm):
    headers = auth("yasmine.candidat")
    r = start(api, auth, program_id)
    assert r.status_code == 201, r.text
    session = r.json()
    assert session["total_questions"] == 6 and session["current"]["position"] == 1
    assert start(api, auth, program_id).status_code == 200  # reprise de l'entretien en cours
    plan = db.get(InterviewSession, session["id"]).question_ids
    questions = [db.get(InterviewQuestion, q) for q in plan]
    assert all(q.program_id in (None, program_id("IIT-LIC-INFO")) for q in questions)
    assert len({q.competency_id for q in questions}) >= 3
    assert [q.difficulty for q in questions] == sorted(q.difficulty for q in questions)

    # première question ouverte : réponse trop brève -> relance (LLM), puis réponse à la relance
    body = session
    while body["current"]["question_type"] != "open":
        body = api.post(f"{MINE}/{body['id']}/reponses", json={"choice_index": 1}, headers=headers).json()
    position = body["current"]["position"]
    body = api.post(f"{MINE}/{body['id']}/reponses", json={"answer_text": "Parce que j'aime ça."},
                    headers=headers).json()
    assert body["current"]["kind"] == "followup" and body["current"]["position"] == position
    assert body["current"]["prompt"] == "Pouvez-vous illustrer votre réponse par une situation vécue ?"
    body = api.post(f"{MINE}/{body['id']}/reponses", json={"answer_text": GOOD_ANSWER}, headers=headers).json()
    assert body["current"] is None or body["current"]["position"] == position + 1

    body = run_interview(api, headers, body)
    assert body["status"] == "completed" and body["report_id"]
    assert body["answered_questions"] == 6
    report = api.get(f"{MINE}/{body['id']}/rapport", headers=headers).json()
    assert report["status"] == "pending_review" and 0 <= report["overall_score"] <= 20
    assert "INDICATIF" in report["nature"] and report["competencies"]
    assert "details" not in report  # le détail (attendus, notes par critère) reste réservé au personnel
    answers = db.scalars(select(InterviewAnswer).where(InterviewAnswer.session_id == body["id"])).all()
    followups = db.get(InterviewSession, body["id"]).followups_used
    assert 1 <= followups <= 2 and len(answers) == 6 + followups and all(a.score is not None and a.evaluated_at for a in answers)
    assert {a.evaluated_by for a in answers} == {"auto", "llm"}
    assert db.scalar(select(Notification.id).where(Notification.template_code == "interview_completed"))
    # réponse supplémentaire refusée, réponse enregistrée non modifiable en base
    assert api.post(f"{MINE}/{body['id']}/reponses", json={"answer_text": "x"},
                    headers=headers).json()["error"]["code"] == "session_closed"
    with pytest.raises(DBAPIError, match="ne se modifie pas"), db.begin_nested():
        db.execute(text("UPDATE interview_answers SET answer_text = 'modifié' WHERE id = :id"), {"id": answers[0].id})


def test_wrong_answer_types_and_ownership(api, auth, program_id):
    headers = auth("yasmine.candidat")
    session = start(api, auth, program_id).json()
    current = session["current"]
    wrong = {"answer_text": "texte"} if current["question_type"] == "mcq" else {"choice_index": 0}
    assert api.post(f"{MINE}/{session['id']}/reponses", json=wrong, headers=headers).status_code == 422
    assert api.post(f"{MINE}/{session['id']}/reponses", json={"answer_text": "a", "choice_index": 0},
                    headers=headers).status_code == 422
    assert api.get(f"{MINE}/{session['id']}", headers=auth("karim.candidat")).status_code == 404
    assert api.get(f"{MINE}/{session['id']}/rapport", headers=headers).status_code == 404


def test_abandon_and_expiry(api, auth, db, program_id):
    headers = auth("yasmine.candidat")
    session = start(api, auth, program_id).json()
    r = api.post(f"{MINE}/{session['id']}/abandon", headers=headers)
    assert r.status_code == 200 and r.json()["status"] == "abandoned" and r.json()["current"] is None
    second = start(api, auth, program_id).json()
    assert second["id"] != session["id"]
    db.execute(text("UPDATE interview_sessions SET started_at = now() - interval '2 hours', "
                    "expires_at = now() - interval '1 hour' WHERE id = :id"), {"id": second["id"]})
    db.expire_all()
    r = api.post(f"{MINE}/{second['id']}/reponses", json={"answer_text": "x"}, headers=headers)
    assert r.status_code == 409 and r.json()["error"]["code"] == "session_expired"
    assert api.get(f"{MINE}/{second['id']}", headers=headers).json()["status"] == "expired"


def test_attempt_limit(api, auth, program_id):
    headers = auth("yasmine.candidat")
    for _ in range(2):
        run_interview(api, headers, start(api, auth, program_id).json())
    assert start(api, auth, program_id).json()["error"]["code"] == "too_many_attempts"


def test_bank_too_small(api, auth, db, program_id):
    db.execute(text("UPDATE interview_questions SET status = 'archived'"))
    db.expire_all()
    assert start(api, auth, program_id).json()["error"]["code"] == "question_bank_insufficient"


def test_used_question_is_frozen(api, auth, program_id):
    session = start(api, auth, program_id).json()
    qid = session["current"]["question_id"]
    r = api.patch(f"{BANK}/questions/{qid}", json={"difficulty": 3}, headers=auth("responsable.entretien"))
    assert r.status_code == 409 and r.json()["error"]["code"] == "question_in_use"


# ------------------------------------------------------------------ SA-80 évaluation et rapport
def test_rule_evaluation_is_discriminant(db):
    q = db.scalars(select(InterviewQuestion).where(InterviewQuestion.prompt.like("Pourquoi avez-vous choisi%"))).one()
    good = evaluation.rule_evaluation(q, GOOD_ANSWER)
    poor = evaluation.rule_evaluation(q, "Je ne sais pas.")
    assert good.score > 60 > poor.score and poor.score < 20
    assert good.evaluated_by == "rules" and len(good.covered_points) >= 2
    assert {c["code"] for c in good.criteria_scores} == {"pertinence", "justesse", "clarte"}


def test_llm_fallback_and_invalid_output(db):
    q = db.scalars(select(InterviewQuestion).where(InterviewQuestion.prompt.like("Pourquoi avez-vous choisi%"))).one()
    answer = InterviewAnswer(position=0, is_followup=False, answer_text=GOOD_ANSWER)
    assert evaluation.evaluate_question(q, [answer], FakeLLMClient(fail=True)).evaluated_by == "rules"
    bad = FakeLLMClient(responses=[json.dumps({"criteria": [{"code": "inconnu", "score": 9, "justification": "x"}],
                                               "feedback": "x"})])
    assert evaluation.evaluate_question(q, [answer], bad).evaluated_by == "rules"
    ok = FakeLLMClient(responder=llm_responder)
    result = evaluation.evaluate_question(q, [answer], ok)
    assert result.evaluated_by == "llm" and result.score == 75.0 and result.model == "fake-llm"
    # la réponse du candidat est transmise comme DONNÉE délimitée
    assert "<<<DONNEES" in ok.calls[0][1].content


def test_staff_report_review_and_scope(api, auth, db, program_id):
    headers = auth("yasmine.candidat")
    body = run_interview(api, headers, start(api, auth, program_id).json())
    rid = body["report_id"]
    assert api.get(f"{REPORTS}/{rid}", headers=auth("responsable.isb")).status_code == 404  # autre établissement
    assert api.get(f"{REPORTS}/{rid}", headers=headers).status_code == 403
    listing = api.get(REPORTS, params={"statut": "pending_review"}, headers=auth("responsable.iit")).json()
    assert [r["id"] for r in listing] == [rid]
    detail = api.get(f"{REPORTS}/{rid}", headers=auth("responsable.entretien")).json()
    assert detail["candidate_name"] == "Yasmine Démo" and len(detail["details"]) == 6
    assert detail["method"]["evaluator"] in ("llm", "mixed", "rules")
    open_detail = next(d for d in detail["details"] if d["question_type"] == "open")
    assert open_detail["criteria"] and "missing_points" in open_detail

    # réévaluation : nouvelle version, l'ancienne ne peut plus être revue
    r = api.post(f"{REPORTS}/{rid}/reevaluation", headers=auth("responsable.iit"))
    assert r.status_code == 201 and r.json()["version"] == 2
    new_id = r.json()["id"]
    review = {"opinion": "favorable", "comment": "Candidate motivée, bonnes bases en informatique."}
    assert api.post(f"{REPORTS}/{rid}/revue", json=review,
                    headers=auth("responsable.iit")).json()["error"]["code"] == "report_outdated"
    assert api.post(f"{REPORTS}/{new_id}/revue", json={"opinion": "favorable", "comment": "court"},
                    headers=auth("responsable.iit")).status_code == 422
    r = api.post(f"{REPORTS}/{new_id}/revue", json=review, headers=auth("responsable.iit"))
    assert r.status_code == 200 and r.json()["status"] == "reviewed" and r.json()["reviewed_by"]
    assert api.post(f"{REPORTS}/{new_id}/revue", json=review,
                    headers=auth("responsable.entretien")).json()["error"]["code"] == "report_reviewed"
    assert api.post(f"{REPORTS}/{new_id}/reevaluation",
                    headers=auth("admin")).json()["error"]["code"] == "report_reviewed"
    mine = api.get(f"{MINE}/{body['id']}/rapport", headers=headers).json()
    assert mine["version"] == 2 and mine["reviewer_opinion"] == "favorable"
    assert db.scalar(select(Notification.id).where(Notification.template_code == "competency_report_reviewed"))


def test_report_db_guards(db, owner_db, api, auth, program_id, user_by_email):
    body = run_interview(api, auth("yasmine.candidat"), start(api, auth, program_id).json())
    report = db.get(CompetencyReport, body["report_id"])
    with pytest.raises(DBAPIError, match="figé"), db.begin_nested():
        db.execute(text("UPDATE competency_reports SET overall_score = 20 WHERE id = :id"), {"id": report.id})
    with pytest.raises(DBAPIError), db.begin_nested():
        db.execute(text("DELETE FROM competency_reports WHERE id = :id"), {"id": report.id})
    # un candidat ne peut pas être enregistré comme réviseur
    with pytest.raises(DBAPIError), db.begin_nested():
        db.execute(text("UPDATE competency_reports SET status = 'reviewed', reviewed_by = :u, reviewed_at = now(), "
                        "reviewer_opinion = 'favorable', reviewer_comment = 'commentaire assez long' WHERE id = :id"),
                   {"u": user_by_email("karim.candidat").id, "id": report.id})
    with pytest.raises(DBAPIError, match="figé"), db.begin_nested():
        db.execute(text("UPDATE interview_sessions SET question_ids = '[1]' WHERE id = :id"), {"id": body["id"]})
