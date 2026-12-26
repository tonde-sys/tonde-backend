"""
Router Bookings — réservations Lot B (contrat HTTP unifié).

Monté à `prefix="/api/v1"` avec chemins complets.

Sert à la fois :
- le dashboard (`tonde-web`) : `/organizations/{org}/branches/{br}/bookings…` et
  `POST /organizations/{org}/branches/{br}/slots/{slot}/bookings` (sans
  `service_id` obligatoire en query — déduit du créneau — et réponse `Booking`
  complète sur toutes les transitions) ;
- le mobile visiteur : `/organizations/{org}/agencies/{ag}/services/{svc}/slots/{slot}/bookings`,
  `/organizations/{org}/bookings/mine`, `/organizations/{org}/bookings/{id}/cancel` ;
- la vue cross-institutions « Mes RDV » : `GET /bookings/mine` (toutes les orgs).

Sécurité : un client ne lit/annule que SES réservations (404 anti-IDOR sinon) ;
le staff est borné à sa branche et au module `rdv` (RBAC Tâche 6).
"""
from datetime import date, datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.access import assert_branch_access, assert_module_access, forbidden
from app.core.database import get_db
from app.core.deps import get_current_user
from app.models.branch import Branch, Service
from app.models.slot import Booking, BookingStatus, Slot
from app.models.user import User, UserRole
from app.schemas.slot import BookingCreateRequest, CancelBookingRequest, RescheduleBookingRequest
from app.services.booking_notifications import notify_booking_created_if_confirmed, notify_booking_user
from app.services.booking_service import BookingService
from app.services.rdv_serializers import branch_timezone_name, serialize_booking, serialize_bookings, slot_local_bounds
from app.services.slot_alert_service import safe_notify_slot_alerts

router = APIRouter()


async def _staff_rdv_check(
    db: AsyncSession, user: User, org_id: str, branch_id: str, permission: str = "view"
) -> Branch:
    if user.role == UserRole.CLIENT:
        raise forbidden("Réservé au personnel de l'institution", code="STAFF_ONLY")
    branch = await assert_branch_access(db, user, org_id, branch_id)
    await assert_module_access(db, user, org_id, "rdv", permission=permission)
    return branch


async def _create_on_slot(
    db: AsyncSession,
    user: User,
    org_id: str,
    branch_id: str,
    slot_id: str,
    body: BookingCreateRequest,
    *,
    service_id: str | None = None,
    idempotency_header: str | None = None,
    force_self_service: bool = False,
) -> dict:
    slot = await db.scalar(select(Slot).where(Slot.id == slot_id, Slot.org_id == org_id))
    if slot is None or slot.branch_id != branch_id or (
        service_id is not None and slot.service_id != service_id
    ):
        raise HTTPException(status.HTTP_404_NOT_FOUND, {"code": "SLOT_NOT_FOUND", "message": "Créneau introuvable"})

    is_self_service = (
        force_self_service
        or user.role == UserRole.CLIENT
        or body.origin == "self_service"
    )

    if is_self_service:
        branch = await db.get(Branch, branch_id)
        tz_name = branch_timezone_name(branch)
        start_at, _ = slot_local_bounds(slot, tz_name)
        if start_at <= datetime.now(timezone.utc):
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                {"code": "SLOT_IN_PAST", "message": "Ce créneau a déjà commencé ou est passé"},
            )
        service = await db.get(Service, slot.service_id)
        needs_validation = bool(service.booking_requires_confirmation) if service is not None else False
        target_user_id = user.id
        origin_value = "self_service"
        status_override: BookingStatus = BookingStatus.PENDING if needs_validation else BookingStatus.CONFIRMED
        skip_published = False
    else:
        await _staff_rdv_check(db, user, org_id, branch_id, "create")
        target_user_id = body.user_id  # None autorisé : RDV staff sans compte (Tâche 5)
        origin_value = "staff_created"
        status_override = BookingStatus.CONFIRMED
        skip_published = True

    booking = await BookingService(db).create_booking(
        org_id,
        branch_id,
        service_id or body.service_id or slot.service_id,
        slot_id,
        target_user_id,
        body,
        idempotency_key=idempotency_header,
        origin=origin_value,
        status_override=status_override,
        skip_published_check=skip_published,
        actor_role=user.role.value if user.role else None,
    )
    await notify_booking_created_if_confirmed(db, booking)
    return {
        "success": True,
        "data": await serialize_booking(db, booking),
        "message": "Réservation créée",
    }


