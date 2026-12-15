"""SA-75 — gestion des rendez-vous : créneaux, réservation, confirmation, report, annulation, présence.

Base de test réelle (transaction annulée), créneaux DEMO du seed (janvier 2027) : entretiens IIT (responsable
d'entretien, dont un réservé au cycle ingénieur), orientation IIT (responsable IIT), orientation ISB.
"""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.models import Appointment, AppointmentSlot, Institution, Notification, StatusHistory, User

API = "/api/v1/dossiers/me/rendez-vous"
STAFF = "/api/v1/rendez-vous"
PRE = "/api/v1/dossiers/me/preinscriptions"


def slots(client, auth, who: str = "karim.candidat", **params) -> list[dict]:
    r = client.get(f"{API}/creneaux", params=params, headers=auth(who))
    assert r.status_code == 200, r.text
    return r.json()


def book(client, auth, slot_id: int, who: str = "karim.candidat", **extra):
    return client.post(API, json={"slot_id": slot_id} | extra, headers=auth(who))


def future(days: int = 30, hour: int = 9) -> str:
    d = datetime.now(UTC).replace(hour=hour, minute=0, second=0, microsecond=0) + timedelta(days=days)
    return d.isoformat()


@pytest.fixture
def orientation(client, auth) -> list[dict]:
    return slots(client, auth, etablissement="IIT", motif="orientation")


@pytest.fixture
def submitted_pre(client, auth, program_id):
    def _make(who: str = "karim.candidat", program: str = "IIT-ING-GI") -> int:
        pid = client.post(PRE, json={"formation_id": program_id(program)}, headers=auth(who)).json()["id"]
        assert client.post(f"{PRE}/{pid}/soumission", headers=auth(who)).status_code == 200
        return pid

    return _make


# ------------------------------------------------------------------------- créneaux
def test_available_slots_filters(client, auth, program_id):
    interviews = slots(client, auth, etablissement="IIT", motif="interview")
    assert len(interviews) == 3 and all(s["purpose"] == "interview" for s in interviews)
    assert [s["starts_at"] for s in interviews] == sorted(s["starts_at"] for s in interviews)
    lic = slots(client, auth, etablissement="IIT", motif="interview", formation_id=program_id("IIT-LIC-INFO"))
    assert len(lic) == 2 and all(s["formation_id"] is None for s in lic)
    isb = slots(client, auth, etablissement="isb")
    assert [s["institution_code"] for s in isb] == ["ISB"]
    assert client.get(f"{API}/creneaux").status_code == 401


# ------------------------------------------------------------------------- réservation
def test_book_orientation_with_notifications(client, auth, orientation, db: Session, user_by_email):
    slot = orientation[0]
    r = book(client, auth, slot["id"])
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["status"] == "scheduled" and body["purpose"] == "orientation" and body["slot_id"] == slot["id"]
    assert body["scheduled_at"] == slot["starts_at"] and body["institution_code"] == "IIT" and body["can_change"]
    assert body["organizer"] == "Responsable IIT Démo"
    user = user_by_email("karim.candidat")
    notifs = {n.kind.value: n for n in db.scalars(select(Notification).where(
        Notification.user_id == user.id, Notification.dossier_id == body["dossier_id"]))}
    assert notifs["confirmation"].template_code == "appointment_booked"
    assert notifs["reminder"].template_code == f"appointment_reminder:{body['id']}"
    assert notifs["reminder"].scheduled_for < datetime.fromisoformat(body["scheduled_at"])
    hist = db.scalars(select(StatusHistory.new_status).where(StatusHistory.entity_type == "appointments",
                                                             StatusHistory.entity_id == body["id"])).all()
    assert hist == ["scheduled"]
    # créneau pris : plus proposé, refusé à un autre candidat ; second rendez-vous du même type refusé
    assert slot["id"] not in [s["id"] for s in slots(client, auth, "salma.candidat", motif="orientation")]
    taken = book(client, auth, slot["id"], "salma.candidat")
    assert taken.status_code == 409 and taken.json()["error"]["code"] == "slot_taken"
    again = book(client, auth, orientation[1]["id"])
    assert again.status_code == 409 and again.json()["error"]["code"] == "appointment_exists"


