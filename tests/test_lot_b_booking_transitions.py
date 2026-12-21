"""Lot B — transitions terminales et atomicité de l'annulation.

Ce que ces tests protègent :
1. Annuler un RDV COMPLETED/CANCELLED répond 409 avec un CODE métier et ne
   libère pas le créneau une seconde fois.
2. `cancel_booking` fait UN seul commit : `_release_slot` ne doit pas en faire
   un autre, sinon le statut du booking et le compteur du créneau peuvent
   diverger si le second commit échoue.
"""
from __future__ import annotations

import uuid
from datetime import date, timedelta

import pytest
from fastapi import HTTPException
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.slot import Booking, BookingStatus, Slot, SlotStatus
from app.schemas.slot import BookingCreateRequest, SlotGenerateRequest
from app.services.booking_service import BookingService
from app.services.slot_service import SlotService
from tests.test_ticket_service import (
    _create_test_agency,
    _create_test_org,
    _create_test_service,
)


def _code_of(exc: HTTPException) -> str | None:
    detail = exc.detail
    return detail.get("code") if isinstance(detail, dict) else None


async def _make_booking(db) -> tuple:
    org = await _create_test_org(db)
    branch = await _create_test_agency(db, org.id)
    service = await _create_test_service(db, branch.id, org.id)
    slot = await SlotService(db).create_slot(
        org.id, branch.id, service.id,
        SlotGenerateRequest(
            date=date.today() + timedelta(days=1),
            start_time="09:00", end_time="09:30", capacity=1,
        ),
    )
    booking = await BookingService(db).create_booking(
        org.id, branch.id, service.id, slot.id, f"user-{uuid.uuid4().hex[:10]}",
        BookingCreateRequest(customer_name="Client Test"),
    )
    return org, slot, booking


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal", [BookingStatus.COMPLETED, BookingStatus.CANCELLED])
async def test_cancel_terminal_booking_is_refused(db_session, terminal):
    """Un statut terminal ne peut pas être annulé et ne libère pas le slot."""
    org, slot, booking = await _make_booking(db_session)
    booking.status = terminal
    await db_session.commit()

    with pytest.raises(HTTPException) as caught:
        await BookingService(db_session).cancel_booking(org.id, booking.id, internal=True)

    assert caught.value.status_code == 409
    assert _code_of(caught.value) == "BOOKING_NOT_CANCELLABLE"
    await db_session.refresh(slot)
    assert slot.booked_count == 1


@pytest.mark.asyncio
async def test_cancel_fait_un_seul_commit(db_session, db_engine):
    """Annuler = une seule transaction (booking + slot atomiques)."""
    org, slot, booking = await _make_booking(db_session)

    factory = async_sessionmaker(db_engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        commits = []

        @event.listens_for(session.sync_session, "after_commit")
        def _count(_session):
            commits.append(1)

        await BookingService(session).cancel_booking(org.id, booking.id, internal=True)

    assert len(commits) == 1, f"attendu 1 commit, observé {len(commits)}"


@pytest.mark.asyncio
async def test_double_cancel_ne_libere_pas_deux_fois(db_session):
    """Le 2ᵉ cancel est refusé et ne rend pas le compteur négatif."""
    org, slot, booking = await _make_booking(db_session)
    svc = BookingService(db_session)

    await svc.cancel_booking(org.id, booking.id, internal=True)
    with pytest.raises(HTTPException):
        await svc.cancel_booking(org.id, booking.id, internal=True)

    await db_session.refresh(slot)
    assert slot.booked_count == 0
    assert slot.status == SlotStatus.AVAILABLE
