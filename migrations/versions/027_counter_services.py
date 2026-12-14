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
    # `index=True` sur une colonne de `op.create_table` n'émet rien : Alembic
    # n'exécute que le CREATE TABLE. Les index sont donc créés explicitement,
    # avec les noms par défaut du modèle (`ix_<table>_<colonne>`), pour que la
    # base migrée et le schéma des tests (`create_all`) restent identiques.
    op.create_table(
        "counter_services",
        sa.Column("id", sa.String(36), primary_key=True, nullable=False),
        sa.Column(
            "org_id", sa.String(36),
            sa.ForeignKey("organizations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "counter_id", sa.String(36),
            sa.ForeignKey("counters.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "service_id", sa.String(36),
            sa.ForeignKey("services.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True),
            nullable=False, server_default=sa.func.now(),
        ),
        sa.UniqueConstraint("counter_id", "service_id", name="uq_counter_service"),
    )
    op.create_index("ix_counter_services_org_id", "counter_services", ["org_id"])
    op.create_index("ix_counter_services_counter_id", "counter_services", ["counter_id"])
    op.create_index("ix_counter_services_service_id", "counter_services", ["service_id"])


def downgrade() -> None:
    op.drop_index("ix_counter_services_service_id", table_name="counter_services")
    op.drop_index("ix_counter_services_counter_id", table_name="counter_services")
    op.drop_index("ix_counter_services_org_id", table_name="counter_services")
    op.drop_table("counter_services")
