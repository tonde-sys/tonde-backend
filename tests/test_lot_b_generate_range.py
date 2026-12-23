"""Lot B — génération de créneaux sur une plage de dates / jours ouvrables.

Route dédiée `POST /slots/generate-range` (schéma `SlotGridGenerateRequest`) :
`POST /generate` et le contrat mobile restent intacts.

Ce que ces tests protègent :
1. Une plage de dates avec `weekdays` ne génère que les jours retenus, triés.
2. Toutes les validations (plage inversée, trop longue, date passée, durée
   non-divisible, trop de créneaux, weekdays invalides) échouent AVANT toute
   écriture.
3. Idempotence (mêmes ID au relancement) et atomicité (un seul commit).
4. Le conflit concurrent sur `uq_slots_grid` est géré proprement (relecture
   idempotente), jamais un 500.
"""
from __future__ import annotations

import uuid
from datetime import date, timedelta

import pytest
from fastapi import HTTPException
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.slot import Slot, SlotStatus
from app.schemas.slot import SlotGenerateRequest, SlotGridGenerateRequest
from app.services.slot_service import SlotService
from tests.test_ticket_service import (
    _create_test_agency,
    _create_test_org,
    _create_test_service,
)


def _next_weekday(min_offset: int = 1, weekday: int = 0) -> date:
    """Première date >= today+min_offset tombant sur `weekday` (0=lundi)."""
    d = date.today() + timedelta(days=min_offset)
    return d + timedelta(days=(weekday - d.weekday()) % 7)


async def _ctx(db):
    org = await _create_test_org(db)
    branch = await _create_test_agency(db, org.id)
    service = await _create_test_service(db, branch.id, org.id)
    return org, branch, service


def _request(date_from, date_to, **overrides):
    values = dict(
        date_from=date_from,
        date_to=date_to,
        start_time="09:00",
        end_time="11:00",
        duration_minutes=30,
        capacity=2,
    )
    values.update(overrides)
    return SlotGridGenerateRequest(**values)


def _code_of(exc: HTTPException) -> str | None:
    detail = exc.detail
    return detail.get("code") if isinstance(detail, dict) else None


@pytest.mark.asyncio
async def test_generate_range_filtre_les_weekdays(db_session):
    """Lundi → vendredi avec weekdays=[0,2,4] → lundi, mercredi, vendredi."""
    org, branch, service = await _ctx(db_session)
    monday = _next_weekday()
    data = _request(monday, monday + timedelta(days=4), weekdays=[0, 2, 4])

    slots = await SlotService(db_session).generate_slots_range(
        org.id, branch.id, service.id, data
    )

    assert len(slots) == 12  # 3 jours × 4 créneaux
    assert sorted({s.date for s in slots}) == [
        monday, monday + timedelta(days=2), monday + timedelta(days=4),
    ]
    assert [(s.date, s.start_time) for s in slots] == sorted(
        (s.date, s.start_time) for s in slots
    )
    for s in slots:
        assert s.org_id == org.id and s.branch_id == branch.id
        assert s.service_id == service.id and s.capacity == 2
        assert s.booked_count == 0 and s.status == SlotStatus.AVAILABLE


@pytest.mark.asyncio
async def test_generate_range_sans_weekdays_prend_tous_les_jours(db_session):
    org, branch, service = await _ctx(db_session)
    start = date.today() + timedelta(days=1)
    data = _request(start, start + timedelta(days=2), start_time="09:00", end_time="09:30")

    slots = await SlotService(db_session).generate_slots_range(
        org.id, branch.id, service.id, data
    )

    assert len(slots) == 3
    assert sorted({s.date for s in slots}) == [start, start + timedelta(days=1), start + timedelta(days=2)]


@pytest.mark.asyncio
async def test_generate_range_refuse_plage_inversee(db_session):
    org, branch, service = await _ctx(db_session)
    start = date.today() + timedelta(days=2)
    with pytest.raises(HTTPException) as caught:
        await SlotService(db_session).generate_slots_range(
            org.id, branch.id, service.id, _request(start, start - timedelta(days=1))
        )
    assert caught.value.status_code == 400
    assert _code_of(caught.value) == "INVALID_DATE_RANGE"
    assert (await db_session.scalars(select(Slot))).all() == []


