"""SA-75 — API des rendez-vous.

* Espace candidat ``/dossiers/me/rendez-vous`` (rôle ``candidate``) : créneaux disponibles, réservation,
  confirmation, report, annulation.
* Espace personnel ``/rendez-vous`` (responsables IIT / ISB pour leur établissement, responsable d'entretien et admin
  pour tous) : publication et fermeture de créneaux, planning, annulation motivée, relevé de présence.
"""

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query, status

from app.api.deps import DbSession, require_roles
from app.models import User
from app.models.applications import AppointmentPurpose, AppointmentStatus
from app.models.identity import RoleCode
from app.schemas.appointments import (
    AppointmentOut,
    AttendanceIn,
    BookIn,
    CancelIn,
    RescheduleIn,
    SlotOut,
    SlotsCreate,
    StaffAppointmentOut,
    StaffSlotOut,
)
from app.schemas.common import ERROR_RESPONSES
from app.services import appointments as service

router = APIRouter()
staff_router = APIRouter()

CandidateUser = Annotated[User, Depends(require_roles(RoleCode.candidate))]
Staff = Annotated[User, Depends(require_roles(*service.STAFF_ROLES))]
AppointmentId = Annotated[int, Path(ge=1, description="Identifiant du rendez-vous")]
SlotId = Annotated[int, Path(ge=1, description="Identifiant du créneau")]


def _responses(*codes: int) -> dict:
    return {c: ERROR_RESPONSES[c] for c in codes}


# ------------------------------------------------------------------------- candidat
@router.get("/creneaux", response_model=list[SlotOut], summary="Créneaux disponibles",
            description="Créneaux ouverts, non réservés, commençant au moins `APPOINTMENT_MIN_LEAD_HOURS` plus tard.",
            responses=_responses(401, 403, 422))
def available_slots(
    db: DbSession, user: CandidateUser,
    etablissement: Annotated[str | None, Query(max_length=20, description="IIT, ISB...")] = None,
    motif: Annotated[AppointmentPurpose | None, Query(description="orientation ou interview")] = None,
    formation_id: Annotated[int | None, Query(ge=1)] = None,
) -> list[SlotOut]:
    del user
    return service.list_slots(db, institution=etablissement, purpose=motif, program_id=formation_id)


@router.post("", response_model=AppointmentOut, status_code=status.HTTP_201_CREATED,
             summary="Réserver un créneau",
             description="Un entretien exige une préinscription soumise dans l'établissement. Un seul rendez-vous actif "
             "par motif : sinon 409 `appointment_exists` (reporter).",
             responses=_responses(401, 403, 404, 409, 422))
def book(db: DbSession, user: CandidateUser, body: BookIn) -> AppointmentOut:
    return service.book(db, user, body.slot_id, body.formation_id)


@router.get("", response_model=list[AppointmentOut], summary="Mes rendez-vous", responses=_responses(401, 403))
def list_mine(db: DbSession, user: CandidateUser) -> list[AppointmentOut]:
    return service.list_mine(db, user)


@router.get("/{appointment_id}", response_model=AppointmentOut, summary="Consulter un rendez-vous",
            responses=_responses(401, 403, 404, 422))
def get_mine(db: DbSession, user: CandidateUser, appointment_id: AppointmentId) -> AppointmentOut:
    return service.get_mine(db, user, appointment_id)


@router.post("/{appointment_id}/confirmation", response_model=AppointmentOut, summary="Confirmer ma présence",
             responses=_responses(401, 403, 404, 409, 422))
def confirm(db: DbSession, user: CandidateUser, appointment_id: AppointmentId) -> AppointmentOut:
    return service.confirm(db, user, appointment_id)


@router.post("/{appointment_id}/report", response_model=AppointmentOut, status_code=status.HTTP_201_CREATED,
             summary="Reporter sur un autre créneau",
             description="Annule le rendez-vous et en crée un nouveau lié (`rescheduled_from_id`).",
             responses=_responses(401, 403, 404, 409, 422))
def reschedule(db: DbSession, user: CandidateUser, appointment_id: AppointmentId, body: RescheduleIn
               ) -> AppointmentOut:
    return service.reschedule(db, user, appointment_id, body.slot_id)


@router.post("/{appointment_id}/annulation", response_model=AppointmentOut, summary="Annuler un rendez-vous",
             responses=_responses(401, 403, 404, 409, 422))
def cancel(db: DbSession, user: CandidateUser, appointment_id: AppointmentId, body: CancelIn) -> AppointmentOut:
    return service.cancel(db, user, appointment_id, body.reason)


# ------------------------------------------------------------------------- personnel
@staff_router.post("/creneaux", response_model=list[StaffSlotOut], status_code=status.HTTP_201_CREATED,
                   summary="Publier des créneaux", responses=_responses(401, 403, 409, 422))
def create_slots(db: DbSession, user: Staff, body: SlotsCreate) -> list[StaffSlotOut]:
    return service.create_slots(db, user, body)


@staff_router.get("/creneaux", response_model=list[StaffSlotOut], summary="Créneaux de mon périmètre",
                  responses=_responses(401, 403, 422))
def staff_slots(db: DbSession, user: Staff, debut: datetime | None = None, fin: datetime | None = None,
                fermes: bool = False) -> list[StaffSlotOut]:
    return service.staff_slots(db, user, start=debut, end=fin, include_closed=fermes)


@staff_router.post("/creneaux/{slot_id}/fermeture", response_model=StaffSlotOut, summary="Fermer un créneau",
                   responses=_responses(401, 403, 404, 409, 422))
def close_slot(db: DbSession, user: Staff, slot_id: SlotId) -> StaffSlotOut:
    return service.close_slot(db, user, slot_id)


@staff_router.get("", response_model=list[StaffAppointmentOut], summary="Planning des rendez-vous",
                  responses=_responses(401, 403, 422))
def staff_appointments(db: DbSession, user: Staff, statut: AppointmentStatus | None = None,
                       motif: AppointmentPurpose | None = None, debut: datetime | None = None,
                       fin: datetime | None = None) -> list[StaffAppointmentOut]:
    return service.staff_appointments(db, user, status=statut, start=debut, end=fin, purpose=motif)


@staff_router.get("/{appointment_id}", response_model=StaffAppointmentOut, summary="Détail d'un rendez-vous",
                  responses=_responses(401, 403, 404, 422))
def staff_get(db: DbSession, user: Staff, appointment_id: AppointmentId) -> StaffAppointmentOut:
    return service.staff_get(db, user, appointment_id)


@staff_router.post("/{appointment_id}/annulation", response_model=StaffAppointmentOut,
                   summary="Annuler (le candidat est prévenu)", responses=_responses(401, 403, 404, 409, 422))
def staff_cancel(db: DbSession, user: Staff, appointment_id: AppointmentId, body: CancelIn) -> StaffAppointmentOut:
    return service.staff_cancel(db, user, appointment_id, body.reason)


@staff_router.post("/{appointment_id}/presence", response_model=StaffAppointmentOut,
                   summary="Relever la présence (effectué / absent)", responses=_responses(401, 403, 404, 409, 422))
def attendance(db: DbSession, user: Staff, appointment_id: AppointmentId, body: AttendanceIn) -> StaffAppointmentOut:
    return service.record_attendance(db, user, appointment_id, body.status)
