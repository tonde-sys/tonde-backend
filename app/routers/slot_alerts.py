"""Router des alertes de libération de créneaux (« Me prévenir »).

Monté à `prefix="/api/v1"` avec chemins complets. Accessible au visiteur
authentifié (chaque utilisateur ne gère que ses propres alertes — anti-IDOR).
"""
from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.deps import get_current_user
from app.models.user import User
from app.schemas.slot_alert import SlotAlertCreateRequest
from app.services.slot_alert_service import (
    list_user_alerts,
    subscribe_alert,
    unsubscribe_alert,
)

router = APIRouter()


async def _subscribe(
    db: AsyncSession,
    user: User,
    body: SlotAlertCreateRequest,
    org_id: str | None,
) -> dict:
    data, available_now = await subscribe_alert(
        db,
        user_id=user.id,
        service_id=body.service_id,
        target_date=body.target_date,
        org_id=org_id or body.org_id,
        branch_id=body.branch_id,
    )
    data["available_now"] = available_now
    return {
        "success": True,
        "data": data,
        "message": "Alerte enregistrée" if data["active"] else "Alerte inactive",
    }


@router.post("/slot-alerts", summary="S'abonner à une alerte de libération de créneau")
async def create_slot_alert(
    body: SlotAlertCreateRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    return await _subscribe(db, current_user, body, None)


@router.post(
    "/organizations/{org_id}/slot-alerts",
    include_in_schema=False,
)
async def create_org_slot_alert(
    org_id: str,
    body: SlotAlertCreateRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    return await _subscribe(db, current_user, body, org_id)


@router.get("/slot-alerts", summary="Mes alertes de créneaux")
async def list_slot_alerts(
    active_only: bool = Query(default=False),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    data = await list_user_alerts(db, user_id=current_user.id, active_only=active_only)
    return {"success": True, "data": data}


@router.get("/slot-alerts/mine", include_in_schema=False)
async def list_my_slot_alerts(
    active_only: bool = Query(default=False),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    return await list_slot_alerts(active_only=active_only, db=db, current_user=current_user)


@router.get("/organizations/{org_id}/slot-alerts", include_in_schema=False)
async def list_org_slot_alerts(
    org_id: str,
    active_only: bool = Query(default=False),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    data = await list_user_alerts(db, user_id=current_user.id, org_id=org_id, active_only=active_only)
    return {"success": True, "data": data}


@router.delete("/slot-alerts/{alert_id}", summary="Désactiver une alerte de créneau")
async def delete_slot_alert(
    alert_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    data = await unsubscribe_alert(db, user_id=current_user.id, alert_id=alert_id)
    return {"success": True, "data": data, "message": "Alerte désactivée"}


@router.delete("/organizations/{org_id}/slot-alerts/{alert_id}", include_in_schema=False)
async def delete_org_slot_alert(
    org_id: str,
    alert_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    data = await unsubscribe_alert(db, user_id=current_user.id, alert_id=alert_id)
    return {"success": True, "data": data, "message": "Alerte désactivée"}
