"""SA-13 — Candidats, conversations, recommandations, dossiers de candidature et suivi.

Règles portées par la base (voir migration 0001) :
- aucune suppression physique (trigger prevent_delete + rôle applicatif sans DELETE) ;
- historique automatique des changements de statut (status_history) ;
- decisions / revues : uniquement par un utilisateur humain ayant un rôle responsable
  (trigger assert_human_responsable) — un agent IA ne peut jamais en créer.
"""

import enum
from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, DemoMixin, IdMixin, TimestampMixin, pg_enum


# --------------------------------------------------------------------------- ENUMs
class EducationLevel(str, enum.Enum):
    lycee = "lycee"                # élève de terminale
    bac = "bac"                    # bachelier
    bac_plus_1 = "bac_plus_1"
    bac_plus_2 = "bac_plus_2"
    bac_plus_3 = "bac_plus_3"
    bac_plus_4_or_more = "bac_plus_4_or_more"
    other = "other"


class ConversationStatus(str, enum.Enum):
    active = "active"
    closed = "closed"


class MessageSender(str, enum.Enum):
    user = "user"
    assistant = "assistant"
    system = "system"


class MessageChannel(str, enum.Enum):
    text = "text"
    audio = "audio"


class MessageLanguage(str, enum.Enum):
    fr = "fr"
    ar = "ar"                    # arabe standard
    tn_darija = "tn_darija"      # dialecte tunisien (graphie arabe)
    arabizi = "arabizi"          # dialecte tunisien en caractères latins/chiffres
    en = "en"
    mixed = "mixed"
    unknown = "unknown"


class ReviewStatus(str, enum.Enum):
    pending = "pending"
    confirmed = "confirmed"
    adjusted = "adjusted"


class ConsentType(str, enum.Enum):
    data_processing = "data_processing"
    ai_processing = "ai_processing"
    audio_recording = "audio_recording"
    email_notifications = "email_notifications"


class DossierStatus(str, enum.Enum):
    open = "open"
    in_progress = "in_progress"
    interview_scheduled = "interview_scheduled"
    decision_pending = "decision_pending"
    decided = "decided"
    enrolled = "enrolled"
    withdrawn = "withdrawn"
    closed = "closed"


# Statuts "terminés" : hors de la contrainte "un dossier actif par candidat et campagne".
DOSSIER_FINAL_STATUSES = ("enrolled", "withdrawn", "closed")


class PreinscriptionStatus(str, enum.Enum):
    draft = "draft"
    submitted = "submitted"
    under_review = "under_review"
    validated = "validated"
    rejected = "rejected"
    cancelled = "cancelled"


class EquivalenceStatus(str, enum.Enum):
    submitted = "submitted"
    under_review = "under_review"
    accepted = "accepted"
    rejected = "rejected"
    more_info_requested = "more_info_requested"


class EquivalenceDocumentType(str, enum.Enum):
    diploma = "diploma"
    transcript = "transcript"        # relevé de notes
    syllabus = "syllabus"            # descriptif de matières
    identity = "identity"
    other = "other"
    curriculum = "curriculum"        # SA-70 : programme d'études


# SA-70 — statuts d'une demande d'équivalence encore modifiables par le candidat (ensuite : étude par un responsable).
EQUIVALENCE_EDITABLE_STATUSES = ("submitted", "more_info_requested")


class EquivalenceExtractionStatus(str, enum.Enum):
    """SA-70 — lecture d'une pièce pour en tirer les matières."""

    pending = "pending"                # déposée, pas encore lue
    succeeded = "succeeded"            # lue (éventuellement sans matière trouvée)
    failed = "failed"                  # échec réessayable (ex. service LLM indisponible)
    unreadable = "unreadable"          # aucun texte exploitable (scan sans OCR, PDF protégé, fichier abîmé)
    not_applicable = "not_applicable"  # pièce sans matières (diplôme, autre justificatif)


class EquivalenceMatchCategory(str, enum.Enum):
    """SA-71 — correspondance d'une matière du programme cible avec les matières du candidat."""

    strong = "strong"              # correspondance forte
    partial = "partial"            # correspondance partielle
    weak = "weak"                  # correspondance faible
    missing = "missing"            # aucune matière du candidat ne s'en approche
    insufficient = "insufficient"  # informations insuffisantes pour conclure


class EquivalenceReportStatus(str, enum.Enum):
    """SA-72 — état métier d'un rapport d'équivalence (décision HUMAINE du responsable pédagogique)."""

    pending_review = "pending_review"  # à examiner
    validated = "validated"            # validé : la demande passe en ``accepted``
    rejected = "rejected"              # refusé : la demande passe en ``rejected``


# Décision sur le rapport -> statut existant de la demande d'équivalence (pas de statut en double).
REPORT_DECISION_REQUEST_STATUS = {"validated": "accepted", "rejected": "rejected"}


class EquivalenceSubjectOrigin(str, enum.Enum):
    extracted = "extracted"  # lue dans une pièce (valeurs d'origine conservées dans extracted_data)
    manual = "manual"        # ajoutée par le candidat


class QcmGeneratedBy(str, enum.Enum):
    ai = "ai"
    template = "template"


class QcmStatus(str, enum.Enum):
    generated = "generated"
    in_progress = "in_progress"
    completed = "completed"
    expired = "expired"


class AppointmentMode(str, enum.Enum):
    on_site = "on_site"
    online = "online"
    phone = "phone"


class AppointmentStatus(str, enum.Enum):
    scheduled = "scheduled"
    confirmed = "confirmed"
    completed = "completed"
    cancelled = "cancelled"
    no_show = "no_show"


class AppointmentPurpose(str, enum.Enum):
    """SA-75 — motif d'un rendez-vous."""

    orientation = "orientation"  # rendez-vous d'orientation / d'information
    interview = "interview"      # entretien d'admission


