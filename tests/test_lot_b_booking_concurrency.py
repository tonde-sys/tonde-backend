"""Lot B — un créneau de capacité 1 ne peut être réservé qu'une fois.

Le danger n'est pas l'ordonnancement asyncio mais la lecture périmée de l'objet
`Slot` : deux sessions peuvent toutes deux lire `booked_count=0`, puis chacune
incrémenter et committer. Le test simule cette lecture périmée de façon
STRUCTURELLE (monkeypatch), sans `asyncio.sleep` ni dépendance au timing.

Le correctif attendu ne doit pas faire confiance à la lecture initiale : mise à
jour conditionnelle `UPDATE ... WHERE booked_count < capacity` (vérification du
rowcount) — ce qui fonctionne sur SQLite comme sur PostgreSQL.
"""
from __future__ import annotations

import uuid
from datetime import date, timedelta
from unittest.mock import patch

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.slot import Booking, Slot, SlotStatus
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


def _request() -> BookingCreateRequest:
    return BookingCreateRequest(customer_name="Client Test")


async def _make_slot(db, capacity: int = 1) -> tuple:
    org = await _create_test_org(db)
    branch = await _create_test_agency(db, org.id)
    service = await _create_test_service(db, branch.id, org.id)
    slot = await SlotService(db).create_slot(
        org.id, branch.id, service.id,
        SlotGenerateRequest(
            date=date.today() + timedelta(days=1),
            start_time="09:00", end_time="09:30", capacity=capacity,
        ),
    )
    return org, branch, service, slot


async def _uid_user() -> str:
    return f"user-{uuid.uuid4().hex[:12]}"


@pytest.mark.asyncio
async def test_two_stale_reads_produce_exactly_one_booking(db_session, db_engine):
    """Deux lectures identiques du slot ne donnent qu'UNE réservation."""
    org, branch, service, slot = await _make_slot(db_session, capacity=1)
    user_id = await _uid_user()

    factory = async_sessionmaker(db_engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session_a, factory() as session_b:
        # Les deux sessions lisent le même état avant toute écriture : c'est
        # l'interleave déterministe, obtenu sans timer.
        stale = await session_b.get(Slot, slot.id)
        assert stale.booked_count == 0

        original_scalar = session_a.scalar

        async def stale_scalar(statement, *args, **kwargs):
            value = await original_scalar(statement, *args, **kwargs)
            if "FROM slots" in str(statement):
                return stale  # on force le service à voir l'état périmé
            return value

        svc = BookingService(session_a)
        with patch.object(session_a, "scalar", side_effect=stale_scalar):
            first = await svc.create_booking(
                org.id, branch.id, service.id, slot.id, user_id, _request()
            )

        second_error = None
        try:
            with patch.object(session_a, "scalar", side_effect=stale_scalar):
                await svc.create_booking(
                    org.id, branch.id, service.id, slot.id, user_id, _request()
                )
        except HTTPException as exc:
            second_error = exc

    assert first.status.value == "pending"
    assert second_error is not None, "le 2ᵉ appel doit refuser, pas créer un doublon"
    assert second_error.status_code == 409
    assert _code_of(second_error) == "SLOT_FULL"

    bookings = (await db_session.scalars(
        select(Booking).where(Booking.slot_id == slot.id)
    )).all()
    assert len(bookings) == 1, "un seul booking doit survivre"
    # StaticPool partage une connexion : la session d'origine garde un objet
    # Slot périmé. On vérifie l'état persisté dans une session neuve.
    async with factory() as check:
        stored = await check.get(Slot, slot.id)
        assert stored.booked_count == 1
        assert stored.status == SlotStatus.BOOKED


@pytest.mark.asyncio
async def test_capacity_three_accepts_three_then_refuses(db_session):
    """Une capacité > 1 reste utilisable : 3 acceptés, le 4ᵉ refusé."""
    org, branch, service, slot = await _make_slot(db_session, capacity=3)
    svc = BookingService(db_session)

    for _ in range(3):
        await svc.create_booking(
            org.id, branch.id, service.id, slot.id, await _uid_user(), _request()
        )

    with pytest.raises(HTTPException) as caught:
        await svc.create_booking(
            org.id, branch.id, service.id, slot.id, await _uid_user(), _request()
        )

    assert caught.value.status_code == 409
    assert _code_of(caught.value) == "SLOT_FULL"
    stored = await db_session.get(Slot, slot.id)
    assert stored.booked_count == 3
    assert stored.status == SlotStatus.BOOKED
