"""
Service Slots — Logique métier des créneaux (Lot B).

Création, génération, modification, suppression, disponibilité.
Pattern : Router → Service → Model. Isolation multi-tenant par org_id + branch_id.
"""
import logging
import uuid
from datetime import date, datetime, timedelta, timezone

from fastapi import HTTPException, status
from sqlalchemy import select, delete
from sqlalchemy.exc import IntegrityError

logger = logging.getLogger(__name__)
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.branch import Service
from app.models.slot import Slot, SlotStatus
from app.models.slot import Booking, BookingStatus
from app.schemas.slot import (
    MAX_RANGE_DAYS,
    SlotGenerateRequest,
    SlotGridGenerateRequest,
    SlotUpdateRequest,
)

# Garde-fous : une requête ne peut pas créer des milliers de créneaux et
# verrouiller la table (500/jour ≈ 8 h à 1 minute, 1000 sur toute la plage).
MAX_SLOTS_PER_REQUEST = 500
MAX_SLOTS_PER_RANGE = 1000


def _minutes(hhmm: str) -> int:
    """Convertit 'HH:MM' en minutes depuis minuit (format borné par Pydantic)."""
    hours, minutes = hhmm.split(":")
    return int(hours) * 60 + int(minutes)


def _hour_label(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _pairs(start_time: str, end_time: str, duration_minutes: int) -> list[tuple[str, str]]:
    """Découpe une plage horaire en créneaux consécutifs.

    On refuse une durée qui ne divise pas exactement la plage : tronquer
    créerait une grille silencieusement incomplète (le client croirait que
    09:00→10:00 avec 40 min couvre toute l'heure). Helper partagé par les
    générations mono-jour et multi-jours pour garantir les mêmes règles.
    """
    start, end = _minutes(start_time), _minutes(end_time)
    span = end - start
    if span <= 0 or span % duration_minutes != 0:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            {"code": "INVALID_SLOT_RANGE", "message": "Plage horaire ou durée invalide"},
        )
    count = span // duration_minutes
    if count > MAX_SLOTS_PER_REQUEST:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            {"code": "TOO_MANY_SLOTS", "message": "Trop de créneaux demandés"},
        )
    return [
        (_hour_label(start + i * duration_minutes),
         _hour_label(start + (i + 1) * duration_minutes))
        for i in range(count)
    ]


def _grid(data: SlotGenerateRequest) -> list[tuple[str, str]]:
    """Découpe la plage d'une génération mono-jour, en refusant le passé."""
    # Question 3 tranchée par le chef : on ne génère jamais de créneaux dans
    # le passé. Vérifié avant toute écriture pour ne rien persister partiellement.
    if data.date < date.today():
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            {"code": "PAST_DATE", "message": "Impossible de générer des créneaux dans le passé"},
        )
    return _pairs(data.start_time, data.end_time, data.duration_minutes)


def _validate_range(data: SlotGridGenerateRequest) -> tuple[list[date], list[tuple[str, str]]]:
    """Valide toute la plage AVANT la première écriture, puis retourne dates et créneaux."""
    if data.date_to < data.date_from:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            {"code": "INVALID_DATE_RANGE", "message": "date_to doit être >= date_from"},
        )
    if (data.date_to - data.date_from).days + 1 > MAX_RANGE_DAYS:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            {"code": "RANGE_TOO_LONG", "message": "Plage limitée à 31 jours"},
        )
    if data.date_from < date.today():
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            {"code": "PAST_DATE", "message": "Impossible de générer des créneaux dans le passé"},
        )
    pairs = _pairs(data.start_time, data.end_time, data.duration_minutes)
    span = (data.date_to - data.date_from).days
    dates = [
        data.date_from + timedelta(days=i)
        for i in range(span + 1)
        if data.weekdays is None or (data.date_from + timedelta(days=i)).weekday() in data.weekdays
    ]
    if len(pairs) * len(dates) > MAX_SLOTS_PER_RANGE:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            {"code": "TOO_MANY_SLOTS", "message": "Trop de créneaux demandés"},
        )
    return dates, pairs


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

    async def generate_slots_range(
        self, org_id: str, branch_id: str, service_id: str, data: SlotGridGenerateRequest
    ) -> list[Slot]:
        """Génère la grille sur une plage de dates, en UNE transaction.

        On réutilise les primitives `_pairs`/`_validate_range` plutôt que
        `generate_slots` en boucle : un commit par date perdrait l'atomicité
        (une panne au jour 3 laisserait une demi-grille) et ferait N+1 SELECT.
        """
        dates, pairs = _validate_range(data)  # tout est validé avant la 1re écriture

        # `assert_branch_access` ne porte que sur org/branch : sans ce contrôle,
        # un service_id libre permettrait de créer des créneaux rattachés au
        # service d'une autre agence ou d'une autre organisation.
        service = await self.db.scalar(
            select(Service.id).where(
                Service.id == service_id,
                Service.org_id == org_id,
                Service.branch_id == branch_id,
            )
        )
        if service is None:
            raise HTTPException(
                status.HTTP_404_NOT_FOUND,
                {"code": "SERVICE_NOT_FOUND", "message": "Service introuvable pour cette agence"},
            )

        existing = (await self.db.scalars(
            select(Slot).where(
                Slot.org_id == org_id, Slot.branch_id == branch_id,
                Slot.service_id == service_id, Slot.date.in_(dates),
            )
        )).all()
        known = {(s.date, s.start_time, s.end_time): s for s in existing}

        for target in dates:
            for start, end in pairs:
                key = (target, start, end)
                if key in known:
                    continue
                slot = Slot(
                    org_id=org_id, branch_id=branch_id, service_id=service_id,
                    date=target, start_time=start, end_time=end,
                    capacity=data.capacity, booked_count=0, status=SlotStatus.AVAILABLE,
                )
                self.db.add(slot)
                known[key] = slot

        try:
            await self.db.commit()
        except IntegrityError as exc:
            await self.db.rollback()
            # Seul un conflit concurrent sur uq_slots_grid est idempotent :
            # toute autre panne DB (disque plein, timeout, FK…) doit remonter,
            # jamais être maquillée en 201 avec une liste vide.
            if "uq_slots_grid" not in str(exc.orig):
                raise
            logger.warning(
                "Conflit concurrent sur uq_slots_grid (org=%s, branch=%s, service=%s) : relecture idempotente",
                org_id, branch_id, service_id,
            )
            existing = (await self.db.scalars(
                select(Slot).where(
                    Slot.org_id == org_id, Slot.branch_id == branch_id,
                    Slot.service_id == service_id, Slot.date.in_(dates),
                )
            )).all()
            return sorted(existing, key=lambda s: (s.date, s.start_time))
        except Exception:
            await self.db.rollback()
            raise

        for slot in known.values():
            await self.db.refresh(slot)
        return sorted(
            (known[(d, s, e)] for d in dates for s, e in pairs),
            key=lambda s: (s.date, s.start_time),
        )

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
