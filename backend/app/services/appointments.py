"""SA-75 — gestion des rendez-vous : créneaux, réservation, confirmation, report, annulation, présence.

Règles :

- **Créneaux** publiés par un responsable HUMAIN (trigger ``assert_human_responsable``) : responsable IIT / ISB pour son
  établissement, responsable d'entretien pour l'établissement qu'il précise. Créneaux futurs, sans chevauchement avec
  les créneaux ouverts du même responsable. Un créneau réservé ne peut pas être fermé.
- **Réservation** par le candidat : créneau ouvert, au moins ``appointment_min_lead_hours`` avant son début, non
  réservé (index unique partiel en base : aucune double réservation, même en concurrence). Un entretien exige une
  préinscription soumise (ou en examen / validée) dans l'établissement — à la formation du créneau s'il en a une.
  Un seul rendez-vous actif par dossier et par motif (sinon : reporter).
- **Report / annulation** par le candidat jusqu'à ``appointment_min_lead_hours`` avant le rendez-vous ; reports
  limités (``appointment_max_reschedules``). Le report annule l'ancien rendez-vous et en crée un nouveau lié.
- **Présence** (``completed`` / ``no_show``) relevée par le personnel après l'heure du rendez-vous.
- **Notifications** in-app : confirmation, rappel programmé (annulé si le rendez-vous change), annulation.
- **Traçabilité** : ``audit_log`` + ``status_history`` (trigger). Transitions verrouillées en base.
"""

from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import or_, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.errors import ConflictError, ForbiddenError, NotFoundError, UnprocessableError
from app.models import (
    AdmissionCampaign,
    Appointment,
    AppointmentSlot,
    AuditLog,
    Candidate,
    Dossier,
    Institution,
    Notification,
    Preinscription,
    Program,
    User,
)
from app.models.applications import (
    APPOINTMENT_ACTIVE_STATUSES,
    ActorType,
    AppointmentPurpose,
    AppointmentSlotStatus,
    AppointmentStatus,
    NotificationStatus,
)
from app.models.catalog import ProgramStatus
from app.models.identity import RoleCode
from app.schemas.appointments import (
    STATUS_LABELS,
    AppointmentOut,
    SlotOut,
    SlotsCreate,
    StaffAppointmentOut,
    StaffSlotOut,
)
from app.services.preinscriptions import active_dossier, candidate_for, open_campaign

ENTITY = "appointments"
SLOT_ENTITY = "appointment_slots"
_INSTITUTION_ROLES = (RoleCode.responsable_iit, RoleCode.responsable_isb)
STAFF_ROLES = (RoleCode.responsable_iit, RoleCode.responsable_isb, RoleCode.responsable_entretien, RoleCode.admin)
SLOT_AUTHOR_ROLES = (RoleCode.responsable_iit, RoleCode.responsable_isb, RoleCode.responsable_entretien)
INTERVIEW_PREINSCRIPTION_STATUSES = ("submitted", "under_review", "validated")


def _now() -> datetime:
    return datetime.now(UTC)


def _value(x: Any) -> Any:
    return getattr(x, "value", x)


def _lead() -> timedelta:
    return timedelta(hours=get_settings().appointment_min_lead_hours)


def _set_actor(db: Session, user: User) -> None:
    db.execute(text("SELECT set_config('app.current_user_id', :uid, true)"), {"uid": str(user.id)})


def _audit(db: Session, user: User, action: str, entity: str, entity_id: int,
           details: dict[str, Any] | None = None) -> None:
    db.add(AuditLog(actor_type=ActorType.user, actor_user_id=user.id, action=action, entity_type=entity,
                    entity_id=entity_id, details=details or {}))


def _commit(db: Session, message: str = "Modification refusée : données incohérentes ou déjà enregistrées.",
            code: str = "conflict") -> None:
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise ConflictError(message, code=code) from None