class AppointmentSlotStatus(str, enum.Enum):
    open = "open"
    closed = "closed"


# SA-75 — rendez-vous actifs (occupent un créneau).
APPOINTMENT_ACTIVE_STATUSES = ("scheduled", "confirmed")


class InterviewOpinion(str, enum.Enum):
    favorable = "favorable"
    reserved = "reserved"
    unfavorable = "unfavorable"


class DecisionValue(str, enum.Enum):
    admitted = "admitted"
    admitted_with_conditions = "admitted_with_conditions"
    waitlisted = "waitlisted"
    rejected = "rejected"


class NotificationKind(str, enum.Enum):
    reminder = "reminder"
    confirmation = "confirmation"
    appointment = "appointment"
    decision = "decision"
    other = "other"


class NotificationChannel(str, enum.Enum):
    email = "email"
    in_app = "in_app"


class NotificationStatus(str, enum.Enum):
    pending = "pending"
    sent = "sent"
    failed = "failed"
    cancelled = "cancelled"


class ActorType(str, enum.Enum):
    user = "user"
    ai_agent = "ai_agent"
    system = "system"


# ------------------------------------------------------------------- Candidats
class Candidate(IdMixin, TimestampMixin, DemoMixin, Base):
    """Identité minimale du candidat (minimisation des données personnelles)."""

    __tablename__ = "candidates"
    __table_args__ = (
        CheckConstraint("birth_year IS NULL OR birth_year BETWEEN 1950 AND 2020", name="birth_year_range"),
        CheckConstraint("phone IS NULL OR phone ~ '^\\+?[0-9 ]{8,20}$'", name="phone_format"),
    )

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), nullable=False, unique=True)
    first_name: Mapped[str] = mapped_column(String(100), nullable=False)
    last_name: Mapped[str] = mapped_column(String(100), nullable=False)
    phone: Mapped[str | None] = mapped_column(String(20))
    birth_year: Mapped[int | None] = mapped_column(SmallInteger)  # année seule : minimisation
    governorate: Mapped[str | None] = mapped_column(String(100))

    user = relationship("User")
    profile: Mapped["CandidateProfile | None"] = relationship(back_populates="candidate", uselist=False)


class CandidateProfile(IdMixin, TimestampMixin, DemoMixin, Base):
    __tablename__ = "candidate_profiles"
    __table_args__ = (
        CheckConstraint("bac_average IS NULL OR bac_average BETWEEN 0 AND 20", name="bac_average_range"),
        CheckConstraint("bac_year IS NULL OR bac_year BETWEEN 1980 AND 2100", name="bac_year_range"),
    )

    candidate_id: Mapped[int] = mapped_column(
        ForeignKey("candidates.id", ondelete="RESTRICT"), nullable=False, unique=True
    )
    education_level: Mapped[EducationLevel | None] = mapped_column(pg_enum(EducationLevel, "education_level"))
    bac_section: Mapped[str | None] = mapped_column(String(50))  # ex. "Mathématiques", "Informatique"
    bac_year: Mapped[int | None] = mapped_column(SmallInteger)
    bac_average: Mapped[Decimal | None] = mapped_column(Numeric(4, 2))
    current_program: Mapped[str | None] = mapped_column(String(255))  # parcours actuel (réorientation)
    interests: Mapped[list[str]] = mapped_column(ARRAY(String(100)), nullable=False, server_default="{}")
    preferred_subjects: Mapped[list[str]] = mapped_column(ARRAY(String(100)), nullable=False, server_default="{}")
    goals: Mapped[str | None] = mapped_column(Text)
    constraints: Mapped[str | None] = mapped_column(Text)  # budget, mobilité, horaires…
    preferred_language: Mapped[MessageLanguage | None] = mapped_column(pg_enum(MessageLanguage, "message_language"))

    candidate: Mapped[Candidate] = relationship(back_populates="profile")


# ---------------------------------------------------------------- Conversations
class Conversation(IdMixin, TimestampMixin, DemoMixin, Base):
    """Conversation chatbot. Visiteur anonyme : candidate_id NULL, identifié par session_token_hash.
    À la création du compte, candidate_id est renseigné (attached_at)."""

    __tablename__ = "conversations"
    __table_args__ = (
        CheckConstraint("candidate_id IS NULL OR attached_at IS NOT NULL", name="attached_has_date"),
        CheckConstraint("session_token_hash ~ '^[0-9a-f]{64}$'", name="session_token_sha256"),
        CheckConstraint("jsonb_typeof(memory) = 'object'", name="memory_is_object"),
    )

    candidate_id: Mapped[int | None] = mapped_column(ForeignKey("candidates.id", ondelete="RESTRICT"), index=True)
    # SHA-256 du jeton de session : le jeton brut n'est jamais stocké.
    session_token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    status: Mapped[ConversationStatus] = mapped_column(
        pg_enum(ConversationStatus, "conversation_status"), nullable=False, server_default="active"
    )
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    last_message_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attached_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # SA-37 — mémoire longue du chatbot (profil candidat, questions posées, langue) : voir app/llm/memory.py.
    memory: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))

    messages: Mapped[list["Message"]] = relationship(back_populates="conversation", order_by="Message.sequence")


