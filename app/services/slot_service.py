"""
Service Slots — Logique métier des créneaux (Lot B).

Création, génération, modification, suppression, disponibilité.
Pattern : Router → Service → Model. Isolation multi-tenant par org_id + branch_id.
"""
import uuid
from datetime import date, datetime, timezone

from fastapi import HTTPException, status
from sqlalchemy import select, delete
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.slot import Slot, SlotStatus
from app.models.slot import Booking, BookingStatus
from app.schemas.slot import SlotGenerateRequest, SlotUpdateRequest


class SlotService:

    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def list_by_date(
        self, org_id: str, branch_id: str, service_id: str, target_date: date
    ) -> list[Slot]:
        rows = await self.db.scalars(
            select(Slot).where(
                Slot.org_id == org_id,
                Slot.branch_id == branch_id,
                Slot.service_id == service_id,
                Slot.date == target_date,
                Slot.is_active == True,
            ).order_by(Slot.start_time)
        )
        return list(rows)

    async def get_slot(self, org_id: str, slot_id: str) -> Slot:
        slot = await self.db.scalar(
            select(Slot).where(Slot.id == slot_id, Slot.org_id == org_id)
        )
        if slot is None:
            raise HTTPException(
                status.HTTP_404_NOT_FOUND,
                {"code": "SLOT_NOT_FOUND", "message": "Créneau introuvable"},
            )
        return slot

    async def create_slot(
        self, org_id: str, branch_id: str, service_id: str, data: SlotGenerateRequest
    ) -> Slot:
        slot = Slot(
            id=str(uuid.uuid4()),
            org_id=org_id,
            branch_id=branch_id,
            service_id=service_id,
            date=data.date,
            start_time=data.start_time,
            end_time=data.end_time,
            capacity=data.capacity,
            status=SlotStatus.AVAILABLE,
        )
        self.db.add(slot)
        await self.db.commit()
        await self.db.refresh(slot)
        return slot

    async def generate_slots(
        self, org_id: str, branch_id: str, service_id: str, data: SlotGenerateRequest
    ) -> list[Slot]:
        """Crée UN créneau et le renvoie dans une liste.

        Le request ne contient ni intervalle ni date de fin : cette route est
        un alias déprécié de create_slot, conservé pour le mobile qui parcourt
        `data` comme une collection. Une vraie génération de grille sera un
        lot séparé avec un nouveau schéma.
        """
        slot = await self.create_slot(org_id, branch_id, service_id, data)
        return [slot]

    async def update_slot(
        self, org_id: str, slot_id: str, data: SlotUpdateRequest
    ) -> Slot:
        slot = await self.get_slot(org_id, slot_id)
        changes = data.model_dump(exclude_unset=True)
        for field, value in changes.items():
            setattr(slot, field, value)
        await self.db.commit()
        await self.db.refresh(slot)
        return slot

    async def delete_slot(self, org_id: str, slot_id: str) -> None:
        slot = await self.get_slot(org_id, slot_id)
        # Annule les bookings actifs sur ce slot
        await self.db.execute(
            delete(Booking).where(Booking.slot_id == slot_id)
        )
        await self.db.delete(slot)
        await self.db.commit()

    async def get_availability(self, org_id: str, slot_id: str) -> dict:
        slot = await self.get_slot(org_id, slot_id)
        remaining = max(0, slot.capacity - slot.booked_count)
        return {
            "slot_id": slot.id,
            "date": slot.date,
            "start_time": slot.start_time,
            "end_time": slot.end_time,
            "status": slot.status.value if hasattr(slot.status, "value") else str(slot.status),
            "capacity": slot.capacity,
            "booked_count": slot.booked_count,
            "remaining": remaining,
            "is_available": remaining > 0 and slot.status == SlotStatus.AVAILABLE,
        }
