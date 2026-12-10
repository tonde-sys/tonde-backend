"""Pages légales éditables : brouillon + version publiée.

Revision ID: 026_legal_documents
Revises: 025_paper_tickets
"""
from alembic import op
import sqlalchemy as sa


revision = "026_legal_documents"
down_revision = "025_paper_tickets"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "legal_documents",
        sa.Column("slug", sa.String(32), primary_key=True, nullable=False),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("draft_body", sa.Text(), nullable=False, server_default=""),
        sa.Column("published_body", sa.Text(), nullable=True),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("updated_by", sa.String(255), nullable=True),
        sa.Column("revision", sa.Integer(), nullable=False, server_default="1"),
        sa.Column(
            "is_published",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )


def downgrade() -> None:
    op.drop_table("legal_documents")
