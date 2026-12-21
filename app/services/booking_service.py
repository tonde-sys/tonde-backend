"""
Service Bookings — Logique métier des réservations (Lot B).

Création, annulation, actions (confirmer, absent, rappel), listing.
Pattern : Router → Service → Model. Isolation multi-tenant par org_id.
"""
import uuid
from datetime import datetime, timezone

from fastapi import HTTPException, status
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.slot import Slot, SlotStatus
from app.models.slot import Booking, BookingStatus, ACTIVE_BOOKING_STATUSES
from app.schemas.slot import BookingCreateRequest


class BookingService:

    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def create_booking(
        self,
        org_id: str,
        branch_id: str,
        service_id: str,
        slot_id: str,
        user_id: str | None,
        data: BookingCreateRequest,
    ) -> Booking:
        slot = await self.db.scalar(
            select(Slot).where(Slot.id == slot_id, Slot.org_id == org_id)
        )
        if slot is None or slot.branch_id != branch_id or slot.service_id != service_id:
            # On dérive branch/service du créneau : accepter des valeurs venues
            # du client permettrait d'étiqueter un RDV d'une autre agence et
            # de fausser les statistiques périmétrées par branch/service.
            raise HTTPException(
                status.HTTP_404_NOT_FOUND,
                {"code": "SLOT_NOT_FOUND", "message": "Créneau introuvable"},
            )
        # Mise à jour CONDITIONNELLE : on ne fait pas confiance au `slot` lu
        # plus haut (une autre requête peut avoir réservé entre-temps). Le
        # WHERE + rowcount sérialise l'accès sur SQLite comme sur PostgreSQL,
        # sans verrou FOR UPDATE (qui n'existe pas sur SQLite).
        result = await self.db.execute(
            update(Slot)
            .where(
                Slot.id == slot_id,
                Slot.org_id == org_id,
                Slot.booked_count < Slot.capacity,
                Slot.is_active.is_(True),
            )
            .values(booked_count=Slot.booked_count + 1)
        )
        if result.rowcount != 1:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                {"code": "SLOT_FULL", "message": "Créneau complet"},
            )

        booking = Booking(
            id=str(uuid.uuid4()),
            org_id=org_id,
            branch_id=branch_id,
            service_id=service_id,
            slot_id=slot_id,
            date=slot.date,
            user_id=user_id,
            customer_name=data.customer_name,
            customer_phone=data.customer_phone,
            customer_email=data.customer_email,
            notes=data.notes,
            status=BookingStatus.PENDING,
        )
        self.db.add(booking)
        # On ne pose BOOKED qu'à saturation : avec une capacité > 1, un
        # créneau partiellement réservé doit rester disponible.
        # On pose BOOKED via une UPDATE conditionnelle, sans relire l'objet :
        # une relecture pourrait être périmée (cf. test de concurrence).
        await self.db.execute(
            update(Slot)
            .where(
                Slot.id == slot_id,
                Slot.org_id == org_id,
                Slot.booked_count >= Slot.capacity,
            )
            .values(status=SlotStatus.BOOKED)
        )
        await self.db.commit()
        await self.db.refresh(booking)
        return booking

    async def get_booking(
        self,
        org_id: str,
        booking_id: str,
        *,
        user_id: str | None = None,
        staff_bypass: bool = False,
        internal: bool = False,
        branch_id: str | None = None,
    ) -> Booking:
        """Lit un RDV, réservé à son propriétaire sauf accès staff explicite.

        On répond 404 dans les deux cas (ID inexistant OU RDV d'un autre
        client) : un 403 confirmerait l'existence du RDV et permettrait
        d'énumérer lesidentifiants des clients.
        """
        query = select(Booking).where(Booking.id == booking_id, Booking.org_id == org_id)
        if branch_id is not None:
            # Le périmètre branch est vérifié ici, pas seulement dans le router :
            # sinon un SUPERVISOR pourrait lire un RDV d'une autre agence de
            # sa propre organisation en changeant le branch_id de l'URL.
            query = query.where(Booking.branch_id == branch_id)
        booking = await self.db.scalar(query)
        if booking is None or (
            not (staff_bypass or internal)
            and (user_id is None or booking.user_id != user_id)
        ):
            raise HTTPException(
                status.HTTP_404_NOT_FOUND,
                {"code": "BOOKING_NOT_FOUND", "message": "Réservation introuvable"},
            )
        return booking

    async def list_bookings(
        self,
        org_id: str,
        branch_id: str | None = None,
        status_filter: str | None = None,
        date_filter: str | None = None,
        service_id: str | None = None,
    ) -> list[Booking]:
        conditions = [Booking.org_id == org_id]
        if branch_id:
            conditions.append(Booking.branch_id == branch_id)
        if status_filter:
            conditions.append(Booking.status == status_filter)
        if date_filter:
            conditions.append(Booking.created_at >= date_filter)
        if service_id:
            conditions.append(Booking.service_id == service_id)
        rows = await self.db.scalars(
            select(Booking).where(*conditions).order_by(Booking.created_at.desc())
        )
        return list(rows)

    async def list_my_bookings(self, org_id: str, user_id: str) -> list[Booking]:
        rows = await self.db.scalars(
            select(Booking).where(
                Booking.org_id == org_id,
                Booking.user_id == user_id,
            ).order_by(Booking.created_at.desc())
        )
        return list(rows)

    async def cancel_booking(
        self,
        org_id: str,
        booking_id: str,
        *,
        user_id: str | None = None,
        staff_bypass: bool = False,
        branch_id: str | None = None,
        internal: bool = False,
    ) -> Booking:
        # Fail-closed : un appelant qui omet user_id et staff_bypass n'obtient
        # pas un accès implicite. Les tâches internes passent `internal=True`
        # explicitement (jamais dérivé de l'absence de user_id).
        booking = await self.get_booking(
            org_id,
            booking_id,
            user_id=user_id,
            staff_bypass=staff_bypass,
            branch_id=branch_id,
            internal=internal,
        )
        if booking.status not in ACTIVE_BOOKING_STATUSES:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                {"code": "BOOKING_NOT_CANCELLABLE", "message": "Réservation déjà terminée"},
            )
        booking.status = BookingStatus.CANCELLED
        booking.updated_at = datetime.now(timezone.utc)
        await self._release_slot(booking.slot_id)
        await self.db.commit()
        await self.db.refresh(booking)
        return booking

    async def _transition(
        self, org_id: str, booking_id: str, new_status: BookingStatus,
        branch_id: str | None = None,
    ) -> Booking:
        booking = await self.get_booking(
            org_id, booking_id, internal=True, branch_id=branch_id
        )
        if booking.status not in ACTIVE_BOOKING_STATUSES:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                {"code": "BOOKING_NOT_CANCELLABLE", "message": "Réservation déjà terminée"},
            )
        booking.status = new_status
        booking.updated_at = datetime.now(timezone.utc)
        if new_status in (BookingStatus.COMPLETED, BookingStatus.ABSENT):
            await self._release_slot(booking.slot_id)
        await self.db.commit()
        await self.db.refresh(booking)
        return booking

    async def _release_slot(self, slot_id: str) -> None:
        slot = await self.db.scalar(select(Slot).where(Slot.id == slot_id))
        if slot is None:
            return
        if slot.booked_count > 0:
            slot.booked_count -= 1
        if slot.booked_count == 0:
            slot.status = SlotStatus.AVAILABLE
        # Pas de commit ici : cancel_booking et _transition commitent déjà.
        # Deux commits séparés pourraient laisser le booking annulé mais le
        # compteur du créneau inchangé si le second échoue.
