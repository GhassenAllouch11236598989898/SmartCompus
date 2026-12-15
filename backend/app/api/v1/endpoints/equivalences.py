"""SA-70 — API du dossier de demande d'équivalence (espace candidat : ``/dossiers/me/equivalences``).

Réservée au candidat connecté (JWT, rôle ``candidate``) : un visiteur reçoit 401, un autre rôle 403, et la demande
d'un autre candidat 404. Les pièces sont envoyées en multipart/form-data, le reste en JSON.

Parcours : créer la demande -> déposer les pièces -> lancer l'extraction -> relire, corriger, compléter les matières
-> valider -> analyser la correspondance avec le programme officiel (SA-71, ``/correspondances``) -> générer le
rapport soumis au responsable pédagogique (SA-72, ``/rapports``) -> consulter la décision (``/decision``). Le taux est
INDICATIF : le candidat ne peut ni modifier les scores ni décider ; la décision finale est humaine
(``/equivalences/rapports``, espace responsable).
"""

from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, Path, Query, UploadFile, status
from fastapi.responses import Response

from app.api.deps import DbSession, require_roles
from app.api.v1.endpoints.documents import _content_disposition
from app.core.config import get_settings
from app.core.storage import LocalDocumentStorage, get_equivalence_storage
from app.llm.client import LLMClient, get_llm_client
from app.models import User
from app.models.applications import EquivalenceDocumentType, EquivalenceMatchCategory
from app.models.identity import RoleCode
from app.rag.embeddings import EmbeddingClient, get_embedding_client
from app.schemas.common import ERROR_RESPONSES
from app.schemas.equivalence_reports import FinalDecisionOut, ReportOut, ReportStateOut
from app.schemas.equivalences import (
    AnalysisOut,
    AnalysisSummaryOut,
    CourseMatchOut,
    CoverageOut,
    EquivalenceCreate,
    EquivalenceDocumentOut,
    EquivalenceOut,
    EquivalencePatch,
    ExtractionRunOut,
    MissingOut,
    SubjectCreate,
    SubjectListOut,
    SubjectOut,
    SubjectPatch,
    SubjectsValidationOut,
    UploadableType,
)
from app.services import equivalence_analyses as analyses
from app.services import equivalence_reports as reports
from app.services import equivalences as service
from app.services.documents import UploadedFile

router = APIRouter()

CandidateUser = Annotated[User, Depends(require_roles(RoleCode.candidate))]
Storage = Annotated[LocalDocumentStorage, Depends(get_equivalence_storage)]
LLM = Annotated[LLMClient, Depends(get_llm_client)]
RequestId = Annotated[int, Path(ge=1, description="Identifiant de la demande d'équivalence")]
DocumentId = Annotated[int, Path(ge=1, description="Identifiant de la pièce")]
SubjectId = Annotated[int, Path(ge=1, description="Identifiant de la matière")]
AnalysisId = Annotated[int, Path(ge=1, description="Identifiant de l'analyse")]
ReportId = Annotated[int, Path(ge=1, description="Identifiant du rapport")]
Embedder = Annotated[EmbeddingClient, Depends(get_embedding_client)]


def _responses(*codes: int) -> dict:
    return {c: ERROR_RESPONSES[c] for c in codes}


def _read_uploads(files: list[UploadFile]) -> list[UploadedFile]:
    limit = get_settings().equivalence_max_upload_mb * 1024 * 1024
    return [UploadedFile(data=f.file.read(limit + 1), filename=f.filename, content_type=f.content_type)
            for f in files]


# ------------------------------------------------------------------------- demandes
@router.post(
    "",
    response_model=EquivalenceOut,
    status_code=status.HTTP_201_CREATED,
    summary="Créer une demande d'équivalence",
    description="La demande est rattachée automatiquement au candidat connecté, dans son dossier de candidature de "
    "la campagne ouverte de l'établissement visé (dossier créé s'il n'existe pas). Une seule demande en cours par "
    "formation visée.",
    responses=_responses(401, 403, 409, 422),
)
def create_equivalence(db: DbSession, user: CandidateUser, body: EquivalenceCreate) -> EquivalenceOut:
    return service.create_request(db, user, body)


