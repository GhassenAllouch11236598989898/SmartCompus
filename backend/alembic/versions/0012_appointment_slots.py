"""SA-75 — gestion des rendez-vous : créneaux publiés par les responsables, réservation, report, annulation, présence.

* ``appointment_slots`` : créneau proposé par un responsable HUMAIN (``assert_human_responsable`` sur
  ``organizer_id``) pour un établissement, un motif (``orientation`` / ``interview``) et éventuellement une formation.
  Statut ``open`` / ``closed`` ; aucune suppression physique.
* ``appointments`` : ajout du créneau réservé (``slot_id``), du motif, de la formation, de la confirmation du
  candidat, de l'annulation (date, auteur) et du report (``rescheduled_from_id``, ``reschedule_count``).

Garanties en base :

* index unique partiel : un créneau ne porte qu'UN rendez-vous actif (``scheduled`` / ``confirmed``) — pas de double
  réservation, même en concurrence ;
* index unique : un responsable ne publie pas deux créneaux à la même heure ;
* ``guard_appointment_transition`` : ``scheduled -> confirmed | cancelled | completed | no_show``,
  ``confirmed -> cancelled | completed | no_show`` ; ``completed``, ``cancelled`` et ``no_show`` sont définitifs.

Revision ID: 0012_appointment_slots
Revises: 0011_preinscription_review
Create Date: 2026-12-15
"""
from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0012_appointment_slots"
down_revision: str | None = "0011_preinscription_review"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

S, A = "appointment_slots", "appointments"

GUARD_SQL = r"""
CREATE OR REPLACE FUNCTION guard_appointment_transition() RETURNS trigger
LANGUAGE plpgsql SET search_path = public AS $$
BEGIN
    IF NEW.status IS NOT DISTINCT FROM OLD.status THEN
        RETURN NEW;
    END IF;
    IF NOT (
        (OLD.status = 'scheduled' AND NEW.status IN ('confirmed', 'cancelled', 'completed', 'no_show'))
        OR (OLD.status = 'confirmed' AND NEW.status IN ('cancelled', 'completed', 'no_show'))
    ) THEN
        RAISE EXCEPTION 'appointments : transition % -> % interdite.', OLD.status, NEW.status
            USING ERRCODE = 'restrict_violation';
    END IF;
    RETURN NEW;
END $$;
"""


