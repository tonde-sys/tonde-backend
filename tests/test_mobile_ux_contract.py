"""
Contrat du mobile — programme UX (échéance d'appel, bilan de passage).

Deux manques empêchaient le mobile d'être honnête :

  1. Après un redémarrage pendant l'appel, le mobile ne recevait que le
     snapshot de connexion — sans l'échéance de présentation. L'écran « C'est
     votre tour » s'affichait sans compte à rebours. D'où `present_before`
     (ticket, snapshot WebSocket, scan public).
  2. Après le passage, le mobile ne connaissait ni l'heure d'appel ni celle de
     fin : résumer l'attente aurait été inventer. Les horodatages existaient
     dans `TicketResponse` ; ils voyagent désormais aussi dans le snapshot et
     dans `ticket_done`.
"""
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.core.config import settings
from app.models.ticket import Ticket, TicketStatus
from app.services.ticket_service import TicketService, as_utc
from tests.http_helpers import (  # noqa: F401  (fixtures importées par nom)
    api, auth, make_user, make_world, real_redis,
)


def _parse(value: str) -> datetime:
    return as_utc(datetime.fromisoformat(value.replace("Z", "+00:00")))


async def _take_and_call(api, world):
    org, branch, service, counter, agent, client = world
    created = await api.post(
        "/api/v1/tickets",
        json={"agency_id": branch.id, "service_id": service.id},
        headers=auth(client),
    )
    assert created.status_code == 200, created.text
    called = await api.post("/api/v1/tickets/counter/call-next", headers=auth(agent), json={
        "agency_id": branch.id, "service_id": service.id, "counter_id": counter.id,
    })
    assert called.status_code == 200, called.text
    return created.json()["id"]


@pytest.mark.asyncio
async def test_un_ticket_appele_porte_son_echeance_de_presentation(api, db_session):
    world = await make_world(db_session)
    client = world[5]
    ticket_id = await _take_and_call(api, world)

    active = (await api.get("/api/v1/tickets/active", headers=auth(client))).json()["data"]

    assert active["status"] == "called"
    called_at = _parse(active["called_at"])
    present_before = _parse(active["present_before"])
    assert present_before - called_at == timedelta(seconds=settings.ABSENT_TIMEOUT_SECONDS)

    # Le scan public dit la même chose : un proche voit le même délai.
    qr = (await api.get(f"/api/v1/tickets/qr/{active['qr_token']}")).json()
    assert _parse(str(qr["present_before"])) == present_before
    assert ticket_id == active["id"]


@pytest.mark.asyncio
async def test_le_snapshot_de_reconnexion_transporte_l_echeance(api, db_session):
    """C'est le seul message qu'un mobile redémarré reçoit pendant l'appel."""
    world = await make_world(db_session)
    client = world[5]
    ticket_id = await _take_and_call(api, world)

    snapshot = await TicketService(db_session).get_ws_snapshot(ticket_id, client.id)

    assert snapshot["status"] == "called"
    assert snapshot["present_before"] is not None
    assert _parse(snapshot["present_before"]) - _parse(snapshot["called_at"]) == timedelta(
        seconds=settings.ABSENT_TIMEOUT_SECONDS
    )
    # Dates explicitement en UTC : un mobile en UTC+2 ne doit pas décaler
    # l'échéance de deux heures.
    assert snapshot["present_before"].endswith("+00:00")


@pytest.mark.asyncio
async def test_une_relance_repousse_l_echeance(db_session):
    """L'échéance suit la DERNIÈRE annonce, comme le scheduler."""
    now = datetime.now(timezone.utc)
    ticket = Ticket(
        status=TicketStatus.CALLED,
        called_at=now - timedelta(seconds=150),
        # Relance il y a 10 s : la grâce a été reposée à « relance + grâce ».
        grace_expires_at=now - timedelta(seconds=10) + timedelta(seconds=settings.GRACE_PERIOD_SECONDS),
    )

    deadline = TicketService.presentation_deadline(ticket)

    assert deadline == now - timedelta(seconds=10) + timedelta(seconds=settings.ABSENT_TIMEOUT_SECONDS)