# ------------------------------------------------------------------------- vues
def _institution_of(appointment: Appointment) -> Institution:
    return appointment.dossier.campaign.institution


def slot_view(slot: AppointmentSlot) -> SlotOut:
    return SlotOut(
        id=slot.id, institution_code=slot.institution.code, purpose=slot.purpose, formation_id=slot.program_id,
        formation=slot.program.title if slot.program else None, starts_at=slot.starts_at,
        ends_at=slot.starts_at + timedelta(minutes=slot.duration_minutes), duration_minutes=slot.duration_minutes,
        mode=slot.mode, location=slot.location, meeting_url=slot.meeting_url, organizer=slot.organizer.full_name)


def view(db: Session, a: Appointment) -> AppointmentOut:
    organizer = db.get(User, a.organizer_id)
    active = _value(a.status) in APPOINTMENT_ACTIVE_STATUSES
    deadline = a.scheduled_at - _lead()
    return AppointmentOut(
        id=a.id, dossier_id=a.dossier_id, institution_code=_institution_of(a).code, purpose=a.purpose,
        formation_id=a.program_id, formation=a.program.title if a.program else None, status=a.status,
        status_label=STATUS_LABELS[_value(a.status)], scheduled_at=a.scheduled_at,
        duration_minutes=a.duration_minutes, mode=a.mode, location=a.location, meeting_url=a.meeting_url,
        organizer=organizer.full_name if organizer else "", slot_id=a.slot_id, confirmed_at=a.confirmed_at,
        cancelled_at=a.cancelled_at, cancellation_reason=a.cancellation_reason,
        rescheduled_from_id=a.rescheduled_from_id, reschedule_count=a.reschedule_count,
        can_change=active and _now() <= deadline, change_deadline=deadline if active else None)


def staff_view(db: Session, a: Appointment) -> StaffAppointmentOut:
    c = a.dossier.candidate
    return StaffAppointmentOut(**view(db, a).model_dump(), candidate_id=c.id,
                               candidate_name=f"{c.first_name} {c.last_name}")


def _booked(db: Session, slot_id: int) -> int | None:
    return db.scalar(select(Appointment.id).where(Appointment.slot_id == slot_id,
                                                  Appointment.status.in_(APPOINTMENT_ACTIVE_STATUSES)))


def staff_slot_view(db: Session, slot: AppointmentSlot) -> StaffSlotOut:
    return StaffSlotOut(**slot_view(slot).model_dump(), status=slot.status, booked_appointment_id=_booked(db, slot.id))


# ------------------------------------------------------------------------- créneaux (candidat / agent)
def available_slots(db: Session, *, institution: str | None = None, purpose: AppointmentPurpose | None = None,
                    program_id: int | None = None, limit: int = 50) -> list[AppointmentSlot]:
    """Créneaux ouverts, assez éloignés et non réservés (lecture seule : utilisée aussi par l'agent)."""
    busy = select(Appointment.slot_id).where(Appointment.slot_id.is_not(None),
                                             Appointment.status.in_(APPOINTMENT_ACTIVE_STATUSES))
    stmt = (select(AppointmentSlot).join(Institution, Institution.id == AppointmentSlot.institution_id)
            .where(AppointmentSlot.status == AppointmentSlotStatus.open,
                   AppointmentSlot.starts_at >= _now() + _lead(), AppointmentSlot.id.not_in(busy)))
    if institution:
        stmt = stmt.where(Institution.code == institution.upper())
    if purpose is not None:
        stmt = stmt.where(AppointmentSlot.purpose == purpose)
    if program_id is not None:
        stmt = stmt.where(or_(AppointmentSlot.program_id.is_(None), AppointmentSlot.program_id == program_id))
    return list(db.scalars(stmt.order_by(AppointmentSlot.starts_at, AppointmentSlot.id).limit(limit)))