class Message(IdMixin, TimestampMixin, DemoMixin, Base):
    __tablename__ = "messages"
    __table_args__ = (
        UniqueConstraint("conversation_id", "sequence"),
        CheckConstraint("sequence >= 1", name="sequence_positive"),
        CheckConstraint("channel <> 'audio' OR audio_uri IS NOT NULL", name="audio_has_uri"),
        CheckConstraint(
            "language_confidence IS NULL OR language_confidence BETWEEN 0 AND 1", name="confidence_range"
        ),
    )

    conversation_id: Mapped[int] = mapped_column(ForeignKey("conversations.id", ondelete="RESTRICT"), nullable=False)
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    sender: Mapped[MessageSender] = mapped_column(pg_enum(MessageSender, "message_sender"), nullable=False)
    channel: Mapped[MessageChannel] = mapped_column(
        pg_enum(MessageChannel, "message_channel"), nullable=False, server_default="text"
    )
    content: Mapped[str] = mapped_column(Text, nullable=False)  # texte ou transcription Whisper
    detected_language: Mapped[MessageLanguage] = mapped_column(
        pg_enum(MessageLanguage, "message_language"), nullable=False, server_default="unknown"
    )
    language_confidence: Mapped[Decimal | None] = mapped_column(Numeric(3, 2))
    audio_uri: Mapped[str | None] = mapped_column(String(1024))
    audio_duration_ms: Mapped[int | None] = mapped_column(Integer)

    conversation: Mapped[Conversation] = relationship(back_populates="messages")


# -------------------------------------------------------------- Recommandations
class Recommendation(IdMixin, TimestampMixin, DemoMixin, Base):
    """Recommandation de formation produite par l'agent IA, à valider par un responsable."""

    __tablename__ = "recommendations"
    __table_args__ = (
        CheckConstraint("candidate_id IS NOT NULL OR conversation_id IS NOT NULL", name="has_subject"),
        CheckConstraint("compatibility_score BETWEEN 0 AND 100", name="score_range"),
        CheckConstraint("rank BETWEEN 1 AND 3", name="rank_range"),
        CheckConstraint(
            "(review_status = 'pending' AND reviewed_by IS NULL AND reviewed_at IS NULL)"
            " OR (review_status <> 'pending' AND reviewed_by IS NOT NULL AND reviewed_at IS NOT NULL)",
            name="review_consistency",
        ),
        CheckConstraint("review_status <> 'adjusted' OR review_comment IS NOT NULL", name="adjusted_has_comment"),
        Index("ix_recommendations_review_status", "review_status"),
    )

    candidate_id: Mapped[int | None] = mapped_column(ForeignKey("candidates.id", ondelete="RESTRICT"), index=True)
    conversation_id: Mapped[int | None] = mapped_column(ForeignKey("conversations.id", ondelete="RESTRICT"), index=True)
    program_id: Mapped[int] = mapped_column(ForeignKey("programs.id", ondelete="RESTRICT"), nullable=False, index=True)
    rank: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    compatibility_score: Mapped[Decimal] = mapped_column(Numeric(5, 2), nullable=False)
    justification: Mapped[str] = mapped_column(Text, nullable=False)
    # Sources citées par le RAG (ids de document_chunks / source_documents).
    cited_sources: Mapped[list | None] = mapped_column(JSONB)
    model_name: Mapped[str | None] = mapped_column(String(100))
    review_status: Mapped[ReviewStatus] = mapped_column(
        pg_enum(ReviewStatus, "review_status"), nullable=False, server_default="pending"
    )
    reviewed_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    review_comment: Mapped[str | None] = mapped_column(Text)

    program = relationship("Program")


# ------------------------------------------------------------------ Consentements
class Consent(IdMixin, TimestampMixin, DemoMixin, Base):
    __tablename__ = "consents"
    __table_args__ = (
        CheckConstraint("user_id IS NOT NULL OR conversation_id IS NOT NULL", name="has_subject"),
        CheckConstraint("revoked_at IS NULL OR revoked_at >= granted_at", name="revocation_after_grant"),
        Index("ix_consents_user_type", "user_id", "consent_type"),
    )

    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    conversation_id: Mapped[int | None] = mapped_column(ForeignKey("conversations.id", ondelete="RESTRICT"), index=True)
    consent_type: Mapped[ConsentType] = mapped_column(pg_enum(ConsentType, "consent_type"), nullable=False)
    policy_version: Mapped[str] = mapped_column(String(20), nullable=False)
    granted: Mapped[bool] = mapped_column(Boolean, nullable=False)
    granted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


# ------------------------------------------------------------------------ Dossiers
class Dossier(IdMixin, TimestampMixin, DemoMixin, Base):
    """Dossier de candidature : regroupe préinscriptions, équivalences, QCM, rendez-vous, décisions.
    Le périmètre établissement se déduit de la campagne (admission_campaigns.institution_id)."""

    __tablename__ = "dossiers"
    __table_args__ = (
        CheckConstraint(
            "(ai_summary IS NULL) = (ai_summary_updated_at IS NULL)", name="ai_summary_has_date"
        ),
        # Un seul dossier ACTIF par candidat et par campagne.
        Index(
            "uq_dossiers_active_candidate_campaign",
            "candidate_id",
            "campaign_id",
            unique=True,
            postgresql_where=text("status NOT IN ('enrolled', 'withdrawn', 'closed')"),
        ),
        Index("ix_dossiers_campaign_status", "campaign_id", "status"),
    )

    candidate_id: Mapped[int] = mapped_column(ForeignKey("candidates.id", ondelete="RESTRICT"), nullable=False, index=True)
    campaign_id: Mapped[int] = mapped_column(ForeignKey("admission_campaigns.id", ondelete="RESTRICT"), nullable=False)
    status: Mapped[DossierStatus] = mapped_column(
        pg_enum(DossierStatus, "dossier_status"), nullable=False, server_default="open"
    )
    ai_summary: Mapped[str | None] = mapped_column(Text)
    ai_summary_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    candidate: Mapped[Candidate] = relationship()
    campaign = relationship("AdmissionCampaign")


