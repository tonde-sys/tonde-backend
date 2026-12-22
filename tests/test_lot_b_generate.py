"""Lot B — POST /slots/generate produit une VRAIE grille de créneaux.

Le chef a tranché (PR #21) : `generate` ne doit pas rester un alias qui crée
un seul créneau. `SlotGenerateRequest` gagne une durée (par défaut 30 min pour
rester compatible avec le mobile qui envoie 09:00→09:30), et la route découpe
la plage en créneaux consécutifs, dans une seule transaction.

Ce que ces tests protègent :
1. 09:00 → 11:00 par pas de 30 min = 4 créneaux, sans chevauchement.
2. Une plage invalide (end <= start, durée qui ne divise pas la plage) est
   refusée avant toute écriture.
3. La génération est idempotente : relancer la même demande ne duplique pas.
4. Tous les créneaux sont créés dans un seul commit (atomicité).
"""
from __future__ import annotations

from datetime import date, timedelta

import pytest
from fastapi import HTTPException
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.slot import Slot, SlotStatus
from app.schemas.slot import SlotGenerateRequest
from app.services.slot_service import SlotService
from tests.test_ticket_service import (
    _create_test_agency,
    _create_test_org,
    _create_test_service,
)


async def _ctx(db):
    org = await _create_test_org(db)
    branch = await _create_test_agency(db, org.id)
    service = await _create_test_service(db, branch.id, org.id)
    return org, branch, service


def _request(target: date, start="09:00", end="11:00", duration=30, capacity=2):
    return SlotGenerateRequest(
        date=target,
        start_time=start,
        end_time=end,
        duration_minutes=duration,
        capacity=capacity,
    )


def _code_of(exc: HTTPException) -> str | None:
    detail = exc.detail
    return detail.get("code") if isinstance(detail, dict) else None


@pytest.mark.asyncio
async def test_generate_renvoie_une_grille_de_quatre_creneaux(db_session):
    org, branch, service = await _ctx(db_session)
    target = date.today() + timedelta(days=1)

    slots = await SlotService(db_session).generate_slots(
        org.id, branch.id, service.id, _request(target)
    )

    assert [(s.start_time, s.end_time) for s in slots] == [
        ("09:00", "09:30"),
        ("09:30", "10:00"),
        ("10:00", "10:30"),
        ("10:30", "11:00"),
    ]
    assert len({(s.start_time, s.end_time) for s in slots}) == 4
    for slot in slots:
        assert slot.org_id == org.id and slot.branch_id == branch.id
        assert slot.service_id == service.id and slot.date == target
        assert slot.capacity == 2
        assert slot.booked_count == 0
        assert slot.status == SlotStatus.AVAILABLE


@pytest.mark.asyncio
async def test_generate_respecte_la_duree_personnalisee(db_session):
    org, branch, service = await _ctx(db_session)
    slots = await SlotService(db_session).generate_slots(
        org.id, branch.id, service.id,
        _request(date.today() + timedelta(days=1), "08:00", "10:00", duration=60),
    )
    assert [(s.start_time, s.end_time) for s in slots] == [
        ("08:00", "09:00"), ("09:00", "10:00"),
    ]


@pytest.mark.asyncio
async def test_generate_refuse_une_plage_inversee(db_session):
    org, branch, service = await _ctx(db_session)
    with pytest.raises(HTTPException) as caught:
        await SlotService(db_session).generate_slots(
            org.id, branch.id, service.id,
            _request(date.today() + timedelta(days=1), "17:00", "09:00"),
        )
    assert caught.value.status_code in {400, 422}
    assert _code_of(caught.value) == "INVALID_SLOT_RANGE"
    rows = (await db_session.scalars(select(Slot).where(Slot.org_id == org.id))).all()
    assert rows == []