def upgrade() -> None:
    bind = op.get_bind()
    postgresql.ENUM("orientation", "interview", name="appointment_purpose").create(bind, checkfirst=True)
    postgresql.ENUM("open", "closed", name="appointment_slot_status").create(bind, checkfirst=True)

    op.create_table(
        S,
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("institution_id", sa.BigInteger(), nullable=False),
        sa.Column("organizer_id", sa.BigInteger(), nullable=False),
        sa.Column("purpose", postgresql.ENUM(name="appointment_purpose", create_type=False), nullable=False),
        sa.Column("program_id", sa.BigInteger(), nullable=True),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("duration_minutes", sa.SmallInteger(), server_default="30", nullable=False),
        sa.Column("mode", postgresql.ENUM(name="appointment_mode", create_type=False), nullable=False),
        sa.Column("location", sa.String(255), nullable=True),
        sa.Column("meeting_url", sa.String(1024), nullable=True),
        sa.Column("status", postgresql.ENUM(name="appointment_slot_status", create_type=False),
                  server_default="open", nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("duration_minutes BETWEEN 5 AND 240", name=op.f(f"ck_{S}_duration_range")),
        sa.CheckConstraint("mode <> 'online' OR meeting_url IS NOT NULL", name=op.f(f"ck_{S}_online_has_url")),
        sa.CheckConstraint("mode <> 'on_site' OR location IS NOT NULL", name=op.f(f"ck_{S}_on_site_has_location")),
        sa.ForeignKeyConstraint(["institution_id"], ["institutions.id"], ondelete="RESTRICT",
                                name=op.f(f"fk_{S}_institution_id_institutions")),
        sa.ForeignKeyConstraint(["organizer_id"], ["users.id"], ondelete="RESTRICT",
                                name=op.f(f"fk_{S}_organizer_id_users")),
        sa.ForeignKeyConstraint(["program_id"], ["programs.id"], ondelete="RESTRICT",
                                name=op.f(f"fk_{S}_program_id_programs")),
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{S}")),
        sa.UniqueConstraint("organizer_id", "starts_at", name=op.f(f"uq_{S}_organizer_id_starts_at")),
    )
    op.create_index(f"ix_{S}_institution_starts_at", S, ["institution_id", "starts_at"])
    op.create_index(op.f(f"ix_{S}_program_id"), S, ["program_id"])

    op.add_column(A, sa.Column("slot_id", sa.BigInteger(), nullable=True))
    op.add_column(A, sa.Column("purpose", postgresql.ENUM(name="appointment_purpose", create_type=False),
                               server_default="orientation", nullable=False))
    op.add_column(A, sa.Column("program_id", sa.BigInteger(), nullable=True))
    op.add_column(A, sa.Column("confirmed_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(A, sa.Column("cancelled_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(A, sa.Column("cancelled_by", sa.BigInteger(), nullable=True))
    op.add_column(A, sa.Column("rescheduled_from_id", sa.BigInteger(), nullable=True))
    op.add_column(A, sa.Column("reschedule_count", sa.SmallInteger(), server_default="0", nullable=False))
    op.create_foreign_key(op.f(f"fk_{A}_slot_id_{S}"), A, S, ["slot_id"], ["id"], ondelete="RESTRICT")
    op.create_foreign_key(op.f(f"fk_{A}_program_id_programs"), A, "programs", ["program_id"], ["id"],
                          ondelete="RESTRICT")
    op.create_foreign_key(op.f(f"fk_{A}_cancelled_by_users"), A, "users", ["cancelled_by"], ["id"],
                          ondelete="RESTRICT")
    op.create_foreign_key(op.f(f"fk_{A}_rescheduled_from_id_{A}"), A, A, ["rescheduled_from_id"], ["id"],
                          ondelete="RESTRICT")
    op.create_check_constraint(op.f(f"ck_{A}_reschedule_count_positive"), A, "reschedule_count >= 0")
    op.create_index(op.f(f"ix_{A}_slot_id"), A, ["slot_id"])
    op.create_index(f"uq_{A}_one_active_per_slot", A, ["slot_id"], unique=True,
                    postgresql_where=sa.text("slot_id IS NOT NULL AND status IN ('scheduled', 'confirmed')"))
    # Rendez-vous existants suivis d'un compte rendu d'entretien : motif « entretien ».
    op.execute(f"UPDATE {A} SET purpose = 'interview' WHERE id IN (SELECT appointment_id FROM interview_results)")

    op.execute(GUARD_SQL)
    op.execute(f"CREATE TRIGGER trg_{A}_transition BEFORE UPDATE OF status ON {A} "
               "FOR EACH ROW EXECUTE FUNCTION guard_appointment_transition()")
    op.execute(f"CREATE TRIGGER trg_{S}_updated_at BEFORE UPDATE ON {S} FOR EACH ROW EXECUTE FUNCTION set_updated_at()")
    op.execute(f"CREATE TRIGGER trg_{S}_no_delete BEFORE DELETE ON {S} FOR EACH ROW EXECUTE FUNCTION prevent_delete()")
    op.execute(f"CREATE TRIGGER trg_{S}_status_history AFTER INSERT OR UPDATE OF status ON {S} "
               "FOR EACH ROW EXECUTE FUNCTION log_status_change('status')")
    op.execute(f"CREATE TRIGGER trg_{S}_organizer_id_human BEFORE INSERT OR UPDATE OF organizer_id ON {S} "
               "FOR EACH ROW EXECUTE FUNCTION assert_human_responsable('organizer_id')")


def downgrade() -> None:
    op.execute(f"DROP TRIGGER IF EXISTS trg_{A}_transition ON {A}")
    op.execute("DROP FUNCTION IF EXISTS guard_appointment_transition()")
    op.drop_index(f"uq_{A}_one_active_per_slot", table_name=A)
    op.drop_index(op.f(f"ix_{A}_slot_id"), table_name=A)
    op.drop_constraint(op.f(f"ck_{A}_reschedule_count_positive"), A, type_="check")
    for fk in (f"fk_{A}_rescheduled_from_id_{A}", f"fk_{A}_cancelled_by_users", f"fk_{A}_program_id_programs",
               f"fk_{A}_slot_id_{S}"):
        op.drop_constraint(op.f(fk), A, type_="foreignkey")
    for col in ("reschedule_count", "rescheduled_from_id", "cancelled_by", "cancelled_at", "confirmed_at",
                "program_id", "purpose", "slot_id"):
        op.drop_column(A, col)
    for trigger in ("organizer_id_human", "status_history", "no_delete", "updated_at"):
        op.execute(f"DROP TRIGGER IF EXISTS trg_{S}_{trigger} ON {S}")
    op.drop_table(S)
    bind = op.get_bind()
    postgresql.ENUM(name="appointment_slot_status").drop(bind, checkfirst=True)
    postgresql.ENUM(name="appointment_purpose").drop(bind, checkfirst=True)
