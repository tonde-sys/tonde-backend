"""Lot découverte client (Lot 1) — vitrine publique des institutions et créneaux.

Aucune migration : toutes ces informations existent déjà en base et ne sont que
des données publiques rédigées par l'institution (présentation, logo, horaires).
"""
from __future__ import annotations

from datetime import date, timedelta

import pytest

from app.models.user import UserRole
from tests.http_helpers import (  # noqa: F401  (fixtures importées par nom)
    api,
    auth,
    make_branch,
    make_org,
    make_service,
    make_staff,
    make_user,
    real_redis,
)


@pytest.mark.asyncio
async def test_public_organizations_and_branches_exposent_vitrine(api, db_session):
    org = await make_org(db_session)
    org.description = "Banque de proximité : comptes, épargne et crédits habitat."
    org.logo_url = "https://cdn.example.com/logo-banque.png"
    org.invitation_code = "SECRET-CODE-123"
    branch = await make_branch(db_session, org.id, name="Agence Centrale")
    branch.description = "Ouverture du lundi au vendredi."
    branch.operating_hours = {
        "monday": {"open": "08:00", "close": "16:30"},
        "tuesday": {"open": "08:00", "close": "16:30"},
    }
    branch.logo_url = "https://cdn.example.com/agence-centrale.png"
    await db_session.commit()

    orgs = (await api.get("/api/v1/public/organizations")).json()["data"]
    mine = next(o for o in orgs if o["id"] == org.id)
    assert mine["description"] == org.description
    assert mine["logo_url"] == "https://cdn.example.com/logo-banque.png"
    assert "invitation_code" not in mine

    branches = (
        await api.get(f"/api/v1/public/organizations/{org.id}/branches")
    ).json()["data"]
    mine_b = next(b for b in branches if b["id"] == branch.id)
    assert mine_b["description"] == "Ouverture du lundi au vendredi."
    assert mine_b["operating_hours"]["monday"] == {"open": "08:00", "close": "16:30"}
    assert mine_b["logo_url"] == "https://cdn.example.com/agence-centrale.png"


@pytest.mark.asyncio
async def test_slots_explorer_expose_logos_descriptions_et_horaires(api, db_session):
    org = await make_org(db_session)
    org.name = "Banque Étoile"
    org.logo_url = "https://cdn.example.com/banque-etoile.png"
    org.description = "Banque nationale."
    branch = await make_branch(db_session, org.id, name="Agence Gitega")
    branch.opens_at = "08:30"
    branch.closes_at = "16:00"
    branch.operating_hours = {"monday": {"open": "08:30", "close": "16:00"}}
    svc = await make_service(db_session, org.id, branch.id, name="Ouverture de compte")
    svc.description = "Compte courant en BIF ou USD."
    svc.requirements = "Carte d'identité\nPhoto passeport"
    admin = await make_staff(db_session, org.id, UserRole.ADMIN_ORG)
    client = await make_user(db_session)
    await db_session.commit()

    target = (date.today() + timedelta(days=2)).isoformat()
    created = await api.post(
        f"/api/v1/organizations/{org.id}/branches/{branch.id}/slots/generate",
        json={
            "service_id": svc.id,
            "date": target,
            "start_time": "09:00",
            "end_time": "10:00",
            "step_minutes": 30,
            "capacity": 2,
        },
        headers=auth(admin),
    )
    assert created.status_code == 201, created.text

    items = (await api.get("/api/v1/slots/explorer?only_published=true", headers=auth(client))).json()["data"]["items"]
    item = next(i for i in items if i["service_id"] == svc.id)
    assert item["organization_logo_url"] == "https://cdn.example.com/banque-etoile.png"
    assert item["organization_description"] == "Banque nationale."
    assert item["service_description"] == "Compte courant en BIF ou USD."
    assert item["requirements"] == "Carte d'identité\nPhoto passeport"
    assert item["opens_at"] == "08:30"
    assert item["closes_at"] == "16:00"
    assert item["operating_hours"]["monday"]["close"] == "16:00"
    assert isinstance(item["is_open"], bool)
    assert "invitation_code" not in item
