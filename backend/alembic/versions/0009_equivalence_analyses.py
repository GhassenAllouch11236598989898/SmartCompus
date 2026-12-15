"""SA-71 — matières des programmes officiels et analyses de correspondance des équivalences.

* ``program_courses`` : matières du programme officiel d'une formation (nom, code, semestre, année universitaire,
  contenu, compétences, crédits, volume horaire), chacune avec son document source officiel (obligatoire).
* ``equivalence_analyses`` : analyse INDICATIVE d'une demande (taux, bornes, part évaluable, synthèse), avec les
  références exactes des données utilisées (``inputs``) et la méthode (``parameters`` : version, pondérations,
  seuils, modèles). Une relance crée une nouvelle ligne : l'historique est conservé.
* ``equivalence_course_matches`` : résultat par matière du programme cible (catégorie, score, couverture des
  informations, incertitude, détail des critères et justification).

* Triggers réutilisés (0001) : ``set_updated_at`` et ``prevent_delete``.
* Droits : privilèges par défaut de 0002 (``smartcampus_app`` : SELECT, INSERT, UPDATE ; ``ai_readonly`` : aucun).

Revision ID: 0009_equivalence_analyses
Revises: 0008_equivalence_subjects
Create Date: 2026-12-15
"""
from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0009_equivalence_analyses"
down_revision: str | None = "0008_equivalence_subjects"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

CATEGORIES = ("strong", "partial", "weak", "missing", "insufficient")
TABLES = ("program_courses", "equivalence_analyses", "equivalence_course_matches")


def _timestamps() -> list[sa.Column]:
    return [
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
    ]