class Preinscription(IdMixin, TimestampMixin, DemoMixin, Base):
    """Préinscription à une formation (SA-74 : service candidat, contrôle d'éligibilité, examen humain).

    Transitions (trigger ``guard_preinscription_transition``, migration 0011) : ``draft -> submitted | cancelled``,
    ``submitted -> under_review | validated | rejected | cancelled``, ``under_review -> validated | rejected``.
    """

    __tablename__ = "preinscriptions"
    __table_args__ = (
        UniqueConstraint("dossier_id", "program_id"),
        CheckConstraint("status IN ('draft', 'cancelled') OR submitted_at IS NOT NULL", name="submitted_has_date"),
        CheckConstraint("motivation IS NULL OR length(motivation) <= 2000", name="motivation_length"),
        CheckConstraint("eligibility IS NULL OR jsonb_typeof(eligibility) = 'object'", name="eligibility_object"),
        CheckConstraint(
            "status NOT IN ('validated', 'rejected') OR (reviewed_by IS NOT NULL AND reviewed_at IS NOT NULL)",
            name="decision_reviewed",
        ),
        CheckConstraint("status <> 'rejected' OR length(btrim(coalesce(review_comment, ''))) >= 10",
                        name="rejection_has_comment"),
        CheckConstraint("(status = 'cancelled') = (cancelled_at IS NOT NULL AND cancellation_reason IS NOT NULL)",
                        name="cancel_complete"),
        Index("ix_preinscriptions_status", "status"),
    )

    dossier_id: Mapped[int] = mapped_column(ForeignKey("dossiers.id", ondelete="RESTRICT"), nullable=False, index=True)
    program_id: Mapped[int] = mapped_column(ForeignKey("programs.id", ondelete="RESTRICT"), nullable=False, index=True)
    status: Mapped[PreinscriptionStatus] = mapped_column(
        pg_enum(PreinscriptionStatus, "preinscription_status"), nullable=False, server_default="draft"
    )
    choice_rank: Mapped[int] = mapped_column(SmallInteger, nullable=False, server_default="1")
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # SA-74
    motivation: Mapped[str | None] = mapped_column(Text)
    eligibility: Mapped[dict | None] = mapped_column(JSONB)  # contrôles figés à la soumission (indicatifs)
    reviewed_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), index=True)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    review_comment: Mapped[str | None] = mapped_column(Text)
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancellation_reason: Mapped[str | None] = mapped_column(Text)

    dossier: Mapped[Dossier] = relationship()
    program = relationship("Program")


# SA-74 — statuts d'une préinscription encore « en cours » (comptent dans le nombre maximal de vœux).
PREINSCRIPTION_ACTIVE_STATUSES = ("draft", "submitted", "under_review", "validated")


class EquivalenceRequest(IdMixin, TimestampMixin, DemoMixin, Base):
    __tablename__ = "equivalence_requests"
    __table_args__ = (
        CheckConstraint(
            "status NOT IN ('accepted', 'rejected', 'more_info_requested')"
            " OR (reviewed_by IS NOT NULL AND reviewed_at IS NOT NULL)",
            name="reviewed_when_decided",
        ),
        Index("ix_equivalence_requests_status", "status"),
    )

    dossier_id: Mapped[int] = mapped_column(ForeignKey("dossiers.id", ondelete="RESTRICT"), nullable=False, index=True)
    target_program_id: Mapped[int] = mapped_column(ForeignKey("programs.id", ondelete="RESTRICT"), nullable=False, index=True)
    origin_diploma: Mapped[str] = mapped_column(String(255), nullable=False)
    origin_program: Mapped[str | None] = mapped_column(String(255))
    origin_institution: Mapped[str] = mapped_column(String(255), nullable=False)
    origin_country: Mapped[str] = mapped_column(String(2), nullable=False, server_default="TN")  # ISO 3166-1
    origin_level: Mapped[EducationLevel | None] = mapped_column(pg_enum(EducationLevel, "education_level"))
    requested_entry_level: Mapped[str | None] = mapped_column(String(100))
    status: Mapped[EquivalenceStatus] = mapped_column(
        pg_enum(EquivalenceStatus, "equivalence_status"), nullable=False, server_default="submitted"
    )
    submitted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    reviewed_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    review_comment: Mapped[str | None] = mapped_column(Text)
    # SA-70 : le candidat a relu et validé ses matières (remis à NULL à chaque modification ultérieure).
    subjects_validated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    documents: Mapped[list["EquivalenceDocument"]] = relationship(back_populates="request")
    dossier: Mapped[Dossier] = relationship()
    target_program = relationship("Program")


