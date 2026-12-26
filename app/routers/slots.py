"""
Router Slots — créneaux Lot B (contrat HTTP unifié).

Monté à `prefix="/api/v1"` avec chemins complets (aucune route à chemin `""`,
donc aucune collision avec `/organizations/{org_id}/branches/{branch_id}`).

Familles d'URLs servies :
- staff branche : `/organizations/{org}/branches/{br}/slots[/generate|/availability|/{id}]`
- alias historique non déprécié : `/organizations/{org}/branches/{br}/generate`
- visiteur (créneaux publiés) :
    `GET /organizations/{org}/branches/{br}/slots` (rôle client)
    `GET /organizations/{org}/agencies/{ag}/services/{svc}/slots?date=`
    `GET /organizations/{org}/branches/{br}/services/{svc}/slots?date=`
    `.../slots/available-dates?month=YYYY-MM` (B-06, jamais null)
- alias `agencies` pour le guide Lot B §7.
"""
from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.access import assert_branch_access, assert_module_access, forbidden
from app.core.database import get_db
from app.core.deps import get_current_user
from app.models.branch import Branch
from app.models.slot import Slot, SlotStatus
from app.models.user import User, UserRole
from app.schemas.slot import (
    SlotGenerateRequest,
    SlotGridGenerateRequest,
    SlotUpdateRequest,
)
from app.services.rdv_serializers import branch_timezone_name, serialize_slots, slot_to_dict
from app.services.slot_alert_service import safe_notify_slot_alerts
from app.services.slot_explorer import explore_slots
from app.services.slot_service import SlotService

router = APIRouter()


def _is_publicly_visible(s: Slot) -> bool:
    value = s.status.value if isinstance(s.status, SlotStatus) else str(s.status)
    return bool(s.is_active and s.published and value not in ("closed", "occupied"))


async def _staff_check(
    db: AsyncSession, user: User, org_id: str, branch_id: str, permission: str = "view"
) -> Branch:
    if user.role == UserRole.CLIENT:
        raise forbidden("Réservé au personnel de l'institution", code="STAFF_ONLY")
    branch = await assert_branch_access(db, user, org_id, branch_id)
    await assert_module_access(db, user, org_id, "slots", permission=permission)
    return branch


async def _do_list_slots(
    db: AsyncSession,
    user: User,
    org_id: str,
    branch_id: str,
    service_id: str | None,
    target_date: date | None,
    status_filter: str | None,
    start_date: date | None,
    end_date: date | None,
    published: bool | None,
) -> dict:
    svc = SlotService(db)
    if user.role == UserRole.CLIENT:
        if start_date or end_date:
            rows = await svc.list_by_date(
                org_id, branch_id, service_id, target_date or date.today(),
                include_unpublished=False, start_date=start_date, end_date=end_date,
            )
            rows = [s for s in rows if _is_publicly_visible(s)]
            return {"success": True, "data": await serialize_slots(db, rows)}
        data = await svc.list_for_visitor(org_id, branch_id, service_id, target_date)
        return {"success": True, "data": data}

    await _staff_check(db, user, org_id, branch_id, "view")
    rows = await svc.list_by_date(
        org_id,
        branch_id,
        service_id,
        target_date or date.today(),
        include_unpublished=True,
        status_filter=status_filter,
        start_date=start_date,
        end_date=end_date,
    )
    if published is not None:
        rows = [s for s in rows if s.published is published]
    return {"success": True, "data": await serialize_slots(db, rows)}


async def _do_create_slot(
    db: AsyncSession,
    user: User,
    org_id: str,
    branch_id: str,
    service_id: str | None,
    body: SlotGenerateRequest,
) -> dict:
    branch = await _staff_check(db, user, org_id, branch_id, "create")
    resolved_service = service_id or body.service_id
    if not resolved_service:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            {"code": "SERVICE_REQUIRED", "message": "service_id est requis"},
        )
    slot = await SlotService(db).create_slot(
        org_id, branch_id, resolved_service, body, actor_id=user.id
    )
    await safe_notify_slot_alerts(db, [slot.id])
    return {
        "success": True,
        "data": slot_to_dict(slot, timezone_name=branch_timezone_name(branch)),
        "message": "Créneau créé",
    }


