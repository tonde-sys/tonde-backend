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

# Garde-fou : une requête ne peut pas créer des milliers de créneaux et
# verrouiller la table (500 ≈ 8 h à 1 minute, largement au-delà du besoin).
MAX_SLOTS_PER_REQUEST = 500


def _minutes(hhmm: str) -> int:
    """Convertit 'HH:MM' en minutes depuis minuit (format borné par Pydantic)."""
    hours, minutes = hhmm.split(":")
    return int(hours) * 60 + int(minutes)


def _hour_label(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _grid(data: SlotGenerateRequest) -> list[tuple[str, str]]:
    """Découpe la plage en créneaux consécutifs de `duration_minutes`.

    On refuse une durée qui ne divise pas exactement la plage : tronquer
    créerait une grille silencieusement incomplète (le client croirait que
    09:00→10:00 avec 40 min couvre toute l'heure).
    """
    # Question 3 tranchée par le chef : on ne génère jamais de créneaux dans
    # le passé. Vérifié avant toute écriture pour ne rien persister partiellement.
    if data.date < date.today():
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            {"code": "PAST_DATE", "message": "Impossible de générer des créneaux dans le passé"},
        )
    start, end = _minutes(data.start_time), _minutes(data.end_time)
    span = end - start
    if span <= 0 or span % data.duration_minutes != 0:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            {"code": "INVALID_SLOT_RANGE", "message": "Plage horaire ou durée invalide"},
        )
    count = span // data.duration_minutes
    if count > MAX_SLOTS_PER_REQUEST:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            {"code": "TOO_MANY_SLOTS", "message": "Trop de créneaux demandés"},
        )
    return [
        (_hour_label(start + i * data.duration_minutes),
         _hour_label(start + (i + 1) * data.duration_minutes))
        for i in range(count)
    ]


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
        """Crée la grille de créneaux pour une date, de façon idempotente.

        Tout est validé avant la première écriture, puis les créneaux manquants
        sont ajoutés dans UNE transaction : une panne ne laisse pas une grille
        à moitié générée.
        """
        pairs = _grid(data)  # lève INVALID_SLOT_RANGE avant toute écriture

        existing = (await self.db.scalars(
            select(Slot).where(
                Slot.org_id == org_id,
                Slot.branch_id == branch_id,
                Slot.service_id == service_id,
                Slot.date == data.date,
            )
        )).all()
        known = {(s.start_time, s.end_time): s for s in existing}

        # On ne recrée pas un créneau déjà présent : relancer la même demande
        # doit renvoyer les mêmes ID, pas des doublons.
        for start, end in pairs:
            if (start, end) in known:
                continue
            slot = Slot(
                org_id=org_id,
                branch_id=branch_id,
                service_id=service_id,
                date=data.date,
                start_time=start,
                end_time=end,
                capacity=data.capacity,
                booked_count=0,
                status=SlotStatus.AVAILABLE,
            )
            self.db.add(slot)
            known[(start, end)] = slot

        await self.db.commit()
        for slot in known.values():
            await self.db.refresh(slot)
        return [known[pair] for pair in pairs]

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
