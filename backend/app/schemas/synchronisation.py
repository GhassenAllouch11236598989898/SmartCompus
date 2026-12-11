"""SA-48 — Schémas de la synchronisation documents officiels <-> base vectorielle."""

from datetime import datetime

from pydantic import BaseModel, Field

from app.models.documents import DocumentChangeType


class DocumentChangeOut(BaseModel):
    id: int
    document_id: int
    document_title: str
    change_type: DocumentChangeType
    old_status: str | None
    new_status: str
    changed_fields: list[str] | None
    changed_by: int | None
    detected_at: datetime
    processed: bool = Field(description="false = changement encore à prendre en compte par la synchronisation")
    processed_at: datetime | None
    sync_job_id: int | None


class ChangesSummary(BaseModel):
    pending: int = Field(description="Changements en attente de synchronisation")
    pending_documents: int = Field(description="Documents distincts concernés par ces changements")
    by_type: dict[str, int] = Field(description="Changements en attente, par type")
    

class SyncLogOut(BaseModel):
    level: str
    message: str
    created_at: datetime


class SyncJobOut(BaseModel):
    """SA-49 — un traitement de synchronisation et son état."""

    id: int
    document_id: int | None
    document_title: str | None
    job_type: str = Field(description="ingest : premier traitement ; reindex : mise à jour")
    status: str = Field(description="pending (en attente), running (en cours), succeeded / partial (terminé), "
                                    "failed (échoué)")
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    processed_count: int = Field(description="Passages enregistrés dans la base vectorielle")
    error_count: int
    last_error: str | None


class SyncJobDetail(SyncJobOut):
    logs: list[SyncLogOut]
    changes: list[DocumentChangeOut] = Field(description="Changements de documents pris en compte par ce traitement")


class SyncJobResult(BaseModel):
    job_id: int
    document_id: int
    status: str
    chunks: int
    error: str | None


class SyncRunReport(BaseModel):
    jobs_created: int = Field(description="Traitements créés à partir des changements en attente")
    processed: int
    succeeded: int
    failed: int
    results: list[SyncJobResult]