"""SA-74 — service de préinscription : vœux, éligibilité indicative, soumission, annulation, examen humain.

Base de test réelle (transaction annulée à la fin de chaque test), données DEMO du seed :
karim (bac+2, IIT, sans préinscription), salma (lycée, brouillon prépa), yasmine (licence soumise).
"""

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.models import AuditLog, Candidate, Notification, Preinscription, StatusHistory, User
from app.services.preinscriptions import required_level

API = "/api/v1/dossiers/me/preinscriptions"
REVIEW = "/api/v1/preinscriptions"
REASON = "Dossier incomplet : relevés de notes du bac manquants."


@pytest.fixture
def create(client, auth, program_id):
    def _create(who: str = "karim.candidat", program: str = "IIT-ING-GI", **fields):
        return client.post(API, json={"formation_id": program_id(program)} | fields, headers=auth(who))

    return _create


def seeded_pre(db: Session, email_local: str, program_code: str) -> Preinscription:
    from app.models import Dossier, Program
    return db.scalars(select(Preinscription).join(Dossier).join(Candidate).join(User, User.id == Candidate.user_id)
                      .join(Program, Program.id == Preinscription.program_id)
                      .where(User.email == f"{email_local}@demo.smartcampus.invalid",
                             Program.code == program_code)).one()


def history(db: Session, pre_id: int) -> list[tuple[str | None, str]]:
    rows = db.scalars(select(StatusHistory).where(StatusHistory.entity_type == "preinscriptions",
                                                  StatusHistory.entity_id == pre_id).order_by(StatusHistory.id))
    return [(r.old_status, r.new_status) for r in rows]


# ------------------------------------------------------------------------- unités
@pytest.mark.parametrize(("label", "level"), [
    ("Bac+2 scientifique validé", "bac_plus_2"),
    ("Licence (Bac+3) en gestion, commerce ou équivalent", "bac_plus_3"),
    ("Baccalauréat (toutes sections)", "bac"),
    ("Master ou diplôme d'ingénieur", "bac_plus_4_or_more"),
    ("Bac + 5", "bac_plus_4_or_more"),
    ("Bases de programmation", None),
])
def test_required_level(label, level):
    assert required_level(label) == level


# ------------------------------------------------------------------------- candidat
def test_create_draft_with_live_eligibility(create, db: Session):
    r = create(motivation="  Je veux devenir ingénieur logiciel.  ")
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["status"] == "draft" and body["editable"] and body["choice_rank"] == 1
    assert body["motivation"] == "Je veux devenir ingénieur logiciel."
    assert body["formation"]["code"] == "IIT-ING-GI" and body["formation"]["institution_code"] == "IIT"
    elig = body["eligibility"]
    assert elig["verdict"] == "eligible" and elig["can_submit"]
    codes = {c["code"]: c["status"] for c in elig["checks"]}
    assert codes["profile_complete"] == codes["campaign_open"] == codes["required_level"] == "ok"
    assert codes["minimum_average"] == "ok"
    assert "Entretien (rendez-vous à réserver)" in elig["other_steps"]
    assert body["next_steps"] == ["Relire votre préinscription puis la soumettre"]
    assert history(db, body["id"]) == [(None, "draft")]


def test_submit_freezes_eligibility_and_notifies(create, client, auth, db: Session, user_by_email):
    pid = create().json()["id"]
    r = client.post(f"{API}/{pid}/soumission", headers=auth("karim.candidat"))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "submitted" and not body["editable"] and body["submitted_at"]
    assert body["eligibility"]["verdict"] == "eligible"
    assert body["next_steps"][0].startswith("Attendre l'examen")
    pre = db.get(Preinscription, pid)
    assert pre.eligibility["verdict"] == "eligible"
    assert history(db, pid) == [(None, "draft"), ("draft", "submitted")]
    user = user_by_email("karim.candidat")
    notif = db.scalars(select(Notification).where(Notification.user_id == user.id,
                                                  Notification.template_code == "preinscription_submitted")).one()
    assert notif.channel.value == "in_app" and "Cycle ingénieur" in notif.subject
    actions = list(db.scalars(select(AuditLog.action).where(AuditLog.entity_type == "preinscriptions",
                                                            AuditLog.entity_id == pid).order_by(AuditLog.id)))
    assert actions == ["preinscription.create", "preinscription.submit"]
    # Une fois soumise : plus modifiable ni resoumise
    assert client.patch(f"{API}/{pid}", json={"motivation": "x"}, headers=auth("karim.candidat")).status_code == 409
    again = client.post(f"{API}/{pid}/soumission", headers=auth("karim.candidat"))
    assert again.status_code == 409 and again.json()["error"]["code"] == "preinscription_locked"


