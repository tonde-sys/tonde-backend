"""Rappels « il vous reste 2h / 1h / 30min » calculés sur l'ETA AWTE."""
from unittest.mock import AsyncMock

import pytest

from app.services.eta_service import EtaEstimator, ServiceQueueEstimate
from app.services.notification_service import NotificationService
from app.services.ticket_service import TicketService
from tests.test_eta_production import _make_ticket, _make_world  # noqa: F401


async def _prepare(db, *, minutes_left: int, sms_enabled: bool = False):
    org, branch, service, counter = await _make_world(db)
    branch.enable_sms_reminders = sms_enabled
    ticket = await _make_ticket(db, org, branch, service, counter, sequence=1)
    await db.flush()

    async def fake_estimate_many(self, services, **kwargs):
        return {
            service.id: ServiceQueueEstimate(
                ticket_minutes={ticket.id: minutes_left},
                next_ticket_minutes=minutes_left,
            )
        }

    return ticket, fake_estimate_many


@pytest.mark.asyncio
async def test_rappel_30_minutes_est_envoye_sans_sms_par_defaut(
    db_session, monkeypatch, mock_redis
):
    ticket, fake_estimate = await _prepare(db_session, minutes_left=25)
    notify = AsyncMock()
    mark_once = AsyncMock(return_value=True)
    monkeypatch.setattr(EtaEstimator, "estimate_many", fake_estimate)
    monkeypatch.setattr(NotificationService, "notify_eta_milestone", notify)
    monkeypatch.setattr("app.services.ticket_service.mark_once", mark_once)

    count = await TicketService(db_session).alert_eta_milestones()

    assert count == 1
    notify.assert_awaited_once_with(ticket, 30, send_sms=False)
    assert mark_once.await_args.args[0] == f"eta-milestone:{ticket.id}:30"
    assert mark_once.await_args.args[1] == 24 * 3600


@pytest.mark.asyncio
@pytest.mark.parametrize("minutes_left,milestone", [
    (110, 120),
    (61, 120),
    (60, 60),
    (119, 120),
])
async def test_palier_immediatement_superieur_est_choisi(
    db_session, monkeypatch, mock_redis, minutes_left, milestone
):
    ticket, fake_estimate = await _prepare(
        db_session, minutes_left=minutes_left, sms_enabled=True
    )
    notify = AsyncMock()
    monkeypatch.setattr(EtaEstimator, "estimate_many", fake_estimate)
    monkeypatch.setattr(NotificationService, "notify_eta_milestone", notify)
    monkeypatch.setattr(
        "app.services.ticket_service.mark_once", AsyncMock(return_value=True)
    )

    assert await TicketService(db_session).alert_eta_milestones() == 1
    notify.assert_awaited_once_with(ticket, milestone, send_sms=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("minutes_left", [0, 121, 180])
async def test_aucun_rappel_hors_des_paliers(
    db_session, monkeypatch, mock_redis, minutes_left
):
    _ticket, fake_estimate = await _prepare(db_session, minutes_left=minutes_left)
    notify = AsyncMock()
    monkeypatch.setattr(EtaEstimator, "estimate_many", fake_estimate)
    monkeypatch.setattr(NotificationService, "notify_eta_milestone", notify)
    monkeypatch.setattr(
        "app.services.ticket_service.mark_once", AsyncMock(return_value=True)
    )

    assert await TicketService(db_session).alert_eta_milestones() == 0
    notify.assert_not_awaited()


@pytest.mark.asyncio
async def test_un_palier_deja_envoye_n_est_pas_renvoye(
    db_session, monkeypatch, mock_redis
):
    ticket, fake_estimate = await _prepare(db_session, minutes_left=20)
    notify = AsyncMock()
    monkeypatch.setattr(EtaEstimator, "estimate_many", fake_estimate)
    monkeypatch.setattr(NotificationService, "notify_eta_milestone", notify)
    monkeypatch.setattr(
        "app.services.ticket_service.mark_once", AsyncMock(return_value=False)
    )

    assert await TicketService(db_session).alert_eta_milestones() == 0
    notify.assert_not_awaited()
    assert ticket.status.value == "waiting"
