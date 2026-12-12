"""Affectation guichet ↔ services (D2).

Revision ID: 027_counter_services
Revises: 026_legal_documents
"""
from alembic import op
import sqlalchemy as sa


revision = "027_counter_services"
down_revision = "026_legal_documents"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "counter_services",
        sa.Column("id", sa.String(36), primary_key=True, nullable=False),
        sa.Column(
            "org_id", sa.String(36),
            sa.ForeignKey("organizations.id", ondelete="CASCADE"),
            nullable=False, index=True,
        ),
        sa.Column(
            "counter_id", sa.String(36),
            sa.ForeignKey("counters.id", ondelete="CASCADE"),
            nullable=False, index=True,
        ),
        sa.Column(
            "service_id", sa.String(36),
            sa.ForeignKey("services.id", ondelete="CASCADE"),
            nullable=False, index=True,
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True),
            nullable=False, server_default=sa.func.now(),
        ),
        sa.UniqueConstraint("counter_id", "service_id", name="uq_counter_service"),
    )


def downgrade() -> None:
    op.drop_table("counter_services")
