"""
Tests HTTP de bout en bout — contrat Lot B unifié (dashboard + mobile).

Ces tests passent par l'application FastAPI complète (`api` fixture : vrai JWT,
vraies routes, vraie base de session), là où les tests unitaires historiques ne
testaient que les services et laissaient passer des routes collisionnées ou
absentes (`""`, `/generate`, `/rdv/stats`).
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import func, select

from app.models.notification import Notification
from app.models.org_module import OrgModule
from app.models.slot import Booking, BookingStatus, Slot, SlotStatus
from app.models.user import UserRole
from app.services.booking_service import BookingService
from tests.http_helpers import (
    api,  # noqa: F401  (fixture importée par nom)
    real_redis,  # noqa: F401  (dépendance de `api`, importée par nom)
    auth,
    make_branch,
    make_org,
    make_service,
    make_staff,
    make_user,
)


async def _world(db):
    org = await make_org(db)
    branch = await make_branch(db, org.id)
    service = await make_service(db, org.id, branch.id)
    admin = await make_staff(db, org.id, UserRole.ADMIN_ORG)
    return org, branch, service, admin


@pytest.mark.asyncio
async def test_web_staff_generate_list_availability_et_stats(api, db_session):
    org, branch, service, admin = await _world(db_session)
    headers = auth(admin)
    target = date.today() + timedelta(days=2)

    # 1. Génération avec le payload exact de tonde-web (`step_minutes` + `service_id` dans le corps).
    resp = await api.post(
        f"/api/v1/organizations/{org.id}/branches/{branch.id}/slots/generate",
        json={
            "service_id": service.id,
            "date": target.isoformat(),
            "start_time": "09:00",
            "end_time": "11:00",
            "step_minutes": 30,
            "capacity": 2,
        },
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    slots = resp.json()["data"]
    assert len(slots) == 4
    for s in slots:
        assert s["branch_id"] == branch.id and s["service_id"] == service.id
        assert s["date"] == target.isoformat()
        assert s["status"] == "available" and s["capacity"] == 2
        assert s["is_active"] is True and s["booked_count"] == 0
        assert "created_at" in s and "updated_at" in s

    # 2. Listing staff : vraies routes `/slots` (pas de collision avec la branche) et DTO complet.
    r_list = await api.get(
        f"/api/v1/organizations/{org.id}/branches/{branch.id}/slots",
        params={"date": target.isoformat(), "service_id": service.id},
        headers=headers,
    )
    assert r_list.status_code == 200, r_list.text
    listed = r_list.json()["data"]
    assert len(listed) == 4
    assert all("_sa_instance_state" not in row for row in listed)
    assert {row["start_time"] for row in listed} == {"09:00", "09:30", "10:00", "10:30"}

    # 3. Disponibilité agrégée `/slots/availability` : `available` est un NOMBRE (contrat web).
    r_av = await api.get(
        f"/api/v1/organizations/{org.id}/branches/{branch.id}/slots/availability",
        params={"service_id": service.id, "date": target.isoformat()},
        headers=headers,
    )
    assert r_av.status_code == 200, r_av.text
    rows = r_av.json()["data"]
    assert len(rows) == 4
    assert rows[0]["service_name"] == service.name
    assert rows[0]["available"] == 2 and isinstance(rows[0]["available"], int)

    # 4. Création unitaire web (`POST /slots` avec `service_id` dans le corps).
    r_one = await api.post(
        f"/api/v1/organizations/{org.id}/branches/{branch.id}/slots",
        json={
            "service_id": service.id,
            "date": target.isoformat(),
            "start_time": "14:00",
            "end_time": "14:45",
            "capacity": 3,
        },
        headers=headers,
    )
    assert r_one.status_code == 201, r_one.text
    one = r_one.json()["data"]
    assert one["start_time"] == "14:00" and one["end_time"] == "14:45" and one["capacity"] == 3

    # 5. PATCH de statut et fermeture/réouverture.
    sid = slots[0]["id"]
    r_patch = await api.patch(
        f"/api/v1/organizations/{org.id}/branches/{branch.id}/slots/{sid}",
        json={"status": "closed"},
        headers=headers,
    )
    assert r_patch.status_code == 200 and r_patch.json()["data"]["status"] == "closed"

    # 6. Stats RDV au bon chemin `/rdv/stats` (et plus `/branches/{id}/stats`).
    r_stats = await api.get(
        f"/api/v1/organizations/{org.id}/branches/{branch.id}/rdv/stats",
        headers=headers,
    )
    assert r_stats.status_code == 200, r_stats.text
    stats = r_stats.json()["data"]
    assert stats["total"] == 0 and "completion_rate" in stats

    # 7. Alias historique `/branches/{id}/generate` toujours actif et non déprécié.
    r_legacy = await api.post(
        f"/api/v1/organizations/{org.id}/branches/{branch.id}/generate",
        params={"service_id": service.id},
        json={"date": (date.today() + timedelta(days=5)).isoformat(), "start_time": "08:00", "end_time": "08:30"},
        headers=headers,
    )
    assert r_legacy.status_code == 201, r_legacy.text


@pytest.mark.asyncio
async def test_visiteur_liste_slots_et_dates_disponibles(api, db_session):
    org, branch, service, admin = await _world(db_session)
    branch.timezone = "Africa/Bujumbura"
    branch.latitude, branch.longitude = -3.3614, 29.3599
    await db_session.commit()

    client_user = await make_user(db_session)
    headers_c = auth(client_user)
    tomorrow = date.today() + timedelta(days=1)

    # Un créneau publié, un brouillon non publié.
    r1 = await api.post(
        f"/api/v1/organizations/{org.id}/branches/{branch.id}/slots",
        json={"service_id": service.id, "date": tomorrow.isoformat(), "start_time": "09:30", "end_time": "10:00", "capacity": 2, "published": True},
        headers=auth(admin),
    )
    assert r1.status_code == 201, r1.text
    pub_slot = r1.json()["data"]
    r2 = await api.post(
        f"/api/v1/organizations/{org.id}/branches/{branch.id}/slots",
        json={"service_id": service.id, "date": tomorrow.isoformat(), "start_time": "11:00", "end_time": "11:30", "capacity": 2, "published": False},
        headers=auth(admin),
    )
    assert r2.status_code == 201

    # URL exacte actuellement appelée par `ApiSlotService.availableSlots` (mobile).
    r_vis = await api.get(
        f"/api/v1/organizations/{org.id}/agencies/{branch.id}/services/{service.id}/slots",
        params={"date": tomorrow.isoformat()},
        headers=headers_c,
    )
    assert r_vis.status_code == 200, r_vis.text
    data = r_vis.json()["data"]
    assert len(data) == 1, "le brouillon non publié ne doit pas sortir chez le visiteur"
    s = data[0]
    assert s["agency_id"] == branch.id and s["service_id"] == service.id
    assert s["start_at"].endswith("+02:00"), f"start_at doit porter l'offset de Bujumbura : {s['start_at']}"
    assert s["duration_minutes"] == 30 and s["remaining"] == 2 and s["available"] is True
    assert s["status"] == "available"

    # Le staff voit aussi le brouillon.
    r_staff = await api.get(
        f"/api/v1/organizations/{org.id}/branches/{branch.id}/slots",
        params={"date": tomorrow.isoformat(), "service_id": service.id},
        headers=auth(admin),
    )
    assert len(r_staff.json()["data"]) == 2

    # B-06 : jours disponibles sur le mois et mois vide → listes vides, JAMAIS null.
    month = tomorrow.strftime("%Y-%m")
    r_m = await api.get(
        f"/api/v1/organizations/{org.id}/agencies/{branch.id}/services/{service.id}/slots/available-dates",
        params={"month": month},
        headers=headers_c,
    )
    assert r_m.status_code == 200
    payload = r_m.json()["data"]
    assert tomorrow.isoformat() in payload["available_dates"]
    assert payload["counts"][tomorrow.isoformat()] == 1

    r_empty = await api.get(
        f"/api/v1/organizations/{org.id}/agencies/{branch.id}/services/{service.id}/slots/available-dates",
        params={"month": "2031-02"},
        headers=headers_c,
    )
    assert r_empty.status_code == 200
    assert r_empty.json()["data"]["available_dates"] == []
    assert r_empty.json()["data"]["counts"] == {}


@pytest.mark.asyncio
async def test_reservation_visiteur_confirmee_direct_idempotente_et_prefill(api, db_session):
    org, branch, service, admin = await _world(db_session)
    client_user = await make_user(db_session, name="Jeanne Niyonsaba")
    headers_c = auth(client_user)
    tomorrow = date.today() + timedelta(days=3)

    r_gen = await api.post(
        f"/api/v1/organizations/{org.id}/branches/{branch.id}/slots/generate",
        json={"service_id": service.id, "date": tomorrow.isoformat(), "start_time": "09:00", "end_time": "09:30", "step_minutes": 30, "capacity": 5},
        headers=auth(admin),
    )
    slot_id = r_gen.json()["data"][0]["id"]

    # 1. URL mobile historique + `visitor_label` + `Idempotency-Key` → `confirmed` immédiat.
    url = f"/api/v1/organizations/{org.id}/agencies/{branch.id}/services/{service.id}/slots/{slot_id}/bookings"
    r1 = await api.post(url, json={"visitor_label": "Jeanne N."}, headers={**headers_c, "Idempotency-Key": "mob-123"})
    assert r1.status_code == 201, r1.text
    b1 = r1.json()["data"]
    assert b1["status"] == "confirmed"
    assert b1["reference_code"] and b1["reference_code"].startswith("RDV-")
    assert b1["org_id"] == org.id and b1["agency_id"] == branch.id
    assert b1["visitor_label"] == "Jeanne N." and b1["customer_name"] == "Jeanne N."
    assert b1["slot_start_at"] and b1["slot_start_at"].endswith("+02:00")
    assert b1["expires_at"] is None  # confirmé direct : pas de TTL d'attente

    # 2. Rejeu réseau avec la même clé → MÊME réservation, pas de place consommée en plus.
    r2 = await api.post(url, json={"visitor_label": "Jeanne N."}, headers={**headers_c, "Idempotency-Key": "mob-123"})
    assert r2.status_code == 201
    assert r2.json()["data"]["id"] == b1["id"]
    assert await db_session.scalar(select(func.count(Booking.id)).where(Booking.slot_id == slot_id)) == 1
    slot = await db_session.get(Slot, slot_id)
    assert slot.booked_count == 1

    # 3. Règle §4.5 : un second RDV actif sur le MÊME service est refusé (409).
    r_dup = await api.post(url, json={}, headers=headers_c)
    assert r_dup.status_code == 409 and r_dup.json()["detail"]["code"] == "BOOKING_ALREADY_ACTIVE"

    # Sans nom, le pré-remplissage depuis le profil fonctionne sur un AUTRE service.
    service2 = await make_service(db_session, org.id, branch.id, prefix="B", name="Retrait")
    r_gen2 = await api.post(
        f"/api/v1/organizations/{org.id}/branches/{branch.id}/slots",
        json={"service_id": service2.id, "date": tomorrow.isoformat(), "start_time": "11:00", "end_time": "11:30", "capacity": 2},
        headers=auth(admin),
    )
    slot2_id = r_gen2.json()["data"]["id"]
    url2 = f"/api/v1/organizations/{org.id}/agencies/{branch.id}/services/{service2.id}/slots/{slot2_id}/bookings"
    r3 = await api.post(url2, json={}, headers=headers_c)
    assert r3.status_code == 201, r3.text
    assert r3.json()["data"]["customer_name"] == "Jeanne Niyonsaba"

    # 4. « Mes RDV » : route org historique + route cross-org `/bookings/mine`.
    # Ajout d'un RDV dans une AUTRE institution pour vérifier le cross-org réel.
    org2 = await make_org(db_session)
    admin2 = await make_staff(db_session, org2.id, UserRole.ADMIN_ORG)
    branch2 = await make_branch(db_session, org2.id)
    service3 = await make_service(db_session, org2.id, branch2.id)
    r_s3 = await api.post(
        f"/api/v1/organizations/{org2.id}/branches/{branch2.id}/slots",
        json={"service_id": service3.id, "date": tomorrow.isoformat(), "start_time": "10:00", "end_time": "10:30", "capacity": 1},
        headers=auth(admin2),
    )
    s3_id = r_s3.json()["data"]["id"]
    r_b3 = await api.post(
        f"/api/v1/organizations/{org2.id}/branches/{branch2.id}/slots/{s3_id}/bookings",
        json={"customer_name": "Jeanne N."},
        headers=headers_c,
    )
    assert r_b3.status_code == 201

    r_mine_org = await api.get(f"/api/v1/organizations/{org.id}/bookings/mine", headers=headers_c)
    assert r_mine_org.status_code == 200 and len(r_mine_org.json()["data"]) == 2
    r_mine_all = await api.get("/api/v1/bookings/mine", headers=headers_c)
    assert r_mine_all.status_code == 200 and len(r_mine_all.json()["data"]) == 3


@pytest.mark.asyncio
async def test_409_codes_metier_annulation_et_reouverture_capacite(api, db_session):
    org, branch, service, admin = await _world(db_session)
    alice = await make_user(db_session)
    bob = await make_user(db_session)
    tomorrow = date.today() + timedelta(days=2)

    r_gen = await api.post(
        f"/api/v1/organizations/{org.id}/branches/{branch.id}/slots",
        json={"service_id": service.id, "date": tomorrow.isoformat(), "start_time": "10:00", "end_time": "10:30", "capacity": 1},
        headers=auth(admin),
    )
    slot_id = r_gen.json()["data"]["id"]
    book_url = f"/api/v1/organizations/{org.id}/branches/{branch.id}/slots/{slot_id}/bookings"

    r_a = await api.post(book_url, json={"customer_name": "Alice"}, headers=auth(alice))
    assert r_a.status_code == 201 and r_a.json()["data"]["status"] == "confirmed"
    b_id = r_a.json()["data"]["id"]

    # Créneau plein → 409 JSON `detail.code == "SLOT_FULL"` (mobile & web lisibles).
    r_b = await api.post(book_url, json={"customer_name": "Bob"}, headers=auth(bob))
    assert r_b.status_code == 409
    assert r_b.json()["detail"]["code"] == "SLOT_FULL"

    # Le visiteur voit le créneau complet mais non réservable (`available=False`, `remaining=0`).
    r_vis = await api.get(
        f"/api/v1/organizations/{org.id}/agencies/{branch.id}/services/{service.id}/slots",
        params={"date": tomorrow.isoformat()},
        headers=auth(bob),
    )
    vis_slot = next(s for s in r_vis.json()["data"] if s["id"] == slot_id)
    assert vis_slot["available"] is False and vis_slot["remaining"] == 0

    # IDOR : Bob ne lit ni n'annule le RDV d'Alice (404 uniforme).
    assert (await api.get(f"/api/v1/organizations/{org.id}/bookings/{b_id}", headers=auth(bob))).status_code == 404
    assert (await api.post(f"/api/v1/organizations/{org.id}/bookings/{b_id}/cancel", json={}, headers=auth(bob))).status_code == 404

    # Alice annule via la route org exacte du mobile avec `reason`.
    r_cancel = await api.post(
        f"/api/v1/organizations/{org.id}/bookings/{b_id}/cancel",
        json={"reason": "Empêchement"},
        headers=auth(alice),
    )
    assert r_cancel.status_code == 200, r_cancel.text
    cancelled = r_cancel.json()["data"]
    assert cancelled["status"] == "cancelled"
    assert cancelled["cancel_reason"] == "Empêchement" and cancelled["cancelled_at"]

    # Second cancel → 409 `BOOKING_NOT_CANCELLABLE` sans libérer une 2ᵉ fois.
    r_cancel2 = await api.post(f"/api/v1/organizations/{org.id}/bookings/{b_id}/cancel", headers=auth(alice))
    assert r_cancel2.status_code == 409 and r_cancel2.json()["detail"]["code"] == "BOOKING_NOT_CANCELLABLE"

    # La place est réellement rendue → Bob peut maintenant réserver.
    r_b2 = await api.post(book_url, json={"customer_name": "Bob"}, headers=auth(bob))
    assert r_b2.status_code == 201
    slot = await db_session.get(Slot, slot_id)
    await db_session.refresh(slot)
    assert slot.booked_count == 1 and slot.status == SlotStatus.BOOKED


@pytest.mark.asyncio
async def test_transitions_staff_booking_complet_et_perimetre_branche(api, db_session):
    org, branch_a, service, admin = await _world(db_session)
    branch_b = await make_branch(db_session, org.id, name="Agence B")
    sup_b = await make_staff(db_session, org.id, UserRole.SUPERVISOR, branch_b.id)
    agent_a = await make_staff(db_session, org.id, UserRole.AGENT, branch_a.id)
    client_user = await make_user(db_session)
    tomorrow = date.today() + timedelta(days=2)

    r_s = await api.post(
        f"/api/v1/organizations/{org.id}/branches/{branch_a.id}/slots",
        json={"service_id": service.id, "date": tomorrow.isoformat(), "start_time": "09:00", "end_time": "09:30", "capacity": 5},
        headers=auth(admin),
    )
    slot_id = r_s.json()["data"]["id"]

    # Service avec validation staff requise → réservation `pending` + `expires_at` TTL.
    service.booking_requires_confirmation = True
    await db_session.commit()
    r_b = await api.post(
        f"/api/v1/organizations/{org.id}/branches/{branch_a.id}/slots/{slot_id}/bookings",
        json={"visitor_label": "Client Attente"},
        headers=auth(client_user),
    )
    assert r_b.status_code == 201
    pending_b = r_b.json()["data"]
    assert pending_b["status"] == "pending" and pending_b["expires_at"]

    # Superviseur de la branche B → 403 sur le RDV de la branche A.
    url_trans = f"/api/v1/organizations/{org.id}/branches/{branch_a.id}/bookings/{pending_b['id']}"
    assert (await api.post(f"{url_trans}/confirm", headers=auth(sup_b))).status_code == 403
    # AGENT sans permission explicite `rdv` write → 403.
    assert (await api.post(f"{url_trans}/confirm", headers=auth(agent_a))).status_code == 403

    # Admin org : confirm → `remind` (rappel réellement persisté et notifié) → complete.
    r_conf = await api.post(f"{url_trans}/confirm", headers=auth(admin))
    assert r_conf.status_code == 200
    confirmed = r_conf.json()["data"]
    # `tonde-web` attend un objet `Booking` complet sur toutes les transitions.
    for key in ("id", "date", "customer_name", "customer_email", "notes", "updated_at", "status"):
        assert key in confirmed
    assert confirmed["status"] == "confirmed" and confirmed["expires_at"] is None

    r_rem = await api.post(f"{url_trans}/remind", headers=auth(admin))
    assert r_rem.status_code == 200
    reminded = r_rem.json()["data"]
    assert reminded["reminder_sent_at"] and "customer_name" in reminded
    notif_count = await db_session.scalar(
        select(func.count(Notification.id)).where(
            Notification.user_id == client_user.id,
            Notification.ticket_id.is_(None),
            Notification.title.like("%Rappel%"),
        )
    )
    assert notif_count and notif_count >= 1

    r_comp = await api.post(f"{url_trans}/complete", headers=auth(admin))
    assert r_comp.status_code == 200 and r_comp.json()["data"]["status"] == "completed"

    # Listing staff `/bookings` et alias `/agencies/{id}/bookings` avec filtre date = date du RDV.
    r_list = await api.get(
        f"/api/v1/organizations/{org.id}/branches/{branch_a.id}/bookings",
        params={"date": tomorrow.isoformat(), "status": "completed"},
        headers=auth(admin),
    )
    assert r_list.status_code == 200 and len(r_list.json()["data"]) == 1
    r_ag = await api.get(
        f"/api/v1/organizations/{org.id}/agencies/{branch_a.id}/bookings",
        headers=auth(admin),
    )
    assert r_ag.status_code == 200 and len(r_ag.json()["data"]) == 1


@pytest.mark.asyncio
async def test_suppression_slot_sure_et_module_desactive(api, db_session):
    org, branch, service, admin = await _world(db_session)
    client_user = await make_user(db_session)
    tomorrow = date.today() + timedelta(days=4)

    r_s = await api.post(
        f"/api/v1/organizations/{org.id}/branches/{branch.id}/slots",
        json={"service_id": service.id, "date": tomorrow.isoformat(), "start_time": "09:00", "end_time": "09:30", "capacity": 1},
        headers=auth(admin),
    )
    slot_id = r_s.json()["data"]["id"]
    r_b = await api.post(
        f"/api/v1/organizations/{org.id}/branches/{branch.id}/slots/{slot_id}/bookings",
        json={"customer_name": "Client Sûr"},
        headers=auth(client_user),
    )
    b_id = r_b.json()["data"]["id"]
    slot_url = f"/api/v1/organizations/{org.id}/branches/{branch.id}/slots/{slot_id}"

    # Suppression d'un créneau avec réservation active → 409 `SLOT_HAS_ACTIVE_BOOKINGS`.
    r_del = await api.delete(slot_url, headers=auth(admin))
    assert r_del.status_code == 409 and r_del.json()["detail"]["code"] == "SLOT_HAS_ACTIVE_BOOKINGS"

    # Annulation par le staff puis suppression → fermeture douce, ligne booking CONSERVÉE.
    r_c = await api.post(f"/api/v1/organizations/{org.id}/branches/{branch.id}/bookings/{b_id}/cancel", json={}, headers=auth(admin))
    assert r_c.status_code == 200 and r_c.json()["data"]["status"] == "cancelled"
    r_del2 = await api.delete(slot_url, headers=auth(admin))
    assert r_del2.status_code == 200 and r_del2.json()["data"]["soft_closed"] is True
    assert await db_session.get(Booking, b_id) is not None, "l'historique de réservation ne doit pas être effacé"

    # Désactivation du module `slots` → staff et visiteur refusés en 403 `MODULE_DISABLED`.
    db_session.add(OrgModule(org_id=org.id, module_id="slots", enabled=False))
    await db_session.commit()
    r_mod_staff = await api.get(
        f"/api/v1/organizations/{org.id}/branches/{branch.id}/slots",
        params={"date": tomorrow.isoformat(), "service_id": service.id},
        headers=auth(admin),
    )
    assert r_mod_staff.status_code == 403 and r_mod_staff.json()["detail"]["code"] == "MODULE_DISABLED"
    r_mod_vis = await api.get(
        f"/api/v1/organizations/{org.id}/agencies/{branch.id}/services/{service.id}/slots",
        params={"date": tomorrow.isoformat()},
        headers=auth(client_user),
    )
    assert r_mod_vis.status_code == 403 and r_mod_vis.json()["detail"]["code"] == "MODULE_DISABLED"


@pytest.mark.asyncio
async def test_expiration_pending_ttl_et_rappels_idempotents(db_session):
    from tests.test_ticket_service import _create_test_agency, _create_test_org, _create_test_service
    from app.schemas.slot import BookingCreateRequest

    org = await _create_test_org(db_session)
    branch = await _create_test_agency(db_session, org.id)
    service = await _create_test_service(db_session, branch.id, org.id)
    client_user = await make_user(db_session)
    now = datetime.now(timezone.utc)

    svc = BookingService(db_session)
    tomorrow = date.today() + timedelta(days=1)
    from app.models.slot import Slot as SlotModel
    slot_ttl = SlotModel(org_id=org.id, branch_id=branch.id, service_id=service.id, date=tomorrow, start_time="14:00", end_time="14:30", capacity=2, booked_count=1, status="BOOKED")
    slot_rem = SlotModel(org_id=org.id, branch_id=branch.id, service_id=service.id, date=tomorrow, start_time="15:00", end_time="15:30", capacity=2, booked_count=1, status="BOOKED")
    db_session.add_all([slot_ttl, slot_rem])
    await db_session.commit()

    b_ttl = Booking(
        org_id=org.id, branch_id=branch.id, service_id=service.id, slot_id=slot_ttl.id,
        date=tomorrow, user_id=client_user.id, customer_name="TTL", status=BookingStatus.PENDING,
        expires_at=now - timedelta(minutes=5),
    )
    db_session.add(b_ttl)
    await db_session.commit()

    expired1 = await svc.expire_due_pending(now=now)
    assert [b.id for b in expired1] == [b_ttl.id]
    expired2 = await svc.expire_due_pending(now=now)
    assert expired2 == []
    await db_session.refresh(b_ttl)
    assert b_ttl.status == BookingStatus.CANCELLED and b_ttl.cancel_reason == "pending_expired"
    await db_session.refresh(slot_ttl)
    assert slot_ttl.booked_count == 0 and slot_ttl.status.value == "available"


@pytest.mark.asyncio
async def test_rappels_automatiques_maintenance_une_seule_fois(db_session):
    from app.models.branch import Branch
    from app.services.booking_notifications import run_booking_maintenance
    from app.services.rdv_serializers import branch_timezone_name, slot_local_bounds
    from tests.test_ticket_service import _create_test_agency, _create_test_org, _create_test_service

    org = await _create_test_org(db_session)
    branch = await _create_test_agency(db_session, org.id)
    service = await _create_test_service(db_session, branch.id, org.id)
    client_user = await make_user(db_session)

    # Créneau dans 45 minutes (dans la fenêtre de rappel de 120 min).
    tz = ZoneInfo(branch_timezone_name(branch))
    start_local = datetime.now(tz) + timedelta(minutes=45)
    slot = Slot(
        org_id=org.id, branch_id=branch.id, service_id=service.id,
        date=start_local.date(), start_time=start_local.strftime("%H:%M"),
        end_time=(start_local + timedelta(minutes=30)).strftime("%H:%M"),
        capacity=2, booked_count=1, status=SlotStatus.BOOKED,
    )
    db_session.add(slot)
    await db_session.flush()
    booking = Booking(
        org_id=org.id, branch_id=branch.id, service_id=service.id, slot_id=slot.id,
        date=slot.date, user_id=client_user.id, customer_name="Rappel Auto", status=BookingStatus.CONFIRMED,
    )
    db_session.add(booking)
    await db_session.commit()

    first = await run_booking_maintenance(db_session)
    second = await run_booking_maintenance(db_session)
    assert first["booking_reminders"] == 1
    assert second["booking_reminders"] == 0
    await db_session.refresh(booking)
    assert booking.reminder_sent_at is not None
    in_app = await db_session.scalar(
        select(func.count(Notification.id)).where(
            Notification.user_id == client_user.id,
            Notification.ticket_id.is_(None),
        )
    )
    assert in_app == 1
