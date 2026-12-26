"""Tests HTTP E2E — Lot B Tâche 3 : règles fériés, fermetures, horaires spéciaux, absences."""
from __future__ import annotations

from datetime import date, timedelta

import pytest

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


def _future_day(offset: int = 10) -> date:
    return date.today() + timedelta(days=offset)


async def _seed(db):
    org = await make_org(db)
    br = await make_branch(db, org.id, name="Agence Rules")
    svc = await make_service(db, org.id, br.id, name="Guichet spécial")
    admin = await make_staff(db, org.id, UserRole.ADMIN_ORG)
    client = await make_user(db)
    await db.commit()
    return org, br, svc, admin, client


def _rules_url(org_id: str, branch_id: str) -> str:
    return f"/api/v1/organizations/{org_id}/branches/{branch_id}/slot-rules"


def _gen_url(org_id: str, branch_id: str) -> str:
    return f"/api/v1/organizations/{org_id}/branches/{branch_id}/slots/generate"


async def _generate(api_client, org_id, branch_id, service_id, admin, day: date, start="09:00", end="11:00", duration=30, resource_id=None):
    payload = {
        "service_id": service_id,
        "date": day.isoformat(),
        "start_time": start,
        "end_time": end,
        "step_minutes": duration,
        "capacity": 2,
    }
    if resource_id is not None:
        payload["resource_id"] = resource_id
    r = await api_client.post(_gen_url(org_id, branch_id), json=payload, headers=auth(admin))
    assert r.status_code == 201, r.text
    return r.json()["data"]


@pytest.mark.asyncio
async def test_holiday_exclut_la_generation_et_le_listing_visiteur_reste_materialise(api, db_session):
    org, br, svc, admin, client = await _seed(db_session)
    d_hol = _future_day(10)
    d_next = _future_day(11)

    r = await api.post(
        _rules_url(org.id, br.id),
        json={"rule_type": "holiday", "start_date": d_hol.isoformat(), "label": "Fête nationale"},
        headers=auth(admin),
    )
    assert r.status_code == 201, r.text
    assert r.json()["data"]["rule_type"] == "holiday"
    assert r.json()["data"]["end_date"] == d_hol.isoformat()

    # Jour férié → aucun créneau généré.
    slots_hol = await _generate(api, org.id, br.id, svc.id, admin, d_hol)
    assert slots_hol == []

    # Le lendemain n'est pas touché : 09:00→10:00 par pas de 30 = 2 créneaux.
    slots_next = await _generate(api, org.id, br.id, svc.id, admin, d_next, "09:00", "10:00")
    assert [s["start_time"] for s in slots_next] == ["09:00", "09:30"]

    # Listing visiteur : consomme les matérialisés, n'expose pas les règles.
    v_hol = await api.get(
        f"/api/v1/organizations/{org.id}/agencies/{br.id}/services/{svc.id}/slots",
        params={"date": d_hol.isoformat()},
        headers=auth(client),
    )
    assert v_hol.status_code == 200, v_hol.text
    assert v_hol.json()["data"] == []

    v_next = await api.get(
        f"/api/v1/organizations/{org.id}/agencies/{br.id}/services/{svc.id}/slots",
        params={"date": d_next.isoformat()},
        headers=auth(client),
    )
    assert len(v_next.json()["data"]) == 2

    # Le client ne peut pas consulter le CRUD des règles.
    r_client = await api.get(_rules_url(org.id, br.id), headers=auth(client))
    assert r_client.status_code == 403


