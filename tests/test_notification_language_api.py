"""
Lot 3 — La langue du client est réellement utilisée à l'envoi.

Les tests de `test_notification_templates.py` prouvent que le catalogue est
complet. Ceux-ci prouvent que `NotificationService` le lit : un client kirundi
doit recevoir son SMS et son push en kirundi, et un langage non traduit (`sw`,
accepté par PATCH /auth/me) doit replier sur le français sans jamais envoyer
un message vide.
"""
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select

from app.models.notification import Notification, NotificationChannel
from app.models.ticket import Ticket, TicketStatus
from app.services import fcm_gateway
from app.services.notification_service import NotificationService
from tests.test_security_gateways_realtime import make_called_ticket, notes_of


@pytest.mark.asyncio
@pytest.mark.parametrize("language,expected", [
    ("rn", "irahamagarirwa"),
    ("en", "is called"),
    ("fr", "est appele"),
    ("sw", "est appele"),   # repli : sw est accepté par l'API mais non traduit
    ("", "est appele"),     # repli : langue vide
])
async def test_sms_et_push_sont_dans_la_language_du_client(db_session, language, expected):
    """Le même événement produit trois textes différents selon user.language."""
    ticket, client = await make_called_ticket(db_session)
    client.language = language
    await db_session.commit()

    with patch.object(fcm_gateway, "send_push", new_callable=AsyncMock) as push:
        await NotificationService(db_session).notify_ticket_called(ticket, "Guichet 1")

    notes = {n.channel: n for n in await notes_of(db_session, client.id)}
    assert set(notes) == {NotificationChannel.SMS, NotificationChannel.FCM}
    assert expected in notes[NotificationChannel.SMS].body
    assert expected in notes[NotificationChannel.FCM].body

    # Le push porte exactement le même corps que le SMS : pas de divergence
    # entre canaux. send_push est positionnel : (token, title, body, data).
    args = push.await_args.args
    assert args[2] == notes[NotificationChannel.SMS].body
    assert expected.lower() in args[2].lower()
    assert "A-001" in args[2]


@pytest.mark.asyncio
@pytest.mark.parametrize("language,expected", [
    ("rn", "Uze kuri"),
    ("en", "Go to counter"),
    ("fr", "Rendez-vous"),
])
async def test_absent_warning_suit_la_language(db_session, language, expected):
    """Le rappel push avant absence est traduit aussi."""
    ticket, client = await make_called_ticket(db_session)
    client.language = language
    await db_session.commit()

    with patch.object(fcm_gateway, "send_push", new_callable=AsyncMock) as push:
        await NotificationService(db_session).notify_absent_warning(ticket, 60)

    body = push.await_args.args[2]
    assert expected.lower() in body.lower()
    assert "60" in body


@pytest.mark.asyncio
@pytest.mark.parametrize("language,expected", [
    ("rn", "Murakoze"),
    ("en", "Thank you"),
    ("fr", "Merci"),
])
async def test_done_est_traduit_en_in_app(db_session, language, expected):
    """La notification in-app de fin de service est traduite elle aussi."""
    ticket, client = await make_called_ticket(db_session)
    client.language = language
    await db_session.commit()

    await NotificationService(db_session).notify_ticket_done(ticket)

    note = (await notes_of(db_session, client.id))[0]
    assert note.channel == NotificationChannel.IN_APP
    assert expected in note.body
    assert "A-001" in note.body


@pytest.mark.asyncio
async def test_cancelled_et_transferred_sont_traduits_et_cables(db_session):
    """Les deux événements ajoutés par le lot 3 émettent bien une notification."""
    ticket, client = await make_called_ticket(db_session)
    client.language = "rn"
    await db_session.commit()

    service = NotificationService(db_session)
    await service.notify_ticket_cancelled(ticket, "cloture")
    await service.notify_ticket_transferred(ticket)

    notes = (await db_session.execute(
        select(Notification).where(Notification.user_id == client.id)
    )).scalars().all()
    # Chaque événement écrit un IN_APP et un FCM : 4 lignes au total.
    assert len(notes) == 4
    assert all("itike" in n.body.lower() for n in notes)
    assert {n.channel for n in notes} == {
        NotificationChannel.IN_APP, NotificationChannel.FCM
    }


@pytest.mark.asyncio
async def test_aucun_message_vide_pour_une_language_inconnue(db_session):
    """Une langue non cataloguée ne produit jamais un corps vide."""
    ticket, client = await make_called_ticket(db_session)
    client.language = "sw"
    await db_session.commit()

    await NotificationService(db_session).notify_ticket_absent(ticket)
    note = (await notes_of(db_session, client.id))[0]
    assert note.body.strip()
    assert "A-001" in note.body
