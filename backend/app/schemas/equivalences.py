"""SA-70 — schémas du dossier de demande d'équivalence (candidat) : demande, pièces, matières extraites et corrigées.

``SubjectValues`` sert à la fois à valider les matières lues dans les documents (extraction) et les corrections du
candidat : un champ absent du document vaut ``null`` (jamais de valeur inventée).
"""

from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.models.applications import (
    EducationLevel,
    EquivalenceMatchCategory,
    EquivalenceExtractionStatus,
    EquivalenceStatus,
    EquivalenceSubjectOrigin,
)

SUBJECT_FIELDS = ("name", "code", "semester", "academic_year", "grade", "grade_scale", "coefficient", "credits",
                  "hours", "description", "competencies")
# Champs utiles à la comparaison (SA-71) signalés comme manquants quand ils sont vides.
COMPARISON_FIELDS = ("code", "semester", "academic_year", "grade", "grade_scale", "coefficient", "credits", "hours",
                     "description", "competencies")

UploadableType = Literal["transcript", "diploma", "syllabus", "curriculum", "other"]
Competency = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
ShortText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]


# ------------------------------------------------------------------------- demande
class EquivalenceCreate(BaseModel):
    """Création d'une demande : le dossier est rattaché automatiquement au candidat connecté."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    target_program_id: int = Field(ge=1, description="Formation visée (catalogue officiel)")
    origin_diploma: str = Field(min_length=2, max_length=255, description="Diplôme d'origine, ex. « Licence (L2) »")
    origin_institution: str = Field(min_length=2, max_length=255, description="Établissement d'origine")
    origin_country: str = Field("TN", pattern=r"^[A-Z]{2}$", description="Pays d'origine (code ISO 3166-1, ex. TN)")
    origin_level: EducationLevel | None = Field(None, description="Niveau d'études atteint")
    specialty: str | None = Field(None, min_length=2, max_length=255, description="Spécialité / parcours d'origine")
    requested_entry_level: str | None = Field(None, min_length=2, max_length=100,
                                              description="Niveau d'intégration souhaité, ex. « 1ère année cycle "
                                                          "ingénieur »")


class EquivalencePatch(BaseModel):
    """Modification partielle (uniquement tant que la demande n'est pas à l'étude)."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    target_program_id: int | None = Field(None, ge=1)
    origin_diploma: str | None = Field(None, min_length=2, max_length=255)
    origin_institution: str | None = Field(None, min_length=2, max_length=255)
    origin_country: str | None = Field(None, pattern=r"^[A-Z]{2}$")
    origin_level: EducationLevel | None = None
    specialty: str | None = Field(None, min_length=2, max_length=255)
    requested_entry_level: str | None = Field(None, min_length=2, max_length=100)


class TargetProgramOut(BaseModel):
    id: int
    code: str
    title: str
    institution_code: str


class EquivalenceOut(BaseModel):
    id: int
    dossier_id: int
    status: EquivalenceStatus
    editable: bool = Field(description="Le candidat peut encore modifier la demande, ses pièces et ses matières")
    target_program: TargetProgramOut
    origin_diploma: str
    origin_institution: str
    origin_country: str
    origin_level: EducationLevel | None
    specialty: str | None
    requested_entry_level: str | None
    submitted_at: datetime
    updated_at: datetime
    review_comment: str | None = Field(None, description="Commentaire du responsable (ex. pièces demandées)")
    documents_count: int
    subjects_count: int = Field(description="Matières retenues (hors matières écartées)")
    subjects_validated_at: datetime | None = Field(None, description="Validation des matières par le candidat")


# ------------------------------------------------------------------------- pièces
class ExtractionIssueOut(BaseModel):
    code: str
    message: str
    page: int | None = None
    severity: str = "warning"


class ExtractionReportOut(BaseModel):
    status: EquivalenceExtractionStatus
    method: Literal["regles", "llm"] | None = Field(None, description="regles : tableaux / rubriques ; llm : repli")
    subjects_found: int = 0
    message: str | None = None
    pages: int | None = None
    issues: list[ExtractionIssueOut] = Field(default_factory=list)


class EquivalenceDocumentOut(BaseModel):
    id: int
    document_type: str
    file_name: str
    mime_type: str
    size_bytes: int
    sha256: str
    uploaded_at: datetime
    extraction_status: EquivalenceExtractionStatus
    extracted_at: datetime | None
    extraction: ExtractionReportOut | None = Field(None, description="Dernière lecture des matières")


class ExtractionRunOut(BaseModel):
    request_id: int
    documents: list[EquivalenceDocumentOut]
    subjects_added: int
    subjects_total: int
    message: str