@pytest.mark.asyncio
async def test_pas_d_echeance_hors_de_l_appel(db_session):
    now = datetime.now(timezone.utc)
    for status in (TicketStatus.WAITING, TicketStatus.SERVING, TicketStatus.DONE, TicketStatus.ABSENT):
        ticket = Ticket(status=status, called_at=now, grace_expires_at=now)
        assert TicketService.presentation_deadline(ticket) is None, status
    # Ticket appelé avant la migration 011 (sans grâce persistée) : repli sur l'appel.
    legacy = Ticket(status=TicketStatus.CALLED, called_at=now, grace_expires_at=None)
    assert TicketService.presentation_deadline(legacy) == now + timedelta(
        seconds=settings.ABSENT_TIMEOUT_SECONDS
    )


@pytest.mark.asyncio
async def test_apres_le_passage_les_horodatages_permettent_un_bilan(api, db_session):
    world = await make_world(db_session)
    agent, client = world[4], world[5]
    ticket_id = await _take_and_call(api, world)
    assert (await api.post(f"/api/v1/tickets/{ticket_id}/serving", headers=auth(agent))).status_code == 200
    assert (await api.post(f"/api/v1/tickets/{ticket_id}/done", headers=auth(agent))).status_code == 200

    detail = (await api.get(f"/api/v1/tickets/{ticket_id}", headers=auth(client))).json()
    created_at = _parse(detail["created_at"])
    called_at = _parse(detail["called_at"])
    served_at = _parse(detail["served_at"])
    done_at = _parse(detail["done_at"])
    assert created_at <= called_at <= served_at <= done_at
    assert detail["present_before"] is None, "l'appel est terminé : plus d'échéance"

    snapshot = await TicketService(db_session).get_ws_snapshot(ticket_id, client.id)
    assert snapshot["status"] == "done"
    assert _parse(snapshot["done_at"]) == done_at
    assert _parse(snapshot["called_at"]) == called_at


@pytest.mark.asyncio
async def test_ticket_done_publie_les_horodatages(api, db_session, monkeypatch):
    from app.services import ticket_service as module

    published: list[dict] = []
    original = module.publish_event

    async def capture(org_id, event):
        published.append(event)
        return await original(org_id, event)

    monkeypatch.setattr(module, "publish_event", capture)
    world = await make_world(db_session)
    agent = world[4]
    ticket_id = await _take_and_call(api, world)
    await api.post(f"/api/v1/tickets/{ticket_id}/serving", headers=auth(agent))
    await api.post(f"/api/v1/tickets/{ticket_id}/done", headers=auth(agent))

    done = [e for e in published if e.get("type") == "ticket_done"]
    assert len(done) == 1
    event = done[0]
    assert event["ticket_id"] == ticket_id
    for key in ("created_at", "called_at", "served_at", "done_at"):
        assert event[key] is not None and event[key].endswith("+00:00"), key


@pytest.mark.asyncio
async def test_reprogrammation_depuis_la_derniere_annonce(api, db_session, monkeypatch):
    """Après une perte de Redis, un client relancé garde son délai complet."""
    from app.services import ticket_service as module

    world = await make_world(db_session)
    ticket_id = await _take_and_call(api, world)
    ticket = (await db_session.execute(select(Ticket).where(Ticket.id == ticket_id))).scalar_one()
    await db_session.refresh(ticket)
    # Simule une relance survenue 60 s après l'appel.
    relance = as_utc(ticket.called_at) + timedelta(seconds=60)
    ticket.grace_expires_at = relance + timedelta(seconds=settings.GRACE_PERIOD_SECONDS)
    await db_session.commit()

    scheduled: dict[str, float] = {}

    async def fake_set_deadline(kind, org_id, tid, when_ts):
        if tid == ticket_id:
            scheduled[kind] = when_ts

    monkeypatch.setattr(module, "set_deadline", fake_set_deadline)
    count = await TicketService(db_session).rebuild_deadlines()

    assert count >= 1
    assert scheduled[module.DEADLINE_ABSENT] == pytest.approx(
        (relance + timedelta(seconds=settings.ABSENT_TIMEOUT_SECONDS)).timestamp()
    )
    assert scheduled[module.DEADLINE_WARNING] == pytest.approx(
        (relance + timedelta(seconds=settings.ABSENT_WARNING_SECONDS)).timestamp()
    )
