"""
Modèles Lot B — Slots (crénéaux) et Bookings (réservations).

Slot : créneau horaire disponible pour un service d'une agence.
Booking : réservation d'un slot par un client.

Convention : org_id + branch_id (Branch) + service_id (Service) pour le
multi-tenant. Statuts en enum Python (SAEnum pour la colonne).
"""
import uuid
from datetime import datetime, date, timezone

from sqlalchemy import String, DateTime, Date, ForeignKey, Enum as SAEnum, Boolean, Index, JSON, UniqueConstraint, text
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
    # B-06 / Tâche 1 : publié (visible par le visiteur) et ressource optionnelle.
    published: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1")
    resource_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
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
        Index("ix_bookings_expires_at", "expires_at"),
        Index(
            "uq_bookings_idempotency_user",
            "user_id",
            "idempotency_key",
            unique=True,
            sqlite_where=text("idempotency_key IS NOT NULL"),
            postgresql_where=text("idempotency_key IS NOT NULL"),
        ),
        Index(
            "uq_bookings_reference_org",
            "org_id",
            "reference_code",
            unique=True,
            sqlite_where=text("reference_code IS NOT NULL"),
            postgresql_where=text("reference_code IS NOT NULL"),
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
    # Origine : "self_service" (app mobile) ou "staff_created" (agent, Tâche 5).
    # Chaîne simple plutôt qu'un ENUM PostgreSQL pour éviter les types figés.
    origin: Mapped[str] = mapped_column(String(20), default="self_service", server_default="self_service")
    reference_code: Mapped[str | None] = mapped_column(String(16), nullable=True)
    idempotency_key: Mapped[str | None] = mapped_column(String(64), nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    cancelled_by: Mapped[str | None] = mapped_column(String(36), nullable=True)
    cancel_reason: Mapped[str | None] = mapped_column(String(100), nullable=True)
    reminder_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    linked_ticket_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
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


class SlotAlert(Base):
    """Abonnement « Me prévenir si un créneau se libère » (par visiteur).

    `target_date` NULL signifie « n'importe quel jour ouvert à venir ». Une
    alerte est consommée (désactivée via `active=False` + `notified_at`) dès
    la première libération notifiée : pas de spam. Un nouvel appel à l'abonnement
    réactive la ligne existante de façon idempotente.
    """
    __tablename__ = "slot_alerts"
    __table_args__ = (
        Index("ix_slot_alerts_lookup", "org_id", "service_id", "active"),
    )

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    org_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("organizations.id", ondelete="CASCADE"), index=True
    )
    branch_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("branches.id", ondelete="CASCADE")
    )
    service_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("services.id", ondelete="CASCADE"), index=True
    )
    user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    target_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1")
    notified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )


class SlotRule(Base):
    """Règle de génération de créneaux (Tâche 3) — table distincte de `slots`.

    Types (`rule_type`) :
    - `holiday`       : jour(s) férié(s) — journée entière non générée ;
    - `closure`       : fermeture exceptionnelle (agence/service) — journée
                        entière si `start_time`/`end_time` NULL, sinon plage ;
    - `special_hours` : horaires spéciaux d'ouverture — seuls les créneaux
                        contenus dans la fenêtre `[start_time, end_time)` sont
                        générés (union des fenêtres du jour si plusieurs) ;
    - `absence`       : absence d'un professionnel (`resource_id` requis) —
                        exclut les créneaux assignés à cette ressource.

    `branch_id` est obligatoire (règle propre à une agence, isolation `org_id`),
    `service_id` NULL = tous les services de l'agence. `weekdays` NULL = tous les
    jours de `[start_date, end_date]`, sinon liste d'entiers 0=lundi…6=dimanche.
    Les règles ne sont jamais exposées aux visiteurs.
    """
    __tablename__ = "slot_rules"
    __table_args__ = (
        Index("ix_slot_rules_lookup", "org_id", "branch_id", "start_date", "end_date", "is_active"),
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
    service_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("services.id", ondelete="CASCADE"), nullable=True
    )
    resource_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    rule_type: Mapped[str] = mapped_column(String(20), nullable=False)
    start_date: Mapped[date] = mapped_column(Date, nullable=False)
    end_date: Mapped[date] = mapped_column(Date, nullable=False)
    weekdays: Mapped[list[int] | None] = mapped_column(JSON, nullable=True)
    start_time: Mapped[str | None] = mapped_column(String(5), nullable=True)
    end_time: Mapped[str | None] = mapped_column(String(5), nullable=True)
    label: Mapped[str | None] = mapped_column(String(200), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1")
    created_by: Mapped[str | None] = mapped_column(String(36), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )
