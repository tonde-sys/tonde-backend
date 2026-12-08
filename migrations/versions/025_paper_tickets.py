"""Tickets papier : propriétaire facultatif et origine du ticket.

Un ticket imprimé par l'agence (borne, accueil) n'a pas de propriétaire à
l'émission ; le client le rattache plus tard à son compte en scannant le QR
(`POST /tickets/claim`). `user_id` devient donc NULLABLE.

L'invariant « un seul ticket actif par utilisateur » est inchangé :
`uq_tickets_active_per_user` est un index unique PARTIEL sur `user_id`, et
PostgreSQL considère les NULL comme distincts. Les tickets papier non
rattachés ne se gênent pas entre eux ; dès qu'un ticket est rattaché, il
retombe sous l'index.

`source` ('app' | 'paper') est une chaîne, pas un enum PostgreSQL : extensible
sans migration (ex. « kiosk », « sms »), et sans le piège des libellés d'enum.

Revision ID: 025_paper_tickets
Revises: 024_user_account_deletion
"""
from alembic import op
import sqlalchemy as sa


revision = "025_paper_tickets"
down_revision = "024_user_account_deletion"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "tickets",
        sa.Column("source", sa.String(16), nullable=False, server_default="app"),
    )
    op.alter_column("tickets", "user_id", existing_type=sa.String(36), nullable=True)


def downgrade() -> None:
    # Un ticket papier jamais rattaché n'a pas de propriétaire : il ne peut pas
    # survivre au retour de la contrainte NOT NULL. On les supprime (ils ont
    # au plus QR_TICKET_TTL_HOURS d'intérêt ; leur émission reste dans
    # audit_logs, leurs queue_logs partent en cascade).
    op.execute("DELETE FROM tickets WHERE user_id IS NULL")
    op.alter_column("tickets", "user_id", existing_type=sa.String(36), nullable=False)
    op.drop_column("tickets", "source")
