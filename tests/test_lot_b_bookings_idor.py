"""Lot B — isolation des réservations : un client ne voit que les siennes.

Ce que ces tests protègent :
1. `GET /bookings/{id}` et `POST /{id}/cancel` ne doivent jamais renvoyer le
   RDV d'un autre client — même avec un UUID connu (IDOR). On répond 404 dans
   les deux cas (introuvable OU pas le sien) pour ne pas révéler l'existence.
2. Le staff (superviseur et +) reste autorisé à lire/annuler les RDV de son
   organisation : ce sont les actions qu'il accomplit déjà (confirm, absent…).
"""
from __future__ import annotations

import uuid
from datetime import date

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app.models.slot import Booking, Slot, SlotStatus
from app.models.user import User, UserRole
from app.schemas.slot import BookingCreateRequest
from app.services.booking_service import BookingService


def _uid(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


async def _make_user(db, role: UserRole, org_id: str | None = None) -> User:
    user = User(
        id=_uid("user"),
        phone=f"+257{uuid.uuid4().int % 10**8:08d}",
        role=role,
        org_id=org_id,
        is_active=True,
    )
    db.add(user)
    await db.commit()
    await db.refresh(user)
    return user


async def _seed_slot_and_booking(db, *, owner: User, capacity: int = 1):
    """Organisation, agence, service, créneau et un booking appartenant à owner."""
    from tests.test_ticket_service import (
        _create_test_agency,
        _create_test_org,
        _create_test_service,
    )

    org = await _create_test_org(db)
    branch = await _create_test_agency(db, org.id)
    service = await _create_test_service(db, branch.id, org.id)
    slot = Slot(
        id=_uid("slot"), org_id=org.id, branch_id=branch.id, service_id=service.id,
        date=date(2026, 12, 21), start_time="09:00", end_time="09:30",
        capacity=capacity, booked_count=1, status=SlotStatus.BOOKED,
    )
    booking = Booking(
        id=_uid("bk"), org_id=org.id, branch_id=branch.id, service_id=service.id,
        slot_id=slot.id, date=date(2026, 12, 21), user_id=owner.id,
        customer_name="Client A", status="PENDING",
    )
    db.add_all([org, branch, service, slot, booking])
    await db.commit()
    await db.refresh(booking)
    return {"org": org, "branch": branch, "slot": slot, "booking": booking}


def _request() -> BookingCreateRequest:
    return BookingCreateRequest(customer_name="Client B")


# ── Garantie 1 : un client ne lit pas le RDV d'un autre ──────────────────────

@pytest.mark.asyncio
async def test_client_ne_peut_pas_lire_le_rdv_dun_autre_client(db_session):
    owner = await _make_user(db_session, UserRole.CLIENT)
    other = await _make_user(db_session, UserRole.CLIENT)
    ctx = await _seed_slot_and_booking(db_session, owner=owner)

    with pytest.raises(HTTPException) as exc:
        await BookingService(db_session).get_booking(ctx["org"].id, ctx["booking"].id, user_id=other.id)

    assert exc.value.status_code == 404
    assert exc.value.detail["code"] == "BOOKING_NOT_FOUND"


@pytest.mark.asyncio
async def test_rdv_inexistant_et_rdv_dautre_client_donnent_la_meme_reponse(db_session):
    """Anti-fuite : même code et même message, sinon on peut énumérer les IDs."""
    owner = await _make_user(db_session, UserRole.CLIENT)
    other = await _make_user(db_session, UserRole.CLIENT)
    ctx = await _seed_slot_and_booking(db_session, owner=owner)

    with pytest.raises(HTTPException) as a:
        await BookingService(db_session).get_booking(ctx["org"].id, _uid("absent"), user_id=other.id)
    with pytest.raises(HTTPException) as b:
        await BookingService(db_session).get_booking(ctx["org"].id, ctx["booking"].id, user_id=other.id)

    assert a.value.status_code == b.value.status_code == 404
    assert a.value.detail == b.value.detail


@pytest.mark.asyncio
async def test_proprietaire_peut_lire_son_rdv(db_session):
    owner = await _make_user(db_session, UserRole.CLIENT)
    ctx = await _seed_slot_and_booking(db_session, owner=owner)

    booking = await BookingService(db_session).get_booking(
        ctx["org"].id, ctx["booking"].id, user_id=owner.id
    )

    assert booking.id == ctx["booking"].id


# ── Garantie 2 : le staff garde l'accès ──────────────────────────────────────

@pytest.mark.asyncio
async def test_staff_peut_lire_un_rdv_de_sa_branche(db_session):
    owner = await _make_user(db_session, UserRole.CLIENT)
    ctx = await _seed_slot_and_booking(db_session, owner=owner)

    booking = await BookingService(db_session).get_booking(
        ctx["org"].id, ctx["booking"].id,
        staff_bypass=True, branch_id=ctx["branch"].id,
    )

    assert booking.id == ctx["booking"].id


@pytest.mark.asyncio
async def test_staff_ne_peut_pas_lire_un_rdv_dune_autre_branche(db_session):
    """F1 : le staff branch ne doit pas voir un RDV d'une autre agence de l'org."""
    owner = await _make_user(db_session, UserRole.CLIENT)
    ctx = await _seed_slot_and_booking(db_session, owner=owner)

    with pytest.raises(HTTPException) as exc:
        await BookingService(db_session).get_booking(
            ctx["org"].id, ctx["booking"].id,
            staff_bypass=True, branch_id=_uid("autre-branche"),
        )

    assert exc.value.status_code == 404
    assert exc.value.detail["code"] == "BOOKING_NOT_FOUND"


@pytest.mark.asyncio
async def test_reservation_refuse_un_service_id_etranger_au_creneau(db_session):
    """F2 : les valeurs branch/service doivent venir du créneau, pas du client."""
    owner = await _make_user(db_session, UserRole.CLIENT)
    ctx = await _seed_slot_and_booking(db_session, owner=owner)

    with pytest.raises(HTTPException) as exc:
        await BookingService(db_session).create_booking(
            ctx["org"].id, ctx["branch"].id, _uid("service-etranger"),
            ctx["slot"].id, owner.id, _request(),
        )

    assert exc.value.status_code == 404
    assert exc.value.detail["code"] == "SLOT_NOT_FOUND"


# ── Garantie 3 : annulation protégée ─────────────────────────────────────────

@pytest.mark.asyncio
async def test_client_ne_peut_pas_annuler_le_rdv_dun_autre(db_session):
    owner = await _make_user(db_session, UserRole.CLIENT)
    other = await _make_user(db_session, UserRole.CLIENT)
    ctx = await _seed_slot_and_booking(db_session, owner=owner)
    slot_before = ctx["slot"].booked_count

    with pytest.raises(HTTPException) as exc:
        await BookingService(db_session).cancel_booking(
            ctx["org"].id, ctx["booking"].id, user_id=other.id
        )

    assert exc.value.status_code == 404
    await db_session.refresh(ctx["slot"])
    assert ctx["slot"].booked_count == slot_before  # aucun effet de bord
