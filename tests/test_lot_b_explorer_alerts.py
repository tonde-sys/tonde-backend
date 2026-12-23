"""Tests HTTP E2E Lot B — explorateur groupé de créneaux et alertes de libération."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.models.branch import Branch, Service
from app.models.notification import Notification, NotificationChannel
from app.models.org_module import OrgModule
from app.models.slot import Slot, SlotAlert
from app.models.user import UserRole
from tests.http_helpers import (
    api,  # noqa: F401  (fixture importée par nom)
    real_redis,  # noqa: F401
    auth,
    make_branch,
    make_org,
    make_service,
    make_staff,
    make_user,
)


def _in_2_days_iso() -> str:
    # J+2 garantit un créneau dans le futur quelle que soit l'heure du run CI.
    return (date.today() + timedelta(days=2)).isoformat()


async def _seed_world(db):
    org_bank = await make_org(db)
    org_bank.name = "Banque Étoile"
    org_bank.sector = "bank"
    branch_bank = await make_branch(db, org_bank.id, name="Agence Gitega")
    branch_bank.sector = "bank"
    branch_bank.latitude = -3.427
    branch_bank.longitude = 29.925
    svc_credit = await make_service(db, org_bank.id, branch_bank.id, prefix="C", name="Crédit Habitat")

    org_health = await make_org(db)
    org_health.name = "Hôpital Kira"
    org_health.sector = "hospital"
    branch_health = await make_branch(db, org_health.id, name="Clinique Kira")
    branch_health.sector = "hospital"
    svc_care = await make_service(db, org_health.id, branch_health.id, prefix="M", name="Consultation")

    admin = await make_staff(db, org_bank.id, UserRole.ADMIN_ORG)
    admin_h = await make_staff(db, org_health.id, UserRole.ADMIN_ORG)
    client = await make_user(db)
    await db.commit()
    return org_bank, branch_bank, svc_credit, org_health, branch_health, svc_care, admin, admin_h, client


@pytest.mark.asyncio
async def test_explorer_recherche_accents_secteurs_fenetres_et_module_desactive(api, db_session):
    org_b, br_b, svc_b, org_h, br_h, svc_h, admin, admin_h, client = await _seed_world(db_session)
    target = _in_2_days_iso()

    # Créneaux J+2 pour les deux institutions.
    r = await api.post(
        f"/api/v1/organizations/{org_b.id}/branches/{br_b.id}/slots/generate",
        json={"service_id": svc_b.id, "date": target, "start_time": "09:00", "end_time": "10:00", "step_minutes": 30, "capacity": 2},
        headers=auth(admin),
    )
    assert r.status_code == 201, r.text
    r_h = await api.post(
        f"/api/v1/organizations/{org_h.id}/branches/{br_h.id}/slots/generate",
        json={"service_id": svc_h.id, "date": target, "start_time": "10:00", "end_time": "11:00", "step_minutes": 30, "capacity": 1},
        headers=auth(admin_h),
    )
    assert r_h.status_code == 201, r_h.text

    # Un service universitaire dont le module `slots` est désactivé ne doit PAS apparaître.
    org_u = await make_org(db_session)
    org_u.name = "Université Libre"
    org_u.sector = "university"
    br_u = await make_branch(db_session, org_u.id, name="Campus")
    br_u.sector = "university"
    svc_u = await make_service(db_session, org_u.id, br_u.id, name="Inscription")
    db_session.add(OrgModule(org_id=org_u.id, module_id="slots", enabled=False))
    await db_session.commit()

    headers = auth(client)
    r_all = await api.get("/api/v1/slots/explorer", headers=headers)
    assert r_all.status_code == 200, r_all.text
    payload = r_all.json()["data"]
    items = payload["items"]
    ids = {it["service_id"] for it in items}
    assert svc_b.id in ids and svc_h.id in ids and svc_u.id not in ids

    item_b = next(it for it in items if it["service_id"] == svc_b.id)
    assert item_b["organization_name"] == "Banque Étoile"
    assert item_b["branch_name"] == "Agence Gitega"
    assert item_b["latitude"] == pytest.approx(-3.427)
    assert item_b["longitude"] == pytest.approx(29.925)
    assert item_b["week_count"] >= 2 and item_b["today_count"] == 0
    assert item_b["badge"] == "open_week"
    assert item_b["next_available"]["date"] == target
    assert item_b["next_available"]["start_time"] == "09:00"
    assert "T" in item_b["next_available"]["start_at"]

    # Recherche insensible à la casse ET aux accents (« crédit » vs « CREDIT », « hopital » vs « Hôpital »).
    r_q = await api.get("/api/v1/slots/explorer", params={"q": "credit habitat"}, headers=headers)
    assert {it["service_id"] for it in r_q.json()["data"]["items"]} == {svc_b.id}
    r_q2 = await api.get("/api/v1/slots/explorer", params={"q": "hopital"}, headers=headers)
    assert svc_h.id in {it["service_id"] for it in r_q2.json()["data"]["items"]}
    assert svc_b.id not in {it["service_id"] for it in r_q2.json()["data"]["items"]}

    # Filtre secteur libellé humain (« Banque » / « Santé »).
    r_bank = await api.get("/api/v1/slots/explorer", params={"sector": "Banque"}, headers=headers)
    bank_services = {it["service_id"] for it in r_bank.json()["data"]["items"]}
    assert svc_b.id in bank_services and svc_h.id not in bank_services
    r_sante = await api.get("/api/v1/slots/explorer", params={"sector": "Santé"}, headers=headers)
    sante_services = {it["service_id"] for it in r_sante.json()["data"]["items"]}
    assert svc_h.id in sante_services and svc_b.id not in sante_services

    # `window=today` exclut les créneaux seulement prévus à J+2 ; `org_ids` borne au tenant.
    r_today = await api.get("/api/v1/slots/explorer", params={"window": "today"}, headers=headers)
    today_ids = {it["service_id"] for it in r_today.json()["data"]["items"]}
    assert svc_b.id not in today_ids
    r_org = await api.get(
        "/api/v1/slots/explorer",
        params={"org_ids": f"{org_b.id}"},
        headers=headers,
    )
    assert {it["org_id"] for it in r_org.json()["data"]["items"]} == {org_b.id}

    # Un service sans aucun créneau publié porte le badge « Complet cette semaine ».
    svc_empty = await make_service(db_session, org_b.id, br_b.id, prefix="V", name="Épargne")
    r_empty = await api.get("/api/v1/slots/explorer", params={"q": "Épargne"}, headers=headers)
    rows_empty = r_empty.json()["data"]["items"]
    assert len(rows_empty) == 1 and rows_empty[0]["service_id"] == svc_empty.id
    assert rows_empty[0]["badge"] == "full_week"
    assert rows_empty[0]["badge_label"] == "Complet cette semaine"
    assert rows_empty[0]["next_available"] is None and rows_empty[0]["can_alert"] is True

    # Filtre `only_published=true` exclut le service vide.
    r_op = await api.get("/api/v1/slots/explorer", params={"q": "Épargne", "only_published": True}, headers=headers)
    assert r_op.json()["data"]["items"] == []


@pytest.mark.asyncio
async def test_abonnement_idempotent_reactivation_unsubscribe_et_anti_idor(api, db_session):
    org, br, svc, *_rest, client = await _seed_world(db_session)
    other_client = await make_user(db_session)
    headers = auth(client)
    target = _in_2_days_iso()

    # Date passée → 400 PAST_DATE.
    r_past = await api.post(
        "/api/v1/slot-alerts",
        json={"service_id": svc.id, "target_date": (date.today() - timedelta(days=1)).isoformat()},
        headers=headers,
    )
    assert r_past.status_code == 400 and r_past.json()["detail"]["code"] == "PAST_DATE"

    # Service inconnu → 404.
    r_unknown = await api.post("/api/v1/slot-alerts", json={"service_id": "missing-svc"}, headers=headers)
    assert r_unknown.status_code == 404 and r_unknown.json()["detail"]["code"] == "SERVICE_NOT_FOUND"

    # Création + idempotence (même ligne, même id).
    r1 = await api.post("/api/v1/slot-alerts", json={"service_id": svc.id, "target_date": target}, headers=headers)
    assert r1.status_code == 200, r1.text
    a1 = r1.json()["data"]
    assert a1["active"] is True and a1["available_now"] is False
    r2 = await api.post("/api/v1/slot-alerts", json={"service_id": svc.id, "date": target}, headers=headers)
    assert r2.json()["data"]["id"] == a1["id"]

    # Seconde alerte « n'importe quel jour » (`target_date=None`).
    r_any = await api.post("/api/v1/slot-alerts", json={"service_id": svc.id}, headers=headers)
    a_any = r_any.json()["data"]
    assert a_any["target_date"] is None and a_any["id"] != a1["id"]

    r_list = await api.get("/api/v1/slot-alerts", headers=headers)
    assert r_list.status_code == 200 and len(r_list.json()["data"]) == 2

    # Anti-IDOR : un autre visiteur ne peut pas supprimer mon alerte (404, pas 403 révélateur).
    r_steal = await api.delete(f"/api/v1/slot-alerts/{a1['id']}", headers=auth(other_client))
    assert r_steal.status_code == 404 and r_steal.json()["detail"]["code"] == "SLOT_ALERT_NOT_FOUND"

    # Désactivation puis réactivation sur la même ligne.
    r_del = await api.delete(f"/api/v1/slot-alerts/{a1['id']}", headers=headers)
    assert r_del.status_code == 200 and r_del.json()["data"]["active"] is False
    r_only_active = await api.get("/api/v1/slot-alerts", params={"active_only": True}, headers=headers)
    assert [x["id"] for x in r_only_active.json()["data"]] == [a_any["id"]]

    r_react = await api.post("/api/v1/slot-alerts", json={"service_id": svc.id, "target_date": target}, headers=headers)
    assert r_react.json()["data"]["id"] == a1["id"] and r_react.json()["data"]["active"] is True

    alerts_in_db = (await db_session.scalars(select(SlotAlert).where(SlotAlert.user_id == client.id))).all()
    assert len(alerts_in_db) == 2

    # Module désactivé → 403 MODULE_DISABLED.
    db_session.add(OrgModule(org_id=org.id, module_id="slots", enabled=False))
    await db_session.commit()
    r_mod = await api.post("/api/v1/slot-alerts", json={"service_id": svc.id}, headers=headers)
    assert r_mod.status_code == 403 and r_mod.json()["detail"]["code"] == "MODULE_DISABLED"


@pytest.mark.asyncio
async def test_annulation_declenche_alerte_sans_spam_ni_auto_notification(api, db_session):
    org, br, svc, *_rest, client_b = await _seed_world(db_session)
    client_c = await make_user(db_session)
    admin = await make_staff(db_session, org.id, UserRole.ADMIN_ORG)

    target = _in_2_days_iso()
    r_gen = await api.post(
        f"/api/v1/organizations/{org.id}/branches/{br.id}/slots",
        json={"service_id": svc.id, "date": target, "start_time": "14:00", "end_time": "14:30", "capacity": 1},
        headers=auth(admin),
    )
    assert r_gen.status_code == 201, r_gen.text
    slot_id = r_gen.json()["data"]["id"]

    # B réserve le seul siège → créneau complet.
    r_book = await api.post(
        f"/api/v1/organizations/{org.id}/agencies/{br.id}/services/{svc.id}/slots/{slot_id}/bookings",
        json={"visitor_label": "Client B"},
        headers=auth(client_b),
    )
    assert r_book.status_code == 201, r_book.text
    booking_id = r_book.json()["data"]["id"]

    # C s'abonne (deux alertes qui matchent : spécifique date + toute date) et B s'abonne aussi.
    r_c1 = await api.post("/api/v1/slot-alerts", json={"service_id": svc.id, "target_date": target}, headers=auth(client_c))
    r_c2 = await api.post("/api/v1/slot-alerts", json={"service_id": svc.id}, headers=auth(client_c))
    assert r_c1.json()["data"]["available_now"] is False
    await api.post("/api/v1/slot-alerts", json={"service_id": svc.id}, headers=auth(client_b))

    # B annule → libère la place : C reçoit UNE notification (pas deux), B n'en reçoit PAS.
    r_cancel = await api.post(
        f"/api/v1/organizations/{org.id}/bookings/{booking_id}/cancel",
        json={"reason": "changement de programme"},
        headers=auth(client_b),
    )
    assert r_cancel.status_code == 200, r_cancel.text

    r_notif_c = await api.get("/api/v1/notifications", params={"page_size": 50}, headers=auth(client_c))
    items_c = r_notif_c.json()["data"]["items"]
    alert_notifs_c = [n for n in items_c if n["title"] == "Créneau disponible"]
    assert len(alert_notifs_c) == 1
    assert alert_notifs_c[0]["ticket_id"] is None and alert_notifs_c[0]["type"] == "booking"

    r_notif_b = await api.get("/api/v1/notifications", params={"page_size": 50}, headers=auth(client_b))
    assert not [n for n in r_notif_b.json()["data"]["items"] if n["title"] == "Créneau disponible"]

    # Alertes de C consommées (désactivées + `notified_at` renseigné) → aucune alerte active restante pour C.
    r_active_c = await api.get("/api/v1/slot-alerts", params={"active_only": True}, headers=auth(client_c))
    assert r_active_c.json()["data"] == []

    # Un second événement sur le même créneau (ex. publication d'un autre créneau) ne renvoie PAS
    # d'alerte à C tant qu'il ne s'est pas réabonné ; B (encore abonné) EST notifié de la libération.
    r_gen2 = await api.post(
        f"/api/v1/organizations/{org.id}/branches/{br.id}/slots",
        json={"service_id": svc.id, "date": target, "start_time": "15:00", "end_time": "15:30", "capacity": 1},
        headers=auth(admin),
    )
    assert r_gen2.status_code == 201
    r_notif_c2 = await api.get("/api/v1/notifications", params={"page_size": 50}, headers=auth(client_c))
    assert len([n for n in r_notif_c2.json()["data"]["items"] if n["title"] == "Créneau disponible"]) == 1
    r_notif_b2 = await api.get("/api/v1/notifications", params={"page_size": 50}, headers=auth(client_b))
    assert len([n for n in r_notif_b2.json()["data"]["items"] if n["title"] == "Créneau disponible"]) == 1


@pytest.mark.asyncio
async def test_alerte_push_sans_ticket_id_reprogrammation_et_creneau_non_publie(api, db_session, monkeypatch):
    from app.services.notification_service import fcm_gateway

    org, br, svc, *_rest, client_b = await _seed_world(db_session)
    client_c = await make_user(db_session, fcm_token="fcm-token-test-alert")
    admin = await make_staff(db_session, org.id, UserRole.ADMIN_ORG)
    target = _in_2_days_iso()

    async def _make_slot(hhmm_start: str, hhmm_end: str, published: bool = True):
        r = await api.post(
            f"/api/v1/organizations/{org.id}/branches/{br.id}/slots",
            json={
                "service_id": svc.id, "date": target,
                "start_time": hhmm_start, "end_time": hhmm_end,
                "capacity": 1, "published": published,
            },
            headers=auth(admin),
        )
        assert r.status_code == 201, r.text
        return r.json()["data"]["id"]

    s1 = await _make_slot("08:00", "08:30")
    s2 = await _make_slot("09:00", "09:30")

    # B réserve s1, puis se reprogramme vers s2 → s1 se libère et déclenche l'alerte.
    r_book = await api.post(
        f"/api/v1/organizations/{org.id}/agencies/{br.id}/services/{svc.id}/slots/{s1}/bookings",
        json={"visitor_label": "Client B"},
        headers=auth(client_b),
    )
    booking_id = r_book.json()["data"]["id"]

    sent_pushes: list[dict] = []

    async def _fake_send(token: str, title: str, body: str, data: dict | None = None):
        sent_pushes.append({"token": token, "title": title, "body": body, "data": data})

    monkeypatch.setattr(fcm_gateway, "send_push", _fake_send)

    # C s'abonne : s1 et s2 sont complets/indisponibles ? s2 est libre actuellement → `available_now` True.
    # On consomme d'abord l'alerte « tout de suite » en réservant s2 par un tiers, ou on teste via reprogrammation.
    r_sub = await api.post("/api/v1/slot-alerts", json={"service_id": svc.id, "target_date": target}, headers=auth(client_c))
    assert r_sub.status_code == 200

    # B se reprogramme de s1 vers s2 (s2 passe complet, s1 redevient disponible).
    r_resch = await api.post(
        f"/api/v1/organizations/{org.id}/bookings/{booking_id}/reschedule",
        json={"slot_id": s2},
        headers=auth(client_b),
    )
    assert r_resch.status_code == 200, r_resch.text
    assert len(sent_pushes) == 1
    push_data = sent_pushes[0]["data"]
    assert push_data["type"] == "slot_available"
    assert push_data["slot_id"] == s1 and push_data["service_id"] == svc.id
    assert "ticket_id" not in push_data
    assert push_data["org_id"] == org.id

    # Créneau créé NON publié : n'envoie AUCUNE alerte.
    await api.post("/api/v1/slot-alerts", json={"service_id": svc.id}, headers=auth(client_c))
    s3_unpub = await _make_slot("11:00", "11:30", published=False)
    assert s3_unpub
    assert len(sent_pushes) == 1  # toujours 1 seul push envoyé
    # La publication du créneau via PATCH déclenche l'alerte (créneau désormais réservable).
    r_patch = await api.patch(
        f"/api/v1/organizations/{org.id}/branches/{br.id}/slots/{s3_unpub}",
        json={"published": True},
        headers=auth(admin),
    )
    assert r_patch.status_code == 200, r_patch.text
    assert len(sent_pushes) == 2

    # L'alerte « tout jour » a été consommée par la publication de s3_unpub :
    # il ne reste aucune alerte active pour C.
    r_left = await api.get("/api/v1/slot-alerts", params={"active_only": True}, headers=auth(client_c))
    assert r_left.json()["data"] == []

    # Désabonnement explicite (DELETE) d'une nouvelle inscription → 200 et inactive.
    r_sub2 = await api.post("/api/v1/slot-alerts", json={"service_id": svc.id}, headers=auth(client_c))
    aid2 = r_sub2.json()["data"]["id"]
    r_del = await api.delete(f"/api/v1/slot-alerts/{aid2}", headers=auth(client_c))
    assert r_del.status_code == 200 and r_del.json()["data"]["active"] is False
