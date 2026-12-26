"""
Messages d'agence et tickets papier.

  1. `broadcast_message` existait dans le contrat WebSocket sans qu'aucune
     route ne le publie. Un superviseur peut désormais annoncer un message à
     la salle d'attente ; il est diffusé en direct ET conservé, pour qu'un
     mobile qui se reconnecte le reçoive dans son snapshot.
  2. Le client sans téléphone n'avait aucun ticket possible. Le staff émet
     un ticket papier sans propriétaire, que le client rattache plus tard à
     son compte en scannant le QR — sans jamais casser la règle « un seul
     ticket actif par utilisateur ».
"""
import pytest
from sqlalchemy import select

from app.models.audit_log import AuditAction, AuditLog
from app.models.ticket import Ticket
from app.models.user import UserRole
from app.services.ticket_service import TicketService
from tests.http_helpers import (  # noqa: F401  (fixtures importées par nom)
    api, auth, make_branch, make_staff, make_user, make_world, real_redis,
)


# ── 1. Messages d'agence ─────────────────────────────────────────────────────

def _capture_broadcasts(monkeypatch) -> list[dict]:
    from app.services import broadcast_service as module

    published: list[dict] = []

    async def capture(org_id, event):
        published.append(event)
        return True

    monkeypatch.setattr(module, "publish_event", capture)
    return published


@pytest.mark.asyncio
async def test_un_superviseur_diffuse_un_message_a_la_salle(api, db_session, monkeypatch):
    published = _capture_broadcasts(monkeypatch)
    org, branch, service, counter, agent, client = await make_world(db_session)
    supervisor = await make_staff(db_session, org.id, UserRole.SUPERVISOR, branch.id)

    sent = await api.post(
        f"/api/v1/organizations/{org.id}/branches/{branch.id}/broadcast",
        json={"message": "  Coupure réseau :   les dépôts reprennent à 14 h. ", "level": "warning"},
        headers=auth(supervisor),
    )

    assert sent.status_code == 200, sent.text
    body = sent.json()
    assert body["message"] == "Coupure réseau : les dépôts reprennent à 14 h."
    assert body["level"] == "warning"
    assert body["agency_id"] == branch.id
    assert body["id"] and body["sent_at"] and body["expires_at"]
    assert published == [{"type": "broadcast_message", **body}]

    current = await api.get(
        f"/api/v1/organizations/{org.id}/branches/{branch.id}/broadcast",
        headers=auth(supervisor),
    )
    assert current.json()["data"]["id"] == body["id"]

    audit = (await db_session.execute(
        select(AuditLog).where(AuditLog.action == AuditAction.BROADCAST_SENT)
    )).scalar_one()
    assert audit.actor_id == supervisor.id and audit.target_id == branch.id


@pytest.mark.asyncio
async def test_un_mobile_qui_se_reconnecte_recoit_le_message_en_cours(api, db_session, monkeypatch):
    _capture_broadcasts(monkeypatch)
    org, branch, service, counter, agent, client = await make_world(db_session)
    supervisor = await make_staff(db_session, org.id, UserRole.SUPERVISOR, branch.id)
    created = await api.post(
        "/api/v1/tickets", json={"agency_id": branch.id, "service_id": service.id},
        headers=auth(client),
    )
    ticket_id = created.json()["id"]

    snapshot = await TicketService(db_session).get_ws_snapshot(ticket_id, client.id)
    assert snapshot["agency_message"] is None

    await api.post(
        f"/api/v1/organizations/{org.id}/branches/{branch.id}/broadcast",
        json={"message": "Guichet 2 fermé ce matin."}, headers=auth(supervisor),
    )
    snapshot = await TicketService(db_session).get_ws_snapshot(ticket_id, client.id)
    assert snapshot["agency_message"]["message"] == "Guichet 2 fermé ce matin."
    assert snapshot["agency_message"]["level"] == "info"

    cleared = await api.delete(
        f"/api/v1/organizations/{org.id}/branches/{branch.id}/broadcast",
        headers=auth(supervisor),
    )
    assert cleared.status_code == 200
    snapshot = await TicketService(db_session).get_ws_snapshot(ticket_id, client.id)
    assert snapshot["agency_message"] is None


