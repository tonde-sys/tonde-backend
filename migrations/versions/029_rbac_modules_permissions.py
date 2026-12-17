"""
RBAC par module — modules institution + permissions utilisateurs.

Revision ID: 029_rbac_modules_permissions
Revises: 028_slots_and_bookings
"""
from alembic import op
import sqlalchemy as sa


revision = "029_rbac_modules_permissions"
down_revision = "028_slots_and_bookings"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # ── Table org_modules ──────────────────────────────────────────────────
    op.create_table(
        "org_modules",
        sa.Column("id", sa.String(36), primary_key=True, nullable=False),
        sa.Column("org_id", sa.String(36), sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False),
        sa.Column("module_id", sa.String(50), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("org_id", "module_id", name="uq_org_modules_org_module"),
    )
    op.create_index("ix_org_modules_org_id", "org_modules", ["org_id"])

    # ── Table user_module_permissions ─────────────────────────────────────
    op.create_table(
        "user_module_permissions",
        sa.Column("id", sa.String(36), primary_key=True, nullable=False),
        sa.Column("user_id", sa.String(36), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("org_id", sa.String(36), sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False),
        sa.Column("module_id", sa.String(50), nullable=False),
        sa.Column("can_view", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("can_create", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("can_write", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("can_admin", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("user_id", "module_id", name="uq_ump_user_module"),
    )
    op.create_index("ix_ump_user_id", "user_module_permissions", ["user_id"])
    op.create_index("ix_ump_org_id", "user_module_permissions", ["org_id"])


def downgrade() -> None:
    op.drop_table("user_module_permissions")
    op.drop_table("org_modules")