def test_incomplete_profile_blocks_submission(create, client, auth, db: Session, user_by_email):
    pid = create().json()["id"]
    candidate = db.scalars(select(Candidate).where(Candidate.user_id == user_by_email("karim.candidat").id)).one()
    candidate.profile.bac_average = None
    db.flush()
    check = client.get(f"{API}/{pid}/eligibilite", headers=auth("karim.candidat")).json()
    assert check["verdict"] == "incomplete" and not check["can_submit"]
    assert check["missing_profile_fields"] == ["bac_average"]
    r = client.post(f"{API}/{pid}/soumission", headers=auth("karim.candidat"))
    assert r.status_code == 422
    assert [d["code"] for d in r.json()["error"]["details"]] == ["profile_complete"]
    assert client.get(f"{API}/{pid}", headers=auth("karim.candidat")).json()["next_steps"][0].startswith(
        "Compléter votre profil")


def test_gaps_are_flagged_not_blocking(client, auth, program_id):
    # salma : lycée, sans moyenne -> prépa (bac maths, moyenne >= 12) : à vérifier, soumission possible
    r = client.get(f"{API}/eligibilite", params={"formation_id": program_id("IIT-PREPA-MP")},
                   headers=auth("salma.candidat"))
    assert r.status_code == 200
    body = r.json()
    assert body["verdict"] == "to_verify" and body["can_submit"]
    statuses = {c["code"]: c["status"] for c in body["checks"]}
    assert statuses["required_level"] == "warning" and statuses["minimum_average"] == "missing"
    # oussama (bac économie) -> licence informatique : section hors liste signalée
    r = client.get(f"{API}/eligibilite", params={"formation_id": program_id("IIT-LIC-INFO")},
                   headers=auth("oussama.candidat")).json()
    assert {c["code"]: c["status"] for c in r["checks"]}["bac_section"] == "warning"


def test_duplicate_and_choice_limit(create, monkeypatch):
    assert create().status_code == 201
    dup = create()
    assert dup.status_code == 409 and dup.json()["error"]["code"] == "preinscription_exists"
    assert create(program="IIT-LIC-INFO").json()["choice_rank"] == 2
    monkeypatch.setattr(get_settings(), "preinscription_max_choices", 2)
    over = create(program="IIT-PREPA-MP")
    assert over.status_code == 409 and over.json()["error"]["code"] == "too_many_choices"


def test_update_draft_and_validation(create, client, auth):
    pid = create().json()["id"]
    r = client.patch(f"{API}/{pid}", json={"motivation": "Projet : IA embarquée.", "choice_rank": 2},
                     headers=auth("karim.candidat"))
    assert r.status_code == 200 and r.json()["choice_rank"] == 2 and r.json()["motivation"] == "Projet : IA embarquée."
    assert client.patch(f"{API}/{pid}", json={}, headers=auth("karim.candidat")).status_code == 422
    assert client.patch(f"{API}/{pid}", json={"inconnu": 1}, headers=auth("karim.candidat")).status_code == 422
    assert client.post(API, json={"formation_id": 999999}, headers=auth("karim.candidat")).status_code == 422


def test_draft_or_archived_program_rejected(create):
    for code in ("IIT-ING-GC", "ISB-LIC-ARCH"):
        r = create(program=code)
        assert r.status_code == 422 and r.json()["error"]["details"][0]["loc"] == ["body", "formation_id"]


def test_closed_campaign(create, db: Session):
    db.execute(text("UPDATE admission_campaigns SET status = 'closed'"))
    r = create()
    assert r.status_code == 409 and r.json()["error"]["code"] == "campaign_closed"


def test_cancel_is_final(create, client, auth, db: Session):
    pid = create().json()["id"]
    assert client.post(f"{API}/{pid}/annulation", json={"reason": "x"}, headers=auth("karim.candidat")
                       ).status_code == 422
    r = client.post(f"{API}/{pid}/annulation", json={"reason": "Changement de projet"},
                    headers=auth("karim.candidat"))
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "cancelled" and r.json()["cancelled_at"]
    again = create()
    assert again.status_code == 409 and again.json()["error"]["code"] == "preinscription_cancelled"
    assert client.post(f"{API}/{pid}/soumission", headers=auth("karim.candidat")).status_code == 409


def test_access_control(create, client, auth):
    pid = create().json()["id"]
    assert client.get(f"{API}/{pid}", headers=auth("yasmine.candidat")).status_code == 404
    assert client.get(f"{API}/{pid}").status_code == 401
    assert client.get(API, headers=auth("responsable.iit")).status_code == 403
    mine = client.get(API, headers=auth("karim.candidat")).json()
    assert [p["id"] for p in mine] == [pid]


