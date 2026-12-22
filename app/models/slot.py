"""
Modèles Lot B — Slots (crénéaux) et Bookings (réservations).

Slot : créneau horaire disponible pour un service d'une agence.
Booking : réservation d'un slot par un client.

Convention : org_id + branch_id (Branch) + service_id (Service) pour le
multi-tenant. Statuts en enum Python (SAEnum pour la colonne).
"""
import uuid
from datetime import datetime, date, timezone

from sqlalchemy import String, DateTime, Date, ForeignKey, Enum as SAEnum, Boolean, Index, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base
import enum


class SlotStatus(str, enum.Enum):
    AVAILABLE = "available"
    BOOKED = "booked"
    OCCUPIED = "occupied"
    CLOSED = "closed"


class BookingStatus(str, enum.Enum):
    PENDING = "pending"
    CONFIRMED = "confirmed"
    CANCELLED = "cancelled"
    ABSENT = "absent"
    COMPLETED = "completed"


ACTIVE_BOOKING_STATUSES: frozenset[BookingStatus] = frozenset(
    {BookingStatus.PENDING, BookingStatus.CONFIRMED}
)


class Slot(Base):
    """Créneau horaire pour un service d'une agence."""
    __tablename__ = "slots"
    __table_args__ = (
        Index("ix_slots_org_branch_service_date", "org_id", "branch_id", "service_id", "date"),
        # Deux générations concurrentes ne doivent pas créer le même créneau :
        # l'idempotence applicative seule ne protège pas contre la concurrence.
        UniqueConstraint(
            "org_id", "branch_id", "service_id", "date", "start_time",
            name="uq_slots_grid",
        ),
    )

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    org_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("organizations.id", ondelete="CASCADE"), index=True
    )
    branch_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("branches.id", ondelete="CASCADE"), index=True
    )
    service_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("services.id", ondelete="CASCADE"), index=True
    )
    date: Mapped[date] = mapped_column(Date)
    start_time: Mapped[str] = mapped_column(String(5))   # "09:00"
    end_time: Mapped[str] = mapped_column(String(5))     # "09:30"
    status: Mapped[SlotStatus] = mapped_column(
        SAEnum(SlotStatus), default=SlotStatus.AVAILABLE
    )
    capacity: Mapped[int] = mapped_column(default=1)
    booked_count: Mapped[int] = mapped_column(default=0)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )

    def __repr__(self) -> str:
        return f"<Slot {self.date} {self.start_time}-{self.end_time} ({self.status})>"


class Booking(Base):
    """Réservation d'un créneau par un client."""
    __tablename__ = "bookings"
    __table_args__ = (
        Index("ix_bookings_org_branch_service_date", "org_id", "branch_id", "service_id", "date"),
    )

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    org_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("organizations.id", ondelete="CASCADE"), index=True
    )
    branch_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("branches.id", ondelete="CASCADE"), index=True
    )
    service_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("services.id", ondelete="CASCADE"), index=True
    )
    slot_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("slots.id", ondelete="CASCADE"), index=True
    )
    date: Mapped[date] = mapped_column(Date)   # date du créneau réservé (dénormalisée pour les filtres)
    user_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    customer_name: Mapped[str] = mapped_column(String(200))
    customer_phone: Mapped[str | None] = mapped_column(String(20), nullable=True)
    customer_email: Mapped[str | None] = mapped_column(String(255), nullable=True)
    status: Mapped[BookingStatus] = mapped_column(
        SAEnum(BookingStatus), default=BookingStatus.PENDING
    )
    notes: Mapped[str | None] = mapped_column(String(500), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )

    def __repr__(self) -> str:
        return f"<Booking {self.id} {self.status}>"
