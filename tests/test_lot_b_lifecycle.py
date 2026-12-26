"""
Tests HTTP — Cycle de vie RDV (Lot 2 backend).

Couvre : reprogrammation atomique (guide §4.3), règle §4.5 d'un seul RDV actif
par service, Tâche 5 (`origin` staff_created vs self_service et identité de
contact minimale sans compte), et transformation en ticket de file active via
`TicketService` (conversion RDV → ticket à l'arrivée).
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from app.services.rdv_serializers import branch_timezone_name

import pytest
from sqlalchemy import event, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.ticket import Ticket
from app.models.user import UserRole
from app.models.slot import Booking, BookingStatus, Slot
from tests.http_helpers import (
    api,  # noqa: F401
    auth,
    make_branch,
    make_org,
    make_service,
    make_staff,
    make_user,
    real_redis,  # noqa: F401
)


async def _setup(db):
    org = await make_org(db)
    branch = await make_branch(db, org.id)
    service = await make_service(db, org.id, branch.id)
    admin = await make_staff(db, org.id, UserRole.ADMIN_ORG)
    return org, branch, service, admin


async def _mk_slot(client, admin, org_id, branch_id, service_id, target, start, end, capacity=2):
    r = await client.post(
        f"/api/v1/organizations/{org_id}/branches/{branch_id}/slots",
        json={"service_id": service_id, "date": target.isoformat(), "start_time": start, "end_time": end, "capacity": capacity},
        headers=auth(admin),
    )
    assert r.status_code == 201, r.text
    return r.json()["data"]["id"]


@pytest.mark.asyncio
async def test_reschedule_atomique_et_creneau_plein(api, db_session, db_engine):
    org, branch, service, admin = await _setup(db_session)
    client_user = await make_user(db_session)
    tomorrow = date.today() + timedelta(days=3)
    slot_a = await _mk_slot(api, admin, org.id, branch.id, service.id, tomorrow, "09:00", "09:30", capacity=2)
    slot_b = await _mk_slot(api, admin, org.id, branch.id, service.id, tomorrow, "10:00", "10:30", capacity=1)
    slot_other_service = await _mk_slot(
        api, admin, org.id, branch.id, (await make_service(db_session, org.id, branch.id, prefix="C")).id,
        tomorrow, "11:00", "11:30", capacity=1,
    )

    # Alice réserve le créneau A (capacité 2), puis Bob réserve le créneau B (capacité 1).
    r_a = await api.post(
        f"/api/v1/organizations/{org.id}/branches/{branch.id}/slots/{slot_a}/bookings",
        json={"customer_name": "Alice"},
        headers=auth(client_user),
    )
    booking_id = r_a.json()["data"]["id"]

    # Le créneau B est pris par un autre utilisateur → reprogrammation impossible.
    bob = await make_user(db_session)
    r_bob = await api.post(
        f"/api/v1/organizations/{org.id}/branches/{branch.id}/slots/{slot_b}/bookings",
        json={"customer_name": "Bob"},
        headers=auth(bob),
    )
    assert r_bob.status_code == 201

    # 1. Reprogrammation vers un créneau PLEIN → 409 SLOT_FULL, ancien RDV intact.
    r_full = await api.post(
        f"/api/v1/organizations/{org.id}/bookings/{booking_id}/reschedule",
        json={"slot_id": slot_b},
        headers=auth(client_user),
    )
    assert r_full.status_code == 409 and r_full.json()["detail"]["code"] == "SLOT_FULL"
    bk = await db_session.get(Booking, booking_id)
    await db_session.refresh(bk)
    assert bk.slot_id == slot_a
    assert (await db_session.get(Slot, slot_a)).booked_count == 1

    # 2. Autre service → 409 SLOT_MISMATCH.
    r_mm = await api.post(
        f"/api/v1/organizations/{org.id}/bookings/{booking_id}/reschedule",
        json={"new_slot_id": slot_other_service},
        headers=auth(client_user),
    )
    assert r_mm.status_code == 409 and r_mm.json()["detail"]["code"] == "SLOT_MISMATCH"

    # 3. Succès sur un nouveau créneau libre (créé ensuite en D) → 1 seul commit au niveau service.
    slot_c = await _mk_slot(api, admin, org.id, branch.id, service.id, tomorrow, "14:00", "14:30", capacity=2)
    factory = async_sessionmaker(db_engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        commits = []
        def _listener(_s):
            commits.append(1)
        event.listen(session.sync_session, "after_commit", _listener)
        try:
            from app.services.booking_service import BookingService
            moved = await BookingService(session).reschedule_booking(
                org.id, booking_id, slot_c, user_id=client_user.id
            )
        finally:
            event.remove(session.sync_session, "after_commit", _listener)
        assert len(commits) == 1, f"reschedule doit faire 1 commit, obtenu {len(commits)}"
        assert moved.slot_id == slot_c

    # Ancien créneau libéré, nouveau consommé.
    assert (await db_session.get(Slot, slot_a)).booked_count == 0
    assert (await db_session.get(Slot, slot_c)).booked_count == 1

    # Idempotent si appelé une 2e fois sur le même créneau cible.
    r_same = await api.post(
        f"/api/v1/organizations/{org.id}/bookings/{booking_id}/reschedule",
        json={"slot_id": slot_c},
        headers=auth(client_user),
    )
    assert r_same.status_code == 200
    assert (await db_session.get(Slot, slot_c)).booked_count == 1

    # Après annulation → 409 BOOKING_NOT_RESCHEDULABLE.
    await api.post(f"/api/v1/organizations/{org.id}/bookings/{booking_id}/cancel", json={}, headers=auth(client_user))
    r_term = await api.post(
        f"/api/v1/organizations/{org.id}/bookings/{booking_id}/reschedule",
        json={"slot_id": slot_b},
        headers=auth(client_user),
    )
    assert r_term.status_code == 409 and r_term.json()["detail"]["code"] == "BOOKING_NOT_RESCHEDULABLE"


@pytest.mark.asyncio
async def test_une_seule_reservation_active_par_service_liberee_a_lannulation(api, db_session):
    org, branch, service, admin = await _setup(db_session)
    client_user = await make_user(db_session)
    tomorrow = date.today() + timedelta(days=2)
    s1 = await _mk_slot(api, admin, org.id, branch.id, service.id, tomorrow, "09:00", "09:30", capacity=5)
    s2 = await _mk_slot(api, admin, org.id, branch.id, service.id, tomorrow, "10:00", "10:30", capacity=5)

    r1 = await api.post(
        f"/api/v1/organizations/{org.id}/branches/{branch.id}/slots/{s1}/bookings",
        json={"customer_name": "Client"},
        headers=auth(client_user),
    )
    assert r1.status_code == 201

    # Second RDV actif même service, sur un AUTRE créneau libre → 409 et 0 place consommée.
    r2 = await api.post(
        f"/api/v1/organizations/{org.id}/branches/{branch.id}/slots/{s2}/bookings",
        json={"customer_name": "Client"},
        headers=auth(client_user),
    )
    assert r2.status_code == 409 and r2.json()["detail"]["code"] == "BOOKING_ALREADY_ACTIVE"
    slot2_obj = await db_session.get(Slot, s2)
    await db_session.refresh(slot2_obj)
    assert slot2_obj.booked_count == 0

    # Annulation du 1er → le visiteur peut réserver à nouveau sur ce service.
    b1 = r1.json()["data"]["id"]
    await api.post(f"/api/v1/organizations/{org.id}/bookings/{b1}/cancel", json={}, headers=auth(client_user))
    r3 = await api.post(
        f"/api/v1/organizations/{org.id}/branches/{branch.id}/slots/{s2}/bookings",
        json={"customer_name": "Client"},
        headers=auth(client_user),
    )
    assert r3.status_code == 201


@pytest.mark.asyncio
async def test_staff_created_origin_contact_controle_et_spoofing_refuse(api, db_session):
    org, branch, service, admin = await _setup(db_session)
    client_user = await make_user(db_session)
    tomorrow = date.today() + timedelta(days=2)
    slot_id = await _mk_slot(api, admin, org.id, branch.id, service.id, tomorrow, "09:00", "09:30", capacity=10)
    slot_url = f"/api/v1/organizations/{org.id}/branches/{branch.id}/slots/{slot_id}/bookings"

    # Staff crée un RDV pour un visiteur SANS compte → origin=staff_created, confirmed direct.
    r_staff = await api.post(
        slot_url,
        json={"customer_name": "Visiteur Guichet", "customer_phone": "+25779000001", "notes": "Arrivé au bureau"},
        headers=auth(admin),
    )
    assert r_staff.status_code == 201, r_staff.text
    sb = r_staff.json()["data"]
    assert sb["origin"] == "staff_created" and sb["status"] == "confirmed"
    assert sb["user_id"] is None and sb["customer_phone"] == "+25779000001"

    # Sans contact téléphonique ni e-mail → 400 STAFF_BOOKING_CONTACT_REQUIRED.
    r_no_contact = await api.post(
        slot_url,
        json={"customer_name": "Sans Contact"},
        headers=auth(admin),
    )
    assert r_no_contact.status_code == 400 and r_no_contact.json()["detail"]["code"] == "STAFF_BOOKING_CONTACT_REQUIRED"

    # Un client qui envoie `origin=staff_created` se voit rabattre sur `self_service`
    # (impossible de se créer un RDV au nom du personnel).
    r_spoof = await api.post(
        slot_url,
        json={"origin": "staff_created", "customer_name": "Moi"},
        headers=auth(client_user),
    )
    assert r_spoof.status_code == 201 and r_spoof.json()["data"]["origin"] == "self_service"

    # Filtre `origin` sur le listing staff (seul le RDV créé par le staff ressort).
    r_filter = await api.get(
        f"/api/v1/organizations/{org.id}/branches/{branch.id}/bookings",
        params={"origin": "staff_created"},
        headers=auth(admin),
    )
    assert r_filter.status_code == 200
    items = r_filter.json()["data"]
    assert len(items) == 1 and items[0]["origin"] == "staff_created"


@pytest.mark.asyncio
async def test_convert_rdv_du_jour_en_ticket_idempotent(api, db_session):
    org, branch, service, admin = await _setup(db_session)
    client_user = await make_user(db_session)
    # Le métier compare à « aujourd'hui » dans le fuseau de l'agence (Tâche 6) :
    # calculer la date en UTC/fuseau machine casse le test entre 22h et 23h59 UTC
    # sur un runner UTC quand l'agence est à UTC+2 (Bujumbura).
    today = datetime.now(ZoneInfo(branch_timezone_name(branch))).date()

    # Créneau du jour (créé directement en base pour ne pas dépendre de l'heure du test).
    slot_today = Slot(
        org_id=org.id, branch_id=branch.id, service_id=service.id, date=today,
        start_time="08:00", end_time="08:30", capacity=3, booked_count=1, status="BOOKED",
    )
    slot_tomorrow = Slot(
        org_id=org.id, branch_id=branch.id, service_id=service.id, date=today + timedelta(days=1),
        start_time="09:00", end_time="09:30", capacity=3, booked_count=1, status="BOOKED",
    )
    db_session.add_all([slot_today, slot_tomorrow])
    await db_session.flush()

    booking = Booking(
        org_id=org.id, branch_id=branch.id, service_id=service.id, slot_id=slot_today.id,
        date=today, user_id=client_user.id, customer_name="Client Arrivé",
        status=BookingStatus.CONFIRMED, origin="self_service", reference_code="RDV-TESTCON1",
    )
    booking_tmr = Booking(
        org_id=org.id, branch_id=branch.id, service_id=service.id, slot_id=slot_tomorrow.id,
        date=today + timedelta(days=1), user_id=client_user.id, customer_name="Client Demain",
        status=BookingStatus.CONFIRMED, origin="self_service", reference_code="RDV-TESTCON2",
    )
    db_session.add_all([booking, booking_tmr])
    await db_session.commit()

    # Un RDV de demain ne peut pas être converti aujourd'hui → 409 BOOKING_NOT_TODAY.
    r_tmr = await api.post(
        f"/api/v1/organizations/{org.id}/bookings/{booking_tmr.id}/convert-ticket",
        headers=auth(client_user),
    )
    assert r_tmr.status_code == 409 and r_tmr.json()["detail"]["code"] == "BOOKING_NOT_TODAY"

    # Conversion du RDV du jour → vrai ticket créé via TicketService (file A).
    r1 = await api.post(
        f"/api/v1/organizations/{org.id}/bookings/{booking.id}/convert-ticket",
        headers=auth(client_user),
    )
    assert r1.status_code == 200, r1.text
    data = r1.json()["data"]
    ticket_id = data["linked_ticket_id"]
    assert ticket_id and data["ticket"]["id"] == ticket_id
    assert data["ticket"]["number"].startswith(service.ticket_prefix)
    assert data["status"] == "completed"

    # Le ticket existe réellement en base avec le bon propriétaire et la bonne file.
    t_row = await db_session.get(Ticket, ticket_id)
    await db_session.refresh(t_row)
    assert t_row is not None and t_row.user_id == client_user.id and t_row.service_id == service.id

    # Rejeu immédiat (double-tap réseau) → MÊME ticket, pas de second ticket actif.
    r2 = await api.post(
        f"/api/v1/organizations/{org.id}/branches/{branch.id}/bookings/{booking.id}/convert-ticket",
        headers=auth(client_user),
    )
    assert r2.status_code == 200, r2.text
    assert r2.json()["data"]["ticket"]["id"] == ticket_id
    total_tickets = await db_session.scalar(select(func.count(Ticket.id)).where(Ticket.user_id == client_user.id))
    assert total_tickets == 1

    # La place du créneau horaire a été libérée (le client passe désormais par la file).
    refreshed_slot = await db_session.get(Slot, slot_today.id)
    await db_session.refresh(refreshed_slot)
    assert refreshed_slot.booked_count == 0