# ------------------------------------------------------------------------- responsable
def test_review_flow_with_motivated_decision(client, auth, db: Session, user_by_email):
    pre = seeded_pre(db, "yasmine.candidat", "IIT-LIC-INFO")
    listed = client.get(REVIEW, params={"statut": "submitted"}, headers=auth("responsable.iit"))
    assert listed.status_code == 200
    assert pre.id in [p["id"] for p in listed.json()]
    detail = client.get(f"{REVIEW}/{pre.id}", headers=auth("responsable.iit")).json()
    assert detail["candidate"]["bac_section"] == "Informatique"

    r = client.post(f"{REVIEW}/{pre.id}/examen", headers=auth("responsable.iit"))
    assert r.status_code == 200 and r.json()["status"] == "under_review"
    assert client.post(f"{REVIEW}/{pre.id}/examen", headers=auth("responsable.iit")).status_code == 409
    no_reason = client.post(f"{REVIEW}/{pre.id}/decision", json={"decision": "rejected", "comment": "non"},
                            headers=auth("responsable.iit"))
    assert no_reason.status_code == 422
    r = client.post(f"{REVIEW}/{pre.id}/decision", json={"decision": "rejected", "comment": REASON},
                    headers=auth("responsable.iit"))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "rejected" and body["review"]["comment"] == REASON
    assert body["review"]["reviewed_by"] == "Responsable IIT Démo"
    reviewer = user_by_email("responsable.iit").id
    rows = db.scalars(select(StatusHistory).where(StatusHistory.entity_type == "preinscriptions",
                                                  StatusHistory.entity_id == pre.id).order_by(StatusHistory.id))
    assert [(h.new_status, h.changed_by) for h in rows][-2:] == [("under_review", reviewer), ("rejected", reviewer)]
    assert db.scalars(select(Notification).where(Notification.template_code == "preinscription_rejected",
                                                 Notification.dossier_id == pre.dossier_id)).one()
    final = client.post(f"{REVIEW}/{pre.id}/decision", json={"decision": "validated"},
                        headers=auth("responsable.iit"))
    assert final.status_code == 409
    seen = client.get(f"{API}/{pre.id}", headers=auth("yasmine.candidat")).json()
    assert seen["status_label"] == "Refusée" and seen["review"]["comment"] == REASON


def test_direct_validation_from_submitted(client, auth, db: Session):
    pre = seeded_pre(db, "oussama.candidat", "ISB-LIC-GEST")
    r = client.post(f"{REVIEW}/{pre.id}/decision", json={"decision": "validated"}, headers=auth("responsable.isb"))
    assert r.status_code == 200 and r.json()["status"] == "validated"
    assert r.json()["next_steps"][0].startswith("Préinscription validée")


def test_review_scope(client, auth, db: Session):
    iit = seeded_pre(db, "yasmine.candidat", "IIT-LIC-INFO")
    draft = seeded_pre(db, "salma.candidat", "IIT-PREPA-MP")
    assert client.get(f"{REVIEW}/{iit.id}", headers=auth("responsable.isb")).status_code == 404
    assert iit.id not in [p["id"] for p in client.get(REVIEW, headers=auth("responsable.isb")).json()]
    assert client.get(f"{REVIEW}/{draft.id}", headers=auth("responsable.iit")).status_code == 404
    assert client.get(REVIEW, headers=auth("karim.candidat")).status_code == 403
    assert client.get(REVIEW, headers=auth("responsable.entretien")).status_code == 403
    assert client.get(REVIEW, headers=auth("admin")).status_code == 200


# ------------------------------------------------------------------------- garanties en base
def test_db_forbids_invalid_transition(db: Session):
    pre = seeded_pre(db, "amine.candidat", "IIT-PREPA-MP")  # validée
    with pytest.raises(DBAPIError, match="transition validated -> draft"):
        with db.begin_nested():
            db.execute(text("UPDATE preinscriptions SET status = 'draft' WHERE id = :id"), {"id": pre.id})


def test_db_requires_human_reviewer(db: Session, user_by_email):
    pre = seeded_pre(db, "yasmine.candidat", "IIT-LIC-INFO")
    candidate = user_by_email("karim.candidat")
    with pytest.raises(DBAPIError, match="responsable humain"):
        with db.begin_nested():
            db.execute(text("UPDATE preinscriptions SET status = 'validated', reviewed_by = :u, reviewed_at = now() "
                            "WHERE id = :id"), {"u": candidate.id, "id": pre.id})