def test_interview_requires_submitted_preinscription(client, auth, submitted_pre, program_id):
    interviews = slots(client, auth, etablissement="IIT", motif="interview")
    ing_slot = next(s for s in interviews if s["formation_id"] == program_id("IIT-ING-GI"))
    r = book(client, auth, ing_slot["id"])
    assert r.status_code == 409 and r.json()["error"]["code"] == "preinscription_required"
    submitted_pre()
    r = book(client, auth, ing_slot["id"])
    assert r.status_code == 201, r.text
    assert r.json()["formation_id"] == program_id("IIT-ING-GI") and r.json()["mode"] == "online"
    assert r.json()["meeting_url"]


def test_interview_slot_of_other_program_refused(client, auth, program_id):
    # yasmine : licence soumise -> le créneau réservé au cycle ingénieur ne lui est pas ouvert
    ing_slot = next(s for s in slots(client, auth, "yasmine.candidat", motif="interview")
                    if s["formation_id"] == program_id("IIT-ING-GI"))
    r = book(client, auth, ing_slot["id"], "yasmine.candidat")
    assert r.status_code == 409 and r.json()["error"]["code"] in ("preinscription_required", "appointment_exists")


def test_unknown_or_closed_slot(client, auth, db: Session, orientation):
    assert book(client, auth, 999999).status_code == 404
    db.execute(text("UPDATE appointment_slots SET status = 'closed' WHERE id = :id"), {"id": orientation[0]["id"]})
    assert book(client, auth, orientation[0]["id"]).status_code == 404


# ------------------------------------------------------------------------- confirmation, report, annulation
def test_confirm_reschedule_and_limits(client, auth, orientation, db: Session, monkeypatch):
    first = book(client, auth, orientation[0]["id"]).json()
    r = client.post(f"{API}/{first['id']}/confirmation", headers=auth("karim.candidat"))
    assert r.status_code == 200 and r.json()["status"] == "confirmed" and r.json()["confirmed_at"]
    assert client.post(f"{API}/{first['id']}/confirmation", headers=auth("karim.candidat")).status_code == 409

    isb = slots(client, auth, etablissement="ISB")[0]
    bad = client.post(f"{API}/{first['id']}/report", json={"slot_id": isb["id"]}, headers=auth("karim.candidat"))
    assert bad.status_code == 422

    r = client.post(f"{API}/{first['id']}/report", json={"slot_id": orientation[1]["id"]},
                    headers=auth("karim.candidat"))
    assert r.status_code == 201, r.text
    moved = r.json()
    assert moved["rescheduled_from_id"] == first["id"] and moved["reschedule_count"] == 1
    assert moved["status"] == "scheduled" and moved["slot_id"] == orientation[1]["id"]
    old = client.get(f"{API}/{first['id']}", headers=auth("karim.candidat")).json()
    assert old["status"] == "cancelled" and old["cancellation_reason"] == "Reporté par le candidat"
    reminder = db.scalars(select(Notification).where(
        Notification.template_code == f"appointment_reminder:{first['id']}")).one()
    assert reminder.status.value == "cancelled"
    # l'ancien créneau est de nouveau disponible
    assert orientation[0]["id"] in [s["id"] for s in slots(client, auth, motif="orientation")]

    monkeypatch.setattr(get_settings(), "appointment_max_reschedules", 1)
    r = client.post(f"{API}/{moved['id']}/report", json={"slot_id": orientation[0]["id"]},
                    headers=auth("karim.candidat"))
    assert r.status_code == 409 and r.json()["error"]["code"] == "too_many_reschedules"


def test_cancel_and_deadline(client, auth, orientation, monkeypatch):
    a = book(client, auth, orientation[0]["id"]).json()
    monkeypatch.setattr(get_settings(), "appointment_min_lead_hours", 24 * 365)
    late = client.post(f"{API}/{a['id']}/annulation", json={"reason": "Empêchement"}, headers=auth("karim.candidat"))
    assert late.status_code == 409 and late.json()["error"]["code"] == "too_late"
    assert client.get(f"{API}/{a['id']}", headers=auth("karim.candidat")).json()["can_change"] is False
    assert slots(client, auth, motif="orientation") == []  # créneaux trop proches non proposés
    monkeypatch.setattr(get_settings(), "appointment_min_lead_hours", 24)
    r = client.post(f"{API}/{a['id']}/annulation", json={"reason": "Empêchement"}, headers=auth("karim.candidat"))
    assert r.status_code == 200 and r.json()["status"] == "cancelled" and r.json()["can_change"] is False
    assert client.post(f"{API}/{a['id']}/annulation", json={"reason": "Encore"},
                       headers=auth("karim.candidat")).status_code == 409


