"""
Affectation guichet ↔ services (D2).

Un guichet ne sait pas, sans cette table, quels services il est habilité à
servir. Sans elle, le dispatch serveur (D1) pourrait appeler la file « crédits »
depuis un guichet « dépôts ». La contrainte d'unicité interdit les doublons
d'affectation ; `org_id` est dénormalisé pour filtrer sans jointure et garantir
l'isolation multi-tenant sur chaque lecture.
"""
import uuid
from datetime import datetime, timezone

from sqlalchemy import DateTime, ForeignKey, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class CounterServiceAssignment(Base):
    __tablename__ = "counter_services"
    __table_args__ = (
        # Deux affectations identiques n'ont aucun sens et fausseraient le
        # décompte des services éligibles au dispatch.
        UniqueConstraint("counter_id", "service_id", name="uq_counter_service"),
    )

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    org_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("organizations.id", ondelete="CASCADE"), index=True
    )
    counter_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("counters.id", ondelete="CASCADE"), index=True
    )
    service_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("services.id", ondelete="CASCADE"), index=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc)
    )

    def __repr__(self) -> str:
        return f"<CounterService {self.counter_id} -> {self.service_id}>"
