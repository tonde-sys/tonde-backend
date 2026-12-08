"""
Contrat du mobile — historique, absence, annulation système.

Trois manques empêchaient le mobile de dire la vérité :

  1. `/tickets/history` ne portait aucun nom : l'écran « Mes passages » ne
     pouvait afficher que « B-012, terminé ». Les noms sont désormais remplis
     en une requête pour toute la page.
  2. Un client absent ne savait pas s'il avait encore le droit de revenir en
     file : il l'apprenait par un refus 409. `recovery_allowed` et
     `missed_limit` le disent avant (réponse ticket, snapshot, `ticket_absent`).
  3. `ticket_expired` était publié mais jamais routé vers le client.
"""
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.core.config import settings
from app.models.ticket import Ticket
from app.services.ticket_service import TicketService
from app.websocket.queue_ws import PERSONAL_EVENTS
from tests.http_helpers import (  # noqa: F401  (fixtures importées par nom)
    api, auth, make_user, make_world, real_redis,
)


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


async def _expire_grace(db_session, ticket_id):
    ticket = (await db_session.execute(select(Ticket).where(Ticket.id == ticket_id))).scalar_one()
    await db_session.refresh(ticket)
    ticket.grace_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    await db_session.commit()


@pytest.mark.asyncio
async def test_l_historique_porte_les_noms_lisibles(api, db_session):
    world = await make_world(db_session)
    org, branch, service, agent, client = world[0], world[1], world[2], world[4], world[5]
    ticket_id = await _take_and_call(api, world)
    await api.post(f"/api/v1/tickets/{ticket_id}/serving", headers=auth(agent))
    await api.post(f"/api/v1/tickets/{ticket_id}/done", headers=auth(agent))

    history = (await api.get("/api/v1/tickets/history", headers=auth(client))).json()

    assert history["total"] == 1
    item = history["items"][0]
    assert item["status"] == "done"
    assert item["service_name"] == service.name
    assert item["agency_name"] == branch.name
    assert item["organization_id"] == org.id
    assert item["organization_name"] == org.name
    assert item["called_at"] and item["done_at"]


@pytest.mark.asyncio
async def test_une_page_vide_ne_fait_aucune_requete_de_noms(db_session):
    # Garde-fou : la version groupée accepte une page vide sans requête invalide.
    await TicketService(db_session)._fill_context_names_bulk([])


@pytest.mark.asyncio
async def test_un_absent_sait_s_il_peut_revenir(api, db_session, monkeypatch):
    from app.services import ticket_service as module

    published: list[dict] = []
    original = module.publish_event

    async def capture(org_id, event):
        published.append(event)
        return await original(org_id, event)

    monkeypatch.setattr(module, "publish_event", capture)
    world = await make_world(db_session)
    agent, client = world[4], world[5]
    ticket_id = await _take_and_call(api, world)
    await _expire_grace(db_session, ticket_id)

    marked = await api.post(f"/api/v1/tickets/{ticket_id}/absent", headers=auth(agent))
    assert marked.status_code == 200, marked.text

    active = (await api.get("/api/v1/tickets/active", headers=auth(client))).json()["data"]
    assert active["status"] == "absent"
    assert active["missed_count"] == 1
    assert active["missed_limit"] == settings.MAX_MISSED_COUNT
    assert active["recovery_allowed"] is (1 < settings.MAX_MISSED_COUNT)
    assert active["recovery_expires_at"] is not None

    snapshot = await TicketService(db_session).get_ws_snapshot(ticket_id, client.id)
    assert snapshot["status"] == "absent"
    assert snapshot["recovery_allowed"] is active["recovery_allowed"]
    assert snapshot["missed_limit"] == settings.MAX_MISSED_COUNT
    assert snapshot["recovery_expires_at"].endswith("+00:00")

    absent = [e for e in published if e.get("type") == "ticket_absent"]
    assert len(absent) == 1
    assert absent[0]["missed_limit"] == settings.MAX_MISSED_COUNT
    assert absent[0]["recovery_allowed"] is active["recovery_allowed"]


@pytest.mark.asyncio
async def test_hors_absence_le_droit_de_reprise_n_est_pas_renseigne(api, db_session):
    world = await make_world(db_session)
    client = world[5]
    await _take_and_call(api, world)

    active = (await api.get("/api/v1/tickets/active", headers=auth(client))).json()["data"]

    assert active["status"] == "called"
    assert active["recovery_allowed"] is None
    assert active["missed_limit"] == settings.MAX_MISSED_COUNT


def test_ticket_expired_est_route_vers_le_client():
    assert "ticket_expired" in PERSONAL_EVENTS