def list_slots(db: Session, *, institution: str | None, purpose: AppointmentPurpose | None,
               program_id: int | None) -> list[SlotOut]:
    return [slot_view(s) for s in available_slots(db, institution=institution, purpose=purpose,
                                                  program_id=program_id)]


# ------------------------------------------------------------------------- candidat
def _owned(db: Session, user: User, appointment_id: int, *, lock: bool = False) -> Appointment:
    stmt = (select(Appointment).join(Dossier, Dossier.id == Appointment.dossier_id)
            .join(Candidate, Candidate.id == Dossier.candidate_id)
            .where(Appointment.id == appointment_id, Candidate.user_id == user.id))
    if lock:
        stmt = stmt.with_for_update(of=Appointment)
    a = db.scalars(stmt).first()
    if a is None:
        raise NotFoundError(f"Rendez-vous {appointment_id} introuvable.")
    return a


def _lock_slot(db: Session, slot_id: int) -> AppointmentSlot:
    slot = db.scalars(select(AppointmentSlot).where(AppointmentSlot.id == slot_id).with_for_update()).first()
    if slot is None or slot.status != AppointmentSlotStatus.open:
        raise NotFoundError("Créneau introuvable ou fermé.")
    if slot.starts_at < _now() + _lead():
        raise ConflictError("Ce créneau est trop proche pour être réservé.", code="slot_too_soon")
    if _booked(db, slot.id):
        raise ConflictError("Ce créneau vient d'être réservé : choisissez-en un autre.", code="slot_taken")
    return slot


def _interview_program(db: Session, dossier: Dossier, slot: AppointmentSlot, formation_id: int | None) -> int:
    """Formation de l'entretien : préinscription soumise exigée dans le dossier (celle du créneau s'il en a une)."""
    wanted = slot.program_id or formation_id
    stmt = select(Preinscription).where(Preinscription.dossier_id == dossier.id,
                                        Preinscription.status.in_(INTERVIEW_PREINSCRIPTION_STATUSES))
    if wanted is not None:
        stmt = stmt.where(Preinscription.program_id == wanted)
    pre = db.scalars(stmt.order_by(Preinscription.choice_rank)).first()
    if pre is None:
        raise ConflictError("Un entretien se réserve après avoir soumis une préinscription à la formation concernée "
                            "dans cet établissement.", code="preinscription_required")
    return pre.program_id


def _notify(db: Session, user_id: int, a: Appointment, kind: str, subject: str, template: str,
            when: datetime | None = None) -> None:
    db.add(Notification(user_id=user_id, dossier_id=a.dossier_id, kind=kind, channel="in_app",
                        template_code=template, subject=subject[:255], scheduled_for=when or _now()))


def _cancel_reminders(db: Session, a: Appointment) -> None:
    for n in db.scalars(select(Notification).where(Notification.dossier_id == a.dossier_id,
                                                   Notification.template_code == f"appointment_reminder:{a.id}",
                                                   Notification.status == NotificationStatus.pending)):
        n.status = NotificationStatus.cancelled


def _when(a: Appointment) -> str:
    return f"{a.scheduled_at:%d/%m/%Y %H:%M} UTC"


def _create_from_slot(db: Session, user: User, dossier: Dossier, slot: AppointmentSlot, program_id: int | None,
                      *, previous: Appointment | None = None) -> Appointment:
    a = Appointment(dossier_id=dossier.id, organizer_id=slot.organizer_id, scheduled_at=slot.starts_at,
                    duration_minutes=slot.duration_minutes, mode=slot.mode, location=slot.location,
                    meeting_url=slot.meeting_url, status=AppointmentStatus.scheduled, slot_id=slot.id,
                    purpose=slot.purpose, program_id=program_id,
                    rescheduled_from_id=previous.id if previous else None,
                    reschedule_count=(previous.reschedule_count + 1) if previous else 0)
    db.add(a)
    db.flush()
    label = "Entretien" if slot.purpose == AppointmentPurpose.interview else "Rendez-vous d'orientation"
    _notify(db, user.id, a, "confirmation", f"{label} réservé le {_when(a)}", "appointment_booked")
    reminder = a.scheduled_at - timedelta(hours=get_settings().appointment_reminder_hours)
    if reminder > _now():
        _notify(db, user.id, a, "reminder", f"Rappel : {label.lower()} le {_when(a)}",
                f"appointment_reminder:{a.id}", reminder)
    return a