@pytest.mark.asyncio
async def test_le_retrait_est_diffuse_pour_effacer_les_ecrans(api, db_session, monkeypatch):
    published = _capture_broadcasts(monkeypatch)
    org, branch, *_ = await make_world(db_session)
    supervisor = await make_staff(db_session, org.id, UserRole.SUPERVISOR, branch.id)

    await api.delete(
        f"/api/v1/organizations/{org.id}/branches/{branch.id}/broadcast",
        headers=auth(supervisor),
    )
    assert published == [{"type": "broadcast_message", "agency_id": branch.id, "message": None}]


@pytest.mark.asyncio
async def test_seul_le_staff_de_l_agence_peut_diffuser(api, db_session, monkeypatch):
    published = _capture_broadcasts(monkeypatch)
    org, branch, service, counter, agent, client = await make_world(db_session)
    other_branch = await make_branch(db_session, org.id, name="Agence Nord")
    other_supervisor = await make_staff(db_session, org.id, UserRole.SUPERVISOR, other_branch.id)
    url = f"/api/v1/organizations/{org.id}/branches/{branch.id}/broadcast"

    for user in (client, agent, other_supervisor):
        refused = await api.post(url, json={"message": "Test"}, headers=auth(user))
        assert refused.status_code == 403, (user.role, refused.text)
    assert published == []


@pytest.mark.asyncio
async def test_un_message_vide_ou_un_niveau_inconnu_est_refuse(api, db_session, monkeypatch):
    _capture_broadcasts(monkeypatch)
    org, branch, *_ = await make_world(db_session)
    supervisor = await make_staff(db_session, org.id, UserRole.SUPERVISOR, branch.id)
    url = f"/api/v1/organizations/{org.id}/branches/{branch.id}/broadcast"

    for payload in ({"message": "   "}, {"message": "x" * 281},
                    {"message": "ok", "level": "panic"}, {"message": "ok", "ttl_minutes": 1}):
        refused = await api.post(url, json=payload, headers=auth(supervisor))
        assert refused.status_code == 422, (payload, refused.text)


# ── 2. Tickets papier ────────────────────────────────────────────────────────

async def _issue_paper(api, world):
    org, branch, service, counter, agent, client = world
    issued = await api.post(
        "/api/v1/tickets/paper",
        json={"agency_id": branch.id, "service_id": service.id},
        headers=auth(agent),
    )
    assert issued.status_code == 200, issued.text
    return issued.json()


@pytest.mark.asyncio
async def test_l_agent_emet_un_ticket_papier_sans_proprietaire(api, db_session):
    world = await make_world(db_session)
    org, branch, service, counter, agent, client = world

    paper = await _issue_paper(api, world)

    assert paper["source"] == "paper"
    assert paper["status"] == "waiting"
    assert paper["qr_token"]
    assert paper["position"] == 1
    ticket = (await db_session.execute(select(Ticket).where(Ticket.id == paper["id"]))).scalar_one()
    assert ticket.user_id is None

    # Deux tickets papier coexistent : l'index unique ignore les NULL.
    second = await _issue_paper(api, world)
    assert second["position"] == 2
    assert second["number"] != paper["number"]

    # Et un client mobile prend sa place dans la MÊME file, après eux.
    mobile = await api.post(
        "/api/v1/tickets", json={"agency_id": branch.id, "service_id": service.id},
        headers=auth(client),
    )
    assert mobile.json()["position"] == 3
    assert mobile.json()["source"] == "app"

    audit = (await db_session.execute(
        select(AuditLog).where(AuditLog.action == AuditAction.PAPER_TICKET_ISSUED)
    )).scalars().all()
    assert len(audit) == 2 and audit[0].actor_id == agent.id