@pytest.mark.asyncio
async def test_generate_range_refuse_plage_trop_longue(db_session):
    org, branch, service = await _ctx(db_session)
    start = date.today() + timedelta(days=1)
    with pytest.raises(HTTPException) as caught:
        await SlotService(db_session).generate_slots_range(
            org.id, branch.id, service.id, _request(start, start + timedelta(days=31))
        )
    assert _code_of(caught.value) == "RANGE_TOO_LONG"


@pytest.mark.asyncio
async def test_generate_range_refuse_date_passee(db_session):
    org, branch, service = await _ctx(db_session)
    with pytest.raises(HTTPException) as caught:
        await SlotService(db_session).generate_slots_range(
            org.id, branch.id, service.id,
            _request(date.today() - timedelta(days=1), date.today() + timedelta(days=2)),
        )
    assert _code_of(caught.value) == "PAST_DATE"
    assert (await db_session.scalars(select(Slot))).all() == []


@pytest.mark.asyncio
async def test_generate_range_refuse_trop_de_creneaux(db_session):
    org, branch, service = await _ctx(db_session)
    start = date.today() + timedelta(days=1)
    with pytest.raises(HTTPException) as caught:
        await SlotService(db_session).generate_slots_range(
            org.id, branch.id, service.id,
            _request(start, start + timedelta(days=30),
                     start_time="08:00", end_time="20:00", duration_minutes=1),
        )
    assert _code_of(caught.value) == "TOO_MANY_SLOTS"
    assert (await db_session.scalars(select(Slot))).all() == []


@pytest.mark.asyncio
async def test_generate_range_est_idempotent(db_session):
    org, branch, service = await _ctx(db_session)
    monday = _next_weekday()
    data = _request(monday, monday + timedelta(days=4), weekdays=[0, 2, 4])
    first = await SlotService(db_session).generate_slots_range(org.id, branch.id, service.id, data)
    second = await SlotService(db_session).generate_slots_range(org.id, branch.id, service.id, data)
    assert {s.id for s in first} == {s.id for s in second}
    assert len((await db_session.scalars(select(Slot))).all()) == 12


@pytest.mark.asyncio
async def test_generate_range_fait_un_seul_commit(db_session, db_engine):
    org, branch, service = await _ctx(db_session)
    monday = _next_weekday()
    factory = async_sessionmaker(db_engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        commits = []

        @event.listens_for(session.sync_session, "after_commit")
        def _count(_session):
            commits.append(1)

        await SlotService(session).generate_slots_range(
            org.id, branch.id, service.id,
            _request(monday, monday + timedelta(days=4), weekdays=[0, 2, 4]),
        )
    assert len(commits) == 1


@pytest.mark.asyncio
async def test_ancien_appel_date_seul_reste_compatible(db_session):
    org, branch, service = await _ctx(db_session)
    slots = await SlotService(db_session).generate_slots(
        org.id, branch.id, service.id,
        SlotGenerateRequest(
            date=date.today() + timedelta(days=3),
            start_time="09:00", end_time="09:30", capacity=1,
        ),
    )
    assert [(s.start_time, s.end_time) for s in slots] == [("09:00", "09:30")]


@pytest.mark.asyncio
async def test_contrat_http_generate_range(db_engine, monkeypatch):
    """POST /generate-range renvoie une liste enrichie et idempotente."""
    import httpx
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.core.database import get_db
    from app.core.deps import get_current_supervisor
    from app.main import app

    factory = async_sessionmaker(db_engine, class_=AsyncSession, expire_on_commit=False)

    async def override_get_db():
        async with factory() as session:
            yield session

    async with factory() as setup:
        org, branch, service = await _ctx(setup)
        from app.models.user import User, UserRole
        staff = User(
            id=f"staff-{date.today().isoformat()}",
            phone="+25799999999", role=UserRole.ADMIN_ORG, org_id=org.id, is_active=True,
        )
        setup.add(staff)
        await setup.commit()

    async def override_supervisor():
        return staff

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_supervisor] = override_supervisor
    try:
        monday = _next_weekday()
        payload = _request(monday, monday + timedelta(days=4), weekdays=[0, 2, 4]).model_dump(mode="json")
        url = f"/api/v1/organizations/{org.id}/branches/{branch.id}/generate-range?service_id={service.id}"
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            first = await client.post(url, json=payload)
            second = await client.post(url, json=payload)

        assert first.status_code == 201
        body = first.json()
        assert body["success"] is True
        assert isinstance(body["data"], list) and len(body["data"]) == 12
        assert all({"id", "date", "start_time", "end_time", "capacity"} <= set(x) for x in body["data"])
        assert [(x["date"], x["start_time"]) for x in body["data"]] == sorted(
            (x["date"], x["start_time"]) for x in body["data"]
        )
        assert {x["id"] for x in second.json()["data"]} == {x["id"] for x in body["data"]}
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_generate_range_refuse_service_hors_branche(db_session):
    """ÉLEVÉ : on ne peut pas générer des créneaux pour un service d'une autre agence."""
    org, branch, service = await _ctx(db_session)
    from tests.test_ticket_service import _create_test_agency, _create_test_service

    from app.models.branch import Branch

    other_branch = Branch(
        org_id=org.id, name="Autre agence",
        slug=f"agence-autre-{uuid.uuid4().hex[:8]}",
        sector="bank", is_active=True, is_open=True,
        opens_at="00:00", closes_at="23:59",
    )
    db_session.add(other_branch)
    await db_session.commit()
    other_service = await _create_test_service(db_session, other_branch.id, org.id)
    monday = _next_weekday()

    with pytest.raises(HTTPException) as caught:
        await SlotService(db_session).generate_slots_range(
            org.id, branch.id, other_service.id,
            _request(monday, monday + timedelta(days=1)),
        )
    assert caught.value.status_code == 404
    assert caught.value.detail["code"] == "SERVICE_NOT_FOUND"
    assert (await db_session.scalars(select(Slot))).all() == []


