"""
NotificationService — SMS (Africa's Talking) + FCM (Firebase v1) + In-App.

Responsabilités :
  - Envoyer des SMS via la passerelle Africa's Talking (sms_gateway)
  - Envoyer des push via Firebase Cloud Messaging API v1 (fcm_gateway)
  - Persister chaque notification dans la table 'notifications' (audit trail)
  - Exposer des méthodes de trigger liées aux événements tickets
  - Exposer la boîte de réception in-app (liste, non-lues, marquer comme lu)

Triggers (9 événements traduits via `notification_templates`) :
  - notify_ticket_called()    → SMS + FCM quand le ticket est appelé
  - notify_absent_warning()   → FCM avant le passage automatique en ABSENT
  - notify_ticket_absent()    → FCM + in-app quand le client est déclaré absent
  - notify_ticket_expired()   → FCM + in-app quand le ticket expire
  - notify_ticket_cancelled() → FCM + in-app quand le client annule
  - notify_ticket_transferred() → FCM + in-app quand le ticket change de guichet
  - notify_ticket_done()      → in-app quand le service est terminé
  - notify_long_wait_alert()  → SMS si l'attente dépasse le seuil de la branch
  - notify_eta_milestone()    → push + in-app à 2h / 1h / 30min estimés
  - notify_queue_front()      → push + in-app « vous êtes le prochain » /
                                « votre tour approche » (tête de file)

Chaque texte est choisi selon `user.language` (fr/en/rn, repli fr). Aucun message
destiné au client n'est écrit ici : le catalogue est la source unique, ce qui
permet de tester la complétude des traductions et le coût en segments SMS.

En développement : les envois réels sont simulés (log uniquement).
Un jeton FCM que Google déclare invalide est supprimé de l'utilisateur.
"""
import logging
import uuid
from datetime import datetime, timezone

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.notification import Notification, NotificationChannel, NotificationStatus
from app.models.ticket import Ticket
from app.models.user import User
from app.models.user_device import UserDevice
from app.services import fcm_gateway, sms_gateway
from app.services.notification_templates import (
    estimate_sms_cost,
    render,
    title_for,
)

logger = logging.getLogger(__name__)