def book(db: Session, user: User, slot_id: int, formation_id: int | None = None) -> AppointmentOut:
    candidate = candidate_for(db, user)
    slot = _lock_slot(db, slot_id)
    campaign = open_campaign(db, slot.institution_id)
    if campaign is None:
        raise ConflictError("Aucune campagne d'admission ouverte pour cet établissement.", code="campaign_closed")
    dossier = active_dossier(db, candidate, campaign)
    if formation_id is not None:
        program = db.get(Program, formation_id)
        if program is None or program.status != ProgramStatus.published or program.institution_id != \
                slot.institution_id:
            raise UnprocessableError("Formation inconnue dans l'établissement du créneau.",
                                     details=[{"loc": ["body", "formation_id"], "msg": "formation invalide",
                                               "type": "reference"}])
    program_id = (_interview_program(db, dossier, slot, formation_id) if slot.purpose == AppointmentPurpose.interview
                  else slot.program_id or formation_id)
    active = db.scalar(select(Appointment.id).where(Appointment.dossier_id == dossier.id,
                                                    Appointment.purpose == slot.purpose,
                                                    Appointment.status.in_(APPOINTMENT_ACTIVE_STATUSES)))
    if active:
        raise ConflictError("Vous avez déjà un rendez-vous de ce type : reportez-le plutôt que d'en réserver un "
                            "autre.", code="appointment_exists", details={"appointment_id": active})
    _set_actor(db, user)
    a = _create_from_slot(db, user, dossier, slot, program_id)
    _audit(db, user, "appointment.book", ENTITY, a.id, {"slot_id": slot.id, "purpose": _value(slot.purpose)})
    _commit(db, "Ce créneau vient d'être réservé : choisissez-en un autre.", "slot_taken")
    db.refresh(a)
    return view(db, a)


def list_mine(db: Session, user: User) -> list[AppointmentOut]:
    candidate = candidate_for(db, user)
    rows = db.scalars(select(Appointment).join(Dossier, Dossier.id == Appointment.dossier_id)
                      .where(Dossier.candidate_id == candidate.id).order_by(Appointment.scheduled_at.desc()))
    return [view(db, a) for a in rows]


def get_mine(db: Session, user: User, appointment_id: int) -> AppointmentOut:
    return view(db, _owned(db, user, appointment_id))


def _assert_changeable(a: Appointment) -> None:
    if _value(a.status) not in APPOINTMENT_ACTIVE_STATUSES:
        raise ConflictError(f"Rendez-vous {STATUS_LABELS[_value(a.status)].lower()} : modification impossible.",
                            code="appointment_closed")
    if _now() > a.scheduled_at - _lead():
        hours = get_settings().appointment_min_lead_hours
        raise ConflictError(f"Modification impossible moins de {hours} h avant le rendez-vous : contactez "
                            "l'établissement.", code="too_late")


def confirm(db: Session, user: User, appointment_id: int) -> AppointmentOut:
    a = _owned(db, user, appointment_id, lock=True)
    if a.status != AppointmentStatus.scheduled:
        raise ConflictError(f"Confirmation impossible (statut : {STATUS_LABELS[_value(a.status)]}).",
                            code="appointment_closed")
    if a.scheduled_at <= _now():
        raise ConflictError("Ce rendez-vous est passé.", code="appointment_closed")
    _set_actor(db, user)
    a.status, a.confirmed_at = AppointmentStatus.confirmed, _now()
    _audit(db, user, "appointment.confirm", ENTITY, a.id)
    _commit(db)
    db.refresh(a)
    return view(db, a)


