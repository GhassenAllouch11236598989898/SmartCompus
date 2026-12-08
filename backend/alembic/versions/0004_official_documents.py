"""SA-41 / SA-42 / SA-44 — documents officiels : fichier, formation, versions, publication, extraction.

Ajoute à ``source_documents`` :
- la formation associée (``program_id``) et la visibilité (``public`` / ``internal``) ;
- les informations du fichier importé (nom d'origine, type MIME, taille, auteur de l'import) ;
  le fichier lui-même est stocké hors base, ``uri`` + ``content_hash`` (SHA-256) font le lien ;
- la lignée des versions (``previous_version_id``) et les dates de publication / retrait ;
- le résultat de la dernière extraction de texte (``extraction_status`` + rapport JSON).

Le statut des documents est désormais historisé dans ``status_history`` (trigger ``log_status_change``).

Revision ID: 0004_official_documents
Revises: 0003_conversation_memory
Create Date: 2026-12-08
"""
from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0004_official_documents"
down_revision: str | None = "0003_conversation_memory"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = "source_documents"

ENUMS = {
    "document_visibility": ("public", "internal"),
    "extraction_status": ("pending", "ok", "partial", "unreadable"),
}

CHECKS = {
    "size_positive": "size_bytes IS NULL OR size_bytes > 0",
    "previous_version_not_self": "previous_version_id IS NULL OR previous_version_id <> id",
    "published_has_date": "status NOT IN ('active', 'superseded') OR published_at IS NOT NULL",
    "archived_has_date": "status <> 'archived' OR archived_at IS NOT NULL",
}

FOREIGN_KEYS = [
    # (colonne, table référencée)
    ("program_id", "programs"),
    ("uploaded_by", "users"),
    ("previous_version_id", "source_documents"),
]

NEW_COLUMNS = [
    "program_id", "original_filename", "mime_type", "size_bytes", "uploaded_by", "visibility",
    "previous_version_id", "published_at", "archived_at", "extraction_status", "extraction_report",
]


def upgrade() -> None:
    bind = op.get_bind()
    for name, values in ENUMS.items():
        postgresql.ENUM(*values, name=name).create(bind, checkfirst=True)

    op.add_column(TABLE, sa.Column("program_id", sa.BigInteger(), nullable=True))
    op.add_column(TABLE, sa.Column("original_filename", sa.String(length=255), nullable=True))
    op.add_column(TABLE, sa.Column("mime_type", sa.String(length=100), nullable=True))
    op.add_column(TABLE, sa.Column("size_bytes", sa.BigInteger(), nullable=True))
    op.add_column(TABLE, sa.Column("uploaded_by", sa.BigInteger(), nullable=True))
    op.add_column(TABLE, sa.Column(
        "visibility", postgresql.ENUM(name="document_visibility", create_type=False),
        server_default="public", nullable=False,
    ))
    op.add_column(TABLE, sa.Column("previous_version_id", sa.BigInteger(), nullable=True))
    op.add_column(TABLE, sa.Column("published_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(TABLE, sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(TABLE, sa.Column(
        "extraction_status", postgresql.ENUM(name="extraction_status", create_type=False),
        server_default="pending", nullable=False,
    ))
    op.add_column(TABLE, sa.Column("extraction_report", postgresql.JSONB(astext_type=sa.Text()), nullable=True))

    for column, referred in FOREIGN_KEYS:
        op.create_foreign_key(
            op.f(f"fk_{TABLE}_{column}_{referred}"), TABLE, referred, [column], ["id"], ondelete="RESTRICT"
        )
    op.create_index(op.f(f"ix_{TABLE}_program_id"), TABLE, ["program_id"], unique=False)
    op.create_unique_constraint(op.f(f"uq_{TABLE}_previous_version_id"), TABLE, ["previous_version_id"])

    # Documents déjà présents (seed DEMO, saisies manuelles) : dates déduites du statut actuel.
    op.execute(
        "UPDATE source_documents SET published_at = created_at "
        "WHERE status IN ('active', 'superseded') AND published_at IS NULL"
    )
    op.execute("UPDATE source_documents SET archived_at = updated_at WHERE status = 'archived' AND archived_at IS NULL")

    for name, condition in CHECKS.items():
        op.create_check_constraint(op.f(f"ck_{TABLE}_{name}"), TABLE, condition)

    # Historique automatique des changements de statut (brouillon -> publié -> remplacé / retiré).
    op.execute(
        f"CREATE TRIGGER trg_{TABLE}_status_history AFTER INSERT OR UPDATE OF status ON {TABLE} "
        "FOR EACH ROW EXECUTE FUNCTION log_status_change('status')"
    )


def downgrade() -> None:
    op.execute(f"DROP TRIGGER IF EXISTS trg_{TABLE}_status_history ON {TABLE}")
    for name in CHECKS:
        op.drop_constraint(op.f(f"ck_{TABLE}_{name}"), TABLE, type_="check")
    op.drop_constraint(op.f(f"uq_{TABLE}_previous_version_id"), TABLE, type_="unique")
    op.drop_index(op.f(f"ix_{TABLE}_program_id"), table_name=TABLE)
    for column, referred in FOREIGN_KEYS:
        op.drop_constraint(op.f(f"fk_{TABLE}_{column}_{referred}"), TABLE, type_="foreignkey")
    for column in reversed(NEW_COLUMNS):
        op.drop_column(TABLE, column)
    bind = op.get_bind()
    for name in ENUMS:
        postgresql.ENUM(name=name).drop(bind, checkfirst=True)
