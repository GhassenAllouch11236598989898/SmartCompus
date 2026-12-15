"""SA-72 — schémas des rapports d'équivalence et de la décision humaine.

Deux natures d'information sont toujours séparées dans les réponses :

* ``content`` : rapport INDICATIF, instantané figé des résultats de l'analyse automatique (SA-71) ;
* ``decision`` : décision FINALE, prise et motivée par un responsable pédagogique humain.
"""

from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from app.models.applications import EquivalenceReportStatus, EquivalenceStatus
from app.schemas.equivalences import EquivalenceDocumentOut, TargetProgramOut

Justification = Annotated[str, StringConstraints(strip_whitespace=True, min_length=10, max_length=5000)]
ObservationText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=5000)]

STATUS_LABELS = {"pending_review": "À examiner", "validated": "Validé", "rejected": "Refusé"}


class DecisionIn(BaseModel):
    """Motivation obligatoire de la décision (au moins 10 caractères)."""

    model_config = ConfigDict(extra="forbid")

    justification: Justification = Field(description="Motivation de la décision, communiquée au candidat")


class ObservationIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    content: ObservationText = Field(description="Observation interne du responsable (non visible du candidat)")


class ReviewerOut(BaseModel):
    id: int
    full_name: str


class ObservationOut(BaseModel):
    id: int
    author: ReviewerOut
    content: str
    created_at: datetime


class DecisionOut(BaseModel):
    """Décision FINALE et humaine (``null`` tant que le rapport est à examiner)."""

    kind: Literal["human_decision"] = "human_decision"
    report_id: int
    report_version: int
    decision: Literal["validated", "rejected"]
    request_status: EquivalenceStatus = Field(description="Statut résultant de la demande (accepted / rejected)")
    justification: str
    decided_at: datetime
    decided_by: ReviewerOut | None = Field(None, description="Responsable (visible des seuls responsables)")


class FinalDecisionOut(BaseModel):
    request_id: int
    request_status: EquivalenceStatus
    decided: bool
    decision: DecisionOut | None
    message: str


class ReportStateOut(BaseModel):
    id: int
    request_id: int
    version: int
    status: EquivalenceReportStatus
    status_label: str
    generated_at: datetime
    analysis_id: int
    method_version: str
    coverage_rate: float | None = Field(description="Taux INDICATIF de l'analyse (repris de SA-71, non recalculé)")
    obsolete: bool = Field(description="Données ou analyse du dossier modifiées depuis : décision impossible")
    obsolete_reasons: list[str]


class ReportOut(ReportStateOut):
    nature: str = Field(description="Rappel : résultat indicatif, la décision finale est humaine")
    content: dict[str, Any] = Field(description="Rapport figé (instantané de l'analyse et du dossier)")
    decision: DecisionOut | None


class ReportSummaryOut(ReportStateOut):
    target_program: TargetProgramOut
    origin_diploma: str
    origin_institution: str
    categories: dict[str, int]
    decided_at: datetime | None


class ReviewReportOut(ReportOut):
    """Vue responsable : rapport, pièces justificatives, observations, autres versions."""

    candidate_name: str
    request_status: EquivalenceStatus
    documents: list[EquivalenceDocumentOut]
    observations: list[ObservationOut]
    versions: list[ReportStateOut]
