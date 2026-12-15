"""SA-72 — examen des rapports d'équivalence et décision humaine (espace responsable : ``/equivalences/rapports``).

Réservé aux responsables pédagogiques IIT / ISB (JWT) : un visiteur reçoit 401, un candidat ou un autre rôle 403,
et un rapport hors de l'établissement du responsable 404. La décision (valider / refuser) est toujours motivée,
enregistrée avec l'identité du responsable et la date, journalisée, et reportée sur la demande d'équivalence.
L'agent IA et le LLM n'ont aucun accès à ces routes ni au service de décision.
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query, status
from fastapi.responses import Response

from app.api.deps import DbSession, require_roles
from app.api.v1.endpoints.documents import _content_disposition
from app.core.storage import LocalDocumentStorage, get_equivalence_storage
from app.models import User
from app.models.applications import EquivalenceReportStatus
from app.models.identity import RoleCode
from app.schemas.common import ERROR_RESPONSES
from app.schemas.equivalence_reports import (
    DecisionIn,
    FinalDecisionOut,
    ObservationIn,
    ObservationOut,
    ReportSummaryOut,
    ReviewReportOut,
)
from app.services import equivalence_reports as reports

router = APIRouter()

Reviewer = Annotated[User, Depends(require_roles(*reports.REVIEWER_ROLES))]
Storage = Annotated[LocalDocumentStorage, Depends(get_equivalence_storage)]
ReportId = Annotated[int, Path(ge=1, description="Identifiant du rapport")]
DocumentId = Annotated[int, Path(ge=1, description="Identifiant de la pièce")]


def _responses(*codes: int) -> dict:
    return {c: ERROR_RESPONSES[c] for c in codes}


@router.get(
    "",
    response_model=list[ReportSummaryOut],
    summary="Lister les rapports (par défaut : à examiner)",
    description="Rapports des formations de l'établissement du responsable, du plus ancien au plus récent. "
    "`statut` : `pending_review` (défaut), `validated` ou `rejected` ; `tous=true` pour tous les états. "
    "Un rapport `obsolete` ne peut pas être décidé (une nouvelle version est attendue).",
    responses=_responses(401, 403, 422),
)
def list_equivalence_reports(
    db: DbSession,
    user: Reviewer,
    statut: Annotated[EquivalenceReportStatus, Query(description="État des rapports")] =
    EquivalenceReportStatus.pending_review,
    tous: Annotated[bool, Query(description="Ignorer le filtre d'état")] = False,
) -> list[ReportSummaryOut]:
    return reports.list_reports(db, user, None if tous else statut)


@router.get(
    "/{report_id}",
    response_model=ReviewReportOut,
    summary="Examiner un rapport détaillé",
    description="Rapport indicatif figé (correspondances par matière, compétences, écarts, incertitudes, "
    "justifications, méthode et date de l'analyse), pièces justificatives, observations, autres versions et décision.",
    responses=_responses(401, 403, 404, 422),
)
def get_equivalence_report(db: DbSession, user: Reviewer, report_id: ReportId) -> ReviewReportOut:
    return reports.review_report(db, user, report_id)


@router.get(
    "/{report_id}/documents/{document_id}/fichier",
    response_class=Response,
    summary="Consulter une pièce justificative du dossier",
    description="Fichier privé du candidat (empreinte SHA-256 recontrôlée) ; chaque consultation est journalisée.",
    responses={
        200: {"description": "Fichier déposé", "content": {"application/pdf": {}, "application/octet-stream": {}}},
        **_responses(401, 403, 404),
    },
)
def download_report_document(
    db: DbSession, user: Reviewer, storage: Storage, report_id: ReportId, document_id: DocumentId,
) -> Response:
    data, filename, mime_type = reports.review_document(db, user, storage, report_id, document_id)
    return Response(content=data, media_type=mime_type,
                    headers={"Content-Disposition": _content_disposition(filename),
                             "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"})


@router.post(
    "/{report_id}/observations",
    response_model=ObservationOut,
    status_code=status.HTTP_201_CREATED,
    summary="Ajouter une observation",
    description="Observation interne (non visible du candidat), conservée en ajout seul.",
    responses=_responses(401, 403, 404, 422),
)
def add_report_observation(db: DbSession, user: Reviewer, report_id: ReportId, body: ObservationIn) \
        -> ObservationOut:
    return reports.add_observation(db, user, report_id, body.content)


_DECISION_ERRORS = ("409 : rapport déjà décidé (`report_already_decided`), demande déjà décidée "
                    "(`request_already_decided`) ou rapport obsolète (`report_obsolete`, motifs dans `details`).")


@router.post(
    "/{report_id}/validation",
    response_model=ReviewReportOut,
    summary="Valider le rapport (décision humaine finale)",
    description="Le rapport passe en `validated` et la demande en `accepted`, avec le responsable, la date et la "
    "justification (obligatoire, au moins 10 caractères). " + _DECISION_ERRORS,
    responses=_responses(401, 403, 404, 409, 422),
)
def validate_equivalence_report(db: DbSession, user: Reviewer, report_id: ReportId, body: DecisionIn) \
        -> ReviewReportOut:
    return reports.decide(db, user, report_id, EquivalenceReportStatus.validated, body.justification)


@router.post(
    "/{report_id}/refus",
    response_model=ReviewReportOut,
    summary="Refuser le rapport (décision humaine finale)",
    description="Le rapport passe en `rejected` et la demande en `rejected`, avec le responsable, la date et la "
    "justification (obligatoire, au moins 10 caractères). " + _DECISION_ERRORS,
    responses=_responses(401, 403, 404, 409, 422),
)
def reject_equivalence_report(db: DbSession, user: Reviewer, report_id: ReportId, body: DecisionIn) \
        -> ReviewReportOut:
    return reports.decide(db, user, report_id, EquivalenceReportStatus.rejected, body.justification)


@router.get(
    "/{report_id}/decision",
    response_model=FinalDecisionOut,
    summary="Consulter la décision finale et sa justification",
    responses=_responses(401, 403, 404, 422),
)
def get_report_decision(db: DbSession, user: Reviewer, report_id: ReportId) -> FinalDecisionOut:
    return reports.reviewer_decision(db, user, report_id)
