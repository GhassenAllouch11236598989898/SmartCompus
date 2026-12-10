"""SA-48 — détection automatique des changements des documents officiels.

Crée la table ``document_changes`` et le trigger ``trg_source_documents_changes`` : chaque ajout,
modification ou retrait d'un document (``source_documents``) y est enregistré automatiquement par
PostgreSQL, quel que soit le chemin (API, script, SQL). On conserve ainsi l'historique des changements,
et la synchronisation avec la base vectorielle (SA-49) sait quels documents traiter
(``processed_at IS NULL`` = à traiter).

Les mises à jour faites par l'indexation elle-même (``last_synced_at``, ``extraction_status``...) ne sont
PAS des changements : elles ne créent aucune ligne (sinon l'indexation se relancerait sans fin).
Aucune suppression physique (trigger ``prevent_delete``) : l'historique est conservé.

Revision ID: 0005_document_changes
Revises: 0004_official_documents
Create Date: 2026-12-10
"""
from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0005_document_changes"
down_revision: str | None = "0004_official_documents"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = "document_changes"
CHANGE_TYPES = ("created", "content_updated", "metadata_updated", "published", "withdrawn", "superseded")

# Colonnes dont la modification impose de recalculer les passages (texte, source citée ou filtres de recherche).
WATCHED_COLUMNS = ("title", "version", "doc_type", "institution_id", "program_id", "visibility", "language")

TRIGGER_FUNCTION = f"""
CREATE OR REPLACE FUNCTION record_document_change() RETURNS trigger
LANGUAGE plpgsql SET search_path = public AS $$
DECLARE
    change  document_change_type;
    fields  jsonb := '[]'::jsonb;
    col     text;
BEGIN
    IF TG_OP = 'INSERT' THEN
        change := 'created';
    ELSE
        IF NEW.content_hash IS DISTINCT FROM OLD.content_hash THEN
            change := 'content_updated';
            fields := fields || '["content_hash"]'::jsonb;
        ELSIF NEW.status IS DISTINCT FROM OLD.status THEN
            change := CASE NEW.status::text
                WHEN 'active' THEN 'published'
                WHEN 'archived' THEN 'withdrawn'
                WHEN 'superseded' THEN 'superseded'
                ELSE 'metadata_updated'
            END;
            fields := fields || '["status"]'::jsonb;
        END IF;
        FOREACH col IN ARRAY ARRAY{list(WATCHED_COLUMNS)}::text[] LOOP
            IF (to_jsonb(NEW) -> col) IS DISTINCT FROM (to_jsonb(OLD) -> col) THEN
                fields := fields || to_jsonb(col);
            END IF;
        END LOOP;
        IF change IS NULL THEN
            IF jsonb_array_length(fields) = 0 THEN
                RETURN NEW;  -- rien d'important (ex. last_synced_at, extraction_status mis à jour par l'indexation)
            END IF;
            change := 'metadata_updated';
        END IF;
    END IF;

    INSERT INTO {TABLE} (source_document_id, change_type, old_status, new_status, content_hash,
                         changed_fields, changed_by)
    VALUES (NEW.id, change,
            CASE WHEN TG_OP = 'UPDATE' THEN OLD.status::text END, NEW.status::text, NEW.content_hash,
            CASE WHEN jsonb_array_length(fields) > 0 THEN fields END,
            NULLIF(current_setting('app.current_user_id', true), '')::bigint);
    RETURN NEW;
END $$;
"""


def upgrade() -> None:
    postgresql.ENUM(*CHANGE_TYPES, name="document_change_type").create(op.get_bind(), checkfirst=True)
    op.create_table(
        TABLE,
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("source_document_id", sa.BigInteger(), nullable=False),
        sa.Column("change_type", postgresql.ENUM(name="document_change_type", create_type=False), nullable=False),
        sa.Column("old_status", sa.String(length=20), nullable=True),
        sa.Column("new_status", sa.String(length=20), nullable=False),
        sa.Column("content_hash", sa.String(length=64), nullable=False),
        sa.Column("changed_fields", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("changed_by", sa.BigInteger(), nullable=True),
        sa.Column("detected_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("processed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("sync_job_id", sa.BigInteger(), nullable=True),
        sa.CheckConstraint("processed_at IS NOT NULL OR sync_job_id IS NULL",
                           name=op.f(f"ck_{TABLE}_job_only_when_processed")),
        sa.ForeignKeyConstraint(["source_document_id"], ["source_documents.id"], ondelete="RESTRICT",
                                name=op.f(f"fk_{TABLE}_source_document_id_source_documents")),
        sa.ForeignKeyConstraint(["changed_by"], ["users.id"], ondelete="RESTRICT",
                                name=op.f(f"fk_{TABLE}_changed_by_users")),
        sa.ForeignKeyConstraint(["sync_job_id"], ["sync_jobs.id"], ondelete="RESTRICT",
                                name=op.f(f"fk_{TABLE}_sync_job_id_sync_jobs")),
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{TABLE}")),
    )
    op.create_index(op.f(f"ix_{TABLE}_source_document_id"), TABLE, ["source_document_id"])
    op.create_index(op.f(f"ix_{TABLE}_sync_job_id"), TABLE, ["sync_job_id"])
    op.create_index("ix_document_changes_pending", TABLE, ["detected_at"],
                    postgresql_where=sa.text("processed_at IS NULL"))

    op.execute(TRIGGER_FUNCTION)
    op.execute("CREATE TRIGGER trg_source_documents_changes AFTER INSERT OR UPDATE ON source_documents "
               "FOR EACH ROW EXECUTE FUNCTION record_document_change()")
    op.execute(f"CREATE TRIGGER trg_{TABLE}_no_delete BEFORE DELETE ON {TABLE} "
               "FOR EACH ROW EXECUTE FUNCTION prevent_delete()")


def downgrade() -> None:
    op.execute(f"DROP TRIGGER IF EXISTS trg_{TABLE}_no_delete ON {TABLE}")
    op.execute("DROP TRIGGER IF EXISTS trg_source_documents_changes ON source_documents")
    op.execute("DROP FUNCTION IF EXISTS record_document_change()")
    op.drop_table(TABLE)
    postgresql.ENUM(name="document_change_type").drop(op.get_bind(), checkfirst=True)