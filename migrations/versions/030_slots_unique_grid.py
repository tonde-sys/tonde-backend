"""
Contrainte d'unicité de la grille de créneaux.

Deux générations concurrentes sur le même service/date/heure ne doivent pas
créer de doublon : l'idempotence applicative seule ne protège pas contre la
concurrence entre deux transactions. La contrainte porte sur `start_time`
(pas `end_time`) : un créneau ne peut commencer qu'une fois pour un service
donné à une date donnée, quelle que soit sa durée.

Réversible : `downgrade` supprime uniquement cette contrainte.

Revision ID: 030_slots_unique_grid
Revises: 029_rbac_modules_permissions
"""
from alembic import op

revision = "030_slots_unique_grid"
down_revision = "029_rbac_modules_permissions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_unique_constraint(
        "uq_slots_grid",
        "slots",
        ["org_id", "branch_id", "service_id", "date", "start_time"],
    )


def downgrade() -> None:
    op.drop_constraint("uq_slots_grid", "slots", type_="unique")