def test_candidate_isolation(client, auth, orientation):
    a = book(client, auth, orientation[0]["id"]).json()
    assert client.get(f"{API}/{a['id']}", headers=auth("salma.candidat")).status_code == 404
    assert client.post(f"{API}/{a['id']}/annulation", json={"reason": "pas à moi"},
                       headers=auth("salma.candidat")).status_code == 404
    assert [x["id"] for x in client.get(API, headers=auth("karim.candidat")).json()] == [a["id"]]
    assert client.get(API, headers=auth("responsable.iit")).status_code == 403


# ------------------------------------------------------------------------- personnel
def test_staff_publishes_slots(client, auth):
    body = {"slots": [
        {"starts_at": future(40, 9), "purpose": "orientation", "mode": "on_site", "location": "Salle A"},
        {"starts_at": future(40, 10), "purpose": "interview", "mode": "online",
         "meeting_url": "https://meet.demo.smartcampus.invalid/x", "duration_minutes": 45},
    ]}
    r = client.post(f"{STAFF}/creneaux", json=body, headers=auth("responsable.iit"))
    assert r.status_code == 201, r.text
    created = r.json()
    assert [s["institution_code"] for s in created] == ["IIT", "IIT"] and created[1]["duration_minutes"] == 45
    assert all(s["status"] == "open" and s["booked_appointment_id"] is None for s in created)
    dup = client.post(f"{STAFF}/creneaux", json={"slots": [body["slots"][0]]}, headers=auth("responsable.iit"))
    assert dup.status_code == 409 and dup.json()["error"]["code"] == "slot_overlap"
    listed = client.get(f"{STAFF}/creneaux", headers=auth("responsable.iit")).json()
    assert {s["id"] for s in created} <= {s["id"] for s in listed}


@pytest.mark.parametrize(("who", "body", "code"), [
    ("responsable.iit", {"slots": [{"starts_at": future(-1), "purpose": "orientation", "mode": "phone"}]}, 422),
    ("responsable.iit", {"slots": [{"starts_at": future(5), "purpose": "orientation", "mode": "online"}]}, 422),
    ("responsable.iit", {"slots": [{"starts_at": future(5), "purpose": "orientation", "mode": "on_site"}]}, 422),
    ("responsable.iit", {"slots": [{"starts_at": "2027-02-01T09:00:00", "purpose": "orientation",
                                    "mode": "phone"}]}, 422),
    ("responsable.iit", {"institution": "ISB", "slots": [{"starts_at": future(5), "purpose": "orientation",
                                                          "mode": "phone"}]}, 422),
    ("responsable.entretien", {"slots": [{"starts_at": future(5), "purpose": "interview", "mode": "phone"}]}, 422),
    ("admin", {"institution": "IIT", "slots": [{"starts_at": future(5), "purpose": "orientation",
                                                "mode": "phone"}]}, 403),
    ("karim.candidat", {"slots": [{"starts_at": future(5), "purpose": "orientation", "mode": "phone"}]}, 403),
])
def test_slot_validation(client, auth, who, body, code):
    assert client.post(f"{STAFF}/creneaux", json=body, headers=auth(who)).status_code == code


def test_interview_lead_publishes_for_named_institution(client, auth):
    r = client.post(f"{STAFF}/creneaux", json={"institution": "isb", "slots": [
        {"starts_at": future(20, 15), "purpose": "interview", "mode": "phone"}]},
        headers=auth("responsable.entretien"))
    assert r.status_code == 201 and r.json()[0]["institution_code"] == "ISB"


