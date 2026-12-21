"""Lot B — contrat réel de POST /slots/generate.

`SlotGenerateRequest` ne contient ni intervalle, ni date de fin : cette route
ne peut PAS générer une grille. Elle crée exactement un créneau et le renvoie
dans une liste (le mobile parcourt `data` comme une collection). On verrouille
ce contrat pour éviter qu'un futur refactoring casse le client, et on exige
que la route soit explicitement dépréciée dans OpenAPI — le nom « generate »
est trompeur et doit être clarifié sans casser l'appel existant.

Une vraie génération de grille sera un lot séparé, avec un nouveau schéma.
"""
from __future__ import annotations

import uuid
from datetime import date, timedelta

import pytest

from app.schemas.slot import SlotGenerateRequest
from app.services.slot_service import SlotService
from tests.test_ticket_service import (
    _create_test_agency,
    _create_test_org,
    _create_test_service,
)


@pytest.mark.asyncio
async def test_generate_renvoie_exactement_un_creneau(db_session):
    """Le contrat actuel : une liste d'un seul créneau, pas une grille."""
    org = await _create_test_org(db_session)
    branch = await _create_test_agency(db_session, org.id)
    service = await _create_test_service(db_session, branch.id, org.id)
    target = date.today() + timedelta(days=1)

    slots = await SlotService(db_session).generate_slots(
        org.id, branch.id, service.id,
        SlotGenerateRequest(
            date=target, start_time="09:00", end_time="11:00", capacity=2,
        ),
    )

    assert len(slots) == 1
    assert slots[0].start_time == "09:00"
    assert slots[0].end_time == "11:00"
    assert slots[0].capacity == 2
    assert slots[0].org_id == org.id


def test_route_generate_est_depreciee_dans_openapi():
    """Le nom 'generate' est trompeur : OpenAPI doit le signaler."""
    from app.main import app

    route = next(
        r for r in app.routes
        if getattr(r, "path", "").endswith("/branches/{branch_id}/generate")
    )
    assert route.deprecated is True
    assert "alias" in route.summary.lower() or "dépréci" in route.summary.lower()