@router.get(
    "",
    response_model=list[EquivalenceOut],
    summary="Lister mes demandes d'équivalence",
    responses=_responses(401, 403),
)
def list_equivalences(db: DbSession, user: CandidateUser) -> list[EquivalenceOut]:
    return service.list_requests(db, user)


@router.get(
    "/{request_id}",
    response_model=EquivalenceOut,
    summary="Consulter une demande d'équivalence",
    responses=_responses(401, 403, 404, 422),
)
def get_equivalence(db: DbSession, user: CandidateUser, request_id: RequestId) -> EquivalenceOut:
    return service.get_request(db, user, request_id)


@router.patch(
    "/{request_id}",
    response_model=EquivalenceOut,
    summary="Modifier une demande d'équivalence",
    description="Modification partielle, possible tant que la demande n'est pas à l'étude (statuts `submitted` et "
    "`more_info_requested`) ; sinon 409 `request_locked`. La formation visée ne peut changer que dans le même "
    "établissement.",
    responses=_responses(401, 403, 404, 409, 422),
)
def update_equivalence(
    db: DbSession, user: CandidateUser, request_id: RequestId, body: EquivalencePatch,
) -> EquivalenceOut:
    return service.update_request(db, user, request_id, body)


# ------------------------------------------------------------------------- pièces
@router.post(
    "/{request_id}/documents",
    response_model=list[EquivalenceDocumentOut],
    status_code=status.HTTP_201_CREATED,
    summary="Déposer des pièces justificatives (PDF ou DOCX)",
    description="Un ou plusieurs fichiers du même type : `transcript` (relevé de notes), `diploma`, `syllabus` "
    "(descriptif de matières), `curriculum` (programme d'études), `other`. Type réel, taille, intégrité et doublons "
    "sont vérifiés pour tous les fichiers avant tout enregistrement. Les pièces restent privées (stockage séparé, "
    "jamais indexées dans la recherche documentaire). Un PDF scanné est accepté mais signalé `unreadable` (aucun OCR "
    "disponible).",
    responses=_responses(401, 403, 404, 409, 422),
)
def upload_equivalence_documents(
    db: DbSession,
    user: CandidateUser,
    storage: Storage,
    request_id: RequestId,
    files: Annotated[list[UploadFile], File(description="Fichiers PDF ou DOCX (10 Mo maximum chacun par défaut)")],
    document_type: Annotated[UploadableType, Form(description="transcript, diploma, syllabus, curriculum, other")],
) -> list[EquivalenceDocumentOut]:
    return service.upload_documents(db, user, storage, request_id, EquivalenceDocumentType(document_type),
                                    _read_uploads(files))


@router.get(
    "/{request_id}/documents",
    response_model=list[EquivalenceDocumentOut],
    summary="Lister les pièces d'une demande",
    responses=_responses(401, 403, 404, 422),
)
def list_equivalence_documents(
    db: DbSession, user: CandidateUser, request_id: RequestId,
) -> list[EquivalenceDocumentOut]:
    return service.list_documents(db, user, request_id)


@router.get(
    "/{request_id}/documents/{document_id}",
    response_model=EquivalenceDocumentOut,
    summary="Consulter une pièce et l'état de sa lecture",
    responses=_responses(401, 403, 404, 422),
)
def get_equivalence_document(
    db: DbSession, user: CandidateUser, request_id: RequestId, document_id: DocumentId,
) -> EquivalenceDocumentOut:
    return service.get_document(db, user, request_id, document_id)