@pytest.mark.asyncio
async def test_closure_ferme_les_non_reserves_et_preserve_les_reservations_existantes(api, db_session):
    org, br, svc, admin, client = await _seed(db_session)
    target = _future_day(12)
    slots = await _generate(api, org.id, br.id, svc.id, admin, target, "09:00", "10:00", duration=30)
    assert len(slots) == 2

    # Un visiteur réserve le 09:00.
    booked_id = slots[0]["id"]
    rb = await api.post(
        f"/api/v1/organizations/{org.id}/agencies/{br.id}/services/{svc.id}/slots/{booked_id}/bookings",
        json={"visitor_label": "Client A"},
        headers=auth(client),
    )
    assert rb.status_code == 201, rb.text

    # Fermeture exceptionnelle de l'agence sur ce jour.
    rc = await api.post(
        _rules_url(org.id, br.id),
        json={"rule_type": "closure", "start_date": target.isoformat(), "label": "Fermeture exceptionnelle"},
        headers=auth(admin),
    )
    assert rc.status_code == 201, rc.text
    assert rc.json()["closed_unbooked_slots"] == 1

    # Vue staff : les 2 créneaux existent toujours, le réservé est intact, l'autre fermé.
    ls = await api.get(
        f"/api/v1/organizations/{org.id}/branches/{br.id}/slots",
        params={"date": target.isoformat(), "service_id": svc.id},
        headers=auth(admin),
    )
    assert ls.status_code == 200, ls.text
    by_id = {s["id"]: s for s in ls.json()["data"]}
    assert by_id[booked_id]["status"] != "closed"
    other_id = slots[1]["id"]
    assert by_id[other_id]["status"] == "closed"

    # Le créneau réservé reste visible au visiteur ; le fermé disparaît du listing.
    vis = await api.get(
        f"/api/v1/organizations/{org.id}/agencies/{br.id}/services/{svc.id}/slots",
        params={"date": target.isoformat()},
        headers=auth(client),
    )
    ids_vis = [s["id"] for s in vis.json()["data"]]
    assert booked_id in ids_vis
    assert other_id not in ids_vis

    # La réservation existante n'a pas été annulée.
    rb_detail = await api.get(
        f"/api/v1/organizations/{org.id}/bookings/{rb.json()['data']['id']}",
        headers=auth(client),
    )
    assert rb_detail.status_code == 200, rb_detail.text
    assert rb_detail.json()["data"]["status"] in ("confirmed", "pending")


@pytest.mark.asyncio
async def test_absence_ressource_requise_et_exclusion_ciblee(api, db_session):
    org, br, svc, admin, _ = await _seed(db_session)
    day = _future_day(13)

    # Sans resource_id → refus de validation (422).
    bad = await api.post(
        _rules_url(org.id, br.id),
        json={"rule_type": "absence", "start_date": day.isoformat()},
        headers=auth(admin),
    )
    assert bad.status_code == 422

    # Matérialiser : res-A 09:00-10:00, res-B 10:00-11:00, collectif 11:00-12:00.
    s_a = await _generate(api, org.id, br.id, svc.id, admin, day, "09:00", "10:00", 30, resource_id="res-A")
    s_b = await _generate(api, org.id, br.id, svc.id, admin, day, "10:00", "11:00", 30, resource_id="res-B")
    s_c = await _generate(api, org.id, br.id, svc.id, admin, day, "11:00", "12:00", 30)
    assert len(s_a) == 2 and len(s_b) == 2 and len(s_c) == 2

    # Absence matinale de res-A sur 09:30-10:00 seulement (plage partielle).
    r = await api.post(
        _rules_url(org.id, br.id),
        json={
            "rule_type": "absence",
            "resource_id": "res-A",
            "start_date": day.isoformat(),
            "start_time": "09:30",
            "end_time": "10:00",
            "label": "Congé Dr A",
        },
        headers=auth(admin),
    )
    assert r.status_code == 201, r.text
    assert r.json()["closed_unbooked_slots"] == 1

    # Génération pour res-A sur 12:00-13:00 : exclue car la règle absence existe ?
    # Non : la règle est limitée à 09:30-10:00. On élargit à journée entière pour tester l'exclusion.
    r_full = await api.patch(
        f"{_rules_url(org.id, br.id)}/{r.json()['data']['id']}",
        json={"start_time": None, "end_time": None},
        headers=auth(admin),
    )
    # `exclude_unset` conserve None explicite : la règle passe en absence journée entière.
    assert r_full.status_code == 200, r_full.text

    blocked_gen = await _generate(api, org.id, br.id, svc.id, admin, day, "12:00", "13:00", 30, resource_id="res-A")
    assert blocked_gen == []

    other_res_gen = await _generate(api, org.id, br.id, svc.id, admin, day, "13:00", "14:00", 30, resource_id="res-B")
    assert len(other_res_gen) == 2
    collective_gen = await _generate(api, org.id, br.id, svc.id, admin, day, "14:00", "15:00", 30)
    assert len(collective_gen) == 2