async def _cancel(
    db: AsyncSession,
    user: User,
    org_id: str,
    booking_id: str,
    branch_id: str | None,
    body: CancelBookingRequest | None,
    request: Request,
) -> dict:
    reason = body.reason if body is not None else None
    is_staff = False
    if user.role != UserRole.CLIENT:
        target_branch = branch_id
        if target_branch is None:
            existing = await db.scalar(
                select(Booking.branch_id).where(Booking.id == booking_id, Booking.org_id == org_id)
            )
            if existing is None:
                raise HTTPException(status.HTTP_404_NOT_FOUND, {"code": "BOOKING_NOT_FOUND", "message": "Réservation introuvable"})
            target_branch = existing
        # Un staff qui n'est pas affecté ou n'a pas le droit d'écriture retombe
        # sur un simple annulateur propriétaire UNIQUEMENT s'il est aussi client
        # du RDV ? Non : le staff qui tente un cancel staff sans droit → 403.
        await _staff_rdv_check(db, user, org_id, target_branch, "write")
        is_staff = True

    booking = await BookingService(db).cancel_booking(
        org_id,
        booking_id,
        user_id=user.id,
        staff_bypass=is_staff,
        branch_id=branch_id,
        internal=False,
        reason=reason,
        cancelled_by=user.id,
        actor_role=user.role.value if user.role else None,
    )
    # Notification de confirmation d'annulation au client (hors transaction).
    await notify_booking_user(
        db,
        booking,
        title="Rendez-vous annulé",
        body=f"Votre rendez-vous du {booking.date.isoformat() if booking.date else ''} a bien été annulé.",
        event_type="booking_cancelled",
    )
    # Prévient les abonnés à une libération — sauf l'annulateur lui-même.
    await safe_notify_slot_alerts(db, [booking.slot_id], exclude_user_id=booking.user_id)
    return {"success": True, "data": await serialize_booking(db, booking), "message": "Réservation annulée"}


async def _staff_transition(
    db: AsyncSession,
    user: User,
    org_id: str,
    branch_id: str,
    booking_id: str,
    action: str,
) -> dict:
    await _staff_rdv_check(db, user, org_id, branch_id, "write")
    svc = BookingService(db)
    actor_role = user.role.value if user.role else None
    if action == "confirm":
        booking = await svc._transition(org_id, booking_id, BookingStatus.CONFIRMED, branch_id=branch_id, actor_id=user.id, actor_role=actor_role)
        await notify_booking_user(db, booking, title="Rendez-vous confirmé", body=f"Votre rendez-vous du {booking.date.isoformat()} est confirmé.", event_type="booking_confirmed")
    elif action == "mark-absent":
        booking = await svc._transition(org_id, booking_id, BookingStatus.ABSENT, branch_id=branch_id, actor_id=user.id, actor_role=actor_role)
        await safe_notify_slot_alerts(db, [booking.slot_id], exclude_user_id=booking.user_id)
    elif action == "complete":
        booking = await svc._transition(org_id, booking_id, BookingStatus.COMPLETED, branch_id=branch_id, actor_id=user.id, actor_role=actor_role)
        await safe_notify_slot_alerts(db, [booking.slot_id], exclude_user_id=booking.user_id)
    elif action == "remind":
        booking = await svc.remind_booking(org_id, booking_id, branch_id=branch_id, actor_id=user.id)
        await notify_booking_user(
            db, booking,
            title="Rappel de rendez-vous",
            body=f"Rappel de votre rendez-vous du {booking.date.isoformat()} à {booking.reference_code or ''}. Présentez-vous 10 minutes en avance.",
            event_type="booking_reminder",
        )
    else:  # pragma: no cover - action appelée en dur par les routes ci-dessous
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Action inconnue")
    return {"success": True, "data": await serialize_booking(db, booking)}


# ── Création (branche, guide §7 et mobile) ────────────────────────────────────