def test_staff_cancel_close_and_scope(client, auth, orientation, db: Session, user_by_email):
    a = book(client, auth, orientation[0]["id"]).json()
    booked = client.post(f"{STAFF}/creneaux/{orientation[0]['id']}/fermeture", headers=auth("responsable.iit"))
    assert booked.status_code == 409 and booked.json()["error"]["code"] == "slot_booked"
    assert client.get(f"{STAFF}/{a['id']}", headers=auth("responsable.isb")).status_code == 404
    assert a["id"] not in [x["id"] for x in client.get(STAFF, headers=auth("responsable.isb")).json()]
    planning = client.get(STAFF, params={"motif": "orientation"}, headers=auth("responsable.iit")).json()
    assert a["id"] in [x["id"] for x in planning]
    assert next(x for x in planning if x["id"] == a["id"])["candidate_name"] == "Karim Démo"

    r = client.post(f"{STAFF}/{a['id']}/annulation", json={"reason": "Responsable indisponible"},
                    headers=auth("responsable.iit"))
    assert r.status_code == 200 and r.json()["status"] == "cancelled"
    assert db.get(Appointment, a["id"]).cancelled_by == user_by_email("responsable.iit").id
    assert db.scalars(select(Notification).where(Notification.dossier_id == a["dossier_id"],
                                                 Notification.template_code == "appointment_cancelled_by_staff")).one()
    closed = client.post(f"{STAFF}/creneaux/{orientation[0]['id']}/fermeture", headers=auth("responsable.iit"))
    assert closed.status_code == 200 and closed.json()["status"] == "closed"
    assert client.post(f"{STAFF}/creneaux/{orientation[0]['id']}/fermeture",
                       headers=auth("responsable.iit")).status_code == 409
    assert client.post(f"{STAFF}/creneaux/{orientation[0]['id']}/fermeture",
                       headers=auth("responsable.isb")).status_code == 404


def test_attendance_after_start(client, auth, db: Session):
    seeded = db.scalars(select(Appointment).where(Appointment.status == "scheduled",
                                                  Appointment.purpose == "interview")).first()
    early = client.post(f"{STAFF}/{seeded.id}/presence", json={"status": "completed"},
                        headers=auth("responsable.entretien"))
    assert early.status_code == 409 and early.json()["error"]["code"] == "appointment_not_started"
    db.execute(text("UPDATE appointments SET scheduled_at = now() - interval '1 hour' WHERE id = :id"),
               {"id": seeded.id})
    db.expire_all()
    r = client.post(f"{STAFF}/{seeded.id}/presence", json={"status": "no_show"}, headers=auth("responsable.entretien"))
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "no_show" and r.json()["status_label"] == "Absent"
    assert client.post(f"{STAFF}/{seeded.id}/presence", json={"status": "completed"},
                       headers=auth("responsable.entretien")).status_code == 409


# ------------------------------------------------------------------------- garanties en base
def test_db_forbids_reopening_appointment(db: Session):
    done = db.scalars(select(Appointment).where(Appointment.status == "completed")).first()
    assert done.purpose.value == "interview"  # migration / seed : entretien suivi d'un compte rendu
    with pytest.raises(DBAPIError, match="transition completed -> scheduled"):
        with db.begin_nested():
            db.execute(text("UPDATE appointments SET status = 'scheduled' WHERE id = :id"), {"id": done.id})


def test_db_prevents_double_booking(db: Session, orientation):
    slot = db.get(AppointmentSlot, orientation[0]["id"])
    dossier_id = db.scalar(text("SELECT id FROM dossiers ORDER BY id LIMIT 1"))
    for _ in range(2):
        db.add(Appointment(dossier_id=dossier_id, organizer_id=slot.organizer_id, scheduled_at=slot.starts_at,
                           mode=slot.mode, location=slot.location, slot_id=slot.id, purpose=slot.purpose))
    with pytest.raises(IntegrityError, match="uq_appointments_one_active_per_slot"):
        with db.begin_nested():
            db.flush()


def test_db_requires_human_organizer(db: Session, user_by_email):
    iit = db.scalars(select(Institution).where(Institution.code == "IIT")).one()
    candidate: User = user_by_email("karim.candidat")
    with pytest.raises(DBAPIError, match="responsable humain"):
        with db.begin_nested():
            db.add(AppointmentSlot(institution_id=iit.id, organizer_id=candidate.id, purpose="orientation",
                                   starts_at=datetime.now(UTC) + timedelta(days=9), mode="phone"))
            db.flush()