async def _do_generate_slots(
    db: AsyncSession,
    user: User,
    org_id: str,
    branch_id: str,
    service_id: str | None,
    body: SlotGenerateRequest,
) -> dict:
    await _staff_check(db, user, org_id, branch_id, "create")
    resolved_service = service_id or body.service_id
    slots = await SlotService(db).generate_slots(
        org_id, branch_id, resolved_service, body, actor_id=user.id
    )
    await safe_notify_slot_alerts(db, [s.id for s in slots])
    return {
        "success": True,
        "data": await serialize_slots(db, slots),
        "message": f"{len(slots)} créneaux générés",
    }


async def _do_generate_slots_range(
    db: AsyncSession,
    user: User,
    org_id: str,
    branch_id: str,
    service_id: str | None,
    body: SlotGridGenerateRequest,
) -> dict:
    await _staff_check(db, user, org_id, branch_id, "create")
    resolved_service = service_id or body.service_id
    if not resolved_service:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            {"code": "SERVICE_REQUIRED", "message": "service_id est requis"},
        )
    slots = await SlotService(db).generate_slots_range(
        org_id, branch_id, resolved_service, body, actor_id=user.id
    )
    await safe_notify_slot_alerts(db, [s.id for s in slots])
    # `data` reste une liste (comme /generate), enrichie de façon additive :
    # un client qui ne lit que `id` fonctionne tel quel.
    return {
        "success": True,
        "data": [
            {
                "id": s.id,
                "date": s.date.isoformat(),
                "start_time": s.start_time,
                "end_time": s.end_time,
                "capacity": s.capacity,
            }
            for s in slots
        ],
        "message": f"{len(slots)} créneaux générés",
    }


async def _do_update_slot(
    db: AsyncSession,
    user: User,
    org_id: str,
    branch_id: str,
    slot_id: str,
    body: SlotUpdateRequest,
) -> dict:
    await _staff_check(db, user, org_id, branch_id, "write")
    slot = await SlotService(db).update_slot(
        org_id, slot_id, body, branch_id=branch_id, actor_id=user.id
    )
    await safe_notify_slot_alerts(db, [slot.id])
    return {"success": True, "data": (await serialize_slots(db, [slot]))[0], "message": "Créneau mis à jour"}


async def _do_explore_slots(
    db: AsyncSession,
    *,
    q: str | None,
    sector: str | None,
    window: str,
    org_ids: str | None,
    only_published: bool,
    limit: int,
    offset: int,
    org_id: str | None = None,
) -> dict:
    ids = [part.strip() for part in (org_ids or "").split(",") if part.strip()]
    if org_id and org_id not in ids:
        ids.append(org_id)
    data = await explore_slots(
        db,
        q=q,
        sector=sector,
        window=window,
        org_ids=ids or None,
        only_published=only_published,
        limit=limit,
        offset=offset,
    )
    return {"success": True, "data": data}


