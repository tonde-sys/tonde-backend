"""Alertes de tête de file : « vous êtes le prochain » / « votre tour approche ».

Envoyées par push (application fermée comprise) à chaque publication du
snapshot de file, une seule fois par ticket, par palier et par passage en file.
"""
from unittest.mock import AsyncMock

import pytest

from app.models.ticket import TicketStatus
from app.services import fcm_gateway
from app.services.notification_service import NotificationService
from app.services.notification_templates import render, title_for
from app.services.ticket_service import QUEUE_FRONT_SIZE, TicketService
from tests.test_eta_production import _make_ticket, _make_world  # noqa: F401


async def _queue(db, count: int):
    org, branch, service, counter = await _make_world(db)
    tickets = [
        await _make_ticket(db, org, branch, service, None, sequence=index + 1)
        for index in range(count)
    ]
    await db.flush()
    return org, tickets


@pytest.mark.asyncio
async def test_les_quatre_premiers_sont_prevenus_avec_leur_rang(
    db_session, monkeypatch, mock_redis
):
    org, tickets = await _queue(db_session, 6)
    notify = AsyncMock()
    mark_once = AsyncMock(return_value=True)
    monkeypatch.setattr(NotificationService, "notify_queue_front", notify)
    monkeypatch.setattr("app.services.ticket_service.mark_once", mark_once)

    ids = [ticket.id for ticket in tickets]
    await TicketService(db_session)._notify_queue_front(org.id, ids[:QUEUE_FRONT_SIZE])

    sent = [(call.args[0].id, call.args[1]) for call in notify.await_args_list]
    assert sent == [(ids[0], 1), (ids[1], 2), (ids[2], 3), (ids[3], 4)]
    keys = [call.args[0] for call in mark_once.await_args_list]
    assert keys[0] == f"queue-front:{ids[0]}:0:next"
    assert keys[1] == f"queue-front:{ids[1]}:0:near"


@pytest.mark.asyncio
async def test_un_palier_deja_envoye_ne_repart_pas(
    db_session, monkeypatch, mock_redis
):
    org, tickets = await _queue(db_session, 2)
    notify = AsyncMock()
    monkeypatch.setattr(NotificationService, "notify_queue_front", notify)
    monkeypatch.setattr(
        "app.services.ticket_service.mark_once", AsyncMock(return_value=False)
    )

    await TicketService(db_session)._notify_queue_front(
        org.id, [ticket.id for ticket in tickets]
    )

    notify.assert_not_awaited()


@pytest.mark.asyncio
async def test_un_ticket_qui_n_attend_plus_ou_papier_est_ignore(
    db_session, monkeypatch, mock_redis
):
    org, tickets = await _queue(db_session, 3)
    tickets[0].status = TicketStatus.CALLED
    tickets[1].user_id = None  # ticket papier non rattaché : personne à prévenir
    await db_session.flush()
    notify = AsyncMock()
    monkeypatch.setattr(NotificationService, "notify_queue_front", notify)
    monkeypatch.setattr(
        "app.services.ticket_service.mark_once", AsyncMock(return_value=True)
    )

    await TicketService(db_session)._notify_queue_front(
        org.id, [ticket.id for ticket in tickets]
    )

    sent = [(call.args[0].id, call.args[1]) for call in notify.await_args_list]
    assert sent == [(tickets[2].id, 3)]


@pytest.mark.asyncio
async def test_une_panne_de_notification_ne_bloque_jamais_la_file(
    db_session, monkeypatch, mock_redis
):
    org, tickets = await _queue(db_session, 1)
    monkeypatch.setattr(
        NotificationService,
        "notify_queue_front",
        AsyncMock(side_effect=RuntimeError("fcm down")),
    )
    monkeypatch.setattr(
        "app.services.ticket_service.mark_once", AsyncMock(return_value=True)
    )

    # Ne lève pas.
    await TicketService(db_session)._notify_queue_front(org.id, [tickets[0].id])


@pytest.mark.asyncio
async def test_le_rang_choisit_le_message(db_session, monkeypatch):
    service = NotificationService(db_session)
    user = type("U", (), {"id": "u-1", "language": "fr"})()
    monkeypatch.setattr(service, "_get_user", AsyncMock(return_value=user))
    send = AsyncMock()
    monkeypatch.setattr(service, "_notify_in_app_and_push", send)
    ticket = type("T", (), {"user_id": "u-1"})()

    await service.notify_queue_front(ticket, 1)
    await service.notify_queue_front(ticket, 3)

    assert send.await_args_list[0].args[0] == "next_in_line"
    assert send.await_args_list[1].args[0] == "turn_approaching"
    assert send.await_args_list[1].kwargs == {"people_ahead": 2}


@pytest.mark.asyncio
async def test_fin_de_service_part_aussi_en_push(db_session, monkeypatch):
    service = NotificationService(db_session)
    user = type("U", (), {"id": "u-1", "language": "fr"})()
    monkeypatch.setattr(service, "_get_user", AsyncMock(return_value=user))
    send = AsyncMock()
    monkeypatch.setattr(service, "_notify_in_app_and_push", send)

    await service.notify_ticket_done(type("T", (), {"user_id": "u-1"})())

    assert send.await_args.args[0] == "done"


def test_textes_de_tete_de_file():
    ctx = {"ticket_number": "A-004", "counter_name": "", "people_ahead": 2,
           "seconds_left": 0, "wait_minutes": 0, "reason": ""}
    assert "prochain" in render("next_in_line", "fr", **ctx)
    assert "2" in render("turn_approaching", "fr", **ctx)
    assert title_for("next_in_line", "en", **ctx) == "You're next - A-004"


def test_canal_intermediaire_pour_la_tete_de_file():
    """« Prochain » : bannière et son du système, jamais la sonnerie d'appel."""
    message = fcm_gateway.build_message(
        "jeton", "t", "b", {"type": "next_in_line", "ticket_id": "t-1"}
    )
    android = message["android"]["notification"]
    assert android["channel_id"] == fcm_gateway.CHANNEL_ALERT == "tonde_queue_alerts_v1"
    assert android["notification_priority"] == "PRIORITY_HIGH"
    assert android["default_sound"] is True
    assert "sound" not in android
    # Même étiquette que le reste du ticket : remplace l'alerte précédente.
    assert android["tag"] == "ticket-t-1"

    called = fcm_gateway.build_message("jeton", "t", "b", {"type": "ticket_called"})
    assert called["android"]["notification"]["channel_id"] == fcm_gateway.CHANNEL_URGENT


@pytest.mark.asyncio
async def test_la_position_vue_a_la_prise_du_ticket_n_est_pas_annoncee(
    db_session, monkeypatch, mock_redis
):
    org, tickets = await _queue(db_session, 1)
    mark_once = AsyncMock(return_value=True)
    monkeypatch.setattr("app.services.ticket_service.mark_once", mark_once)
    service = TicketService(db_session)
    ticket = tickets[0]

    await service._mark_queue_front_known(ticket, 1)
    await service._mark_queue_front_known(ticket, 3)
    await service._mark_queue_front_known(ticket, QUEUE_FRONT_SIZE + 1)

    keys = [call.args[0] for call in mark_once.await_args_list]
    assert keys == [
        f"queue-front:{ticket.id}:0:next",
        f"queue-front:{ticket.id}:0:near",
        f"queue-front:{ticket.id}:0:near",
    ]