def _do_cancel(db: Session, user: User, a: Appointment, reason: str) -> None:
    a.status, a.cancellation_reason, a.cancelled_at, a.cancelled_by = (AppointmentStatus.cancelled, reason, _now(),
                                                                       user.id)
    _cancel_reminders(db, a)


def cancel(db: Session, user: User, appointment_id: int, reason: str) -> AppointmentOut:
    a = _owned(db, user, appointment_id, lock=True)
    _assert_changeable(a)
    _set_actor(db, user)
    _do_cancel(db, user, a, reason)
    _audit(db, user, "appointment.cancel", ENTITY, a.id, {"by": "candidate"})
    _commit(db)
    db.refresh(a)
    return view(db, a)


def reschedule(db: Session, user: User, appointment_id: int, slot_id: int) -> AppointmentOut:
    a = _owned(db, user, appointment_id, lock=True)
    _assert_changeable(a)
    if a.reschedule_count >= get_settings().appointment_max_reschedules:
        raise ConflictError("Nombre maximal de reports atteint : contactez l'établissement.",
                            code="too_many_reschedules")
    if slot_id == a.slot_id:
        raise UnprocessableError("Choisissez un autre créneau.")
    slot = _lock_slot(db, slot_id)
    if slot.purpose != a.purpose or slot.institution_id != _institution_of(a).id:
        raise UnprocessableError("Le nouveau créneau doit avoir le même motif et le même établissement.",
                                 details=[{"loc": ["body", "slot_id"], "msg": "créneau incompatible",
                                           "type": "value_error"}])
    if slot.program_id is not None and a.program_id is not None and slot.program_id != a.program_id:
        raise UnprocessableError("Ce créneau est réservé aux candidats d'une autre formation.")
    _set_actor(db, user)
    _do_cancel(db, user, a, "Reporté par le candidat")
    db.flush()
    new = _create_from_slot(db, user, a.dossier, slot, a.program_id, previous=a)
    _audit(db, user, "appointment.reschedule", ENTITY, new.id, {"from": a.id, "slot_id": slot.id})
    _commit(db, "Ce créneau vient d'être réservé : choisissez-en un autre.", "slot_taken")
    db.refresh(new)
    return view(db, new)


# ------------------------------------------------------------------------- personnel
def staff_scope(user: User) -> set[int] | None:
    """None = tous les établissements (admin, responsable d'entretien) ; sinon ceux du responsable."""
    if user.role_codes & {RoleCode.admin, RoleCode.responsable_entretien}:
        return None
    scope = {r.institution_id for r in user.roles if r.code in _INSTITUTION_ROLES and r.institution_id}
    if not scope:
        raise ForbiddenError("Aucun établissement dans votre périmètre.")
    return scope


