"""SA-70 — dossier de demande d'équivalence : lecture des pièces et matières du candidat.

Réutilise les tables ``equivalence_requests`` et ``equivalence_documents`` (migration 0001) et ajoute :

* ``equivalence_document_type`` : valeur ``curriculum`` (programme d'études) ;
* ``equivalence_documents`` : état de la lecture des matières (``extraction_status``, ``extraction_report`` sans
  contenu du document, ``extracted_at``) ;
* ``equivalence_requests.subjects_validated_at`` : le candidat a relu et validé ses matières ;
* table ``equivalence_subjects`` : matières (nom, code, semestre, année, note et barème, coefficient, crédits, volume
  horaire, contenu, compétences, page et passage source). Valeurs courantes (corrigées) dans les colonnes, valeurs
  d'origine lues dans le document dans ``extracted_data`` (figée par le trigger ``freeze_extracted_data``) : données
  d'entrée de la comparaison des matières (SA-71).

* Triggers réutilisés (0001) : ``set_updated_at`` et ``prevent_delete`` (une matière écartée garde sa ligne).
* Droits : privilèges par défaut de 0002 (``smartcampus_app`` : SELECT, INSERT, UPDATE ; ``ai_readonly`` : aucun).

Retour arrière : les colonnes, la table et ses types sont supprimés. La valeur ``curriculum`` reste dans le type
(PostgreSQL ne sait pas retirer une valeur d'énumération) ; elle est ajoutée avec ``IF NOT EXISTS`` pour que la
migration reste rejouable.

Revision ID: 0008_equivalence_subjects
Revises: 0007_agent_capability_settings
Create Date: 2026-12-15
"""
from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0008_equivalence_subjects"
down_revision: str | None = "0007_agent_capability_settings"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = "equivalence_subjects"
EXTRACTION_STATUSES = ("pending", "succeeded", "failed", "unreadable", "not_applicable")
ORIGINS = ("extracted", "manual")


