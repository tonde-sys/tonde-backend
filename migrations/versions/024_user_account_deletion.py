"""Ajout des champs de suppression et anonymisation de compte (Lot 1).

Permet la suppression de compte par anonymisation sans effacer les tickets
rattachés (CASCADE évité pour préserver l'historique et les statistiques d'agence).
`deleted_email_hash` permet d'identifier qu'un compte a été supprimé lors
d'une tentative de reconnexion, sans conserver l'e-mail en clair.

Revision ID: 024_user_account_deletion
Revises: 023_user_devices
"""
from alembic import op
import sqlalchemy as sa


revision = "024_user_account_deletion"
down_revision = "023_user_devices"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # deleted_at : horodatage de la demande de suppression par l'utilisateur
    op.add_column(
        "users",
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
    )
    # deleted_email_hash : HMAC-SHA256 de l'email préfixé par "hmac:" (69 chars),
    # avec compatibility lecture des anciens SHA-256 nus (64 chars).
    op.add_column(
        "users",
        sa.Column("deleted_email_hash", sa.String(80), nullable=True),
    )
    op.create_index(
        "ix_users_deleted_email_hash", "users", ["deleted_email_hash"]
    )


def downgrade() -> None:
    op.drop_index("ix_users_deleted_email_hash", table_name="users")
    op.drop_column("users", "deleted_email_hash")
    op.drop_column("users", "deleted_at")
