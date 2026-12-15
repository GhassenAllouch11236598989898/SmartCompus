"""SA-74 — schémas du service de préinscription (espace candidat et espace responsable)."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.models.applications import PreinscriptionStatus

CheckStatus = Literal["ok", "warning", "missing", "blocking"]
Verdict = Literal["eligible", "to_verify", "not_eligible", "incomplete"]


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


def _clean(value: str | None) -> str | None:
    return value or None


class PreinscriptionCreate(_In):
    formation_id: int = Field(ge=1, description="Formation publiée visée")
    motivation: str | None = Field(default=None, max_length=2000, description="Lettre de motivation courte")

    _motivation = field_validator("motivation")(_clean)


class PreinscriptionPatch(_In):
    motivation: str | None = Field(default=None, max_length=2000)
    choice_rank: int | None = Field(default=None, ge=1, le=10, description="Ordre de préférence parmi les vœux")

    _motivation = field_validator("motivation")(_clean)


class CancelIn(_In):
    reason: str = Field(min_length=3, max_length=500, description="Motif de l'annulation")


class DecisionIn(_In):
    decision: Literal["validated", "rejected"]
    comment: str | None = Field(default=None, max_length=2000,
                                description="Obligatoire (10 caractères minimum) pour un refus")


class EligibilityCheck(BaseModel):
    code: str = Field(description="Identifiant du contrôle (profile_complete, minimum_average, bac_section...)")
    label: str
    status: CheckStatus
    detail: str | None = None


class EligibilityOut(BaseModel):
    verdict: Verdict = Field(description="Indicatif : la décision appartient au responsable de l'établissement")
    can_submit: bool
    checks: list[EligibilityCheck]
    missing_profile_fields: list[str] = Field(default_factory=list)
    other_steps: list[str] = Field(default_factory=list,
                                   description="Étapes d'admission prévues après la soumission (QCM, entretien...)")
    computed_at: datetime
    nature: str = ("Contrôle INDICATIF calculé à partir du profil et du catalogue publié : il ne constitue pas une "
                   "décision d'admission.")


class ProgramRef(BaseModel):
    id: int
    code: str
    title: str
    institution_code: str


class ReviewOut(BaseModel):
    reviewed_by: str | None = None
    reviewed_at: datetime | None = None
    comment: str | None = None


class PreinscriptionOut(BaseModel):
    id: int
    dossier_id: int
    formation: ProgramRef
    status: PreinscriptionStatus
    status_label: str
    choice_rank: int
    motivation: str | None = None
    editable: bool
    submitted_at: datetime | None = None
    cancelled_at: datetime | None = None
    cancellation_reason: str | None = None
    review: ReviewOut | None = None
    eligibility: EligibilityOut | None = Field(default=None,
                                               description="Instantané figé à la soumission (sinon calcul courant)")
    next_steps: list[str] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime


class CandidateRef(BaseModel):
    candidate_id: int
    full_name: str
    education_level: str | None = None
    bac_section: str | None = None
    bac_average: float | None = None


class ReviewPreinscriptionOut(PreinscriptionOut):
    candidate: CandidateRef


STATUS_LABELS = {
    "draft": "Brouillon (non soumise)",
    "submitted": "Soumise",
    "under_review": "En cours d'examen",
    "validated": "Validée",
    "rejected": "Refusée",
    "cancelled": "Annulée",
}