# ------------------------------------------------------------------------- matières
class SubjectValues(BaseModel):
    """Données d'une matière (lue dans un document ou saisie). ``null`` = information absente."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str | None = Field(None, min_length=1, max_length=255, description="Intitulé de la matière")
    code: str | None = Field(None, min_length=1, max_length=50)
    semester: str | None = Field(None, min_length=1, max_length=20, description="ex. S1")
    academic_year: str | None = Field(None, min_length=1, max_length=20, description="ex. 2023-2024")
    grade: Decimal | None = Field(None, ge=0, le=1000, decimal_places=2, description="Note obtenue")
    grade_scale: Decimal | None = Field(None, gt=0, le=1000, decimal_places=2, description="Barème (ex. 20)")
    coefficient: Decimal | None = Field(None, ge=0, le=100, decimal_places=2)
    credits: Decimal | None = Field(None, ge=0, le=100, decimal_places=2)
    hours: Decimal | None = Field(None, ge=0, le=5000, decimal_places=2, description="Volume horaire (heures)")
    description: str | None = Field(None, min_length=1, max_length=5000, description="Contenu pédagogique")
    competencies: list[Competency] = Field(default_factory=list, max_length=30,
                                           description="Compétences et objectifs pédagogiques")

    @model_validator(mode="after")
    def _grade_within_scale(self) -> "SubjectValues":
        if self.grade is not None and self.grade_scale is not None and self.grade > self.grade_scale:
            raise ValueError("La note ne peut pas dépasser le barème.")
        return self


class SubjectCreate(SubjectValues):
    """Matière oubliée, ajoutée par le candidat (l'intitulé est obligatoire)."""

    name: ShortText = Field(description="Intitulé de la matière")


class SubjectPatch(SubjectValues):
    """Correction : seuls les champs envoyés changent ; ``null`` efface une valeur (sauf l'intitulé)."""


class SubjectSourceOut(BaseModel):
    document_id: int | None
    file_name: str | None
    page: int | None
    excerpt: str | None


class SubjectOut(SubjectValues):
    model_config = ConfigDict(extra="ignore")

    id: int
    name: str
    origin: EquivalenceSubjectOrigin
    position: int
    source: SubjectSourceOut | None = Field(None, description="Document, page et passage d'où vient la matière")
    extracted: dict[str, Any] | None = Field(None, description="Valeurs d'origine lues dans le document (figées)")
    corrected_fields: list[str] = Field(description="Champs corrigés ou complétés par le candidat")
    missing_fields: list[str] = Field(description="Champs utiles à l'étude de l'équivalence encore vides")
    removed: bool = False
    updated_at: datetime


class SubjectListOut(BaseModel):
    request_id: int
    subjects_validated_at: datetime | None
    editable: bool
    items: list[SubjectOut]


class SubjectsValidationOut(BaseModel):
    request_id: int
    subjects_validated_at: datetime
    subjects_count: int
    incomplete: list[dict[str, Any]] = Field(description="Matières validées avec des champs encore vides "
                                                         "(id, intitulé, champs manquants)")


# ------------------------------------------------------------------------- SA-71 : correspondances
class CourseRefOut(BaseModel):
    id: int
    code: str | None
    name: str
    semester: str | None
    credits: float | None
    hours: float | None
    competencies: list[str] = Field(default_factory=list)


class CourseMatchOut(BaseModel):
    """Résultat pour une matière du programme cible : catégorie, score et explication critère par critère."""

    course: CourseRefOut
    category: EquivalenceMatchCategory = Field(description="strong, partial, weak, missing, insufficient")
    score: float | None = Field(description="0 à 1 sur les critères disponibles ; null si non évaluable")
    information_coverage: float = Field(description="Part (pondérée) des critères disponibles, 0 à 1")
    uncertainty: Literal["low", "medium", "high"]
    counted: bool = Field(description="Prise en compte dans le taux global (false : informations insuffisantes)")
    needs_complement: bool = Field(description="Complément de formation potentiellement nécessaire")
    matched_subjects: list[dict[str, Any]] = Field(description="Matières du candidat associées (similarités, parts "
                                                               "de crédits et d'heures allouées)")
    criteria: dict[str, dict[str, Any]] = Field(description="content, competencies, credits, hours : disponible, "
                                                            "score, motif d'indisponibilité, détails")
    covered_competencies: list[dict[str, Any]]
    missing_competencies: list[str]
    credit_gap: float | None = Field(None, description="Crédits apportés - crédits attendus")
    hours_gap: float | None = Field(None, description="Heures apportées - heures attendues")
    unavailable: list[str] = Field(description="Informations indisponibles")
    close_titles_not_retained: list[dict[str, Any]] = Field(
        description="Intitulés proches mais contenus différents : non retenus")
    llm_review: dict[str, Any] | None = Field(None, description="Avis pédagogique facultatif du LLM (sans effet sur "
                                                                "le score)")
    justification: str


class CoverageOut(BaseModel):
    """Taux global INDICATIF de couverture du programme cible (jamais une décision)."""

    analysis_id: int
    coverage_rate: float | None = Field(description="% du programme couvert, sur les matières évaluables")
    coverage_low: float | None = Field(description="Borne basse : matières non évaluables comptées 0 %")
    coverage_high: float | None = Field(description="Borne haute : matières non évaluables comptées 100 %")
    evaluated_share: float = Field(description="% du programme (pondéré) évaluable")
    weighting: Literal["credits", "hours", "uniform"]
    categories: dict[str, int]
    stale: bool = Field(description="Les matières du candidat ont changé depuis l'analyse : la relancer")
    disclaimer: str


class AnalysisOut(CoverageOut):
    id: int
    request_id: int
    created_at: datetime
    method_version: str
    target_program: TargetProgramOut
    academic_year: str
    demo_data: bool = Field(description="Programme de démonstration (FICTIF) : résultat non exploitable réellement")
    warnings: list[str]
    parameters: dict[str, Any] = Field(description="Méthode : version, pondérations, seuils, modèles")
    inputs: dict[str, Any] = Field(description="Références des données utilisées (matières, programme, validation)")
    courses: list[CourseMatchOut] = Field(default_factory=list)


class AnalysisSummaryOut(BaseModel):
    id: int
    created_at: datetime
    method_version: str
    coverage_rate: float | None
    evaluated_share: float
    categories: dict[str, int]
    stale: bool


class MissingOut(BaseModel):
    analysis_id: int
    missing_courses: list[dict[str, Any]] = Field(description="Matières du programme sans correspondance")
    complement_courses: list[dict[str, Any]] = Field(description="Matières nécessitant potentiellement un complément")
    missing_competencies: list[dict[str, Any]] = Field(description="Compétences non couvertes, par matière")
    unused_subjects: list[dict[str, Any]] = Field(description="Matières du candidat associées à aucune matière cible")
    stale: bool
    disclaimer: str