@pytest.mark.asyncio
async def test_un_client_ne_peut_pas_emettre_de_ticket_papier(api, db_session):
    org, branch, service, counter, agent, client = await make_world(db_session)
    other_branch = await make_branch(db_session, org.id, name="Agence Nord")
    stranger = await make_staff(db_session, org.id, UserRole.AGENT, other_branch.id)
    for user in (client, stranger):
        refused = await api.post(
            "/api/v1/tickets/paper",
            json={"agency_id": branch.id, "service_id": service.id},
            headers=auth(user),
        )
        assert refused.status_code == 403, refused.text


@pytest.mark.asyncio
async def test_le_scan_public_annonce_qu_un_ticket_papier_est_rattachable(api, db_session):
    world = await make_world(db_session)
    paper = await _issue_paper(api, world)

    scanned = (await api.get(f"/api/v1/tickets/qr/{paper['qr_token']}")).json()
    assert scanned["source"] == "paper"
    assert scanned["claimable"] is True

    mobile = await api.post(
        "/api/v1/tickets", json={"agency_id": world[1].id, "service_id": world[2].id},
        headers=auth(world[5]),
    )
    scanned_mobile = (await api.get(f"/api/v1/tickets/qr/{mobile.json()['qr_token']}")).json()
    assert scanned_mobile["source"] == "app"
    assert scanned_mobile["claimable"] is False


@pytest.mark.asyncio
async def test_le_client_rattache_le_ticket_papier_et_le_suit(api, db_session):
    world = await make_world(db_session)
    client = world[5]
    paper = await _issue_paper(api, world)

    claimed = await api.post(
        "/api/v1/tickets/claim", json={"qr_token": paper["qr_token"]}, headers=auth(client),
    )

    assert claimed.status_code == 200, claimed.text
    assert claimed.json()["id"] == paper["id"]
    assert claimed.json()["source"] == "paper"
    active = (await api.get("/api/v1/tickets/active", headers=auth(client))).json()["data"]
    assert active["id"] == paper["id"]
    assert active["position"] == 1

    # Rejeu (double tap) : même ticket, pas d'erreur.
    again = await api.post(
        "/api/v1/tickets/claim", json={"qr_token": paper["qr_token"]}, headers=auth(client),
    )
    assert again.status_code == 200
    assert again.json()["id"] == paper["id"]

    # Plus rattachable par personne d'autre.
    other = await make_user(db_session)
    stolen = await api.post(
        "/api/v1/tickets/claim", json={"qr_token": paper["qr_token"]}, headers=auth(other),
    )
    assert stolen.status_code == 409
    assert stolen.json()["detail"]["code"] == "TICKET_NOT_CLAIMABLE"
    assert (await api.get(f"/api/v1/tickets/qr/{paper['qr_token']}")).json()["claimable"] is False

    audit = (await db_session.execute(
        select(AuditLog).where(AuditLog.action == AuditAction.PAPER_TICKET_CLAIMED)
    )).scalars().all()
    assert len(audit) == 1 and audit[0].actor_id == client.id


@pytest.mark.asyncio
async def test_un_client_qui_suit_deja_un_ticket_ne_peut_pas_en_rattacher_un_second(api, db_session):
    world = await make_world(db_session)
    org, branch, service, counter, agent, client = world
    await api.post(
        "/api/v1/tickets", json={"agency_id": branch.id, "service_id": service.id},
        headers=auth(client),
    )
    paper = await _issue_paper(api, world)

    refused = await api.post(
        "/api/v1/tickets/claim", json={"qr_token": paper["qr_token"]}, headers=auth(client),
    )

    assert refused.status_code == 409
    assert refused.json()["detail"]["code"] == "TICKET_ALREADY_ACTIVE"
    ticket = (await db_session.execute(select(Ticket).where(Ticket.id == paper["id"]))).scalar_one()
    assert ticket.user_id is None