class EquivalenceDocument(IdMixin, TimestampMixin, DemoMixin, Base):
    """Pièce justificative (le fichier est stocké hors base, ici seulement ses métadonnées)."""

    __tablename__ = "equivalence_documents"
    __table_args__ = (
        CheckConstraint("size_bytes > 0", name="size_positive"),
        CheckConstraint("sha256 ~ '^[0-9a-f]{64}$'", name="sha256_format"),
    )

    equivalence_request_id: Mapped[int] = mapped_column(
        ForeignKey("equivalence_requests.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    document_type: Mapped[EquivalenceDocumentType] = mapped_column(
        pg_enum(EquivalenceDocumentType, "equivalence_document_type"), nullable=False
    )
    file_name: Mapped[str] = mapped_column(String(255), nullable=False)
    storage_key: Mapped[str] = mapped_column(String(1024), nullable=False, unique=True)
    mime_type: Mapped[str] = mapped_column(String(100), nullable=False)
    size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    # SA-70 : lecture des matières (rapport sans contenu du document : statut, pages, problèmes, méthode).
    extraction_status: Mapped[EquivalenceExtractionStatus] = mapped_column(
        pg_enum(EquivalenceExtractionStatus, "equivalence_extraction_status"), nullable=False,
        server_default="pending",
    )
    extraction_report: Mapped[dict | None] = mapped_column(JSONB)
    extracted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    request: Mapped[EquivalenceRequest] = relationship(back_populates="documents")


class EquivalenceSubject(IdMixin, TimestampMixin, Base):
    """SA-70 — matière suivie par le candidat, lue dans une pièce ou ajoutée par lui ; données d'entrée de SA-71.

    Les colonnes portent les valeurs **courantes** (corrigées par le candidat) ; ``extracted_data`` garde les valeurs
    **d'origine** lues dans le document, figées par trigger, et ``corrected_fields`` liste les champs corrigés.
    Une matière écartée par le candidat n'est pas supprimée : ``removed_at`` est renseigné (traçabilité).
    """

    __tablename__ = "equivalence_subjects"
    __table_args__ = (
        CheckConstraint("length(btrim(name)) > 0", name="name_not_blank"),
        CheckConstraint("grade IS NULL OR grade >= 0", name="grade_positive"),
        CheckConstraint("grade_scale IS NULL OR grade_scale > 0", name="grade_scale_positive"),
        CheckConstraint("grade IS NULL OR grade_scale IS NULL OR grade <= grade_scale", name="grade_within_scale"),
        CheckConstraint("coefficient IS NULL OR coefficient >= 0", name="coefficient_positive"),
        CheckConstraint("credits IS NULL OR credits >= 0", name="credits_positive"),
        CheckConstraint("hours IS NULL OR hours >= 0", name="hours_positive"),
        CheckConstraint("source_page IS NULL OR source_page >= 1", name="source_page_positive"),
        CheckConstraint(
            "(origin = 'extracted') = (extracted_data IS NOT NULL AND document_id IS NOT NULL)",
            name="origin_consistency",
        ),
        CheckConstraint("extracted_data IS NULL OR jsonb_typeof(extracted_data) = 'object'",
                        name="extracted_data_is_object"),
        Index("ix_equivalence_subjects_request_position", "equivalence_request_id", "position"),
    )

    equivalence_request_id: Mapped[int] = mapped_column(
        ForeignKey("equivalence_requests.id", ondelete="RESTRICT"), nullable=False
    )
    document_id: Mapped[int | None] = mapped_column(
        ForeignKey("equivalence_documents.id", ondelete="RESTRICT"), index=True
    )
    origin: Mapped[EquivalenceSubjectOrigin] = mapped_column(
        pg_enum(EquivalenceSubjectOrigin, "equivalence_subject_origin"), nullable=False
    )
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    code: Mapped[str | None] = mapped_column(String(50))
    semester: Mapped[str | None] = mapped_column(String(20))
    academic_year: Mapped[str | None] = mapped_column(String(20))
    grade: Mapped[Decimal | None] = mapped_column(Numeric(7, 2))
    grade_scale: Mapped[Decimal | None] = mapped_column(Numeric(7, 2))
    coefficient: Mapped[Decimal | None] = mapped_column(Numeric(6, 2))
    credits: Mapped[Decimal | None] = mapped_column(Numeric(6, 2))
    hours: Mapped[Decimal | None] = mapped_column(Numeric(7, 2))
    description: Mapped[str | None] = mapped_column(Text)
    competencies: Mapped[list[str]] = mapped_column(ARRAY(Text), nullable=False, server_default="{}")
    source_page: Mapped[int | None] = mapped_column(SmallInteger)
    source_excerpt: Mapped[str | None] = mapped_column(String(500))
    extracted_data: Mapped[dict | None] = mapped_column(JSONB)
    corrected_fields: Mapped[list[str]] = mapped_column(ARRAY(String(30)), nullable=False, server_default="{}")
    removed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    document: Mapped[EquivalenceDocument | None] = relationship()


class EquivalenceAnalysis(IdMixin, TimestampMixin, Base):
    """SA-71 — analyse INDICATIVE de correspondance entre les matières validées du candidat et le programme officiel.

    Une relance crée une nouvelle analyse (historique conservé). ``inputs`` garde les références exactes des données
    utilisées (matières du candidat, matières officielles, date de validation) ; ``parameters`` la méthode (version,
    pondérations, seuils, modèles). Ce n'est jamais une décision d'équivalence (SA-72, décision humaine).
    """

    __tablename__ = "equivalence_analyses"
    __table_args__ = (
        CheckConstraint("coverage_rate IS NULL OR coverage_rate BETWEEN 0 AND 100", name="coverage_rate_range"),
        CheckConstraint("coverage_low IS NULL OR coverage_low BETWEEN 0 AND 100", name="coverage_low_range"),
        CheckConstraint("coverage_high IS NULL OR coverage_high BETWEEN 0 AND 100", name="coverage_high_range"),
        CheckConstraint("evaluated_share BETWEEN 0 AND 100", name="evaluated_share_range"),
        CheckConstraint("jsonb_typeof(inputs) = 'object' AND jsonb_typeof(parameters) = 'object'",
                        name="json_objects"),
        Index("ix_equivalence_analyses_request_created", "equivalence_request_id", "created_at"),
    )

    equivalence_request_id: Mapped[int] = mapped_column(
        ForeignKey("equivalence_requests.id", ondelete="RESTRICT"), nullable=False
    )
    target_program_id: Mapped[int] = mapped_column(
        ForeignKey("programs.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    method_version: Mapped[str] = mapped_column(String(30), nullable=False)
    coverage_rate: Mapped[Decimal | None] = mapped_column(Numeric(5, 2))   # % des matières évaluables
    coverage_low: Mapped[Decimal | None] = mapped_column(Numeric(5, 2))    # matières non évaluables comptées 0
    coverage_high: Mapped[Decimal | None] = mapped_column(Numeric(5, 2))   # matières non évaluables comptées 100
    evaluated_share: Mapped[Decimal] = mapped_column(Numeric(5, 2), nullable=False)
    summary: Mapped[dict] = mapped_column(JSONB, nullable=False)
    inputs: Mapped[dict] = mapped_column(JSONB, nullable=False)
    parameters: Mapped[dict] = mapped_column(JSONB, nullable=False)
    warnings: Mapped[list] = mapped_column(JSONB, nullable=False, server_default=text("'[]'::jsonb"))
    requested_by: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), nullable=False,
                                              index=True)

    matches: Mapped[list["EquivalenceCourseMatch"]] = relationship(
        back_populates="analysis", order_by="EquivalenceCourseMatch.position")


class EquivalenceCourseMatch(IdMixin, TimestampMixin, Base):
    """SA-71 — résultat d'une analyse pour UNE matière du programme cible (explicable critère par critère)."""

    __tablename__ = "equivalence_course_matches"
    __table_args__ = (
        UniqueConstraint("analysis_id", "program_course_id"),
        CheckConstraint("score IS NULL OR score BETWEEN 0 AND 1", name="score_range"),
        CheckConstraint("information_coverage BETWEEN 0 AND 1", name="information_coverage_range"),
        CheckConstraint("category <> 'missing' OR score = 0", name="missing_has_zero_score"),
        CheckConstraint("category <> 'insufficient' OR NOT counted", name="insufficient_not_counted"),
    )

    analysis_id: Mapped[int] = mapped_column(
        ForeignKey("equivalence_analyses.id", ondelete="RESTRICT"), nullable=False
    )
    program_course_id: Mapped[int] = mapped_column(
        ForeignKey("program_courses.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    category: Mapped[EquivalenceMatchCategory] = mapped_column(
        pg_enum(EquivalenceMatchCategory, "equivalence_match_category"), nullable=False
    )
    score: Mapped[Decimal | None] = mapped_column(Numeric(5, 4))
    information_coverage: Mapped[Decimal] = mapped_column(Numeric(5, 4), nullable=False)
    uncertainty: Mapped[str] = mapped_column(String(10), nullable=False)  # low | medium | high
    counted: Mapped[bool] = mapped_column(Boolean, nullable=False)        # pris en compte dans le taux global
    needs_complement: Mapped[bool] = mapped_column(Boolean, nullable=False)
    details: Mapped[dict] = mapped_column(JSONB, nullable=False)          # critères, matières, compétences, écarts
    justification: Mapped[str] = mapped_column(Text, nullable=False)

    analysis: Mapped[EquivalenceAnalysis] = relationship(back_populates="matches")
    course = relationship("ProgramCourse")


class EquivalenceReport(IdMixin, TimestampMixin, Base):
    """SA-72 — rapport d'équivalence : instantané FIGÉ d'une analyse SA-71, soumis à la décision humaine.

    ``content`` reprend sans recalcul les résultats de l'analyse ``analysis_id`` et les données du dossier au moment
    de la génération ; il ne change plus ensuite (trigger). Une nouvelle analyse donne une nouvelle version.
    La décision (``decided_by`` : responsable humain actif, contrôlé par trigger) est unique par demande.
    """

    __tablename__ = "equivalence_reports"
    __table_args__ = (
        UniqueConstraint("equivalence_request_id", "version"),
        UniqueConstraint("analysis_id"),
        CheckConstraint("version > 0", name="version_positive"),
        CheckConstraint("jsonb_typeof(content) = 'object'", name="content_object"),
        CheckConstraint(
            "(status = 'pending_review') = "
            "(decided_by IS NULL AND decided_at IS NULL AND decision_justification IS NULL)",
            name="decision_complete",
        ),
        CheckConstraint("decision_justification IS NULL OR length(btrim(decision_justification)) >= 10",
                        name="justification_length"),
        # Une seule décision par demande : pas de décisions concurrentes ou contradictoires.
        Index("uq_equivalence_reports_one_decision", "equivalence_request_id", unique=True,
              postgresql_where=text("status <> 'pending_review'")),
        Index("ix_equivalence_reports_status", "status"),
    )

    equivalence_request_id: Mapped[int] = mapped_column(
        ForeignKey("equivalence_requests.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    analysis_id: Mapped[int] = mapped_column(ForeignKey("equivalence_analyses.id", ondelete="RESTRICT"), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[EquivalenceReportStatus] = mapped_column(
        pg_enum(EquivalenceReportStatus, "equivalence_report_status"), nullable=False, server_default="pending_review"
    )
    content: Mapped[dict] = mapped_column(JSONB, nullable=False)
    generated_by: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), nullable=False, index=True)
    decided_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), index=True)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decision_justification: Mapped[str | None] = mapped_column(Text)

    request: Mapped[EquivalenceRequest] = relationship()
    analysis: Mapped[EquivalenceAnalysis] = relationship()
    observations: Mapped[list["EquivalenceReportObservation"]] = relationship(
        back_populates="report", order_by="EquivalenceReportObservation.id")


