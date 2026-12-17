"""
Lot B : tables Slots et Bookings (créneaux et réservations).

Revision ID: 028_slots_and_bookings
Revises: 027_counter_services
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = "028_slots_and_bookings"
down_revision = "027_counter_services"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Libellés d'ENUM en majuscules : SQLAlchemy persiste les NOMS des membres
    # ('AVAILABLE'), pas leurs valeurs ('available'). Cf. migration 021.
    # `create_type=False` : le type est créé une seule fois explicitement.
    slot_status_enum = postgresql.ENUM(
        "AVAILABLE", "BOOKED", "OCCUPIED", "CLOSED",
        name="slotstatus",
        create_type=False,
    )
    booking_status_enum = postgresql.ENUM(
        "PENDING", "CONFIRMED", "CANCELLED", "ABSENT", "COMPLETED",
        name="bookingstatus",
        create_type=False,
    )
    slot_status_enum.create(op.get_bind(), checkfirst=True)
    booking_status_enum.create(op.get_bind(), checkfirst=True)

    # ── Table slots ─────────────────────────────────────────────────────────
    op.create_table(
        "slots",
        sa.Column("id", sa.String(36), primary_key=True, nullable=False),
        sa.Column("org_id", sa.String(36), sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False),
        sa.Column("branch_id", sa.String(36), sa.ForeignKey("branches.id", ondelete="CASCADE"), nullable=False),
        sa.Column("service_id", sa.String(36), sa.ForeignKey("services.id", ondelete="CASCADE"), nullable=False),
        sa.Column("date", sa.Date(), nullable=False),
        sa.Column("start_time", sa.String(5), nullable=False),
        sa.Column("end_time", sa.String(5), nullable=False),
        sa.Column("status", slot_status_enum, nullable=False, server_default="AVAILABLE"),
        sa.Column("capacity", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("booked_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_slots_org_id", "slots", ["org_id"])
    op.create_index("ix_slots_branch_id", "slots", ["branch_id"])
    op.create_index("ix_slots_service_id", "slots", ["service_id"])
    op.create_index(
        "ix_slots_org_branch_service_date",
        "slots",
        ["org_id", "branch_id", "service_id", "date"],
    )

    # ── Table bookings ──────────────────────────────────────────────────────
    op.create_table(
        "bookings",
        sa.Column("id", sa.String(36), primary_key=True, nullable=False),
        sa.Column("org_id", sa.String(36), sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False),
        sa.Column("branch_id", sa.String(36), sa.ForeignKey("branches.id", ondelete="CASCADE"), nullable=False),
        sa.Column("service_id", sa.String(36), sa.ForeignKey("services.id", ondelete="CASCADE"), nullable=False),
        sa.Column("slot_id", sa.String(36), sa.ForeignKey("slots.id", ondelete="CASCADE"), nullable=False),
        sa.Column("date", sa.Date(), nullable=False),
        sa.Column("user_id", sa.String(36), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("customer_name", sa.String(200), nullable=False),
        sa.Column("customer_phone", sa.String(20), nullable=True),
        sa.Column("customer_email", sa.String(255), nullable=True),
        sa.Column("status", booking_status_enum, nullable=False, server_default="PENDING"),
        sa.Column("notes", sa.String(500), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_bookings_org_id", "bookings", ["org_id"])
    op.create_index("ix_bookings_branch_id", "bookings", ["branch_id"])
    op.create_index("ix_bookings_service_id", "bookings", ["service_id"])
    op.create_index("ix_bookings_slot_id", "bookings", ["slot_id"])
    op.create_index("ix_bookings_user_id", "bookings", ["user_id"])
    op.create_index(
        "ix_bookings_org_branch_service_date",
        "bookings",
        ["org_id", "branch_id", "service_id", "date"],
    )


def downgrade() -> None:
    op.drop_table("bookings")
    op.drop_table("slots")
    postgresql.ENUM(name="bookingstatus").drop(op.get_bind(), checkfirst=True)
    postgresql.ENUM(name="slotstatus").drop(op.get_bind(), checkfirst=True)