@router.get("/slots/explorer", summary="Explorateur groupé de créneaux publiés (B1)")
async def slots_explorer(
    q: str | None = Query(default=None),
    sector: str | None = Query(default=None),
    window: str = Query(default="all"),
    org_ids: str | None = Query(default=None),
    only_published: bool = Query(default=False),
    limit: int = Query(default=100, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    return await _do_explore_slots(db, q=q, sector=sector, window=window, org_ids=org_ids,
                                  only_published=only_published, limit=limit, offset=offset)


@router.get("/organizations/{org_id}/slots/explorer", include_in_schema=False)
async def org_slots_explorer(
    org_id: str,
    q: str | None = Query(default=None),
    sector: str | None = Query(default=None),
    window: str = Query(default="all"),
    only_published: bool = Query(default=False),
    limit: int = Query(default=100, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    return await _do_explore_slots(db, q=q, sector=sector, window=window, org_ids=None,
                                  only_published=only_published, limit=limit, offset=offset, org_id=org_id)


async def _do_delete_slot(
    db: AsyncSession,
    user: User,
    org_id: str,
    branch_id: str,
    slot_id: str,
) -> dict:
    await _staff_check(db, user, org_id, branch_id, "write")
    outcome = await SlotService(db).delete_slot(
        org_id, slot_id, branch_id=branch_id, actor_id=user.id
    )
    return {
        "success": True,
        "data": outcome,
        "message": "Créneau fermé (historique conservé)" if outcome["soft_closed"] else "Créneau supprimé",
    }


# ── Staff : créneaux d'une branche (chemins statiques AVANT `/{slot_id}`) ────────

@router.get("/organizations/{org_id}/branches/{branch_id}/slots", summary="Lister les créneaux d'une agence")
async def list_slots(
    org_id: str,
    branch_id: str,
    service_id: str | None = Query(default=None),
    date_filter: date | None = Query(default=None, alias="date"),
    status_filter: str | None = Query(default=None, alias="status"),
    start_date: date | None = Query(default=None),
    end_date: date | None = Query(default=None),
    published: bool | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    return await _do_list_slots(
        db, current_user, org_id, branch_id, service_id, date_filter,
        status_filter, start_date, end_date, published,
    )


@router.get("/organizations/{org_id}/branches/{branch_id}/slots/availability", summary="Disponibilité des créneaux d'une agence")
async def list_branch_availability(
    org_id: str,
    branch_id: str,
    service_id: str | None = Query(default=None),
    date_filter: date | None = Query(default=None, alias="date"),
    start_date: date | None = Query(default=None),
    end_date: date | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    await _staff_check(db, current_user, org_id, branch_id, "view")
    rows = await SlotService(db).list_availability_rows(
        org_id, branch_id, service_id, date_filter, start_date=start_date, end_date=end_date
    )
    return {"success": True, "data": rows}


@router.get("/organizations/{org_id}/branches/{branch_id}/slots/available-dates", summary="Jours ouverts d'une agence")
async def branch_available_dates(
    org_id: str,
    branch_id: str,
    service_id: str | None = Query(default=None),
    month: str | None = Query(default=None),
    start_date: date | None = Query(default=None),
    end_date: date | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    data = await SlotService(db).available_dates(
        org_id, branch_id, service_id, month=month, start_date=start_date, end_date=end_date
    )
    return {"success": True, "data": data}


@router.post("/organizations/{org_id}/branches/{branch_id}/slots", status_code=status.HTTP_201_CREATED, summary="Créer un créneau")
async def create_slot(
    org_id: str,
    branch_id: str,
    body: SlotGenerateRequest,
    service_id: str | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    return await _do_create_slot(db, current_user, org_id, branch_id, service_id, body)


@router.post("/organizations/{org_id}/branches/{branch_id}/slots/generate", status_code=status.HTTP_201_CREATED, summary="Générer une grille de créneaux")
async def generate_slots_route(
    org_id: str,
    branch_id: str,
    body: SlotGenerateRequest,
    service_id: str | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    return await _do_generate_slots(db, current_user, org_id, branch_id, service_id, body)


# Alias historique exigé par `test_route_generate_nest_plus_depreciee` :
# même chemin que le legacy `/branches/{branch_id}/generate`, non déprécié.
@router.post(
    "/organizations/{org_id}/branches/{branch_id}/generate",
    status_code=status.HTTP_201_CREATED,
    include_in_schema=False,
)
async def generate_slots_legacy_alias(
    org_id: str,
    branch_id: str,
    body: SlotGenerateRequest,
    service_id: str | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    return await _do_generate_slots(db, current_user, org_id, branch_id, service_id, body)


@router.post(
    "/organizations/{org_id}/branches/{branch_id}/generate-range",
    status_code=status.HTTP_201_CREATED,
    summary="Générer une grille de créneaux sur une plage de dates / jours ouvrables",
)
async def generate_slot_range(
    org_id: str,
    branch_id: str,
    body: SlotGridGenerateRequest,
    service_id: str | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    return await _do_generate_slots_range(db, current_user, org_id, branch_id, service_id, body)


@router.post(
    "/organizations/{org_id}/branches/{branch_id}/slots/generate-range",
    status_code=status.HTTP_201_CREATED,
    include_in_schema=False,
)
async def generate_slot_range_under_slots(
    org_id: str,
    branch_id: str,
    body: SlotGridGenerateRequest,
    service_id: str | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    return await _do_generate_slots_range(db, current_user, org_id, branch_id, service_id, body)


@router.get("/organizations/{org_id}/branches/{branch_id}/slots/{slot_id}", summary="Détail d'un créneau")
async def get_slot(
    org_id: str,
    branch_id: str,
    slot_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    slot = await SlotService(db).get_slot(org_id, slot_id, branch_id=branch_id)
    if current_user.role == UserRole.CLIENT:
        if not _is_publicly_visible(slot):
            raise HTTPException(status.HTTP_404_NOT_FOUND, {"code": "SLOT_NOT_FOUND", "message": "Créneau introuvable"})
    else:
        branch = await _staff_check(db, current_user, org_id, branch_id, "view")
        return {"success": True, "data": slot_to_dict(slot, timezone_name=branch_timezone_name(branch))}
    branch = await db.get(Branch, branch_id)
    return {"success": True, "data": slot_to_dict(slot, timezone_name=branch_timezone_name(branch))}


@router.patch("/organizations/{org_id}/branches/{branch_id}/slots/{slot_id}", summary="Modifier un créneau")
async def update_slot(
    org_id: str,
    branch_id: str,
    slot_id: str,
    body: SlotUpdateRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    return await _do_update_slot(db, current_user, org_id, branch_id, slot_id, body)


@router.delete("/organizations/{org_id}/branches/{branch_id}/slots/{slot_id}", summary="Supprimer ou fermer un créneau")
async def delete_slot(
    org_id: str,
    branch_id: str,
    slot_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    return await _do_delete_slot(db, current_user, org_id, branch_id, slot_id)


@router.get("/organizations/{org_id}/branches/{branch_id}/slots/{slot_id}/availability", summary="Disponibilité d'un créneau")
async def get_slot_availability(
    org_id: str,
    branch_id: str,
    slot_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    slot = await SlotService(db).get_slot(org_id, slot_id, branch_id=branch_id)
    if current_user.role == UserRole.CLIENT:
        if not _is_publicly_visible(slot):
            raise HTTPException(status.HTTP_404_NOT_FOUND, {"code": "SLOT_NOT_FOUND", "message": "Créneau introuvable"})
    else:
        await _staff_check(db, current_user, org_id, branch_id, "view")
    data = await SlotService(db).get_availability(org_id, slot_id, branch_id=branch_id)
    return {"success": True, "data": data}


# ── Visiteur : listing par service (patch 0012 / guide §7) ────────────────────

@router.get("/organizations/{org_id}/agencies/{agency_id}/services/{service_id}/slots", summary="Créneaux publiés d'un service (visiteur)")
async def list_service_slots_visitor(
    org_id: str,
    agency_id: str,
    service_id: str,
    date_filter: date | None = Query(default=None, alias="date"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    data = await SlotService(db).list_for_visitor(org_id, agency_id, service_id, date_filter)
    return {"success": True, "data": data}


@router.get("/organizations/{org_id}/branches/{branch_id}/services/{service_id}/slots", include_in_schema=False)
async def list_service_slots_visitor_branch_alias(
    org_id: str,
    branch_id: str,
    service_id: str,
    date_filter: date | None = Query(default=None, alias="date"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    return await list_service_slots_visitor(org_id, branch_id, service_id, date_filter, db, current_user)


@router.get("/organizations/{org_id}/agencies/{agency_id}/services/{service_id}/slots/available-dates", include_in_schema=False)
async def service_available_dates(
    org_id: str,
    agency_id: str,
    service_id: str,
    month: str | None = Query(default=None),
    start_date: date | None = Query(default=None),
    end_date: date | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    data = await SlotService(db).available_dates(
        org_id, agency_id, service_id, month=month, start_date=start_date, end_date=end_date
    )
    return {"success": True, "data": data}


@router.get("/organizations/{org_id}/branches/{branch_id}/services/{service_id}/slots/available-dates", include_in_schema=False)
async def service_available_dates_branch_alias(
    org_id: str,
    branch_id: str,
    service_id: str,
    month: str | None = Query(default=None),
    start_date: date | None = Query(default=None),
    end_date: date | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    return await service_available_dates(org_id, branch_id, service_id, month, start_date, end_date, db, current_user)


@router.get("/organizations/{org_id}/agencies/{agency_id}/services/{service_id}/available-dates", include_in_schema=False)
async def service_available_dates_short_alias(
    org_id: str,
    agency_id: str,
    service_id: str,
    month: str | None = Query(default=None),
    start_date: date | None = Query(default=None),
    end_date: date | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    return await service_available_dates(org_id, agency_id, service_id, month, start_date, end_date, db, current_user)


# ── Alias staff `/agencies/...` (guide Lot B §7) ───────────────────────────────

@router.get("/organizations/{org_id}/agencies/{agency_id}/slots", include_in_schema=False)
async def list_agency_slots_alias(
    org_id: str,
    agency_id: str,
    service_id: str | None = Query(default=None),
    date_filter: date | None = Query(default=None, alias="date"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    return await _do_list_slots(db, current_user, org_id, agency_id, service_id, date_filter, None, None, None, None)


@router.post("/organizations/{org_id}/agencies/{agency_id}/services/{service_id}/slots", status_code=status.HTTP_201_CREATED, include_in_schema=False)
async def create_service_slot_alias(
    org_id: str,
    agency_id: str,
    service_id: str,
    body: SlotGenerateRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    return await _do_create_slot(db, current_user, org_id, agency_id, service_id, body)


@router.post("/organizations/{org_id}/agencies/{agency_id}/services/{service_id}/slots/generate", status_code=status.HTTP_201_CREATED, include_in_schema=False)
async def generate_service_slots_alias(
    org_id: str,
    agency_id: str,
    service_id: str,
    body: SlotGenerateRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    return await _do_generate_slots(db, current_user, org_id, agency_id, service_id, body)


@router.post("/organizations/{org_id}/agencies/{agency_id}/services/{service_id}/slots/generate-range", status_code=status.HTTP_201_CREATED, include_in_schema=False)
async def generate_service_slots_range_alias(
    org_id: str,
    agency_id: str,
    service_id: str,
    body: SlotGridGenerateRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    return await _do_generate_slots_range(db, current_user, org_id, agency_id, service_id, body)


@router.patch("/organizations/{org_id}/agencies/{agency_id}/slots/{slot_id}", include_in_schema=False)
async def update_agency_slot_alias(
    org_id: str,
    agency_id: str,
    slot_id: str,
    body: SlotUpdateRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    return await _do_update_slot(db, current_user, org_id, agency_id, slot_id, body)


@router.delete("/organizations/{org_id}/agencies/{agency_id}/slots/{slot_id}", include_in_schema=False)
async def delete_agency_slot_alias(
    org_id: str,
    agency_id: str,
    slot_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    return await _do_delete_slot(db, current_user, org_id, agency_id, slot_id)


@router.get("/organizations/{org_id}/agencies/{agency_id}/slots/{slot_id}/availability", include_in_schema=False)
async def get_agency_slot_availability_alias(
    org_id: str,
    agency_id: str,
    slot_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    return await get_slot_availability(org_id, agency_id, slot_id, db, current_user)