@router.post("/organizations/{org_id}/branches/{branch_id}/slots/{slot_id}/bookings", status_code=status.HTTP_201_CREATED, summary="Réserver un créneau")
async def create_booking(
    org_id: str,
    branch_id: str,
    slot_id: str,
    request: Request,
    body: BookingCreateRequest | None = None,
    service_id: str | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    return await _create_on_slot(
        db, current_user, org_id, branch_id, slot_id, body or BookingCreateRequest(),
        service_id=service_id, idempotency_header=request.headers.get("Idempotency-Key"),
    )


@router.post("/organizations/{org_id}/agencies/{agency_id}/services/{service_id}/slots/{slot_id}/bookings", status_code=status.HTTP_201_CREATED, include_in_schema=False)
async def create_booking_service_alias(
    org_id: str,
    agency_id: str,
    service_id: str,
    slot_id: str,
    request: Request,
    body: BookingCreateRequest | None = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    return await _create_on_slot(
        db, current_user, org_id, agency_id, slot_id, body or BookingCreateRequest(),
        service_id=service_id, idempotency_header=request.headers.get("Idempotency-Key"),
        force_self_service=True,
    )


@router.post("/organizations/{org_id}/branches/{branch_id}/services/{service_id}/slots/{slot_id}/bookings", status_code=status.HTTP_201_CREATED, include_in_schema=False)
async def create_booking_service_branch_alias(
    org_id: str,
    branch_id: str,
    service_id: str,
    slot_id: str,
    request: Request,
    body: BookingCreateRequest | None = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    return await _create_on_slot(
        db, current_user, org_id, branch_id, slot_id, body or BookingCreateRequest(),
        service_id=service_id, idempotency_header=request.headers.get("Idempotency-Key"),
    )


# ── Listing staff & visiteur (statiques `/mine` AVANT `/{booking_id}`) ──────────

async def _do_list_bookings(
    db: AsyncSession,
    user: User,
    org_id: str,
    branch_id: str,
    status_filter: str | None,
    date_filter: str | None,
    service_id: str | None,
    origin_filter: str | None = None,
) -> dict:
    await _staff_rdv_check(db, user, org_id, branch_id, "view")
    bookings = await BookingService(db).list_bookings(
        org_id, branch_id, status_filter, date_filter, service_id, origin_filter=origin_filter
    )
    return {"success": True, "data": await serialize_bookings(db, bookings)}


@router.get("/organizations/{org_id}/branches/{branch_id}/bookings", summary="Lister les réservations d'une agence")
async def list_bookings(
    org_id: str,
    branch_id: str,
    status_filter: str | None = Query(default=None, alias="status"),
    date_filter: str | None = Query(default=None, alias="date"),
    service_id: str | None = Query(default=None),
    origin_filter: str | None = Query(default=None, alias="origin"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    return await _do_list_bookings(db, current_user, org_id, branch_id, status_filter, date_filter, service_id, origin_filter)


@router.get("/organizations/{org_id}/agencies/{agency_id}/bookings", include_in_schema=False)
async def list_agency_bookings_alias(
    org_id: str,
    agency_id: str,
    status_filter: str | None = Query(default=None, alias="status"),
    date_filter: str | None = Query(default=None, alias="date"),
    service_id: str | None = Query(default=None),
    origin_filter: str | None = Query(default=None, alias="origin"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    return await _do_list_bookings(db, current_user, org_id, agency_id, status_filter, date_filter, service_id, origin_filter)


@router.get("/organizations/{org_id}/branches/{branch_id}/bookings/mine", summary="Mes réservations dans une agence")
async def branch_my_bookings(
    org_id: str,
    branch_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    bookings = await BookingService(db).list_my_bookings(org_id, current_user.id)
    return {"success": True, "data": await serialize_bookings(db, bookings)}


@router.get("/organizations/{org_id}/bookings/mine", summary="Mes réservations dans une organisation")
async def org_my_bookings(
    org_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    bookings = await BookingService(db).list_my_bookings(org_id, current_user.id)
    return {"success": True, "data": await serialize_bookings(db, bookings)}


@router.get("/bookings/mine", summary="Mes réservations toutes institutions (cross-org)")
async def cross_org_my_bookings(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    bookings = await BookingService(db).list_my_bookings(None, current_user.id)
    return {"success": True, "data": await serialize_bookings(db, bookings)}


@router.get("/organizations/{org_id}/branches/{branch_id}/bookings/{booking_id}", summary="Détail d'une réservation (branche)")
async def get_booking(
    org_id: str,
    branch_id: str,
    booking_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    service = BookingService(db)
    if current_user.role == UserRole.CLIENT:
        booking = await service.get_booking(org_id, booking_id, user_id=current_user.id, branch_id=branch_id)
    else:
        await _staff_rdv_check(db, current_user, org_id, branch_id, "view")
        booking = await service.get_booking(org_id, booking_id, staff_bypass=True, branch_id=branch_id)
    return {"success": True, "data": await serialize_booking(db, booking)}


@router.get("/organizations/{org_id}/bookings/{booking_id}", summary="Détail d'une réservation (organisation)")
async def get_booking_org_scope(
    org_id: str,
    booking_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    service = BookingService(db)
    if current_user.role == UserRole.CLIENT:
        booking = await service.get_booking(org_id, booking_id, user_id=current_user.id)
    else:
        booking = await service.get_booking(org_id, booking_id, internal=True)
        await _staff_rdv_check(db, current_user, org_id, booking.branch_id, "view")
    return {"success": True, "data": await serialize_booking(db, booking)}


# ── Annulation ────────────────────────────────────────────────────────────────

@router.post("/organizations/{org_id}/branches/{branch_id}/bookings/{booking_id}/cancel", summary="Annuler une réservation (branche)")
async def cancel_booking(
    org_id: str,
    branch_id: str,
    booking_id: str,
    request: Request,
    body: CancelBookingRequest | None = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    return await _cancel(db, current_user, org_id, booking_id, branch_id, body, request)


@router.post("/organizations/{org_id}/bookings/{booking_id}/cancel", summary="Annuler une réservation (org — mobile)")
async def cancel_booking_org_scope(
    org_id: str,
    booking_id: str,
    request: Request,
    body: CancelBookingRequest | None = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    return await _cancel(db, current_user, org_id, booking_id, None, body, request)


@router.post("/bookings/{booking_id}/cancel", include_in_schema=False)
async def cancel_booking_root(
    booking_id: str,
    request: Request,
    body: CancelBookingRequest | None = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    org_id = await db.scalar(select(Booking.org_id).where(Booking.id == booking_id))
    if org_id is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, {"code": "BOOKING_NOT_FOUND", "message": "Réservation introuvable"})
    return await _cancel(db, current_user, org_id, booking_id, None, body, request)


# ── Transitions staff (chemin complet → réponse `Booking` complète) ─────────────

@router.post("/organizations/{org_id}/branches/{branch_id}/bookings/{booking_id}/confirm", summary="Confirmer une réservation")
async def confirm_booking(
    org_id: str, branch_id: str, booking_id: str,
    db: AsyncSession = Depends(get_db), current_user: User = Depends(get_current_user),
) -> dict:
    return await _staff_transition(db, current_user, org_id, branch_id, booking_id, "confirm")


@router.post("/organizations/{org_id}/branches/{branch_id}/bookings/{booking_id}/mark-absent", summary="Marquer absent")
async def mark_absent(
    org_id: str, branch_id: str, booking_id: str,
    db: AsyncSession = Depends(get_db), current_user: User = Depends(get_current_user),
) -> dict:
    return await _staff_transition(db, current_user, org_id, branch_id, booking_id, "mark-absent")


@router.post("/organizations/{org_id}/branches/{branch_id}/bookings/{booking_id}/complete", summary="Marquer complété")
async def complete_booking(
    org_id: str, branch_id: str, booking_id: str,
    db: AsyncSession = Depends(get_db), current_user: User = Depends(get_current_user),
) -> dict:
    return await _staff_transition(db, current_user, org_id, branch_id, booking_id, "complete")


@router.post("/organizations/{org_id}/branches/{branch_id}/bookings/{booking_id}/remind", summary="Envoyer un rappel")
async def remind_booking(
    org_id: str, branch_id: str, booking_id: str,
    db: AsyncSession = Depends(get_db), current_user: User = Depends(get_current_user),
) -> dict:
    return await _staff_transition(db, current_user, org_id, branch_id, booking_id, "remind")


# ── Reprogrammation légère et conversion en ticket sur place (Lot 2) ───────────

async def _reschedule_or_convert_scope(
    db: AsyncSession,
    user: User,
    org_id: str,
    booking_id: str,
    branch_id: str | None,
) -> tuple[bool, str | None]:
    """Détermine (staff_bypass, branch_id) en respectant le périmètre staff/branche."""
    if branch_id is None:
        existing = await db.scalar(
            select(Booking.branch_id).where(Booking.id == booking_id, Booking.org_id == org_id)
        )
        if existing is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, {"code": "BOOKING_NOT_FOUND", "message": "Réservation introuvable"})
        branch_id = existing
    if user.role == UserRole.CLIENT:
        return False, branch_id
    # Staff : vérification branche + module `rdv` (403 sinon — pas de repli
    # propriétaire automatique qui masquerait un refus RBAC sur un autre RDV).
    try:
        await _staff_rdv_check(db, user, org_id, branch_id, "write")
        return True, branch_id
    except HTTPException as exc:
        if exc.status_code == 403:
            # Un staff qui agit sur SON propre RDV (booked en tant que client)
            # peut encore le reprogrammer en tant que propriétaire.
            own = await db.scalar(
                select(Booking.id).where(Booking.id == booking_id, Booking.user_id == user.id, Booking.org_id == org_id)
            )
            if own is not None:
                return False, branch_id
        raise


async def _do_reschedule(
    db: AsyncSession,
    user: User,
    org_id: str,
    booking_id: str,
    branch_id: str | None,
    body: RescheduleBookingRequest,
) -> dict:
    staff_bypass, scope_branch = await _reschedule_or_convert_scope(db, user, org_id, booking_id, branch_id)
    old_slot_id = await db.scalar(select(Booking.slot_id).where(Booking.id == booking_id))
    booking = await BookingService(db).reschedule_booking(
        org_id,
        booking_id,
        body.target_slot_id(),
        user_id=user.id,
        staff_bypass=staff_bypass,
        branch_id=scope_branch,
        reason=body.reason,
        actor_role=user.role.value if user.role else None,
    )
    await notify_booking_user(
        db, booking,
        title="Rendez-vous reprogrammé",
        body=f"Votre rendez-vous a été déplacé au {booking.date.isoformat()} à {booking.reference_code or ''}.",
        event_type="booking_rescheduled",
    )
    if old_slot_id and old_slot_id != booking.slot_id:
        await safe_notify_slot_alerts(db, [old_slot_id], exclude_user_id=booking.user_id)
    return {"success": True, "data": await serialize_booking(db, booking), "message": "Rendez-vous reprogrammé"}


@router.post("/organizations/{org_id}/branches/{branch_id}/bookings/{booking_id}/reschedule", summary="Reprogrammer un rendez-vous")
async def reschedule_booking(
    org_id: str,
    branch_id: str,
    booking_id: str,
    body: RescheduleBookingRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    return await _do_reschedule(db, current_user, org_id, booking_id, branch_id, body)


@router.post("/organizations/{org_id}/bookings/{booking_id}/reschedule", include_in_schema=False)
async def reschedule_booking_org_scope(
    org_id: str,
    booking_id: str,
    body: RescheduleBookingRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    return await _do_reschedule(db, current_user, org_id, booking_id, None, body)


@router.post("/bookings/{booking_id}/reschedule", include_in_schema=False)
async def reschedule_booking_root(
    booking_id: str,
    body: RescheduleBookingRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    org_id = await db.scalar(select(Booking.org_id).where(Booking.id == booking_id))
    if org_id is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, {"code": "BOOKING_NOT_FOUND", "message": "Réservation introuvable"})
    return await _do_reschedule(db, current_user, org_id, booking_id, None, body)


async def _do_convert_ticket(
    db: AsyncSession,
    user: User,
    org_id: str,
    booking_id: str,
    branch_id: str | None,
) -> dict:
    staff_bypass, scope_branch = await _reschedule_or_convert_scope(db, user, org_id, booking_id, branch_id)
    booking, ticket = await BookingService(db).convert_to_ticket(
        org_id,
        booking_id,
        user_id=user.id,
        staff_bypass=staff_bypass,
        branch_id=scope_branch,
        actor_role=user.role.value if user.role else None,
    )
    data = await serialize_booking(db, booking)
    data["ticket"] = ticket
    return {"success": True, "data": data, "message": "Rendez-vous transformé en ticket"}


@router.post("/organizations/{org_id}/branches/{branch_id}/bookings/{booking_id}/convert-ticket", summary="Transformer un RDV en ticket")
async def convert_booking_to_ticket(
    org_id: str,
    branch_id: str,
    booking_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    return await _do_convert_ticket(db, current_user, org_id, booking_id, branch_id)


@router.post("/organizations/{org_id}/bookings/{booking_id}/convert-ticket", include_in_schema=False)
async def convert_booking_to_ticket_org_scope(
    org_id: str,
    booking_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    return await _do_convert_ticket(db, current_user, org_id, booking_id, None)


@router.post("/bookings/{booking_id}/convert-ticket", include_in_schema=False)
async def convert_booking_to_ticket_root(
    booking_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    org_id = await db.scalar(select(Booking.org_id).where(Booking.id == booking_id))
    if org_id is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, {"code": "BOOKING_NOT_FOUND", "message": "Réservation introuvable"})
    return await _do_convert_ticket(db, current_user, org_id, booking_id, None)


# Alias `agencies` pour les actions staff (guide §7).
@router.post("/organizations/{org_id}/agencies/{agency_id}/bookings/{booking_id}/{action}", include_in_schema=False)
async def agency_booking_action_alias(
    org_id: str,
    agency_id: str,
    booking_id: str,
    action: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    if action == "cancel":
        return await _cancel(db, current_user, org_id, booking_id, agency_id, None, request)
    if action in ("confirm", "mark-absent", "complete", "remind"):
        return await _staff_transition(db, current_user, org_id, agency_id, booking_id, action)
    raise HTTPException(status.HTTP_404_NOT_FOUND, {"code": "UNKNOWN_ACTION", "message": "Action inconnue"})