def upgrade() -> None:
    postgresql.ENUM(*CATEGORIES, name="equivalence_match_category").create(op.get_bind(), checkfirst=True)

    t = "program_courses"
    op.create_table(
        t,
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("program_id", sa.BigInteger(), nullable=False),
        sa.Column("academic_year", sa.String(length=9), nullable=False),
        sa.Column("semester", sa.String(length=20), nullable=True),
        sa.Column("code", sa.String(length=50), nullable=True),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("competencies", postgresql.ARRAY(sa.Text()), server_default="{}", nullable=False),
        sa.Column("credits", sa.Numeric(6, 2), nullable=True),
        sa.Column("hours", sa.Numeric(7, 2), nullable=True),
        sa.Column("position", sa.Integer(), server_default="1", nullable=False),
        sa.Column("source_document_id", sa.BigInteger(), nullable=False),
        *_timestamps(),
        sa.Column("is_demo", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.CheckConstraint("academic_year ~ '^[0-9]{4}-[0-9]{4}$'", name=op.f(f"ck_{t}_academic_year_format")),
        sa.CheckConstraint("length(btrim(name)) > 0", name=op.f(f"ck_{t}_name_not_blank")),
        sa.CheckConstraint("credits IS NULL OR credits > 0", name=op.f(f"ck_{t}_credits_positive")),
        sa.CheckConstraint("hours IS NULL OR hours > 0", name=op.f(f"ck_{t}_hours_positive")),
        sa.ForeignKeyConstraint(["program_id"], ["programs.id"], ondelete="RESTRICT",
                                name=op.f(f"fk_{t}_program_id_programs")),
        sa.ForeignKeyConstraint(["source_document_id"], ["source_documents.id"], ondelete="RESTRICT",
                                name=op.f(f"fk_{t}_source_document_id_source_documents")),
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{t}")),
        sa.UniqueConstraint("program_id", "academic_year", "name", name=op.f(f"uq_{t}_program_id_academic_year_name")),
    )
    op.create_index(op.f(f"ix_{t}_program_id"), t, ["program_id"])
    op.create_index(op.f(f"ix_{t}_source_document_id"), t, ["source_document_id"])

    t = "equivalence_analyses"
    op.create_table(
        t,
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("equivalence_request_id", sa.BigInteger(), nullable=False),
        sa.Column("target_program_id", sa.BigInteger(), nullable=False),
        sa.Column("method_version", sa.String(length=30), nullable=False),
        sa.Column("coverage_rate", sa.Numeric(5, 2), nullable=True),
        sa.Column("coverage_low", sa.Numeric(5, 2), nullable=True),
        sa.Column("coverage_high", sa.Numeric(5, 2), nullable=True),
        sa.Column("evaluated_share", sa.Numeric(5, 2), nullable=False),
        sa.Column("summary", postgresql.JSONB(), nullable=False),
        sa.Column("inputs", postgresql.JSONB(), nullable=False),
        sa.Column("parameters", postgresql.JSONB(), nullable=False),
        sa.Column("warnings", postgresql.JSONB(), server_default=sa.text("'[]'::jsonb"), nullable=False),
        sa.Column("requested_by", sa.BigInteger(), nullable=False),
        *_timestamps(),
        sa.CheckConstraint("coverage_rate IS NULL OR coverage_rate BETWEEN 0 AND 100",
                           name=op.f(f"ck_{t}_coverage_rate_range")),
        sa.CheckConstraint("coverage_low IS NULL OR coverage_low BETWEEN 0 AND 100",
                           name=op.f(f"ck_{t}_coverage_low_range")),
        sa.CheckConstraint("coverage_high IS NULL OR coverage_high BETWEEN 0 AND 100",
                           name=op.f(f"ck_{t}_coverage_high_range")),
        sa.CheckConstraint("evaluated_share BETWEEN 0 AND 100", name=op.f(f"ck_{t}_evaluated_share_range")),
        sa.CheckConstraint("jsonb_typeof(inputs) = 'object' AND jsonb_typeof(parameters) = 'object'",
                           name=op.f(f"ck_{t}_json_objects")),
        sa.ForeignKeyConstraint(["equivalence_request_id"], ["equivalence_requests.id"], ondelete="RESTRICT",
                                name=op.f(f"fk_{t}_equivalence_request_id_equivalence_requests")),
        sa.ForeignKeyConstraint(["target_program_id"], ["programs.id"], ondelete="RESTRICT",
                                name=op.f(f"fk_{t}_target_program_id_programs")),
        sa.ForeignKeyConstraint(["requested_by"], ["users.id"], ondelete="RESTRICT",
                                name=op.f(f"fk_{t}_requested_by_users")),
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{t}")),
    )
    op.create_index(f"ix_{t}_request_created", t, ["equivalence_request_id", "created_at"])
    op.create_index(op.f(f"ix_{t}_target_program_id"), t, ["target_program_id"])
    op.create_index(op.f(f"ix_{t}_requested_by"), t, ["requested_by"])

    t = "equivalence_course_matches"
    op.create_table(
        t,
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("analysis_id", sa.BigInteger(), nullable=False),
        sa.Column("program_course_id", sa.BigInteger(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("category", postgresql.ENUM(name="equivalence_match_category", create_type=False), nullable=False),
        sa.Column("score", sa.Numeric(5, 4), nullable=True),
        sa.Column("information_coverage", sa.Numeric(5, 4), nullable=False),
        sa.Column("uncertainty", sa.String(length=10), nullable=False),
        sa.Column("counted", sa.Boolean(), nullable=False),
        sa.Column("needs_complement", sa.Boolean(), nullable=False),
        sa.Column("details", postgresql.JSONB(), nullable=False),
        sa.Column("justification", sa.Text(), nullable=False),
        *_timestamps(),
        sa.CheckConstraint("score IS NULL OR score BETWEEN 0 AND 1", name=op.f(f"ck_{t}_score_range")),
        sa.CheckConstraint("information_coverage BETWEEN 0 AND 1", name=op.f(f"ck_{t}_information_coverage_range")),
        sa.CheckConstraint("category <> 'missing' OR score = 0", name=op.f(f"ck_{t}_missing_has_zero_score")),
        sa.CheckConstraint("category <> 'insufficient' OR NOT counted", name=op.f(f"ck_{t}_insufficient_not_counted")),
        sa.ForeignKeyConstraint(["analysis_id"], ["equivalence_analyses.id"], ondelete="RESTRICT",
                                name=op.f(f"fk_{t}_analysis_id_equivalence_analyses")),
        sa.ForeignKeyConstraint(["program_course_id"], ["program_courses.id"], ondelete="RESTRICT",
                                name=op.f(f"fk_{t}_program_course_id_program_courses")),
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{t}")),
        sa.UniqueConstraint("analysis_id", "program_course_id",
                            name=op.f(f"uq_{t}_analysis_id_program_course_id")),
    )
    op.create_index(op.f(f"ix_{t}_program_course_id"), t, ["program_course_id"])

    for table in TABLES:
        op.execute(f"CREATE TRIGGER trg_{table}_updated_at BEFORE UPDATE ON {table} "
                   "FOR EACH ROW EXECUTE FUNCTION set_updated_at()")
        op.execute(f"CREATE TRIGGER trg_{table}_no_delete BEFORE DELETE ON {table} "
                   "FOR EACH ROW EXECUTE FUNCTION prevent_delete()")


def downgrade() -> None:
    for table in reversed(TABLES):
        for trigger in ("no_delete", "updated_at"):
            op.execute(f"DROP TRIGGER IF EXISTS trg_{table}_{trigger} ON {table}")
        op.drop_table(table)
    postgresql.ENUM(name="equivalence_match_category").drop(op.get_bind(), checkfirst=True)
