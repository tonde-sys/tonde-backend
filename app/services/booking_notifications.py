"""
Notifications liées aux rendez-vous (Lot B) — in-app (cloche) + push FCM.

Contrairement aux notifications de tickets, `ticket_id` est NULL : le push FCM
porte `data={"type": ..., "booking_id": ...}` sans `ticket_id`, et la ligne in-app
est marquée d'un préfixe / type exploitable par le centre de notifications.
Ces fonctions s'exécutent TOUJOURS hors de la transaction métier (après son
commit) afin de ne jamais casser le « 1 commit = 1 transaction métier ».
"""
import logging
import uuid
from datetime import datetime, timezone

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.notification import Notification, NotificationChannel, NotificationStatus
from app.models.slot import Booking
from app.models.user import User
from app.services.notification_service import NotificationService

logger = logging.getLogger(__name__)


async def notify_booking_user(
    db: AsyncSession,
    booking: Booking,
    *,
    title: str,
    body: str,
    event_type: str,
) -> None:
    """Persiste une notification IN_APP (boîte de réception / cloche) et pousse en FCM.

    Ne lève jamais : une panne FCM ne doit pas annuler un rappel ou une
    expiration déjà commitée. La ligne in-app est commitée même si Firebase
    n'est pas configuré.
    """
    try:
        user = await db.get(User, booking.user_id) if booking.user_id else None
        if user is None:
            return
        ref_suffix = f" ({booking.reference_code})" if booking.reference_code else ""
        full_body = f"{body}{ref_suffix}" if ref_suffix and booking.reference_code not in body else body
        svc = NotificationService(db)
        db.add(Notification(
            id=str(uuid.uuid4()),
            org_id=booking.org_id,
            user_id=user.id,
            ticket_id=None,
            channel=NotificationChannel.IN_APP,
            title=title[:200],
            body=full_body,
            status=NotificationStatus.SENT,
            is_read=False,
            sent_at=datetime.now(timezone.utc),
        ))
        await db.flush()
        if await svc._has_push_target(user):
            await svc._send_fcm(
                booking.org_id,
                user,
                None,
                title=title,
                body=full_body,
                data={"type": event_type, "booking_id": str(booking.id)},
            )
        await db.commit()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Notification RDV %s non délivrée pour booking=%s : %s", event_type, booking.id, exc)
        try:
            await db.rollback()
        except Exception:  # noqa: BLE001
            pass


async def notify_booking_created_if_confirmed(db: AsyncSession, booking: Booking) -> None:
    if booking.status.value == "confirmed":
        when = booking.date.isoformat() if booking.date else ""
        await notify_booking_user(
            db,
            booking,
            title="Rendez-vous confirmé",
            body=f"Votre rendez-vous du {when} est confirmé.",
            event_type="booking_confirmed",
        )
    else:
        await notify_booking_user(
            db,
            booking,
            title="Demande de rendez-vous enregistrée",
            body=f"Votre demande du {booking.date.isoformat() if booking.date else ''} est en attente de validation.",
            event_type="booking_pending",
        )


async def run_booking_maintenance(
    db: AsyncSession,
    now: datetime | None = None,
    *,
    reminder_window_minutes: int = 120,
    absence_grace_minutes: int = 30,
) -> dict[str, int]:
    """Passe de maintenance RDV appelée par `QueueScheduler`.

    Chaque phase est isolée par un try/except : un incident sur les rappels ne
    doit jamais empêcher l'expiration des réservations en attente (ou l'inverse).
    """
    from app.services.booking_service import BookingService
    from app.services.slot_alert_service import safe_notify_slot_alerts

    stats = {"booking_expired": 0, "booking_reminders": 0, "booking_auto_absent": 0}
    svc = BookingService(db)

    try:
        expired = await svc.expire_due_pending(now=now)
        stats["booking_expired"] = len(expired)
        for booking in expired:
            await notify_booking_user(
                db,
                booking,
                title="Rendez-vous annulé (délai dépassé)",
                body="Votre demande en attente a expiré faute de validation dans le délai imparti.",
                event_type="booking_expired",
            )
            await safe_notify_slot_alerts(db, [booking.slot_id], exclude_user_id=booking.user_id)
    except Exception as exc:  # noqa: BLE001
        logger.error("Maintenance RDV (expiration pending) échouée : %s", exc, exc_info=True)
        await db.rollback()

    try:
        reminded = await svc.send_due_reminders(now=now, window_minutes=reminder_window_minutes)
        for booking in reminded:
            await notify_booking_user(
                db,
                booking,
                title="Rappel de rendez-vous",
                body=f"Rappel : votre rendez-vous approche ({booking.date.isoformat()} à l'agence). Présentez-vous 10 minutes en avance.",
                event_type="booking_reminder",
            )
        stats["booking_reminders"] = len(reminded)
    except Exception as exc:  # noqa: BLE001
        logger.error("Maintenance RDV (rappels) échouée : %s", exc, exc_info=True)
        await db.rollback()

    try:
        absent = await svc.mark_due_absent(now=now, grace_minutes=absence_grace_minutes)
        stats["booking_auto_absent"] = len(absent)
        for booking in absent:
            await notify_booking_user(
                db,
                booking,
                title="Rendez-vous marqué absent",
                body=f"Votre rendez-vous du {booking.date.isoformat()} a été marqué non honoré faute de présentation à l'heure prévue.",
                event_type="booking_absent",
            )
            await safe_notify_slot_alerts(db, [booking.slot_id], exclude_user_id=booking.user_id)
    except Exception as exc:  # noqa: BLE001
        logger.error("Maintenance RDV (absences) échouée : %s", exc, exc_info=True)
        await db.rollback()

    return stats