@pytest.mark.asyncio
async def test_special_hours_union_fenetres_et_recurrence_weekdays(api, db_session):
    org, br, svc, admin, _ = await _seed(db_session)
    day = _future_day(14)
    weekday = day.weekday()

    # Deux fenêtres spéciales : 09:00-12:00 et 14:00-17:00, uniquement ce jour de semaine.
    for start, end in (("09:00", "12:00"), ("14:00", "17:00")):
        r = await api.post(
            _rules_url(org.id, br.id),
            json={
                "rule_type": "special_hours",
                "start_date": day.isoformat(),
                "end_date": day.isoformat(),
                "weekdays": [weekday],
                "start_time": start,
                "end_time": end,
            },
            headers=auth(admin),
        )
        assert r.status_code == 201, r.text

    generated = await _generate(api, org.id, br.id, svc.id, admin, day, "08:00", "18:00", 60)
    starts = sorted(s["start_time"] for s in generated)
    assert starts == ["09:00", "10:00", "11:00", "14:00", "15:00", "16:00"]

    # Fermeture partielle 10:00-11:00 → ferme le créneau 10:00 matérialisé non réservé.
    rc = await api.post(
        _rules_url(org.id, br.id),
        json={
            "rule_type": "closure",
            "start_date": day.isoformat(),
            "start_time": "10:00",
            "end_time": "11:00",
        },
        headers=auth(admin),
    )
    assert rc.status_code == 201, rc.text
    assert rc.json()["closed_unbooked_slots"] == 1

    # Férié filtré sur un AUTRE jour de semaine → ne bloque pas `day`.
    rh = await api.post(
        _rules_url(org.id, br.id),
        json={
            "rule_type": "holiday",
            "start_date": day.isoformat(),
            "end_date": day.isoformat(),
            "weekdays": [(weekday + 1) % 7],
        },
        headers=auth(admin),
    )
    assert rh.status_code == 201, rh.text
    # extra_day a le même weekday que `day` : il est hors plage des special_hours
    # et ne correspond pas au weekday du férié → grille normale (1 créneau 1h).
    extra_day = day + timedelta(days=7)
    gen_same = await _generate(api, org.id, br.id, svc.id, admin, extra_day, "09:00", "10:00", 60)
    assert len(gen_same) == 1


@pytest.mark.asyncio
async def test_multi_tenant_isolation_desactivation_et_suppression(api, db_session):
    org, br, svc, admin, _ = await _seed(db_session)
    org2 = await make_org(db_session)
    br2 = await make_branch(db_session, org2.id, name="Autre agence")
    admin2 = await make_staff(db_session, org2.id, UserRole.ADMIN_ORG)
    await db_session.commit()

    target = _future_day(15)
    r = await api.post(
        _rules_url(org.id, br.id),
        json={"rule_type": "holiday", "start_date": target.isoformat(), "label": "Férié"},
        headers=auth(admin),
    )
    assert r.status_code == 201
    rule_id = r.json()["data"]["id"]

    # Un admin d'une autre org ne voit/modifie/supprime pas la règle (isolation stricte).
    url_foreign = f"/api/v1/organizations/{org2.id}/branches/{br2.id}/slot-rules"
    assert (await api.get(_rules_url(org.id, br.id), headers=auth(admin2))).status_code in (403, 404)
    assert (await api.get(url_foreign, headers=auth(admin2))).status_code == 200
    assert (await api.patch(
        f"{_rules_url(org.id, br.id)}/{rule_id}",
        json={"is_active": False},
        headers=auth(admin2),
    )).status_code in (403, 404)
    assert (await api.delete(f"{_rules_url(org.id, br.id)}/{rule_id}", headers=auth(admin2))).status_code in (403, 404)

    # Le propriétaire désactive la règle → la génération redevient possible.
    rp = await api.patch(
        f"{_rules_url(org.id, br.id)}/{rule_id}",
        json={"is_active": False},
        headers=auth(admin),
    )
    assert rp.status_code == 200 and rp.json()["data"]["is_active"] is False
    assert len(await _generate(api, org.id, br.id, svc.id, admin, target)) == 4

    # Suppression de la règle → liste vide.
    rd = await api.delete(f"{_rules_url(org.id, br.id)}/{rule_id}", headers=auth(admin))
    assert rd.status_code == 200
    ls = await api.get(_rules_url(org.id, br.id), headers=auth(admin))
    assert ls.json()["data"] == []
