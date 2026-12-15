"""Import de tous les modèles pour qu'ils soient enregistrés dans Base.metadata (Alembic)."""

from app.models.agent import (
    AgentActionRequest,
    AgentActionStatus,
    AgentActionType,
    AgentCapabilityScope,
    AgentCapabilitySetting,
)
from app.models.applications import (
    Appointment,
    AppointmentSlot,
    AuditLog,
    Candidate,
    CandidateProfile,
    Consent,
    Conversation,
    Decision,
    Dossier,
    EquivalenceAnalysis,
    EquivalenceCourseMatch,
    EquivalenceDocument,
    EquivalenceReport,
    EquivalenceReportObservation,
    EquivalenceRequest,
    EquivalenceSubject,
    InterviewResult,
    Message,
    Notification,
    Preinscription,
    Qcm,
    QcmAnswer,
    QcmQuestion,
    Recommendation,
    StatusHistory,
)
from app.models.base import Base
from app.models.catalog import (
    AdmissionCampaign,
    AdmissionCondition,
    CareerOutcome,
    Institution,
    Program,
    ProgramCourse,
    ProgramPathway,
    ProgramPrerequisite,
    ProgramType,
    SourceDocument,
    TuitionFee,
)
from app.models.documents import EMBEDDING_DIM, DocumentChange, DocumentChunk, SyncJob, SyncLog
from app.models.identity import Role, User, UserRole
from app.models.interviews import (
    CompetencyReport,
    InterviewAnswer,
    InterviewCompetency,
    InterviewQuestion,
    InterviewSession,
)

__all__ = [name for name in dir() if not name.startswith("_")]