class EquivalenceReportObservation(IdMixin, Base):
    """SA-72 — observation d'un responsable sur un rapport (journal en ajout seul, auteur humain contrôlé)."""

    __tablename__ = "equivalence_report_observations"
    __table_args__ = (CheckConstraint("length(btrim(content)) > 0", name="content_not_blank"),)

    report_id: Mapped[int] = mapped_column(
        ForeignKey("equivalence_reports.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    author_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), nullable=False, index=True)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    report: Mapped[EquivalenceReport] = relationship(back_populates="observations")


# ----------------------------------------------------------------------------- QCM
class Qcm(IdMixin, TimestampMixin, DemoMixin, Base):
    __tablename__ = "qcm"
    __table_args__ = (
        CheckConstraint("max_score > 0", name="max_score_positive"),
        CheckConstraint("score IS NULL OR (score >= 0 AND score <= max_score)", name="score_range"),
        CheckConstraint("status <> 'completed' OR (score IS NOT NULL AND completed_at IS NOT NULL)", name="completed_has_score"),
        CheckConstraint("generated_by <> 'template' OR template_code IS NOT NULL", name="template_has_code"),
    )

    dossier_id: Mapped[int] = mapped_column(ForeignKey("dossiers.id", ondelete="RESTRICT"), nullable=False, index=True)
    program_id: Mapped[int | None] = mapped_column(ForeignKey("programs.id", ondelete="RESTRICT"), index=True)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    generated_by: Mapped[QcmGeneratedBy] = mapped_column(pg_enum(QcmGeneratedBy, "qcm_generated_by"), nullable=False)
    template_code: Mapped[str | None] = mapped_column(String(100))
    model_name: Mapped[str | None] = mapped_column(String(100))
    status: Mapped[QcmStatus] = mapped_column(pg_enum(QcmStatus, "qcm_status"), nullable=False, server_default="generated")
    score: Mapped[Decimal | None] = mapped_column(Numeric(6, 2))
    max_score: Mapped[Decimal] = mapped_column(Numeric(6, 2), nullable=False)
    summary_for_interviewer: Mapped[str | None] = mapped_column(Text)  # synthèse pour le responsable d'entretien
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    questions: Mapped[list["QcmQuestion"]] = relationship(back_populates="qcm", order_by="QcmQuestion.position")


class QcmQuestion(IdMixin, TimestampMixin, DemoMixin, Base):
    __tablename__ = "qcm_questions"
    __table_args__ = (
        UniqueConstraint("qcm_id", "position"),
        CheckConstraint("jsonb_typeof(choices) = 'array' AND jsonb_array_length(choices) >= 2", name="choices_array"),
        CheckConstraint(
            "correct_choice_index >= 0 AND correct_choice_index < jsonb_array_length(choices)",
            name="correct_choice_in_range",
        ),
        CheckConstraint("points > 0", name="points_positive"),
    )

    qcm_id: Mapped[int] = mapped_column(ForeignKey("qcm.id", ondelete="RESTRICT"), nullable=False)
    position: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    topic: Mapped[str | None] = mapped_column(String(100))
    question_text: Mapped[str] = mapped_column(Text, nullable=False)
    choices: Mapped[list] = mapped_column(JSONB, nullable=False)
    correct_choice_index: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    points: Mapped[Decimal] = mapped_column(Numeric(5, 2), nullable=False, server_default="1")
    explanation: Mapped[str | None] = mapped_column(Text)

    qcm: Mapped[Qcm] = relationship(back_populates="questions")


class QcmAnswer(IdMixin, TimestampMixin, DemoMixin, Base):
    __tablename__ = "qcm_answers"
    __table_args__ = (CheckConstraint("points_awarded >= 0", name="points_positive"),)

    question_id: Mapped[int] = mapped_column(
        ForeignKey("qcm_questions.id", ondelete="RESTRICT"), nullable=False, unique=True
    )
    selected_choice_index: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    is_correct: Mapped[bool] = mapped_column(Boolean, nullable=False)
    points_awarded: Mapped[Decimal] = mapped_column(Numeric(5, 2), nullable=False, server_default="0")
    answered_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


# ------------------------------------------------------------ Rendez-vous / entretiens
class Appointment(IdMixin, TimestampMixin, DemoMixin, Base):
    __tablename__ = "appointments"
    __table_args__ = (
        CheckConstraint("duration_minutes BETWEEN 5 AND 240", name="duration_range"),
        CheckConstraint("mode <> 'online' OR meeting_url IS NOT NULL", name="online_has_url"),
        CheckConstraint("status <> 'cancelled' OR cancellation_reason IS NOT NULL", name="cancel_has_reason"),
        Index("ix_appointments_organizer_scheduled", "organizer_id", "scheduled_at"),
        CheckConstraint("reschedule_count >= 0", name="reschedule_count_positive"),
        Index("uq_appointments_one_active_per_slot", "slot_id", unique=True,
              postgresql_where=text("slot_id IS NOT NULL AND status IN ('scheduled', 'confirmed')")),
    )

    dossier_id: Mapped[int] = mapped_column(ForeignKey("dossiers.id", ondelete="RESTRICT"), nullable=False, index=True)
    organizer_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    scheduled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    duration_minutes: Mapped[int] = mapped_column(SmallInteger, nullable=False, server_default="30")
    mode: Mapped[AppointmentMode] = mapped_column(pg_enum(AppointmentMode, "appointment_mode"), nullable=False)
    location: Mapped[str | None] = mapped_column(String(255))
    meeting_url: Mapped[str | None] = mapped_column(String(1024))
    status: Mapped[AppointmentStatus] = mapped_column(
        pg_enum(AppointmentStatus, "appointment_status"), nullable=False, server_default="scheduled"
    )
    cancellation_reason: Mapped[str | None] = mapped_column(Text)
    # SA-75
    slot_id: Mapped[int | None] = mapped_column(ForeignKey("appointment_slots.id", ondelete="RESTRICT"), index=True)
    purpose: Mapped[AppointmentPurpose] = mapped_column(
        pg_enum(AppointmentPurpose, "appointment_purpose"), nullable=False, server_default="orientation"
    )
    program_id: Mapped[int | None] = mapped_column(ForeignKey("programs.id", ondelete="RESTRICT"))
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancelled_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    rescheduled_from_id: Mapped[int | None] = mapped_column(ForeignKey("appointments.id", ondelete="RESTRICT"))
    reschedule_count: Mapped[int] = mapped_column(SmallInteger, nullable=False, server_default="0")

    dossier: Mapped[Dossier] = relationship()
    program = relationship("Program")
    slot: Mapped["AppointmentSlot | None"] = relationship(foreign_keys=[slot_id])


class AppointmentSlot(IdMixin, TimestampMixin, Base):
    """SA-75 — créneau de rendez-vous publié par un responsable humain (réservable par un candidat)."""

    __tablename__ = "appointment_slots"
    __table_args__ = (
        UniqueConstraint("organizer_id", "starts_at"),
        CheckConstraint("duration_minutes BETWEEN 5 AND 240", name="duration_range"),
        CheckConstraint("mode <> 'online' OR meeting_url IS NOT NULL", name="online_has_url"),
        CheckConstraint("mode <> 'on_site' OR location IS NOT NULL", name="on_site_has_location"),
        Index("ix_appointment_slots_institution_starts_at", "institution_id", "starts_at"),
    )

    institution_id: Mapped[int] = mapped_column(ForeignKey("institutions.id", ondelete="RESTRICT"), nullable=False)
    organizer_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    purpose: Mapped[AppointmentPurpose] = mapped_column(pg_enum(AppointmentPurpose, "appointment_purpose"),
                                                        nullable=False)
    program_id: Mapped[int | None] = mapped_column(ForeignKey("programs.id", ondelete="RESTRICT"), index=True)
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    duration_minutes: Mapped[int] = mapped_column(SmallInteger, nullable=False, server_default="30")
    mode: Mapped[AppointmentMode] = mapped_column(pg_enum(AppointmentMode, "appointment_mode"), nullable=False)
    location: Mapped[str | None] = mapped_column(String(255))
    meeting_url: Mapped[str | None] = mapped_column(String(1024))
    status: Mapped[AppointmentSlotStatus] = mapped_column(
        pg_enum(AppointmentSlotStatus, "appointment_slot_status"), nullable=False, server_default="open"
    )

    institution = relationship("Institution")
    program = relationship("Program")
    organizer = relationship("User")


class InterviewResult(IdMixin, TimestampMixin, DemoMixin, Base):
    __tablename__ = "interview_results"
    __table_args__ = (CheckConstraint("score IS NULL OR score BETWEEN 0 AND 20", name="score_range"),)

    appointment_id: Mapped[int] = mapped_column(
        ForeignKey("appointments.id", ondelete="RESTRICT"), nullable=False, unique=True
    )
    interviewer_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), nullable=False, index=True)
    observations: Mapped[str] = mapped_column(Text, nullable=False)
    score: Mapped[Decimal | None] = mapped_column(Numeric(4, 2))
    opinion: Mapped[InterviewOpinion] = mapped_column(pg_enum(InterviewOpinion, "interview_opinion"), nullable=False)
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class Decision(IdMixin, TimestampMixin, DemoMixin, Base):
    """Décision OFFICIELLE : toujours prise par un humain responsable (trigger SQL)."""

    __tablename__ = "decisions"
    __table_args__ = (
        CheckConstraint(
            "decision NOT IN ('admitted', 'admitted_with_conditions') OR program_id IS NOT NULL",
            name="admission_has_program",
        ),
        CheckConstraint(
            "decision <> 'admitted_with_conditions' OR observations IS NOT NULL", name="conditions_explained"
        ),
    )

    dossier_id: Mapped[int] = mapped_column(ForeignKey("dossiers.id", ondelete="RESTRICT"), nullable=False, index=True)
    program_id: Mapped[int | None] = mapped_column(ForeignKey("programs.id", ondelete="RESTRICT"), index=True)
    decision: Mapped[DecisionValue] = mapped_column(pg_enum(DecisionValue, "decision_value"), nullable=False)
    observations: Mapped[str | None] = mapped_column(Text)
    responsible_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), nullable=False, index=True)
    decided_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


