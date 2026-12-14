"""
D2 — affectation guichet ↔ services (`counter_services`).

Sans cette table, le dispatch serveur (D1) n'a pas de sens : un guichet « dépôts »
pourrait appeler la file « crédits ». Les tests vérifient que l'affectation est
persistée, filtrée par org/branch, et appliquée côté serveur.
"""
import uuid
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app.models.branch import Branch, Service
from app.models.counter_service import CounterServiceAssignment
from app.models.user import User, UserRole
from app.services.counter_service import CounterService
from app.services.ticket_service import TicketService
from tests.test_queue_atomicity import _world


def _agent(org_id: str) -> User:
    return User(id=f"agent-{uuid.uuid4().hex[:8]}", role=UserRole.SUPERVISOR, org_id=org_id)


async def _service(db_session, org_id: str, agency_id: str, name: str, prefix: str) -> Service:
    service = Service(
        org_id=org_id, branch_id=agency_id, name=name,
        ticket_prefix=prefix, avg_duration_minutes=5,
    )
    db_session.add(service)
    await db_session.commit()
    await db_session.refresh(service)
    return service


@pytest.mark.asyncio
async def test_affectation_persiste_et_est_scopee(db_session):
    """Une affectation est stockée avec org_id, et lue pour ce guichet."""
    org, agency, service, counter, _ = await _world(db_session)
    service_b = await _service(db_session, org.id, agency.id, "Crédit", "B")

    await CounterService(db_session).set_services(
        org.id, agency.id, counter.id, [service.id, service_b.id]
    )
    rows = (await db_session.execute(
        select(CounterServiceAssignment).where(
            CounterServiceAssignment.counter_id == counter.id
        )
    )).scalars().all()
    assert {row.service_id for row in rows} == {service.id, service_b.id}
    assert all(row.org_id == org.id for row in rows)


@pytest.mark.asyncio
async def test_affectation_refuse_un_service_dune_autre_branch(db_session):
    """Un service d'une autre agence ne peut pas être affecté à ce guichet."""
    org, agency, service, counter, _ = await _world(db_session)
    other_branch = type(agency)(
        org_id=org.id, name="Autre", slug=f"autre-{uuid.uuid4().hex[:8]}",
        sector="bank", is_active=True, is_open=True, opens_at="00:00", closes_at="23:59",
    )
    db_session.add(other_branch)
    await db_session.commit()
    await db_session.refresh(other_branch)
    foreign = await _service(db_session, org.id, other_branch.id, "Étranger", "E")

    with pytest.raises(HTTPException) as exc:
        await CounterService(db_session).set_services(
            org.id, agency.id, counter.id, [service.id, foreign.id]
        )
    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_call_next_refuse_service_hors_competence(db_session, mock_redis):
    """Un service_id fourni mais non affecté au guichet donne 403."""
    org, agency, service, counter, _ = await _world(db_session)
    service_b = await _service(db_session, org.id, agency.id, "Crédit", "B")
    await CounterService(db_session).set_services(org.id, agency.id, counter.id, [service.id])

    with pytest.raises(HTTPException) as exc:
        await TicketService(db_session).call_next(
            agency_id=agency.id,
            service_id=service_b.id,
            counter_id=counter.id,
            org_id=org.id,
            actor=_agent(org.id),
        )
    assert exc.value.status_code == 403
    assert exc.value.detail["code"] == "COUNTER_SERVICE_NOT_ALLOWED"


@pytest.mark.asyncio
async def test_dispatch_sans_service_id_respecte_affectation(db_session, mock_redis):
    """Sans service_id, seuls les services affectés sont éligibles au dispatch."""
    org, agency, service, counter, _ = await _world(db_session)
    service_b = await _service(db_session, org.id, agency.id, "Crédit", "B")
    await CounterService(db_session).set_services(org.id, agency.id, counter.id, [service.id])

    scores = {service.id: ("ticket-A", 2000.0), service_b.id: ("ticket-B", 1000.0)}
    with patch("app.services.ticket_service.peek_next_ticket",
               new_callable=AsyncMock, side_effect=lambda o, a, s: scores.get(s)):
        with patch.object(TicketService, "_get_service", new_callable=AsyncMock):
            with patch.object(TicketService, "_pop_and_call",
                              new_callable=AsyncMock, return_value=None) as pop:
                await TicketService(db_session).call_next(
                    agency_id=agency.id, service_id=None, counter_id=counter.id,
                    org_id=org.id, actor=_agent(org.id),
                )

    assert pop.await_args.args[3] == service.id, (
        "le service le plus ancien mais non affecté ne doit pas être choisi"
    )
