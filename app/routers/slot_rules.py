"""
Router SlotRules — CRUD des règles de génération de créneaux (Tâche 3, staff).

Monté à `prefix="/api/v1"` (chemins complets). Réservé au personnel de
l'institution avec module `slots` actif — jamais exposé aux visiteurs.
"""
from datetime import date

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.access import assert_branch_access, assert_module_access, forbidden
from app.core.database import get_db
from app.core.deps import get_current_user
from app.models.user import User, UserRole
from app.schemas.slot_rule import (
    SlotRuleCreateRequest,
    SlotRuleUpdateRequest,
    slot_rule_to_dict,
)
from app.services.slot_rule_service import SlotRuleService

router = APIRouter()


async def _staff_check(
    db: AsyncSession, user: User, org_id: str, branch_id: str, permission: str = "view"
):
    if user.role == UserRole.CLIENT:
        raise forbidden("Réservé au personnel de l'institution", code="STAFF_ONLY")
    branch = await assert_branch_access(db, user, org_id, branch_id)
    await assert_module_access(db, user, org_id, "slots", permission=permission)
    return branch


@router.get(
    "/organizations/{org_id}/branches/{branch_id}/slot-rules",
    summary="Lister les règles de génération de l'agence",
)
async def list_slot_rules(
    org_id: str,
    branch_id: str,
    rule_type: str | None = Query(default=None),
    start_date: date | None = Query(default=None),
    end_date: date | None = Query(default=None),
    include_inactive: bool = Query(default=True),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    await _staff_check(db, current_user, org_id, branch_id, "view")
    rows = await SlotRuleService(db).list_rules(
        org_id,
        branch_id,
        rule_type=rule_type,
        start_date=start_date,
        end_date=end_date,
        include_inactive=include_inactive,
    )
    return {"success": True, "data": [slot_rule_to_dict(r) for r in rows]}


@router.post(
    "/organizations/{org_id}/branches/{branch_id}/slot-rules",
    status_code=status.HTTP_201_CREATED,
    summary="Créer une règle (férié, fermeture, horaire spécial, absence)",
)
async def create_slot_rule(
    org_id: str,
    branch_id: str,
    body: SlotRuleCreateRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    await _staff_check(db, current_user, org_id, branch_id, "create")
    rule, closed_count = await SlotRuleService(db).create_rule(
        org_id, branch_id, body, actor_id=current_user.id
    )
    return {
        "success": True,
        "data": slot_rule_to_dict(rule),
        "closed_unbooked_slots": closed_count,
        "message": "Règle créée",
    }


@router.patch(
    "/organizations/{org_id}/branches/{branch_id}/slot-rules/{rule_id}",
    summary="Modifier ou (dés)activer une règle",
)
async def update_slot_rule(
    org_id: str,
    branch_id: str,
    rule_id: str,
    body: SlotRuleUpdateRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    await _staff_check(db, current_user, org_id, branch_id, "write")
    rule, closed_count = await SlotRuleService(db).update_rule(
        org_id, branch_id, rule_id, body, actor_id=current_user.id
    )
    return {
        "success": True,
        "data": slot_rule_to_dict(rule),
        "closed_unbooked_slots": closed_count,
        "message": "Règle mise à jour",
    }


@router.delete(
    "/organizations/{org_id}/branches/{branch_id}/slot-rules/{rule_id}",
    summary="Supprimer une règle",
)
async def delete_slot_rule(
    org_id: str,
    branch_id: str,
    rule_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    await _staff_check(db, current_user, org_id, branch_id, "write")
    outcome = await SlotRuleService(db).delete_rule(
        org_id, branch_id, rule_id, actor_id=current_user.id
    )
    return {"success": True, "data": outcome, "message": "Règle supprimée"}
