"""
Router Slots — /api/v1/organizations/{org_id}/branches/{branch_id}/slots

Créneaux : création, génération, modification, suppression, disponibilité.
Sécurité : get_current_supervisor + assert_branch_access (staff).
Aucune logique métier ici : tout délègue à SlotService.
"""
from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.access import assert_branch_access
from app.core.database import get_db
from app.core.deps import get_current_supervisor
from app.models.user import User
from app.schemas.slot import SlotGenerateRequest, SlotGridGenerateRequest, SlotUpdateRequest
from app.services.slot_service import SlotService

router = APIRouter()


@router.get("", summary="Lister les créneaux d'un service pour une date")
async def list_slots(
    org_id: str,
    branch_id: str,
    service_id: str,
    date_filter: date = Query(..., alias="date"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_supervisor),
) -> dict:
    await assert_branch_access(db, current_user, org_id, branch_id)
    slots = await SlotService(db).list_by_date(org_id, branch_id, service_id, date_filter)
    return {"success": True, "data": [s.__dict__ for s in slots]}


@router.post("", status_code=status.HTTP_201_CREATED, summary="Créer un créneau")
async def create_slot(
    org_id: str,
    branch_id: str,
    service_id: str,
    body: SlotGenerateRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_supervisor),
) -> dict:
    await assert_branch_access(db, current_user, org_id, branch_id)
    slot = await SlotService(db).create_slot(org_id, branch_id, service_id, body)
    return {"success": True, "data": {"id": slot.id, "date": slot.date, "start_time": slot.start_time, "end_time": slot.end_time}}


@router.post(
    "/generate",
    status_code=status.HTTP_201_CREATED,
    summary="Générer une grille de créneaux consécutifs pour une date",
)
async def generate_slot(
    org_id: str,
    branch_id: str,
    service_id: str,
    body: SlotGenerateRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_supervisor),
) -> dict:
    await assert_branch_access(db, current_user, org_id, branch_id)
    slots = await SlotService(db).generate_slots(org_id, branch_id, service_id, body)
    return {"success": True, "data": [{"id": s.id} for s in slots]}


@router.post(
    "/generate-range",
    status_code=status.HTTP_201_CREATED,
    summary="Générer une grille de créneaux sur une plage de dates / jours ouvrables",
)
async def generate_slot_range(
    org_id: str,
    branch_id: str,
    service_id: str,
    body: SlotGridGenerateRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_supervisor),
) -> dict:
    await assert_branch_access(db, current_user, org_id, branch_id)
    slots = await SlotService(db).generate_slots_range(org_id, branch_id, service_id, body)
    # `data` reste une liste (comme /generate pour le mobile), enrichie de
    # façon additive : un client qui ne lit que `id` fonctionne tel quel.
    return {
        "success": True,
        "data": [
            {
                "id": s.id,
                "date": s.date,
                "start_time": s.start_time,
                "end_time": s.end_time,
                "capacity": s.capacity,
            }
            for s in slots
        ],
    }


@router.patch("/{slot_id}", summary="Modifier un créneau")
async def update_slot(
    org_id: str,
    branch_id: str,
    slot_id: str,
    body: SlotUpdateRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_supervisor),
) -> dict:
    await assert_branch_access(db, current_user, org_id, branch_id)
    slot = await SlotService(db).update_slot(org_id, slot_id, body)
    return {"success": True, "data": {"id": slot.id, "start_time": slot.start_time, "end_time": slot.end_time, "capacity": slot.capacity}}


@router.delete("/{slot_id}", summary="Supprimer un créneau")
async def delete_slot(
    org_id: str,
    branch_id: str,
    slot_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_supervisor),
) -> dict:
    await assert_branch_access(db, current_user, org_id, branch_id)
    await SlotService(db).delete_slot(org_id, slot_id)
    return {"success": True, "message": "Créneau supprimé"}


@router.get("/{slot_id}/availability", summary="Disponibilité d'un créneau")
async def get_availability(
    org_id: str,
    branch_id: str,
    slot_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_supervisor),
) -> dict:
    await assert_branch_access(db, current_user, org_id, branch_id)
    data = await SlotService(db).get_availability(org_id, slot_id)
    return {"success": True, "data": data}
