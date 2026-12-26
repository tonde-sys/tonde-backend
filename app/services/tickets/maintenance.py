"""Tâches de fond du moteur de file — extrait de `app/services/ticket_service.py` (B-04, lot 10).

Mixin sans état : il ne suppose que `self.db` (AsyncSession), posé par
`TicketService.__init__`. Les méthodes gardent leur nom, donc aucun appelant
n'est modifié. Les appels aux helpers Redis et à la publication d'événements
sont routés via la façade `app.services.ticket_service` pour rester compatibles
avec les tests qui patchent `app.services.ticket_service.<nom>`.
"""
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

# Résolution via la façade pour rester compatible avec les tests qui patchent
# `app.services.ticket_service.<nom>` (la façade réexporte ces noms).
import app.services.ticket_service as _facade
from app.core.config import settings
from app.core.redis import DEADLINE_ABSENT, DEADLINE_WARNING, queue_score
from app.models.branch import Branch, Service
from app.models.ticket import PRIORITY_SCORES, Ticket, TicketStatus
from app.services.eta_service import EtaEstimator
from app.services.tickets.time_rules import BURUNDI_TZ, as_utc, is_branch_open_now
from app.websocket.events import EventType

logger = logging.getLogger(__name__)


class TicketMaintenanceMixin:
    """Expiration, reconstruction des files et échéances, alertes planifiées."""

    # ══ Tâches planifiées (appelées par QueueScheduler) ═══════════════════════

    async def expire_stale_tickets(self, now: datetime | None = None, batch: int = 200) -> dict[str, int]:
        """
        Clôt les tickets « actifs » restés bloqués, pour ne jamais bloquer un client à vie.

        Règles :
          - WAITING  dont l'agence a FERMÉ (règle principale)         → CANCELLED + notification
          - WAITING  oublié depuis WAITING_TICKET_TTL_HOURS (filet)   → CANCELLED + notification
          - ABSENT   hors fenêtre de retour (ABSENT_RETURN_WINDOW)    → CANCELLED
          - SERVING  oublié par l'agent (SERVING_TICKET_TTL_HOURS)    → INCOMPLETE
          - INCOMPLETE non résolu (INCOMPLETE_TICKET_TTL_HOURS)       → CANCELLED

        L'expiration se fait à la fermeture de l'agence, pas sur une durée fixe :
        un ticket pris à 08:05 dans une agence ouverte 08:00–17:00 doit vivre
        jusqu'à 17:00, même s'il attend neuf heures. L'ancienne règle « 12 h »
        l'annulait à 20:05 sans prévenir — et surtout, sur une agence ouverte
        plus de douze heures, elle annulait des tickets en pleine journée.

        Returns:
            Compteurs par règle appliquée.
        """
        now = now or datetime.now(timezone.utc)
        counts = {"waiting": 0, "absent": 0, "serving": 0, "incomplete": 0}

        # Règle principale : plus personne ne peut être servi, l'agence est fermée.
        counts["waiting"] += await self._expire_waiting_of_closed_branches(now, batch)

        rules: list[tuple[str, TicketStatus, TicketStatus, datetime, object, list]] = [
            # Filet de sécurité : agence qui ne ferme jamais (horaires mal réglés).
            ("waiting", TicketStatus.WAITING, TicketStatus.CANCELLED,
             now - timedelta(hours=settings.WAITING_TICKET_TTL_HOURS), Ticket.created_at, []),
            # Fenêtre de récupération : DONNÉE persistée, ancrée sur l'ABSENCE
            # (migration 011). Avant, elle était recalculée depuis `called_at`,
            # donc décalée de 180 s et repoussée par tout nouvel appel.
            ("absent", TicketStatus.ABSENT, TicketStatus.CANCELLED,
             now, Ticket.recovery_expires_at, []),
            # Filet pour un ABSENT dont `recovery_expires_at` serait resté NULL
            # (ligne héritée d'avant la migration) : sans cette règle, il serait
            # immortel et bloquerait son client indéfiniment.
            ("absent", TicketStatus.ABSENT, TicketStatus.CANCELLED,
             now - timedelta(minutes=settings.ABSENT_RETURN_WINDOW_MINUTES), Ticket.called_at,
             [Ticket.recovery_expires_at.is_(None)]),
            ("serving", TicketStatus.SERVING, TicketStatus.INCOMPLETE,
             now - timedelta(hours=settings.SERVING_TICKET_TTL_HOURS), Ticket.served_at, []),
            ("incomplete", TicketStatus.INCOMPLETE, TicketStatus.CANCELLED,
             now - timedelta(hours=settings.INCOMPLETE_TICKET_TTL_HOURS), Ticket.served_at, []),
        ]

        for name, from_status, to_status, cutoff, column, extra_filters in rules:
            result = await self.db.execute(
                select(Ticket.id).where(
                    Ticket.status == from_status,
                    column.isnot(None),
                    column < cutoff,
                    *extra_filters,
                ).limit(batch)
            )
            # Identifiants seulement : un rollback (sur une erreur) expire tous les objets
            # chargés ; chaque ticket est donc rechargé individuellement.
            for ticket_id in result.scalars().all():
                try:
                    ticket = (await self.db.execute(
                        select(Ticket).where(Ticket.id == ticket_id).execution_options(populate_existing=True)
                    )).scalar_one()
                    await self._transition(
                        ticket, to_status, actor_role="system",
                        extra={"reason": f"expired_{name}"},
                    )
                    if to_status == TicketStatus.INCOMPLETE:
                        await self._release_counter(ticket)
                    await self.db.commit()
                    await self._leave_queue(ticket)
                    if from_status == TicketStatus.WAITING:
                        await self._notify_expired(
                            ticket, "le délai d'attente maximal a été dépassé"
                        )
                    counts[name] += 1
                except Exception as exc:  # un ticket en erreur ne bloque pas les autres
                    await self.db.rollback()
                    logger.error(f"Expiration du ticket {ticket_id} échouée ({name}): {exc}")
        if any(counts.values()):
            logger.info(f"Tickets expirés: {counts}")
        return counts

    async def _expire_waiting_of_closed_branches(
        self, now: datetime, batch: int
    ) -> int:
        """
        Annule les tickets encore en file dont l'agence est fermée.

        Aucun nouveau ticket ne peut être créé hors horaires (`BRANCH_CLOSED`),
        donc tout ticket WAITING sur une agence fermée est un reste de la
        journée : personne ne viendra l'appeler.

        Returns:
            Nombre de tickets annulés.
        """
        now_local = now.astimezone(BURUNDI_TZ)
        branches = (await self.db.execute(
            select(Branch).where(Branch.is_active == True)  # noqa: E712
        )).scalars().all()
        closed_ids = [b.id for b in branches if not is_branch_open_now(b, now_local)]
        if not closed_ids:
            return 0

        rows = await self.db.execute(
            select(Ticket.id).where(
                Ticket.status == TicketStatus.WAITING,
                Ticket.agency_id.in_(closed_ids),
            ).limit(batch)
        )

        count = 0
        for ticket_id in rows.scalars().all():
            try:
                ticket = (await self.db.execute(
                    select(Ticket).where(Ticket.id == ticket_id).execution_options(populate_existing=True)
                )).scalar_one()
                await self._transition(
                    ticket, TicketStatus.CANCELLED, actor_role="system",
                    extra={"reason": "branch_closed"},
                )
                await self.db.commit()
                await self._leave_queue(ticket)
                await self._notify_expired(ticket, "l'agence a fermé")
                count += 1
            except Exception as exc:
                await self.db.rollback()
                logger.error(f"Clôture de fermeture échouée pour le ticket {ticket_id}: {exc}")
        return count

    async def _notify_expired(self, ticket: Ticket, reason: str) -> None:
        """Prévient le client qu'un ticket a été annulé, et pourquoi (non bloquant)."""
        try:
            await _facade.publish_event(ticket.org_id, {
                "type": EventType.TICKET_EXPIRED.value,
                "ticket_id": ticket.id,
                "ticket_number": ticket.number,
                "agency_id": ticket.agency_id,
                "reason": reason,
                "message": f"Votre ticket {ticket.number} a été annulé : {reason}.",
            })
        except Exception as exc:
            logger.error(f"Événement TICKET_EXPIRED non publié ({ticket.number}): {exc}")

        try:
            from app.services.notification_service import NotificationService

            await NotificationService(self.db).notify_ticket_expired(ticket, reason)
        except Exception as exc:
            logger.error(f"Notification d'annulation non envoyée ({ticket.number}): {exc}")

    async def alert_long_waits(self, limit: int = 500) -> int:
        """
        Règle métier (DÉCISION 9, « Rules Engine ») : prévient par SMS un client dont
        l'attente dépasse le seuil de sa branch (Branch.max_wait_minutes_alert).

        Limité aux branches ayant activé les rappels SMS (enable_sms_reminders) pour
        maîtriser le coût. Chaque ticket n'est alerté qu'une fois.

        Returns:
            Nombre d'alertes envoyées.
        """
        now = datetime.now(timezone.utc)
        result = await self.db.execute(
            select(Ticket, Branch.max_wait_minutes_alert)
            .join(Branch, Branch.id == Ticket.agency_id)
            .where(Ticket.status == TicketStatus.WAITING, Branch.enable_sms_reminders == True)  # noqa: E712
            .limit(limit)
        )
        sent = 0
        for ticket, threshold in result.all():
            waited_minutes = int((now - as_utc(ticket.created_at)).total_seconds() // 60)
            if waited_minutes < threshold:
                continue
            if not await _facade.mark_once(f"longwait:{ticket.id}", 24 * 3600):
                continue
            try:
                from app.services.notification_service import NotificationService
                await NotificationService(self.db).notify_long_wait_alert(ticket, waited_minutes, threshold)
                sent += 1
            except Exception as exc:
                logger.error(f"Alerte attente longue échouée pour {ticket.id}: {exc}")
        return sent

    async def alert_eta_milestones(self, limit: int = 500) -> int:
        """Rappelle le client à 2h, 1h et 30min de l'heure estimée de son tour.

        L'attente déjà écoulée (`alert_long_waits`) ne dit rien du temps restant :
        le rappel « il vous reste ... » utilise donc la prévision AWTE courante.
        Un seul palier est envoyé par passage : le premier seuil supérieur ou
        égal à l'ETA (25 min → 30 min, 110 min → 2h). Chaque palier est
        dédupliqué 24 h dans Redis. Le SMS n'est ajouté que
        pour les agences ayant activé les rappels ; le push et l'in-app restent
        la voie par défaut.

        Returns:
            Nombre de rappels envoyés.
        """
        result = await self.db.execute(
            select(Ticket, Branch.enable_sms_reminders)
            .join(Branch, Branch.id == Ticket.agency_id)
            .where(
                Ticket.status == TicketStatus.WAITING,
                Ticket.service_id.is_not(None),
            )
            .limit(limit)
        )
        rows = result.all()
        if not rows:
            return 0

        service_ids = {ticket.service_id for ticket, _ in rows}
        services = (await self.db.scalars(
            select(Service).where(Service.id.in_(service_ids))
        )).all()
        if not services:
            return 0
        estimates = await EtaEstimator(self.db).estimate_many(services)

        sent = 0
        from app.services.notification_service import NotificationService

        service = NotificationService(self.db)
        for ticket, sms_enabled in rows:
            estimate = estimates.get(ticket.service_id)
            if estimate is None:
                continue
            minutes_left = estimate.ticket_minutes.get(ticket.id)
            if minutes_left is None or minutes_left < 1:
                continue
            milestone = next(
                (value for value in _facade.ETA_MILESTONES_MINUTES if minutes_left <= value),
                None,
            )
            if milestone is None:
                continue
            if not await _facade.mark_once(
                f"eta-milestone:{ticket.id}:{milestone}", 24 * 3600
            ):
                continue
            try:
                await service.notify_eta_milestone(
                    ticket, milestone, send_sms=bool(sms_enabled)
                )
                sent += 1
            except Exception as exc:
                logger.error(
                    f"Rappel ETA échoué pour {ticket.id} (palier {milestone} min): {exc}"
                )
        return sent

    # ══ File Redis : reconstruction et diffusion ═══════════════════════════════

    async def rebuild_queue(
        self,
        org_id: str | None = None,
        agency_id: str | None = None,
        service_id: str | None = None,
    ) -> int:
        """
        Reconstruit les files Redis depuis PostgreSQL (la source de vérité).

        Ajoute à la file chaque ticket WAITING qui n'y figure pas (ZADD NX : ne touche
        jamais un score existant), avec son score d'origine (priorité + ancienneté).
        Appelée au démarrage de l'API et en auto-réparation quand une file est vide.

        Args:
            org_id / agency_id / service_id: Filtres optionnels (aucun = toutes les files)

        Returns:
            Nombre de tickets réinsérés dans Redis.
        """
        query = select(
            Ticket.id, Ticket.org_id, Ticket.agency_id, Ticket.service_id,
            Ticket.priority, Ticket.queue_sequence,
        ).where(Ticket.status == TicketStatus.WAITING)
        if org_id:
            query = query.where(Ticket.org_id == org_id)
        if agency_id:
            query = query.where(Ticket.agency_id == agency_id)
        if service_id:
            query = query.where(Ticket.service_id == service_id)

        restored = 0
        for tid, t_org, t_agency, t_service, t_priority, t_seq in (await self.db.execute(query)).all():
            score = queue_score(PRIORITY_SCORES[t_priority], t_seq)
            if await _facade.add_to_queue_if_absent(t_org, t_agency, t_service, tid, score):
                restored += 1
        return restored

    async def repair_open_branches(self) -> int:
        """
        Réinsère dans Redis les tickets `WAITING` des agences ouvertes qui manquent.

        Pourquoi ne pas appeler `rebuild_queue()` sans filtre (constat P1-11) :
        cette requête ne filtre que sur `status`, sans index dédié, et la table
        `tickets` grandit indéfiniment. Un scan complet toutes les minutes finit
        par coûter cher au bout de quelques mois — exactement le genre de dette
        qui n'apparaît qu'en production.

        On se limite donc aux agences **ouvertes et actives** : ce sont les
        seules dont les tickets `WAITING` ont un sens. Un ticket en attente dans
        une agence fermée est de toute façon expiré par
        `_expire_waiting_of_closed_branches`. Chaque `rebuild_queue` filtré
        s'appuie sur l'index `(agency_id, service_id, status)`.

        Returns:
            Nombre de tickets réinsérés.
        """
        branches = (
            await self.db.execute(
                select(Branch.org_id, Branch.id).where(
                    Branch.is_open.is_(True),
                    Branch.is_active.is_(True),
                )
            )
        ).all()

        restored = 0
        for org_id, branch_id in branches:
            restored += await self.rebuild_queue(org_id=org_id, agency_id=branch_id)
        return restored

    async def rebuild_deadlines(self) -> int:
        """
        Reprogramme les échéances des tickets CALLED depuis PostgreSQL.

        Sans cela, un redémarrage de Redis efface les échéances : un client appelé
        mais jamais présenté ne serait plus jamais passé en ABSENT.

        Returns:
            Nombre de tickets dont l'échéance a été reprogrammée.
        """
        result = await self.db.execute(
            select(Ticket).where(
                Ticket.status == TicketStatus.CALLED, Ticket.called_at.isnot(None)
            )
        )
        count = 0
        for ticket in result.scalars().all():
            # Même ancre que l'échéance exposée au mobile : la DERNIÈRE annonce
            # (relance comprise), pas le premier appel. Reprogrammer depuis
            # `called_at` raccourcissait le délai d'un client relancé.
            deadline = self.presentation_deadline(ticket)
            if deadline is None:
                continue
            absent_ts = deadline.timestamp()
            base = absent_ts - settings.ABSENT_TIMEOUT_SECONDS
            await _facade.set_deadline(DEADLINE_WARNING, ticket.org_id, ticket.id, base + settings.ABSENT_WARNING_SECONDS)
            await _facade.set_deadline(DEADLINE_ABSENT, ticket.org_id, ticket.id, absent_ts)
            count += 1
        return count