class NotificationService:

    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    # ── Triggers métier ───────────────────────────────────────────────────────

    def _context(self, ticket: Ticket, **extra) -> dict:
        """Contexte commun à tous les templates, enrichi par chaque trigger."""
        return {
            "ticket_number": ticket.number,
            "counter_name": ticket.counter_name or "",
            "seconds_left": 0,
            "wait_minutes": 0,
            "people_ahead": 0,
            "reason": "",
            **extra,
        }

    async def notify_ticket_called(self, ticket: Ticket, counter_name: str) -> None:
        """Le ticket est appelé : SMS + push, dans la langue du client."""
        user = await self._get_user(ticket.user_id)
        if not user:
            return

        ctx = self._context(ticket, counter_name=counter_name)
        message = render("ticket_called", user.language, **ctx)
        if user.phone:
            await self._send_sms(ticket.org_id, user.id, ticket.id, user.phone, message)
        if await self._has_push_target(user):
            await self._send_fcm(
                ticket.org_id, user, ticket.id,
                title=title_for("ticket_called", user.language, **ctx), body=message,
                data={"type": "ticket_called", "ticket_id": ticket.id},
            )

    async def notify_absent_warning(self, ticket: Ticket, seconds_left: int) -> None:
        """Rappel avant absence : push seulement (le SMS d'appel a déjà été payé)."""
        user = await self._get_user(ticket.user_id)
        if not user or not await self._has_push_target(user):
            return
        ctx = self._context(ticket, seconds_left=seconds_left)
        await self._send_fcm(
            ticket.org_id, user, ticket.id,
            title=title_for("absent_warning", user.language, **ctx),
            body=render("absent_warning", user.language, **ctx),
            data={"type": "absent_warning", "ticket_id": ticket.id},
        )

    async def _notify_in_app_and_push(
        self, event: str, ticket: Ticket, user: User, **extra
    ) -> None:
        """Corps commun à absent / expired / cancelled / transferred / done / tête de file."""
        ctx = self._context(ticket, **extra)
        message = render(event, user.language, **ctx)
        title = title_for(event, user.language, **ctx)
        await self._save_notification(
            org_id=ticket.org_id, user_id=user.id, ticket_id=ticket.id,
            channel=NotificationChannel.IN_APP,
            title=title, body=message,
            status=NotificationStatus.SENT,
        )
        if await self._has_push_target(user):
            await self._send_fcm(
                ticket.org_id, user, ticket.id,
                title=title, body=message,
                data={"type": event, "ticket_id": ticket.id},
            )

    async def notify_ticket_absent(self, ticket: Ticket) -> None:
        """Le client est déclaré absent : il peut revenir en file depuis l'app."""
        user = await self._get_user(ticket.user_id)
        if user:
            await self._notify_in_app_and_push("absent", ticket, user)

    @staticmethod
    def _clean_reason(reason: str) -> str:
        """
        Motif d'annulation borne et sur une seule ligne.

        Le motif vient de l'agence ou du rules engine : un retour à la ligne
        casserait la mise en page du push, et un texte très long pourrait
        dépasser la taille d'une notification. On garde l'information utile
        sans laisser un champ libre devenir un vecteur de bruit.
        """
        return " ".join(str(reason).split())[:120]

    async def notify_ticket_expired(self, ticket: Ticket, reason: str) -> None:
        """Ticket annulé par expiration : le motif est toujours affiché."""
        user = await self._get_user(ticket.user_id)
        if user:
            await self._notify_in_app_and_push(
                "expired", ticket, user, reason=self._clean_reason(reason)
            )

    async def notify_ticket_cancelled(self, ticket: Ticket, reason: str) -> None:
        """Annulation à la demande du client ou de l'agence, avec le motif."""
        user = await self._get_user(ticket.user_id)
        if user:
            await self._notify_in_app_and_push(
                "cancelled", ticket, user, reason=self._clean_reason(reason)
            )

    async def notify_ticket_transferred(self, ticket: Ticket) -> None:
        """Le ticket change de guichet : le client doit savoir où se présenter."""
        user = await self._get_user(ticket.user_id)
        if user:
            await self._notify_in_app_and_push("transferred", ticket, user)

    async def notify_ticket_done(self, ticket: Ticket) -> None:
        """Service terminé : in-app et push silencieux (jamais de SMS).

        Le push remplace, dans le tiroir du téléphone, la dernière alerte du
        ticket (« appelé », « au guichet ») : sans lui, un client application
        fermée garderait sous les yeux un appel déjà terminé.
        """
        user = await self._get_user(ticket.user_id)
        if user:
            await self._notify_in_app_and_push("done", ticket, user)

    async def notify_queue_front(self, ticket: Ticket, position: int) -> None:
        """Tête de file : « vous êtes le prochain » ou « votre tour approche ».

        Push + in-app, jamais de SMS : ce rappel n'a pas de coût et doit
        atteindre un client application fermée, au moment où il doit se
        rapprocher du guichet.
        """
        user = await self._get_user(ticket.user_id)
        if not user:
            return
        if position <= 1:
            await self._notify_in_app_and_push("next_in_line", ticket, user)
        else:
            await self._notify_in_app_and_push(
                "turn_approaching", ticket, user, people_ahead=position - 1
            )

    async def notify_long_wait_alert(
        self, ticket: Ticket, wait_minutes: int, threshold_minutes: int
    ) -> None:
        """Alerte SMS si l'attente dépasse le seuil configuré sur la branch."""
        user = await self._get_user(ticket.user_id)
        if not user or not user.phone:
            return
        ctx = self._context(ticket, wait_minutes=wait_minutes)
        await self._send_sms(
            ticket.org_id, user.id, ticket.id, user.phone,
            render("long_wait", user.language, **ctx),
        )

    async def notify_eta_milestone(
        self, ticket: Ticket, minutes_left: int, *, send_sms: bool = False
    ) -> None:
        """Rappel « il vous reste environ X min » basé sur l'ETA AWTE.

        Le push et l'in-app sont toujours envoyés : contrairement à l'alerte
        d'attente longue, ce rappel n'est pas un coût SMS et doit atteindre un
        client même sans numéro (compte e-mail). Le SMS reste optionnel et est
        piloté par `Branch.enable_sms_reminders` côté TicketService.
        """
        user = await self._get_user(ticket.user_id)
        if not user:
            return
        await self._notify_in_app_and_push(
            "eta_milestone", ticket, user, minutes_left=minutes_left
        )
        if send_sms and user.phone:
            ctx = self._context(ticket, minutes_left=minutes_left)
            await self._send_sms(
                ticket.org_id, user.id, ticket.id, user.phone,
                render("eta_milestone", user.language, **ctx),
            )

    # ── Boîte de réception in-app ─────────────────────────────────────────────

    async def list_for_user(
        self, user_id: str, page: int = 1, page_size: int = 20, unread_only: bool = False
    ) -> dict:
        """
        Liste les notifications in-app d'un utilisateur (les plus récentes d'abord).

        Seules les notifications du canal IN_APP sont une « boîte de réception » : les
        SMS et les push sont des envois, ils n'ont pas à être relus dans l'application.

        Returns:
            {items, total, unread, page, page_size, has_next}
        """
        page_size = min(max(1, page_size), 100)
        base = [Notification.user_id == user_id, Notification.channel == NotificationChannel.IN_APP]
        if unread_only:
            base.append(Notification.is_read == False)  # noqa: E712

        total = (await self.db.execute(select(func.count(Notification.id)).where(*base))).scalar() or 0
        unread = (await self.db.execute(
            select(func.count(Notification.id)).where(
                Notification.user_id == user_id,
                Notification.channel == NotificationChannel.IN_APP,
                Notification.is_read == False,  # noqa: E712
            )
        )).scalar() or 0
        rows = (await self.db.execute(
            select(Notification).where(*base)
            .order_by(Notification.created_at.desc())
            .limit(page_size).offset((page - 1) * page_size)
        )).scalars().all()

        return {
            "items": [
                {
                    "id": n.id, "ticket_id": n.ticket_id, "title": n.title, "body": n.body,
                    "is_read": n.is_read, "created_at": n.created_at,
                    # Permet au centre de notifications mobile d'ouvrir l'onglet
                    # Rendez-vous pour une notification sans ticket associé.
                    "type": "ticket" if n.ticket_id is not None else "booking",
                }
                for n in rows
            ],
            "total": total,
            "unread": unread,
            "page": page,
            "page_size": page_size,
            "has_next": page * page_size < total,
        }

    async def mark_read(self, user_id: str, notification_id: str) -> bool:
        """
        Marque une notification comme lue. Retourne False si elle n'existe pas pour cet utilisateur.

        Le filtre user_id empêche de marquer la notification de quelqu'un d'autre.
        """
        result = await self.db.execute(
            update(Notification)
            .where(Notification.id == notification_id, Notification.user_id == user_id)
            .values(is_read=True)
        )
        await self.db.commit()
        return result.rowcount == 1

    async def mark_all_read(self, user_id: str) -> int:
        """Marque toutes les notifications in-app non lues comme lues. Retourne leur nombre."""
        result = await self.db.execute(
            update(Notification)
            .where(
                Notification.user_id == user_id,
                Notification.channel == NotificationChannel.IN_APP,
                Notification.is_read == False,  # noqa: E712
            )
            .values(is_read=True)
        )
        await self.db.commit()
        return result.rowcount or 0

    # ── Canaux d'envoi ────────────────────────────────────────────────────────

    async def _send_sms(
        self, org_id: str, user_id: str, ticket_id: str | None, phone: str, body: str
    ) -> None:
        """
        Envoie un SMS via la passerelle et trace le résultat (succès ou échec).

        Ne lève jamais : une panne SMS ne doit pas bloquer l'appel d'un ticket.
        """
        # Coût estimé avant l'envoi : au-delà de 2 segments, on prévient sans
        # bloquer — un SMS coupé reste préférable à une alerte jamais reçue.
        cost = estimate_sms_cost(body)
        if cost["total_segments"] > 2:
            logger.warning(
                f"[SMS] Coût élevé : {cost['total_segments']} segments "
                f"({cost['encoding']}) pour user={user_id} — message raccourci à prévoir"
            )
        try:
            await sms_gateway.send_sms(phone, body)
            await self._save_notification(
                org_id=org_id, user_id=user_id, ticket_id=ticket_id,
                channel=NotificationChannel.SMS, body=body, status=NotificationStatus.SENT,
            )
        except sms_gateway.SmsDeliveryError as exc:
            logger.error(f"[SMS] Échec envoi → {phone} : {exc}")
            await self._save_notification(
                org_id=org_id, user_id=user_id, ticket_id=ticket_id,
                channel=NotificationChannel.SMS, body=body, status=NotificationStatus.FAILED,
                error_message=str(exc)[:500],
            )

    async def _push_tokens(self, user: User) -> list[str]:
        """Tous les appareils joignables du compte, sans doublon.

        `users.fcm_token` est ajouté s'il n'est pas déjà dans `user_devices` :
        c'est le seul jeton des comptes enregistrés avant B1bis.
        """
        tokens = (
            await self.db.execute(
                select(UserDevice.token)
                .where(UserDevice.user_id == user.id)
                .order_by(UserDevice.last_seen_at.desc())
            )
        ).scalars().all()

        ordered = list(tokens)
        if user.fcm_token and user.fcm_token not in ordered:
            ordered.append(user.fcm_token)
        return ordered

    async def _has_push_target(self, user: User) -> bool:
        """Vrai s'il existe au moins un appareil à prévenir."""
        return bool(await self._push_tokens(user))

    async def _forget_token(self, user: User, token: str) -> None:
        """Retire un appareil définitivement invalide (application désinstallée)."""
        await self.db.execute(delete(UserDevice).where(UserDevice.token == token))
        if user.fcm_token == token:
            user.fcm_token = None
        await self.db.commit()

    async def _send_fcm(
        self,
        org_id: str,
        user: User,
        ticket_id: str | None,
        *,
        title: str,
        body: str,
        data: dict[str, str] | None = None,
    ) -> None:
        """
        Envoie un push via FCM v1 à **tous** les appareils du compte.

        - Firebase non configuré : ignoré sans bruit (warning), aucune ligne d'audit.
        - Jeton invalide (app désinstallée) : supprimé, les autres appareils
          restent servis.
        - Ne lève jamais.
        """
        tokens = await self._push_tokens(user)
        if not tokens:
            return

        status, error = NotificationStatus.SENT, None
        delivered = 0
        for token in tokens:
            try:
                await fcm_gateway.send_push(token, title, body, data)
                delivered += 1
            except fcm_gateway.FcmNotConfigured as exc:
                logger.warning(f"[FCM] {exc} — push ignoré")
                return
            except fcm_gateway.FcmTokenInvalid as exc:
                logger.warning(
                    f"[FCM] Jeton invalide pour user={user.id} : appareil retiré"
                )
                await self._forget_token(user, token)
                status, error = NotificationStatus.FAILED, str(exc)[:500]
            except fcm_gateway.FcmDeliveryError as exc:
                logger.error(f"[FCM] Échec envoi → user={user.id} : {exc}")
                status, error = NotificationStatus.FAILED, str(exc)[:500]

        # Une seule ligne d'audit : le support veut savoir si l'alerte est
        # partie, pas combien de téléphones le client possède. Le détail par
        # appareil vit dans les journaux.
        if delivered == 0 and status == NotificationStatus.SENT:
            status = NotificationStatus.FAILED
            error = "Aucun appareil joignable"

        await self._save_notification(
            org_id=org_id, user_id=user.id, ticket_id=ticket_id,
            channel=NotificationChannel.FCM, title=title, body=body,
            status=status, error_message=error,
        )

    # ── Helpers privés ────────────────────────────────────────────────────────

    async def _save_notification(
        self,
        org_id: str,
        user_id: str,
        ticket_id: str | None,
        channel: NotificationChannel,
        body: str,
        status: NotificationStatus,
        title: str | None = None,
        error_message: str | None = None,
    ) -> None:
        """
        Persiste une notification dans la table 'notifications'.
        Appelé après chaque tentative d'envoi (succès ou échec).
        """
        self.db.add(Notification(
            id=str(uuid.uuid4()),
            org_id=org_id,
            user_id=user_id,
            ticket_id=ticket_id,
            channel=channel,
            title=title,
            body=body,
            status=status,
            error_message=error_message,
            sent_at=datetime.now(timezone.utc) if status == NotificationStatus.SENT else None,
        ))
        await self.db.commit()

    async def _get_user(self, user_id: str) -> User | None:
        """Récupère l'utilisateur pour accéder à son phone et fcm_token."""
        result = await self.db.execute(select(User).where(User.id == user_id))
        return result.scalar_one_or_none()