@router.get(
    "/{request_id}/documents/{document_id}/fichier",
    response_class=Response,
    summary="Télécharger une pièce déposée",
    description="L'empreinte SHA-256 du fichier est recontrôlée à chaque téléchargement.",
    responses={
        200: {"description": "Fichier déposé", "content": {"application/pdf": {}, "application/octet-stream": {}}},
        **_responses(401, 403, 404),
    },
)
def download_equivalence_document(
    db: DbSession, user: CandidateUser, storage: Storage, request_id: RequestId, document_id: DocumentId,
) -> Response:
    data, filename, mime_type = service.document_file(db, user, storage, request_id, document_id)
    return Response(content=data, media_type=mime_type,
                    headers={"Content-Disposition": _content_disposition(filename),
                             "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"})


# ------------------------------------------------------------------------- extraction
@router.post(
    "/{request_id}/extraction",
    response_model=ExtractionRunOut,
    summary="Lancer l'extraction des matières",
    description="Lit les pièces en attente ou en échec (relevés, descriptifs, programmes) : tableaux et rubriques "
    "reconnus par règles, puis repli sur le LLM configuré si rien n'est reconnu. Aucune valeur n'est inventée "
    "(`null` si absente du document) ; chaque matière garde sa page et un passage source. Les pièces déjà lues ne "
    "sont pas relues, pour préserver les corrections. Un échec (service LLM indisponible) est signalé sur la pièce "
    "(`failed`) et peut être relancé.",
    responses=_responses(401, 403, 404, 409, 422),
)
def run_equivalence_extraction(
    db: DbSession, user: CandidateUser, storage: Storage, llm: LLM, request_id: RequestId,
) -> ExtractionRunOut:
    return service.run_extraction(db, user, storage, llm, request_id)


# ------------------------------------------------------------------------- matières
@router.get(
    "/{request_id}/matieres",
    response_model=SubjectListOut,
    summary="Consulter les matières extraites",
    description="Valeurs courantes, valeurs d'origine lues dans le document (`extracted`), champs corrigés, champs "
    "encore manquants et source (pièce, page, passage).",
    responses=_responses(401, 403, 404, 422),
)
def list_equivalence_subjects(
    db: DbSession,
    user: CandidateUser,
    request_id: RequestId,
    inclure_ecartees: Annotated[bool, Query(description="Inclure les matières écartées par le candidat")] = False,
) -> SubjectListOut:
    return service.list_subjects(db, user, request_id, include_removed=inclure_ecartees)


@router.post(
    "/{request_id}/matieres",
    response_model=SubjectOut,
    status_code=status.HTTP_201_CREATED,
    summary="Ajouter une matière oubliée",
    responses=_responses(401, 403, 404, 409, 422),
)
def add_equivalence_subject(
    db: DbSession, user: CandidateUser, request_id: RequestId, body: SubjectCreate,
) -> SubjectOut:
    return service.add_subject(db, user, request_id, body)


@router.patch(
    "/{request_id}/matieres/{subject_id}",
    response_model=SubjectOut,
    summary="Corriger ou compléter une matière",
    description="Seuls les champs envoyés changent ; `null` efface une valeur (sauf l'intitulé). Les valeurs "
    "d'origine restent conservées à part. Toute correction annule la validation des matières.",
    responses=_responses(401, 403, 404, 409, 422),
)
def update_equivalence_subject(
    db: DbSession, user: CandidateUser, request_id: RequestId, subject_id: SubjectId, body: SubjectPatch,
) -> SubjectOut:
    return service.update_subject(db, user, request_id, subject_id, body)