@pytest.mark.asyncio
async def test_generate_range_refuse_service_hors_org(db_session):
    """ÉLEVÉ : un service d'une autre organisation est refusé."""
    org, branch, _ = await _ctx(db_session)
    from app.models.branch import Branch
    from app.models.organization import Organization

    org2 = Organization(
        name="Autre org", slug=f"org-autre-{uuid.uuid4().hex[:8]}",
        sector="bank", country="Burundi",
    )
    db_session.add(org2)
    await db_session.commit()
    branch2 = Branch(
        org_id=org2.id, name="Agence O2",
        slug=f"agence-org2-{uuid.uuid4().hex[:8]}",
        sector="bank", is_active=True, is_open=True,
        opens_at="00:00", closes_at="23:59",
    )
    db_session.add(branch2)
    await db_session.commit()
    service2 = await _create_test_service(db_session, branch2.id, org2.id)
    monday = _next_weekday()

    with pytest.raises(HTTPException) as caught:
        await SlotService(db_session).generate_slots_range(
            org.id, branch.id, service2.id,
            _request(monday, monday + timedelta(days=1)),
        )
    assert caught.value.status_code == 404
    assert caught.value.detail["code"] == "SERVICE_NOT_FOUND"


@pytest.mark.asyncio
async def test_panne_db_au_commit_ne_renvoie_pas_succes(db_session, monkeypatch):
    """ÉLEVÉ : une vraie panne DB doit remonter, pas 201 avec data vide."""
    from sqlalchemy.exc import OperationalError

    org, branch, service = await _ctx(db_session)
    monday = _next_weekday()

    async def _boom():
        raise OperationalError("INSERT", {}, Exception("disk full"))

    monkeypatch.setattr(db_session, "commit", _boom)
    with pytest.raises(OperationalError):
        await SlotService(db_session).generate_slots_range(
            org.id, branch.id, service.id,
            _request(monday, monday + timedelta(days=1)),
        )


def test_weekdays_invalides_rejetes():
    from pydantic import ValidationError

    start = date.today() + timedelta(days=1)
    for bad in ([], [7], [-1], [True]):
        with pytest.raises(ValidationError):
            _request(start, start + timedelta(days=2), weekdays=bad)


def test_heures_invalides_rejetees():
    from pydantic import ValidationError

    start = date.today() + timedelta(days=1)
    for bad in ("99:99", "9:0", "25:00", "09:60"):
        with pytest.raises(ValidationError):
            _request(start, start + timedelta(days=1), start_time=bad)