# ---------------------------------------------------------- Relances / notifications
class Notification(IdMixin, TimestampMixin, DemoMixin, Base):
    __tablename__ = "notifications"
    __table_args__ = (
        CheckConstraint("status <> 'sent' OR sent_at IS NOT NULL", name="sent_has_date"),
        CheckConstraint("attempts >= 0", name="attempts_positive"),
        Index("ix_notifications_status_scheduled", "status", "scheduled_for"),
    )

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), nullable=False, index=True)
    dossier_id: Mapped[int | None] = mapped_column(ForeignKey("dossiers.id", ondelete="RESTRICT"), index=True)
    kind: Mapped[NotificationKind] = mapped_column(pg_enum(NotificationKind, "notification_kind"), nullable=False)
    channel: Mapped[NotificationChannel] = mapped_column(
        pg_enum(NotificationChannel, "notification_channel"), nullable=False, server_default="email"
    )
    template_code: Mapped[str | None] = mapped_column(String(100))
    subject: Mapped[str] = mapped_column(String(255), nullable=False)
    scheduled_for: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    status: Mapped[NotificationStatus] = mapped_column(
        pg_enum(NotificationStatus, "notification_status"), nullable=False, server_default="pending"
    )
    attempts: Mapped[int] = mapped_column(SmallInteger, nullable=False, server_default="0")
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(Text)