@router.delete(
    "/{request_id}/matieres/{subject_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Écarter une matière extraite par erreur",
    description="La matière n'apparaît plus dans la liste ; sa ligne est conservée pour la traçabilité "
    "(`inclure_ecartees=true`).",
    responses=_responses(401, 403, 404, 409, 422),
)
def remove_equivalence_subject(
    db: DbSession, user: CandidateUser, request_id: RequestId, subject_id: SubjectId,
) -> Response:
    service.remove_subject(db, user, request_id, subject_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/{request_id}/matieres/validation",
    response_model=SubjectsValidationOut,
    summary="Valider les matières corrigées",
    description="Le candidat confirme ses matières (au moins une, toutes les pièces lues). Les matières validées "
    "sont prêtes pour l'étude de l'équivalence ; les champs encore vides sont listés.",
    responses=_responses(401, 403, 404, 409, 422),
)
def validate_equivalence_subjects(db: DbSession, user: CandidateUser, request_id: RequestId) -> SubjectsValidationOut:
    return service.validate_subjects(db, user, request_id)


# ------------------------------------------------------------------------- SA-71 : correspondances
@router.post(
    "/{request_id}/correspondances",
    response_model=AnalysisOut,
    status_code=status.HTTP_201_CREATED,
    summary="Lancer (ou relancer) l'analyse de correspondance",
    description="Compare les matières **validées** du candidat aux matières du programme officiel visé (contenu, "
    "compétences, crédits, volume horaire) et calcule un taux **indicatif** de couverture. Chaque appel crée une "
    "nouvelle analyse (historique conservé) : à relancer après correction des matières. 409 si les matières ne sont "
    "pas validées (`subjects_not_validated`), si le programme officiel est indisponible "
    "(`official_program_unavailable`) ou si le catalogue est désactivé (`source_disabled`, SA-67) ; 503 si le service "
    "d'embeddings est indisponible. Ce n'est jamais une décision d'équivalence.",
    responses=_responses(401, 403, 404, 409, 422, 503),
)
def run_correspondence_analysis(
    db: DbSession, user: CandidateUser, embedder: Embedder, llm: LLM, request_id: RequestId,
) -> AnalysisOut:
    return analyses.run_analysis(db, user, request_id, embedder, llm)


@router.get(
    "/{request_id}/correspondances",
    response_model=AnalysisOut,
    summary="Consulter la dernière analyse de correspondance",
    description="Taux, bornes, part évaluable, catégories, avertissements, méthode, références des données utilisées "
    "et détail par matière du programme. `stale=true` : les matières ont changé depuis, relancer l'analyse.",
    responses=_responses(401, 403, 404, 422),
)
def get_latest_correspondence(db: DbSession, user: CandidateUser, request_id: RequestId) -> AnalysisOut:
    return analyses.latest_analysis(db, user, request_id)


@router.get(
    "/{request_id}/correspondances/historique",
    response_model=list[AnalysisSummaryOut],
    summary="Historique des analyses de correspondance",
    responses=_responses(401, 403, 404, 422),
)
def list_correspondence_analyses(
    db: DbSession, user: CandidateUser, request_id: RequestId,
) -> list[AnalysisSummaryOut]:
    return analyses.history(db, user, request_id)


@router.get(
    "/{request_id}/correspondances/matieres",
    response_model=list[CourseMatchOut],
    summary="Correspondances détaillées par matière du programme",
    description="Pour chaque matière cible : matières du candidat associées, score, compétences couvertes et "
    "manquantes, écarts de crédits et d'heures, informations indisponibles, justification.",
    responses=_responses(401, 403, 404, 422),
)
def list_course_matches(
    db: DbSession,
    user: CandidateUser,
    request_id: RequestId,
    categorie: Annotated[EquivalenceMatchCategory | None, Query(description="Filtrer par catégorie")] = None,
) -> list[CourseMatchOut]:
    return analyses.course_matches(db, user, request_id, categorie.value if categorie else None)


@router.get(
    "/{request_id}/correspondances/taux",
    response_model=CoverageOut,
    summary="Taux global indicatif de correspondance",
    responses=_responses(401, 403, 404, 422),
)
def get_coverage_rate(db: DbSession, user: CandidateUser, request_id: RequestId) -> CoverageOut:
    return analyses.coverage(db, user, request_id)