@pytest.mark.asyncio
async def test_generate_refuse_une_duree_qui_ne_divise_pas(db_session):
    org, branch, service = await _ctx(db_session)
    with pytest.raises(HTTPException) as caught:
        await SlotService(db_session).generate_slots(
            org.id, branch.id, service.id,
            _request(date.today() + timedelta(days=1), "09:00", "10:00", duration=40),
        )
    assert _code_of(caught.value) == "INVALID_SLOT_RANGE"


@pytest.mark.asyncio
async def test_generate_est_idempotent(db_session):
    org, branch, service = await _ctx(db_session)
    data = _request(date.today() + timedelta(days=4))
    first = await SlotService(db_session).generate_slots(org.id, branch.id, service.id, data)
    second = await SlotService(db_session).generate_slots(org.id, branch.id, service.id, data)
    assert len(first) == len(second) == 4
    assert {s.id for s in second} == {s.id for s in first}


@pytest.mark.asyncio
async def test_generate_fait_un_seul_commit(db_session, db_engine):
    org, branch, service = await _ctx(db_session)
    factory = async_sessionmaker(db_engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        commits = []

        @event.listens_for(session.sync_session, "after_commit")
        def _count(_session):
            commits.append(1)

        await SlotService(session).generate_slots(
            org.id, branch.id, service.id,
            _request(date.today() + timedelta(days=5)),
        )
    assert len(commits) == 1


@pytest.mark.asyncio
async def test_compatibilite_mobile_sans_duree_donne_un_creneau(db_session):
    """Le mobile envoie 09:00→09:30 sans duration : il doit recevoir 1 créneau."""
    org, branch, service = await _ctx(db_session)
    data = SlotGenerateRequest(
        date=date.today() + timedelta(days=6),
        start_time="09:00", end_time="09:30", capacity=1,
    )
    slots = await SlotService(db_session).generate_slots(org.id, branch.id, service.id, data)
    assert [(s.start_time, s.end_time) for s in slots] == [("09:00", "09:30")]


@pytest.mark.asyncio
async def test_generate_refuse_trop_de_creneaux(db_session):
    """Un pas de 1 min sur 12 h dépasse la limite de sécurité (500)."""
    org, branch, service = await _ctx(db_session)
    with pytest.raises(HTTPException) as caught:
        await SlotService(db_session).generate_slots(
            org.id, branch.id, service.id,
            _request(date.today() + timedelta(days=7), "08:00", "20:00", duration=1),
        )
    assert caught.value.detail["code"] == "TOO_MANY_SLOTS"


@pytest.mark.asyncio
async def test_generate_refuse_une_date_passee(db_session):
    """Question 3 tranchée : on ne génère pas de créneaux dans le passé."""
    org, branch, service = await _ctx(db_session)
    with pytest.raises(HTTPException) as caught:
        await SlotService(db_session).generate_slots(
            org.id, branch.id, service.id,
            _request(date.today() - timedelta(days=1), "09:00", "10:00"),
        )
    assert caught.value.detail["code"] == "PAST_DATE"
    rows = (await db_session.scalars(select(Slot).where(Slot.org_id == org.id))).all()
    assert rows == []


@pytest.mark.asyncio
async def test_contrainte_unicite_refuse_un_double_creneau(db_session):
    """Question 1 tranchée : la base refuse deux créneaux identiques (concurrence)."""
    from sqlalchemy.exc import IntegrityError

    org, branch, service = await _ctx(db_session)
    data = _request(date.today() + timedelta(days=8), "09:00", "09:30", duration=30)
    await SlotService(db_session).generate_slots(org.id, branch.id, service.id, data)

    db_session.add(Slot(
        org_id=org.id, branch_id=branch.id, service_id=service.id,
        date=data.date, start_time="09:00", end_time="09:30",
        capacity=1, status=SlotStatus.AVAILABLE,
    ))
    with pytest.raises(IntegrityError):
        await db_session.commit()
    await db_session.rollback()


def test_route_generate_nest_plus_depreciee():
    from app.main import app

    route = next(
        r for r in app.routes
        if getattr(r, "path", "").endswith("/branches/{branch_id}/generate")
    )
    assert route.deprecated is not True