@pytest.mark.asyncio
async def test_un_ticket_mobile_ou_clos_ne_se_rattache_pas(api, db_session):
    world = await make_world(db_session)
    org, branch, service, counter, agent, client = world
    mobile = await api.post(
        "/api/v1/tickets", json={"agency_id": branch.id, "service_id": service.id},
        headers=auth(client),
    )
    other = await make_user(db_session)
    refused = await api.post(
        "/api/v1/tickets/claim", json={"qr_token": mobile.json()["qr_token"]}, headers=auth(other),
    )
    assert refused.status_code == 409
    assert refused.json()["detail"]["code"] == "TICKET_NOT_CLAIMABLE"

    unknown = await api.post(
        "/api/v1/tickets/claim", json={"qr_token": "inconnu-0000-0000"}, headers=auth(other),
    )
    assert unknown.status_code == 404


@pytest.mark.asyncio
async def test_un_ticket_papier_appele_puis_servi_fonctionne_sans_proprietaire(api, db_session):
    world = await make_world(db_session)
    org, branch, service, counter, agent, client = world
    paper = await _issue_paper(api, world)

    called = await api.post("/api/v1/tickets/counter/call-next", headers=auth(agent), json={
        "agency_id": branch.id, "service_id": service.id, "counter_id": counter.id,
    })
    assert called.status_code == 200, called.text
    assert called.json()["ticket_id"] == paper["id"]
    assert called.json()["client_name"] is None
    assert (await api.post(f"/api/v1/tickets/{paper['id']}/serving", headers=auth(agent))).status_code == 200
    assert (await api.post(f"/api/v1/tickets/{paper['id']}/done", headers=auth(agent))).status_code == 200


def test_la_migration_025_suit_la_024_et_garde_une_seule_tete():
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    script = ScriptDirectory.from_config(Config("alembic.ini"))
    # Une seule tête : toute nouvelle migration doit s'enchaîner, jamais bifurquer.
    heads = script.get_heads()
    assert len(heads) == 1, f"têtes multiples : {heads}"
    # Toute nouvelle migration s'enchaîne et met à jour cette tête unique.
    assert heads[0] == "033_slot_rules"
    assert script.get_revision("033_slot_rules").down_revision == "032_slot_alerts"
    assert script.get_revision("032_slot_alerts").down_revision == "031_lot_b_contract_fields"
    assert script.get_revision("031_lot_b_contract_fields").down_revision == "030_slots_unique_grid"
    assert script.get_revision("030_slots_unique_grid").down_revision == "029_rbac_modules_permissions"
    assert script.get_revision("029_rbac_modules_permissions").down_revision == "028_slots_and_bookings"
    assert script.get_revision("028_slots_and_bookings").down_revision == "027_counter_services"
    assert script.get_revision("027_counter_services").down_revision == "026_legal_documents"
    assert script.get_revision("026_legal_documents").down_revision == "025_paper_tickets"
    assert script.get_revision("025_paper_tickets").down_revision == "024_user_account_deletion"


@pytest.mark.asyncio
async def test_le_repli_http_du_mobile_voit_aussi_le_message(api, db_session, monkeypatch):
    _capture_broadcasts(monkeypatch)
    org, branch, service, counter, agent, client = await make_world(db_session)
    supervisor = await make_staff(db_session, org.id, UserRole.SUPERVISOR, branch.id)
    created = await api.post(
        "/api/v1/tickets", json={"agency_id": branch.id, "service_id": service.id},
        headers=auth(client),
    )
    ticket_id = created.json()["id"]
    assert created.json()["agency_message"] is None

    await api.post(
        f"/api/v1/organizations/{org.id}/branches/{branch.id}/broadcast",
        json={"message": "Fermeture à 15 h.", "level": "urgent"}, headers=auth(supervisor),
    )

    detail = (await api.get(f"/api/v1/tickets/{ticket_id}", headers=auth(client))).json()
    assert detail["agency_message"]["message"] == "Fermeture à 15 h."
    assert detail["agency_message"]["level"] == "urgent"
    active = (await api.get("/api/v1/tickets/active", headers=auth(client))).json()["data"]
    assert active["agency_message"]["message"] == "Fermeture à 15 h."
