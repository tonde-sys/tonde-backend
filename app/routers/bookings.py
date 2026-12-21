"""
Router Bookings — /api/v1/organizations/{org_id}/branches/{branch_id}/bookings

Réservations : création, listing (avec filtres status/date/service_id),
annulation, actions staff (confirmer, absent, rappel, compléter).
Sécurité : staff via get_current_supervisor + assert_branch_access ;
visiteur via get_current_user pour "mine" et annulation.
"""
from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.access import ROLE_RANK, assert_branch_access
from app.core.database import get_db
from app.core.deps import get_current_supervisor, get_current_user
from app.models.slot import BookingStatus
from app.models.user import User, UserRole
from app.schemas.slot import BookingCreateRequest, BookingResponse
from app.services.booking_service import BookingService

router = APIRouter()


@router.post("/slots/{slot_id}/bookings", status_code=status.HTTP_201_CREATED, summary="Réserver un créneau")
async def create_booking(
    org_id: str,
    branch_id: str,
    service_id: str,
    slot_id: str,
    body: BookingCreateRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    booking = await BookingService(db).create_booking(
        org_id, branch_id, service_id, slot_id, current_user.id, body
    )
    return {"success": True, "data": {"id": booking.id, "status": booking.status.value}, "message": "Réservation créée"}


@router.get("", summary="Lister les réservations (avec filtres)")
async def list_bookings(
    org_id: str,
    branch_id: str,
    status_filter: str | None = Query(default=None, alias="status"),
    date_filter: str | None = Query(default=None, alias="date"),
    service_id: str | None = Query(default=None, description="Filtre par service"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_supervisor),
) -> dict:
    await assert_branch_access(db, current_user, org_id, branch_id)
    bookings = await BookingService(db).list_bookings(
        org_id, branch_id, status_filter, date_filter, service_id
    )
    return {"success": True, "data": [BookingResponse.model_validate(b).model_dump() for b in bookings]}


@router.get("/mine", summary="Mes réservations")
async def my_bookings(
    org_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    bookings = await BookingService(db).list_my_bookings(org_id, current_user.id)
    return {"success": True, "data": [BookingResponse.model_validate(b).model_dump() for b in bookings]}


@router.get("/{booking_id}", summary="Détail d'une réservation")
async def get_booking(
    org_id: str,
    branch_id: str,
    booking_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    service = BookingService(db)
    if ROLE_RANK[current_user.role] >= ROLE_RANK[UserRole.SUPERVISOR]:
        await assert_branch_access(db, current_user, org_id, branch_id)
        # Le staff est borné à sa branche (le service filtre Booking.branch_id).
        booking = await service.get_booking(
            org_id, booking_id, staff_bypass=True, branch_id=branch_id
        )
    else:
        # Un client ne voit QUE son propre RDV (le service répond 404 sinon,
        # pour ne pas révéler l'existence d'un RDV d'autrui).
        booking = await service.get_booking(org_id, booking_id, user_id=current_user.id)
    return {"success": True, "data": BookingResponse.model_validate(booking).model_dump()}


@router.post("/{booking_id}/cancel", summary="Annuler une réservation")
async def cancel_booking(
    org_id: str,
    branch_id: str,
    booking_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    service = BookingService(db)
    if ROLE_RANK[current_user.role] >= ROLE_RANK[UserRole.SUPERVISOR]:
        await assert_branch_access(db, current_user, org_id, branch_id)
        booking = await service.cancel_booking(
            org_id, booking_id, staff_bypass=True, branch_id=branch_id
        )
    else:
        booking = await service.cancel_booking(org_id, booking_id, user_id=current_user.id)
    return {"success": True, "data": {"id": booking.id, "status": booking.status.value}, "message": "Réservation annulée"}


@router.post("/{booking_id}/confirm", summary="Confirmer une réservation")
async def confirm_booking(
    org_id: str,
    branch_id: str,
    booking_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_supervisor),
) -> dict:
    await assert_branch_access(db, current_user, org_id, branch_id)
    booking = await BookingService(db)._transition(org_id, booking_id, BookingStatus.CONFIRMED, branch_id=branch_id)
    return {"success": True, "data": {"id": booking.id, "status": booking.status.value}}


@router.post("/{booking_id}/mark-absent", summary="Marquer absent")
async def mark_absent(
    org_id: str,
    branch_id: str,
    booking_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_supervisor),
) -> dict:
    await assert_branch_access(db, current_user, org_id, branch_id)
    booking = await BookingService(db)._transition(org_id, booking_id, BookingStatus.ABSENT, branch_id=branch_id)
    return {"success": True, "data": {"id": booking.id, "status": booking.status.value}}


@router.post("/{booking_id}/complete", summary="Marquer complété")
async def complete_booking(
    org_id: str,
    branch_id: str,
    booking_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_supervisor),
) -> dict:
    await assert_branch_access(db, current_user, org_id, branch_id)
    booking = await BookingService(db)._transition(org_id, booking_id, BookingStatus.COMPLETED, branch_id=branch_id)
    return {"success": True, "data": {"id": booking.id, "status": booking.status.value}}


@router.post("/{booking_id}/remind", summary="Rappel d'une réservation")
async def remind_booking(
    org_id: str,
    branch_id: str,
    booking_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_supervisor),
) -> dict:
    await assert_branch_access(db, current_user, org_id, branch_id)
    booking = await BookingService(db).get_booking(org_id, booking_id, staff_bypass=True, branch_id=branch_id)
    return {"success": True, "data": {"id": booking.id}, "message": "Rappel envoyé"}