def upgrade() -> None:
    bind = op.get_bind()
    op.execute("ALTER TYPE equivalence_document_type ADD VALUE IF NOT EXISTS 'curriculum'")
    postgresql.ENUM(*EXTRACTION_STATUSES, name="equivalence_extraction_status").create(bind, checkfirst=True)
    postgresql.ENUM(*ORIGINS, name="equivalence_subject_origin").create(bind, checkfirst=True)

    op.add_column("equivalence_documents", sa.Column(
        "extraction_status", postgresql.ENUM(name="equivalence_extraction_status", create_type=False),
        server_default="pending", nullable=False))
    op.add_column("equivalence_documents", sa.Column("extraction_report", postgresql.JSONB(), nullable=True))
    op.add_column("equivalence_documents", sa.Column("extracted_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("equivalence_requests", sa.Column("subjects_validated_at", sa.DateTime(timezone=True),
                                                    nullable=True))

    op.create_table(
        TABLE,
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("equivalence_request_id", sa.BigInteger(), nullable=False),
        sa.Column("document_id", sa.BigInteger(), nullable=True),
        sa.Column("origin", postgresql.ENUM(name="equivalence_subject_origin", create_type=False), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("code", sa.String(length=50), nullable=True),
        sa.Column("semester", sa.String(length=20), nullable=True),
        sa.Column("academic_year", sa.String(length=20), nullable=True),
        sa.Column("grade", sa.Numeric(7, 2), nullable=True),
        sa.Column("grade_scale", sa.Numeric(7, 2), nullable=True),
        sa.Column("coefficient", sa.Numeric(6, 2), nullable=True),
        sa.Column("credits", sa.Numeric(6, 2), nullable=True),
        sa.Column("hours", sa.Numeric(7, 2), nullable=True),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("competencies", postgresql.ARRAY(sa.Text()), server_default="{}", nullable=False),
        sa.Column("source_page", sa.SmallInteger(), nullable=True),
        sa.Column("source_excerpt", sa.String(length=500), nullable=True),
        sa.Column("extracted_data", postgresql.JSONB(), nullable=True),
        sa.Column("corrected_fields", postgresql.ARRAY(sa.String(length=30)), server_default="{}", nullable=False),
        sa.Column("removed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("length(btrim(name)) > 0", name=op.f(f"ck_{TABLE}_name_not_blank")),
        sa.CheckConstraint("grade IS NULL OR grade >= 0", name=op.f(f"ck_{TABLE}_grade_positive")),
        sa.CheckConstraint("grade_scale IS NULL OR grade_scale > 0", name=op.f(f"ck_{TABLE}_grade_scale_positive")),
        sa.CheckConstraint("grade IS NULL OR grade_scale IS NULL OR grade <= grade_scale",
                           name=op.f(f"ck_{TABLE}_grade_within_scale")),
        sa.CheckConstraint("coefficient IS NULL OR coefficient >= 0", name=op.f(f"ck_{TABLE}_coefficient_positive")),
        sa.CheckConstraint("credits IS NULL OR credits >= 0", name=op.f(f"ck_{TABLE}_credits_positive")),
        sa.CheckConstraint("hours IS NULL OR hours >= 0", name=op.f(f"ck_{TABLE}_hours_positive")),
        sa.CheckConstraint("source_page IS NULL OR source_page >= 1", name=op.f(f"ck_{TABLE}_source_page_positive")),
        sa.CheckConstraint("(origin = 'extracted') = (extracted_data IS NOT NULL AND document_id IS NOT NULL)",
                           name=op.f(f"ck_{TABLE}_origin_consistency")),
        sa.CheckConstraint("extracted_data IS NULL OR jsonb_typeof(extracted_data) = 'object'",
                           name=op.f(f"ck_{TABLE}_extracted_data_is_object")),
        sa.ForeignKeyConstraint(["equivalence_request_id"], ["equivalence_requests.id"], ondelete="RESTRICT",
                                name=op.f(f"fk_{TABLE}_equivalence_request_id_equivalence_requests")),
        sa.ForeignKeyConstraint(["document_id"], ["equivalence_documents.id"], ondelete="RESTRICT",
                                name=op.f(f"fk_{TABLE}_document_id_equivalence_documents")),
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{TABLE}")),
    )
    op.create_index(op.f(f"ix_{TABLE}_document_id"), TABLE, ["document_id"])
    op.create_index(f"ix_{TABLE}_request_position", TABLE, ["equivalence_request_id", "position"])
    op.execute(f"CREATE TRIGGER trg_{TABLE}_updated_at BEFORE UPDATE ON {TABLE} "
               "FOR EACH ROW EXECUTE FUNCTION set_updated_at()")
    op.execute(f"CREATE TRIGGER trg_{TABLE}_no_delete BEFORE DELETE ON {TABLE} "
               "FOR EACH ROW EXECUTE FUNCTION prevent_delete()")
    # Traçabilité : les valeurs lues dans le document ne sont jamais réécrites (les corrections vont dans les colonnes).
    op.execute("""
        CREATE FUNCTION freeze_extracted_data() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF NEW.extracted_data IS DISTINCT FROM OLD.extracted_data
               OR NEW.origin IS DISTINCT FROM OLD.origin
               OR NEW.document_id IS DISTINCT FROM OLD.document_id THEN
                RAISE EXCEPTION 'Les donnees extraites d''origine sont figees (table %)', TG_TABLE_NAME
                    USING ERRCODE = 'check_violation';
            END IF;
            RETURN NEW;
        END;
        $$
    """)
    op.execute(f"CREATE TRIGGER trg_{TABLE}_frozen_extraction BEFORE UPDATE ON {TABLE} "
               "FOR EACH ROW EXECUTE FUNCTION freeze_extracted_data()")


def downgrade() -> None:
    for trigger in ("frozen_extraction", "no_delete", "updated_at"):
        op.execute(f"DROP TRIGGER IF EXISTS trg_{TABLE}_{trigger} ON {TABLE}")
    op.execute("DROP FUNCTION IF EXISTS freeze_extracted_data()")
    op.drop_table(TABLE)
    op.drop_column("equivalence_requests", "subjects_validated_at")
    for column in ("extracted_at", "extraction_report", "extraction_status"):
        op.drop_column("equivalence_documents", column)
    bind = op.get_bind()
    postgresql.ENUM(name="equivalence_subject_origin").drop(bind, checkfirst=True)
    postgresql.ENUM(name="equivalence_extraction_status").drop(bind, checkfirst=True)
