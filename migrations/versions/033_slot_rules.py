"""Lot B Tâche 3 : règles de génération (fériés, fermetures, horaires spéciaux, absences).

Migration additive pure (nouvelle table `slot_rules` uniquement, distincte des
créneaux matérialisés `slots`), parent `032_slot_alerts` pour conserver une
tête Alembic unique. `rule_type` est une colonne VARCHAR (pas de type ENUM
PostgreSQL additionnel).

Revision ID: 033_slot_rules
Revises: 032_slot_alerts
"""
import sqlalchemy as sa
from alembic import op


revision = "033_slot_rules"
down_revision = "032_slot_alerts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "slot_rules",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("org_id", sa.String(length=36), sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False),
        sa.Column("branch_id", sa.String(length=36), sa.ForeignKey("branches.id", ondelete="CASCADE"), nullable=False),
        sa.Column("service_id", sa.String(length=36), sa.ForeignKey("services.id", ondelete="CASCADE"), nullable=True),
        sa.Column("resource_id", sa.String(length=36), nullable=True),
        sa.Column("rule_type", sa.String(length=20), nullable=False),
        sa.Column("start_date", sa.Date(), nullable=False),
        sa.Column("end_date", sa.Date(), nullable=False),
        sa.Column("weekdays", sa.JSON(), nullable=True),
        sa.Column("start_time", sa.String(length=5), nullable=True),
        sa.Column("end_time", sa.String(length=5), nullable=True),
        sa.Column("label", sa.String(length=200), nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_by", sa.String(length=36), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_slot_rules_org_id", "slot_rules", ["org_id"])
    op.create_index("ix_slot_rules_branch_id", "slot_rules", ["branch_id"])
    op.create_index("ix_slot_rules_lookup", "slot_rules", ["org_id", "branch_id", "start_date", "end_date", "is_active"])


def downgrade() -> None:
    op.drop_index("ix_slot_rules_lookup", table_name="slot_rules")
    op.drop_index("ix_slot_rules_branch_id", table_name="slot_rules")
    op.drop_index("ix_slot_rules_org_id", table_name="slot_rules")
    op.drop_table("slot_rules")
