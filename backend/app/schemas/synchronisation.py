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