def create_slots(db: Session, user: User, body: SlotsCreate) -> list[StaffSlotOut]:
    if not user.role_codes & set(SLOT_AUTHOR_ROLES):
        raise ForbiddenError("Seul un responsable publie des créneaux (il en est l'organisateur).")
    scope = staff_scope(user)
    if body.institution:
        institution = db.scalars(select(Institution).where(Institution.code == body.institution.upper())).first()
        if institution is None or (scope is not None and institution.id not in scope):
            raise UnprocessableError("Établissement inconnu ou hors de votre périmètre.",
                                     details=[{"loc": ["body", "institution"], "msg": "établissement invalide",
                                               "type": "reference"}])
    elif scope is not None and len(scope) == 1:
        institution = db.get(Institution, next(iter(scope)))
    else:
        raise UnprocessableError("Précisez l'établissement (institution).",
                                 details=[{"loc": ["body", "institution"], "msg": "requis", "type": "missing"}])
    new = sorted(body.slots, key=lambda s: s.starts_at)
    for i, s in enumerate(new):
        if s.starts_at < _now() + timedelta(hours=1):
            raise UnprocessableError("Un créneau doit commencer au moins une heure plus tard.",
                                     details=[{"loc": ["body", "slots", i, "starts_at"], "msg": "date passée",
                                               "type": "value_error"}])
        end = s.starts_at + timedelta(minutes=s.duration_minutes)
        if i + 1 < len(new) and new[i + 1].starts_at < end:
            raise UnprocessableError("Créneaux qui se chevauchent dans la demande.")
        if s.formation_id is not None:
            program = db.get(Program, s.formation_id)
            if program is None or program.institution_id != institution.id or \
                    program.status != ProgramStatus.published:
                raise UnprocessableError("Formation inconnue dans cet établissement.",
                                         details=[{"loc": ["body", "slots", i, "formation_id"],
                                                   "msg": "formation invalide", "type": "reference"}])
        overlap = db.scalars(select(AppointmentSlot).where(
            AppointmentSlot.organizer_id == user.id, AppointmentSlot.status == AppointmentSlotStatus.open,
            AppointmentSlot.starts_at < end,
            AppointmentSlot.starts_at > s.starts_at - timedelta(minutes=240))).all()
        if any(o.starts_at + timedelta(minutes=o.duration_minutes) > s.starts_at for o in overlap):
            raise ConflictError("Ce créneau chevauche un de vos créneaux ouverts.", code="slot_overlap",
                                details={"starts_at": s.starts_at.isoformat()})
    _set_actor(db, user)
    slots = []
    for s in new:
        slot = AppointmentSlot(institution_id=institution.id, organizer_id=user.id, purpose=s.purpose,
                               program_id=s.formation_id, starts_at=s.starts_at, duration_minutes=s.duration_minutes,
                               mode=s.mode, location=s.location,
                               meeting_url=str(s.meeting_url) if s.meeting_url else None)
        db.add(slot)
        slots.append(slot)
    db.flush()
    for slot in slots:
        _audit(db, user, "appointment_slot.create", SLOT_ENTITY, slot.id, {"institution_id": institution.id})
    _commit(db, "Créneau déjà publié à cette heure.", "slot_overlap")
    return [staff_slot_view(db, s) for s in slots]


def _scoped_slot(db: Session, user: User, slot_id: int, *, lock: bool = False) -> AppointmentSlot:
    scope = staff_scope(user)
    stmt = select(AppointmentSlot).where(AppointmentSlot.id == slot_id)
    if scope is not None:
        stmt = stmt.where(AppointmentSlot.institution_id.in_(scope))
    if lock:
        stmt = stmt.with_for_update()
    slot = db.scalars(stmt).first()
    if slot is None:
        raise NotFoundError(f"Créneau {slot_id} introuvable.")
    return slot


def staff_slots(db: Session, user: User, *, start: datetime | None, end: datetime | None,
                include_closed: bool) -> list[StaffSlotOut]:
    scope = staff_scope(user)
    stmt = select(AppointmentSlot)
    if scope is not None:
        stmt = stmt.where(AppointmentSlot.institution_id.in_(scope))
    if not include_closed:
        stmt = stmt.where(AppointmentSlot.status == AppointmentSlotStatus.open)
    stmt = stmt.where(AppointmentSlot.starts_at >= (start or _now() - timedelta(days=1)))
    if end is not None:
        stmt = stmt.where(AppointmentSlot.starts_at <= end)
    return [staff_slot_view(db, s) for s in db.scalars(stmt.order_by(AppointmentSlot.starts_at).limit(500))]


