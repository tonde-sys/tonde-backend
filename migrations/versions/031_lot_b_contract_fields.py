"""Lot B : champs de contrat unifié, protections T6 et B-06 (migration additive).

Regroupe en une seule migration additive toutes les colonnes nécessaires au
contrat RDV/créneaux pour éviter les courses de tête Alembic :
- slots : published (défaut True pour l'existant), resource_id nullable (Tâche 1)
- bookings : reference_code, origin (self_service), idempotency_key, expires_at,
  cancelled_at, cancelled_by, cancel_reason, reminder_sent_at, linked_ticket_id
- branches : timezone (IANA, nullable → déduit du pays)
- services : requirements (prérequis), booking_requires_confirmation

Revision ID: 031_lot_b_contract_fields
Revises: 030_slots_unique_grid
"""
import sqlalchemy as sa
from alembic import op


revision = "031_lot_b_contract_fields"
down_revision = "030_slots_unique_grid"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("slots") as batch:
        batch.add_column(sa.Column("published", sa.Boolean(), nullable=False, server_default=sa.true()))
        batch.add_column(sa.Column("resource_id", sa.String(length=36), nullable=True))

    with op.batch_alter_table("bookings") as batch:
        batch.add_column(sa.Column("reference_code", sa.String(length=16), nullable=True))
        batch.add_column(sa.Column("origin", sa.String(length=20), nullable=False, server_default="self_service"))
        batch.add_column(sa.Column("idempotency_key", sa.String(length=64), nullable=True))
        batch.add_column(sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True))
        batch.add_column(sa.Column("cancelled_at", sa.DateTime(timezone=True), nullable=True))
        batch.add_column(sa.Column("cancelled_by", sa.String(length=36), nullable=True))
        batch.add_column(sa.Column("cancel_reason", sa.String(length=100), nullable=True))
        batch.add_column(sa.Column("reminder_sent_at", sa.DateTime(timezone=True), nullable=True))
        batch.add_column(sa.Column("linked_ticket_id", sa.String(length=36), nullable=True))

    with op.batch_alter_table("branches") as batch:
        batch.add_column(sa.Column("timezone", sa.String(length=64), nullable=True))

    with op.batch_alter_table("services") as batch:
        batch.add_column(sa.Column("requirements", sa.String(length=1000), nullable=True))
        batch.add_column(
            sa.Column("booking_requires_confirmation", sa.Boolean(), nullable=False, server_default=sa.false())
        )

    # Backfill des codes de référence existants à partir de l'UUID (unique).
    bind = op.get_bind()
    rows = bind.execute(sa.text("SELECT id FROM bookings WHERE reference_code IS NULL")).fetchall()
    for (booking_id,) in rows:
        code = f"R-{str(booking_id).replace('-', '')[:8].upper()}"[:16]
        bind.execute(
            sa.text("UPDATE bookings SET reference_code = :code WHERE id = :id"),
            {"code": code, "id": booking_id},
        )

    op.create_index("ix_bookings_expires_at", "bookings", ["expires_at"], unique=False)
    op.create_index(
        "uq_bookings_idempotency_user",
        "bookings",
        ["user_id", "idempotency_key"],
        unique=True,
        sqlite_where=sa.text("idempotency_key IS NOT NULL"),
        postgresql_where=sa.text("idempotency_key IS NOT NULL"),
    )
    op.create_index(
        "uq_bookings_reference_org",
        "bookings",
        ["org_id", "reference_code"],
        unique=True,
        sqlite_where=sa.text("reference_code IS NOT NULL"),
        postgresql_where=sa.text("reference_code IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("uq_bookings_reference_org", table_name="bookings")
    op.drop_index("uq_bookings_idempotency_user", table_name="bookings")
    op.drop_index("ix_bookings_expires_at", table_name="bookings")

    with op.batch_alter_table("services") as batch:
        batch.drop_column("booking_requires_confirmation")
        batch.drop_column("requirements")
    with op.batch_alter_table("branches") as batch:
        batch.drop_column("timezone")
    with op.batch_alter_table("bookings") as batch:
        batch.drop_column("linked_ticket_id")
        batch.drop_column("reminder_sent_at")
        batch.drop_column("cancel_reason")
        batch.drop_column("cancelled_by")
        batch.drop_column("cancelled_at")
        batch.drop_column("expires_at")
        batch.drop_column("idempotency_key")
        batch.drop_column("origin")
        batch.drop_column("reference_code")
    with op.batch_alter_table("slots") as batch:
        batch.drop_column("resource_id")
        batch.drop_column("published")
