"""SA-75 — schémas de la gestion des rendez-vous (créneaux, réservation, report, annulation, présence)."""

from datetime import datetime
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, model_validator

from app.models.applications import AppointmentMode, AppointmentPurpose, AppointmentSlotStatus, AppointmentStatus


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class BookIn(_In):
    slot_id: int = Field(ge=1, description="Créneau ouvert choisi (GET /creneaux)")
    formation_id: int | None = Field(default=None, ge=1,
                                     description="Formation concernée (entretien) ; déduite du créneau sinon")


class RescheduleIn(_In):
    slot_id: int = Field(ge=1, description="Nouveau créneau")


class CancelIn(_In):
    reason: str = Field(min_length=3, max_length=500)


class AttendanceIn(_In):
    status: Literal["completed", "no_show"]


class SlotIn(_In):
    starts_at: datetime = Field(description="Début (avec fuseau horaire)")
    duration_minutes: int = Field(default=30, ge=5, le=240)
    purpose: AppointmentPurpose
    mode: AppointmentMode
    location: str | None = Field(default=None, max_length=255)
    meeting_url: HttpUrl | None = None
    formation_id: int | None = Field(default=None, ge=1, description="Réservé aux candidats de cette formation")

    @model_validator(mode="after")
    def _consistency(self) -> Self:
        if self.starts_at.tzinfo is None:
            raise ValueError("starts_at doit préciser le fuseau horaire")
        if self.mode == AppointmentMode.online and self.meeting_url is None:
            raise ValueError("meeting_url est requis pour un rendez-vous en ligne")
        if self.mode == AppointmentMode.on_site and not self.location:
            raise ValueError("location est requis pour un rendez-vous sur place")
        return self


class SlotsCreate(_In):
    institution: str | None = Field(default=None, max_length=20,
                                    description="Code établissement (obligatoire pour le responsable d'entretien)")
    slots: list[SlotIn] = Field(min_length=1, max_length=50)


class SlotOut(BaseModel):
    id: int
    institution_code: str
    purpose: AppointmentPurpose
    formation_id: int | None = None
    formation: str | None = None
    starts_at: datetime
    ends_at: datetime
    duration_minutes: int
    mode: AppointmentMode
    location: str | None = None
    meeting_url: str | None = None
    organizer: str


class StaffSlotOut(SlotOut):
    status: AppointmentSlotStatus
    booked_appointment_id: int | None = None


class AppointmentOut(BaseModel):
    id: int
    dossier_id: int
    institution_code: str
    purpose: AppointmentPurpose
    formation_id: int | None = None
    formation: str | None = None
    status: AppointmentStatus
    status_label: str
    scheduled_at: datetime
    duration_minutes: int
    mode: AppointmentMode
    location: str | None = None
    meeting_url: str | None = None
    organizer: str
    slot_id: int | None = None
    confirmed_at: datetime | None = None
    cancelled_at: datetime | None = None
    cancellation_reason: str | None = None
    rescheduled_from_id: int | None = None
    reschedule_count: int
    can_change: bool = Field(description="Report / annulation encore possibles par le candidat")
    change_deadline: datetime | None = None


class StaffAppointmentOut(AppointmentOut):
    candidate_id: int
    candidate_name: str


STATUS_LABELS = {
    "scheduled": "Réservé",
    "confirmed": "Confirmé par le candidat",
    "completed": "Effectué",
    "cancelled": "Annulé",
    "no_show": "Absent",
}