def close_slot(db: Session, user: User, slot_id: int) -> StaffSlotOut:
    slot = _scoped_slot(db, user, slot_id, lock=True)
    if slot.status == AppointmentSlotStatus.closed:
        raise ConflictError("Créneau déjà fermé.", code="slot_closed")
    if booked := _booked(db, slot.id):
        raise ConflictError("Créneau réservé : annulez d'abord le rendez-vous (le candidat sera prévenu).",
                            code="slot_booked", details={"appointment_id": booked})
    _set_actor(db, user)
    slot.status = AppointmentSlotStatus.closed
    _audit(db, user, "appointment_slot.close", SLOT_ENTITY, slot.id)
    _commit(db)
    db.refresh(slot)
    return staff_slot_view(db, slot)


def _scoped_appointment(db: Session, user: User, appointment_id: int, *, lock: bool = False) -> Appointment:
    scope = staff_scope(user)
    stmt = (select(Appointment).join(Dossier, Dossier.id == Appointment.dossier_id)
            .join(AdmissionCampaign, AdmissionCampaign.id == Dossier.campaign_id)
            .where(Appointment.id == appointment_id))
    if scope is not None:
        stmt = stmt.where(AdmissionCampaign.institution_id.in_(scope))
    if lock:
        stmt = stmt.with_for_update(of=Appointment)
    a = db.scalars(stmt).first()
    if a is None:
        raise NotFoundError(f"Rendez-vous {appointment_id} introuvable.")
    return a


def staff_appointments(db: Session, user: User, *, status: AppointmentStatus | None, start: datetime | None,
                       end: datetime | None, purpose: AppointmentPurpose | None) -> list[StaffAppointmentOut]:
    scope = staff_scope(user)
    stmt = (select(Appointment).join(Dossier, Dossier.id == Appointment.dossier_id)
            .join(AdmissionCampaign, AdmissionCampaign.id == Dossier.campaign_id))
    if scope is not None:
        stmt = stmt.where(AdmissionCampaign.institution_id.in_(scope))
    if status is not None:
        stmt = stmt.where(Appointment.status == status)
    if purpose is not None:
        stmt = stmt.where(Appointment.purpose == purpose)
    if start is not None:
        stmt = stmt.where(Appointment.scheduled_at >= start)
    if end is not None:
        stmt = stmt.where(Appointment.scheduled_at <= end)
    return [staff_view(db, a) for a in db.scalars(stmt.order_by(Appointment.scheduled_at).limit(500))]


def staff_get(db: Session, user: User, appointment_id: int) -> StaffAppointmentOut:
    return staff_view(db, _scoped_appointment(db, user, appointment_id))


def staff_cancel(db: Session, user: User, appointment_id: int, reason: str) -> StaffAppointmentOut:
    a = _scoped_appointment(db, user, appointment_id, lock=True)
    if _value(a.status) not in APPOINTMENT_ACTIVE_STATUSES:
        raise ConflictError("Rendez-vous déjà clos.", code="appointment_closed")
    _set_actor(db, user)
    _do_cancel(db, user, a, reason)
    _notify(db, a.dossier.candidate.user_id, a, "appointment", f"Rendez-vous du {_when(a)} annulé par "
            "l'établissement : réservez un autre créneau.", "appointment_cancelled_by_staff")
    _audit(db, user, "appointment.cancel", ENTITY, a.id, {"by": "staff"})
    _commit(db)
    db.refresh(a)
    return staff_view(db, a)


def record_attendance(db: Session, user: User, appointment_id: int, status: str) -> StaffAppointmentOut:
    a = _scoped_appointment(db, user, appointment_id, lock=True)
    if _value(a.status) not in APPOINTMENT_ACTIVE_STATUSES:
        raise ConflictError("Rendez-vous déjà clos.", code="appointment_closed")
    if a.scheduled_at > _now():
        raise ConflictError("La présence se relève après l'heure du rendez-vous.", code="appointment_not_started")
    _set_actor(db, user)
    a.status = AppointmentStatus(status)
    _cancel_reminders(db, a)
    _audit(db, user, "appointment.attendance", ENTITY, a.id, {"status": status})
    _commit(db)
    db.refresh(a)
    return staff_view(db, a)