@router.get(
    "/{request_id}/correspondances/manquantes",
    response_model=MissingOut,
    summary="Matières et compétences manquantes",
    description="Matières du programme sans correspondance, matières nécessitant potentiellement un complément de "
    "formation, compétences non couvertes et matières du candidat non utilisées.",
    responses=_responses(401, 403, 404, 422),
)
def get_missing_courses(db: DbSession, user: CandidateUser, request_id: RequestId) -> MissingOut:
    return analyses.missing(db, user, request_id)


@router.get(
    "/{request_id}/correspondances/{analysis_id}",
    response_model=AnalysisOut,
    summary="Consulter une analyse précise (historique)",
    responses=_responses(401, 403, 404, 422),
)
def get_correspondence_analysis(
    db: DbSession, user: CandidateUser, request_id: RequestId, analysis_id: AnalysisId,
) -> AnalysisOut:
    return analyses.get_analysis(db, user, request_id, analysis_id)


# ------------------------------------------------------------------------- SA-72 : rapport et décision
@router.post(
    "/{request_id}/rapports",
    response_model=ReportOut,
    status_code=status.HTTP_201_CREATED,
    summary="Générer le rapport d'équivalence (soumis au responsable)",
    description="Fige les résultats de la **dernière analyse** de correspondance (sans aucun recalcul) et les données "
    "du dossier dans un rapport versionné, à l'état `pending_review` (à examiner). 409 : aucune analyse "
    "(`no_analysis`), matières modifiées depuis l'analyse (`analysis_stale`), rapport déjà généré pour cette analyse "
    "(`report_already_generated`) ou demande déjà décidée (`request_already_decided`). Après correction des matières "
    "et nouvelle analyse, une nouvelle version peut être générée ; les précédentes deviennent obsolètes.",
    responses=_responses(401, 403, 404, 409, 422),
)
def generate_equivalence_report(db: DbSession, user: CandidateUser, request_id: RequestId) -> ReportOut:
    return reports.generate_report(db, user, request_id)


@router.get(
    "/{request_id}/rapports",
    response_model=ReportOut,
    summary="Consulter le rapport le plus récent",
    description="Rapport indicatif (`content`) et, séparément, décision humaine (`decision`, `null` tant que le "
    "rapport est à examiner). `obsolete=true` : le dossier a changé, le rapport ne peut plus être décidé.",
    responses=_responses(401, 403, 404, 422),
)
def get_latest_report(db: DbSession, user: CandidateUser, request_id: RequestId) -> ReportOut:
    return reports.latest_report(db, user, request_id)


@router.get(
    "/{request_id}/rapports/historique",
    response_model=list[ReportStateOut],
    summary="Historique des versions du rapport",
    responses=_responses(401, 403, 404, 422),
)
def list_report_versions(db: DbSession, user: CandidateUser, request_id: RequestId) -> list[ReportStateOut]:
    return reports.report_history(db, user, request_id)


@router.get(
    "/{request_id}/rapports/{report_id}",
    response_model=ReportOut,
    summary="Consulter une version précise du rapport",
    responses=_responses(401, 403, 404, 422),
)
def get_report_version(db: DbSession, user: CandidateUser, request_id: RequestId, report_id: ReportId) -> ReportOut:
    return reports.get_report(db, user, request_id, report_id)


@router.get(
    "/{request_id}/decision",
    response_model=FinalDecisionOut,
    summary="Consulter la décision finale et sa justification",
    description="Décision prise par le responsable pédagogique (validé -> demande `accepted`, refusé -> `rejected`) "
    "et sa motivation. `decided=false` tant qu'aucune décision n'a été prise.",
    responses=_responses(401, 403, 404, 422),
)
def get_final_decision(db: DbSession, user: CandidateUser, request_id: RequestId) -> FinalDecisionOut:
    return reports.candidate_decision(db, user, request_id)
