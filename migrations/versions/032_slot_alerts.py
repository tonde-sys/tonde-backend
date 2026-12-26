"""Lot B : abonnements d'alerte de libération de créneaux (slot_alerts).

Migration additive pure (nouvelle table uniquement), parent `031` pour
conserver une tête Alembic unique.

Revision ID: 032_slot_alerts
Revises: 031_lot_b_contract_fields
"""
import sqlalchemy as sa
from alembic import op


revision = "032_slot_alerts"
down_revision = "031_lot_b_contract_fields"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "slot_alerts",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("org_id", sa.String(length=36), sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False),
        sa.Column("branch_id", sa.String(length=36), sa.ForeignKey("branches.id", ondelete="CASCADE"), nullable=False),
        sa.Column("service_id", sa.String(length=36), sa.ForeignKey("services.id", ondelete="CASCADE"), nullable=False),
        sa.Column("user_id", sa.String(length=36), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("target_date", sa.Date(), nullable=True),
        sa.Column("active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("notified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_slot_alerts_org_id", "slot_alerts", ["org_id"])
    op.create_index("ix_slot_alerts_service_id", "slot_alerts", ["service_id"])
    op.create_index("ix_slot_alerts_user_id", "slot_alerts", ["user_id"])
    op.create_index("ix_slot_alerts_lookup", "slot_alerts", ["org_id", "service_id", "active"])


def downgrade() -> None:
    op.drop_index("ix_slot_alerts_lookup", table_name="slot_alerts")
    op.drop_index("ix_slot_alerts_user_id", table_name="slot_alerts")
    op.drop_index("ix_slot_alerts_service_id", table_name="slot_alerts")
    op.drop_index("ix_slot_alerts_org_id", table_name="slot_alerts")
    op.drop_table("slot_alerts")