# ---------------------------------------------------------------- Audit / historique
class AuditLog(Base):
    """Journal des actions (append-only : UPDATE/DELETE interdits par trigger). Aucun secret."""

    __tablename__ = "audit_log"
    __table_args__ = (
        CheckConstraint("actor_type <> 'user' OR actor_user_id IS NOT NULL", name="user_actor_has_id"),
        Index("ix_audit_log_entity", "entity_type", "entity_id"),
        Index("ix_audit_log_occurred_at", "occurred_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    actor_type: Mapped[ActorType] = mapped_column(pg_enum(ActorType, "actor_type"), nullable=False)
    actor_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), index=True)
    action: Mapped[str] = mapped_column(String(100), nullable=False)  # ex. "program.create"
    entity_type: Mapped[str] = mapped_column(String(100), nullable=False)
    entity_id: Mapped[int | None] = mapped_column(BigInteger)
    details: Mapped[dict | None] = mapped_column(JSONB)
    request_id: Mapped[str | None] = mapped_column(String(64))


class StatusHistory(Base):
    """Historique des changements de statut, alimenté automatiquement par trigger."""

    __tablename__ = "status_history"
    __table_args__ = (Index("ix_status_history_entity", "entity_type", "entity_id", "changed_at"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    entity_type: Mapped[str] = mapped_column(String(100), nullable=False)
    entity_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    old_status: Mapped[str | None] = mapped_column(String(50))
    new_status: Mapped[str] = mapped_column(String(50), nullable=False)
    # Renseigné via SET LOCAL app.current_user_id par le backend (NULL = système).
    changed_by: Mapped[int | None] = mapped_column(BigInteger)
    changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
