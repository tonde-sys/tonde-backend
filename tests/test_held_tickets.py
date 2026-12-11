"""
Tickets en suspens (absents / interrompus) : une seule liste pour toute l'agence.

Le poste guichet tirait ce panneau de son cache local. Conséquences observées
en agence : un client qui reprenait sa place depuis son téléphone restait
« absent » au guichet, et l'agent tentait de le remettre en file une seconde
fois. `GET /tickets/held` donne la vérité serveur à tous les postes.
"""
from datetime import timedelta

import pytest
from fastapi import HTTPException

from app.core.config import settings
from app.models.ticket import TicketStatus
from app.models.user import UserRole
from app.services.ticket_service import TicketService

from tests.http_helpers import api, real_redis  # noqa: F401  (fixtures importées par nom)
from tests.test_queue_listing import NOW, _branch, _org, _service, _ticket, _user


async def _absent(db, org, branch, service, number, **extra):
    ticket = await _ticket(db, org.id, branch.id, service.id, number,
                           status=TicketStatus.ABSENT, called_at=NOW - timedelta(minutes=4),
                           counter_name="Guichet 2")
    for key, value in extra.items():
        setattr(ticket, key, value)
    await db.commit()
    return ticket


@pytest.mark.asyncio
async def test_absents_et_interrompus_de_toute_l_agence(db_session):
    org = await _org(db_session)
    branch = await _branch(db_session, org.id)
    caisse = await _service(db_session, org.id, branch.id, name="Caisse", prefix="A")
    credit = await _service(db_session, org.id, branch.id, name="Crédit", prefix="C")
    agent = await _user(db_session, org.id, UserRole.AGENT, branch.id)

    absent = await _absent(
        db_session, org, branch, caisse, "A-004",
        missed_count=1,
        last_missed_at=NOW - timedelta(minutes=3),
        recovery_expires_at=NOW + timedelta(minutes=27),
    )
    incomplete = await _ticket(db_session, org.id, branch.id, credit.id, "C-002",
                               status=TicketStatus.INCOMPLETE, called_at=NOW,
                               served_at=NOW - timedelta(minutes=1))
    # Hors liste : en attente, terminé, et un ticket d'une autre journée.
    await _ticket(db_session, org.id, branch.id, caisse.id, "A-005")
    await _ticket(db_session, org.id, branch.id, caisse.id, "A-001", status=TicketStatus.DONE)
    await _ticket(db_session, org.id, branch.id, caisse.id, "A-090",
                  status=TicketStatus.ABSENT, created_at=NOW - timedelta(days=2))

    held = await TicketService(db_session).list_held_tickets(branch.id, agent)

    assert [e.number for e in held.entries] == ["C-002", "A-004"], "plus récent d'abord"
    first, second = held.entries
    assert first.ticket_id == incomplete.id and first.status == "incomplete"
    assert first.service_name == "Crédit" and first.recovery_allowed is True
    assert second.ticket_id == absent.id and second.status == "absent"
    assert second.service_name == "Caisse" and second.counter_name == "Guichet 2"
    assert second.missed_count == 1
    assert second.max_missed_count == settings.MAX_MISSED_COUNT
    assert second.recovery_allowed is True
    assert second.recovery_expires_at is not None


@pytest.mark.asyncio
async def test_la_reprise_impossible_est_signalee(db_session):
    org = await _org(db_session)
    branch = await _branch(db_session, org.id)
    service = await _service(db_session, org.id, branch.id)
    agent = await _user(db_session, org.id, UserRole.AGENT, branch.id)

    await _absent(db_session, org, branch, service, "A-010",
                  recovery_expires_at=NOW - timedelta(minutes=1))
    await _absent(db_session, org, branch, service, "A-011",
                  missed_count=settings.MAX_MISSED_COUNT,
                  recovery_expires_at=NOW + timedelta(minutes=10))

    held = await TicketService(db_session).list_held_tickets(branch.id, agent)

    assert {e.number: e.recovery_allowed for e in held.entries} == {
        "A-010": False,
        "A-011": False,
    }


@pytest.mark.asyncio
async def test_un_ticket_revenu_en_file_quitte_la_liste(db_session):
    """Le cas exact du terrain : le client reprend depuis son téléphone."""
    org = await _org(db_session)
    branch = await _branch(db_session, org.id)
    service = await _service(db_session, org.id, branch.id)
    agent = await _user(db_session, org.id, UserRole.AGENT, branch.id)
    ticket = await _absent(db_session, org, branch, service, "A-020",
                           recovery_expires_at=NOW + timedelta(minutes=20))

    service_obj = TicketService(db_session)
    assert [e.number for e in (await service_obj.list_held_tickets(branch.id, agent)).entries] == ["A-020"]

    ticket.status = TicketStatus.WAITING
    await db_session.commit()

    assert (await service_obj.list_held_tickets(branch.id, agent)).entries == []


@pytest.mark.asyncio
async def test_perimetre_agence_et_role(db_session):
    org = await _org(db_session)
    branch = await _branch(db_session, org.id)
    other = await _branch(db_session, org.id, name="Agence Nord")
    stranger = await _user(db_session, org.id, UserRole.AGENT, other.id)
    client = await _user(db_session, None, UserRole.CLIENT)

    with pytest.raises(HTTPException) as refused:
        await TicketService(db_session).list_held_tickets(branch.id, stranger)
    assert refused.value.status_code == 403

    with pytest.raises(HTTPException) as refused_client:
        await TicketService(db_session).list_held_tickets(branch.id, client)
    assert refused_client.value.status_code == 403


def test_la_route_held_passe_avant_le_detail_de_ticket():
    """`/held` déclaré après `/{ticket_id}` serait lu comme un identifiant."""
    from app.core.deps import get_current_agent
    from app.routers.tickets import router

    paths = [getattr(r, "path", None) for r in router.routes]
    assert paths.index("/held") < paths.index("/{ticket_id}")
    route = next(r for r in router.routes if getattr(r, "path", None) == "/held")
    assert get_current_agent in {d.call for d in route.dependant.dependencies}


@pytest.mark.asyncio
async def test_http_le_guichet_lit_les_tickets_en_suspens(api, db_session):
    from tests.http_helpers import auth, make_world

    org, branch, service, counter, agent, client = await make_world(db_session)
    response = await api.get(
        "/api/v1/tickets/held", params={"agency_id": branch.id}, headers=auth(agent)
    )
    assert response.status_code == 200, response.text
    assert response.json()["entries"] == []

    refused = await api.get(
        "/api/v1/tickets/held", params={"agency_id": branch.id}, headers=auth(client)
    )
    assert refused.status_code == 403
