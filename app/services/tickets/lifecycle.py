"""Cycle de vie d'un ticket — extrait de `app/services/ticket_service.py` (B-04, lot 9).

Mixin sans état : il ne suppose que `self.db` (AsyncSession), posé par
`TicketService.__init__`. Les méthodes gardent leur nom, donc aucun appelant
n'est modifié. Les appels aux helpers Redis et à la publication d'événements
sont routés via la façade `app.services.ticket_service` pour rester compatibles
avec les tests qui patchent `app.services.ticket_service.<nom>`.
"""
import logging
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException, status
from sqlalchemy import select, update

# Résolution via la façade pour rester compatible avec les tests qui patchent
# `app.services.ticket_service.<nom>` (la façade réexporte ces noms).
import app.services.ticket_service as _facade
from app.core.config import settings
from app.models.audit_log import AuditAction
from app.models.counter import Counter
from app.models.queue_log import QueueLogAction
from app.models.ticket import (
    ALLOWED_TRANSITIONS,
    PRIORITY_SCORES,
    Ticket,
    TicketPriority,
    TicketStatus,
)
from app.models.user import User, UserRole
from app.services.audit_service import AuditService
from app.services.eta_service import EtaEstimator
from app.services.tickets.statuses import ACTIVE_STATUSES
from app.services.tickets.time_rules import as_utc
from app.websocket.events import EventType

logger = logging.getLogger(__name__)

# Mapping status → QueueLogAction pour l'audit trail (réexporté par la façade).
STATUS_TO_LOG_ACTION: dict[TicketStatus, QueueLogAction] = {
    TicketStatus.CALLED:      QueueLogAction.TICKET_CALLED,
    TicketStatus.SERVING:     QueueLogAction.TICKET_SERVING,
    TicketStatus.DONE:        QueueLogAction.TICKET_DONE,
    TicketStatus.ABSENT:      QueueLogAction.TICKET_ABSENT,
    TicketStatus.WAITING:     QueueLogAction.TICKET_RETURNED,   # retour ABSENT/INCOMPLETE/TRANSFERRED → WAITING
    TicketStatus.TRANSFERRED: QueueLogAction.TICKET_TRANSFERRED,
    TicketStatus.CANCELLED:   QueueLogAction.TICKET_CANCELLED,
    TicketStatus.INCOMPLETE:  QueueLogAction.TICKET_INCOMPLETE,
}


class TicketLifecycleMixin:
    """Annulation, remise en file, transfert, priorité, clôture et machine à états."""

    # ══ Actions du client ══════════════════════════════════════════════════════

    async def cancel_ticket(
        self, ticket_id: str, user_id: str, org_id: str | None
    ) -> dict:
        """
        Le client annule son ticket.
        Seuls les tickets WAITING peuvent être annulés par le client.

        Args:
            ticket_id: ID du ticket à annuler
            user_id: ID de l'utilisateur connecté (doit être le propriétaire)
            org_id: Organisation de l'utilisateur. None pour un client OTP :
                    l'org du ticket est alors utilisée pour la file Redis.

        Raises:
            HTTPException 400: Transition interdite (ticket non WAITING)
            HTTPException 403: Le ticket appartient à un autre utilisateur
            HTTPException 404: Ticket introuvable
        """
        if org_id is None:
            ticket = await self._get_ticket_for_owner(ticket_id, user_id)
        else:
            ticket = await self._get_ticket_by_id(ticket_id, org_id)

        if ticket.user_id != user_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={"code": "FORBIDDEN", "message": "Accès non autorisé"},
            )

        await self._transition(
            ticket, TicketStatus.CANCELLED,
            actor_id=user_id, actor_role=UserRole.CLIENT.value,
        )
        await self.db.commit()
        await self._leave_queue(ticket)

        # Le client doit savoir pourquoi son ticket a disparu de l'application.
        # Best-effort : une panne de notification ne doit pas défaire une
        # annulation déjà commitée (CHARLE-TACHES.md, lot 3).
        try:
            from app.services.notification_service import NotificationService
            await NotificationService(self.db).notify_ticket_cancelled(
                ticket, "annulation par le client"
            )
        except Exception as e:
            logger.error(f"Notification TICKET_CANCELLED échouée (non bloquant): {e}")

        logger.info(f"Ticket annulé: {ticket.number} | user={user_id}")
        return {"success": True, "message": "Ticket annulé"}

    async def return_to_queue(
        self,
        ticket_id: str,
        org_id: str,
        user_id: str | None = None,
        actor: User | None = None,
    ) -> dict:
        """
        Un ticket ABSENT revient dans la file : ABSENT → WAITING.

        Trois conditions sont vérifiées ici, et elles n'existaient pas
        (spécification §3.4) :

          - la fenêtre de récupération n'est pas écoulée ;
          - le plafond d'absences n'est pas atteint ;
          - l'utilisateur n'a pas déjà un AUTRE ticket actif (garde-fou contre
            une donnée incohérente héritée d'une époque où la règle n'était pas
            atomique).

        Le ticket conserve sa tranche de priorité et revient en FIN de cette
        tranche (spécification §4.3). Le code précédent forçait STANDARD à vie :
        une femme enceinte ou une personne âgée perdait définitivement sa priorité
        après un seul appel manqué. La pénalité de temps est déjà assurée par le
        retour en fin de tranche — la double peine n'ajoutait rien qu'une injustice.

        Deux appelants possibles :
          - le CLIENT (user_id fourni) : ticket retrouvé par propriétaire ;
          - le STAFF (actor fourni) : ticket de sa branch uniquement.

        Args:
            ticket_id: ID du ticket absent
            org_id: Organisation de l'appelant (staff)
            user_id: Client OTP sans organisation : un client ne remet en file que son ticket
            actor: Agent/superviseur/admin qui remet le ticket en file

        Raises:
            HTTPException 400: Transition interdite (ticket non ABSENT)
            HTTPException 403: Staff hors de sa branch
            HTTPException 404: Ticket introuvable (ou appartenant à un autre user)
            HTTPException 409: Fenêtre expirée, plafond atteint, ou autre ticket actif
        """
        if user_id is not None:
            ticket = await self._get_ticket_for_owner(ticket_id, user_id)
        elif actor is not None:
            ticket = await self._get_ticket_for_staff(ticket_id, actor)
            await self._assert_staff_in_branch(actor, ticket)
        else:
            ticket = await self._get_ticket_by_id(ticket_id, org_id)

        # La machine à états refuse déjà tout statut autre qu'ABSENT (400).
        # Ces contrôles ne s'appliquent donc qu'aux tickets réellement absents.
        if ticket.status == TicketStatus.ABSENT:
            now = datetime.now(timezone.utc)

            deadline = self._recovery_deadline(ticket)
            if deadline is not None and now >= deadline:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={
                        "code": "RECOVERY_WINDOW_EXPIRED",
                        "message": (
                            "La fenêtre de retour est écoulée : ce ticket ne peut plus "
                            "être réactivé. Prenez un nouveau ticket."
                        ),
                        "recovery_expires_at": deadline.isoformat(),
                    },
                )

            missed = ticket.missed_count or 0
            if missed >= settings.MAX_MISSED_COUNT:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={
                        "code": "MAX_MISSED_COUNT_REACHED",
                        "message": (
                            f"Vous avez été absent {missed} fois : la reprise n'est plus "
                            "possible. Prenez un nouveau ticket."
                        ),
                        "missed_count": missed,
                        "max_missed_count": settings.MAX_MISSED_COUNT,
                    },
                )

            # Garde-fou : un autre ticket actif rendrait la règle « un seul ticket
            # actif global » fausse. On exclut CE ticket, qui est lui-même actif.
            autre = (await self.db.execute(
                select(Ticket.id).where(
                    Ticket.user_id == ticket.user_id,
                    Ticket.id != ticket.id,
                    Ticket.status.in_(ACTIVE_STATUSES),
                ).limit(1)
            )).scalar_one_or_none()
            if autre is not None:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={
                        "code": "ACTIVE_TICKET_ALREADY_EXISTS",
                        "message": "Vous avez déjà un autre ticket en cours.",
                        "active_ticket_id": autre,
                    },
                )

        await self._transition(
            ticket, TicketStatus.WAITING,
            actor_id=user_id or (actor.id if actor else None),
            actor_role=UserRole.CLIENT.value if user_id else (actor.role.value if actor else None),
            extra={"missed_count": ticket.missed_count or 0},
        )
        # La priorité est CONSERVÉE (spécification §4.3). Le retour en fin de
        # tranche suffit, et il est désormais FORMEL : la reprise reçoit une
        # NOUVELLE séquence de file (spécification §4.2), donc postérieure à
        # tous les tickets déjà en attente — y compris ceux de sa propre tranche.
        ticket.requeued_at = datetime.now(timezone.utc)
        ticket.recovery_expires_at = None
        ticket.grace_expires_at = None
        ticket.queue_sequence = await self._next_queue_sequence()
        await self.db.commit()

        # Constat P1-11 : `add_to_queue` n'était pas protégé. Une panne Redis
        # laissait le ticket WAITING en base mais absent du ZSET ; le client
        # restait bloqué par la règle « 1 ticket actif » jusqu'à ce qu'un
        # `call_next` ou une lecture de son ticket déclenche l'auto-réparation.
        # Sur une agence sans activité, cela pouvait durer des heures.
        #
        # On ne peut pas annuler la transition (elle est déjà commitée, et
        # WAITING → ABSENT n'est pas une transition autorisée) : on répond donc
        # la vérité au client (`queue_degraded`) au lieu de simuler un succès
        # complet, et on laisse la réparation périodique du scheduler remettre
        # le ticket dans la file dès le retour de Redis (voir
        # QueueScheduler.run_once → rebuild_queue).
        queue_degraded = False
        try:
            await _facade.add_to_queue(
                ticket.org_id, ticket.agency_id, ticket.service_id, ticket.id,
                PRIORITY_SCORES[ticket.priority],
                sequence=ticket.queue_sequence,
            )
        except Exception as exc:  # noqa: BLE001
            queue_degraded = True
            logger.error(
                f"Ticket {ticket.number} remis en file en base mais Redis indisponible "
                f"(position indisponible jusqu'à réparation) : {exc}"
            )

        if not queue_degraded:
            # Le guichet doit apprendre la reprise APRÈS l'insertion en file :
            # annoncé plus tôt (ce que fait `_transition`), il relisait une file
            # qui ne contenait pas encore ce ticket et ne le voyait jamais
            # revenir. C'est exactement le symptôme « je reprends sur le mobile,
            # le desktop ne bouge pas ».
            await self._announce_queue_change(ticket, "ticket_returned")
            await self._publish_queue_snapshot(ticket.org_id, ticket.agency_id, ticket.service_id)
        return {
            "success": True,
            "ticket_id": ticket.id,
            "queue_degraded": queue_degraded,
            "priority": ticket.priority.value,
            "missed_count": ticket.missed_count or 0,
        }

    def _recovery_deadline(self, ticket: Ticket) -> datetime | None:
        """
        Fin de la fenêtre de reprise d'un ticket ABSENT.

        `recovery_expires_at` est la donnée de référence, ancrée sur l'ABSENCE.
        Repli sur `last_missed_at` puis `called_at` pour les tickets antérieurs à
        la migration 011 : mieux vaut une échéance approchée qu'un ticket
        immortel. Retourne None si aucune date n'est exploitable — auquel cas la
        reprise est autorisée, pour ne pas punir un client à cause d'un champ
        manquant.
        """
        if ticket.recovery_expires_at is not None:
            return as_utc(ticket.recovery_expires_at)
        anchor = ticket.last_missed_at or ticket.called_at
        if anchor is None:
            return None
        return as_utc(anchor) + timedelta(minutes=settings.ABSENT_RETURN_WINDOW_MINUTES)

    # ══ Actions du guichetier ══════════════════════════════════════════════════

    async def requeue_after_counter_close(self, ticket: Ticket) -> bool:
        """
        Remet en file un ticket CALLED ou SERVING dont le guichet vient de fermer.

        Le problème corrigé (P1-7 de l'audit) : `CounterService.close` remettait
        `current_ticket_id` à NULL sans toucher au ticket. Le client restait
        CALLED, personne ne le servait, et le scheduler le passait en ABSENT
        180 s plus tard — avec 30 minutes de pénalité avant de pouvoir revenir.
        Le client était présent : c'est le guichet qui a fermé.

        Le ticket retrouve sa place d'origine (le score de file utilise
        `created_at`, donc son ancienneté réelle), pas la fin de file.

        Returns:
            True si le ticket a été remis en file, False s'il n'était pas appelé.
        """
        if ticket.status not in (TicketStatus.CALLED, TicketStatus.SERVING):
            return False

        previous = ticket.status
        await self._transition(
            ticket, TicketStatus.WAITING,
            actor_role="system",
            extra={"reason": "counter_closed", "from_status": previous.value},
        )
        ticket.counter_id = None
        ticket.counter_name = None
        ticket.called_at = None
        ticket.served_at = None
        await self.db.commit()

        await _facade.add_to_queue(
            ticket.org_id, ticket.agency_id, ticket.service_id, ticket.id,
            PRIORITY_SCORES[ticket.priority],
            sequence=ticket.queue_sequence,
        )
        await self._publish_queue_snapshot(ticket.org_id, ticket.agency_id, ticket.service_id)

        logger.info(
            f"Ticket {ticket.number} remis en file ({previous.value} → waiting) : guichet fermé"
        )
        return True

    async def transfer_ticket(
        self,
        ticket_id: str,
        target_service_id: str,
        actor: User,
        reason: str | None = None,
    ) -> dict:
        """
        Transfère un ticket appelé ou en service vers un autre service de la même branch.

        Flux : CALLED|SERVING → TRANSFERRED → WAITING. Le ticket garde son identité, son
        QR et son ancienneté (il ne repasse pas en fin de file) mais reçoit un nouveau
        numéro du service cible. TRANSFERRED est transitoire : il est tracé dans
        l'audit puis le ticket rejoint immédiatement la file du service cible, ce qui
        respecte la règle « 1 ticket actif ».

        Args:
            ticket_id: Ticket à transférer
            target_service_id: Service cible (même branch, actif, différent de l'actuel)
            actor: Agent / superviseur / admin
            reason: Motif libre (tracé dans l'audit)

        Returns:
            Dict avec le nouveau numéro, le service cible et la position dans sa file.

        Raises:
            HTTPException 400: Statut non transférable ou même service
            HTTPException 403: Ticket d'un autre guichet / d'une autre branch
            HTTPException 404: Ticket ou service cible introuvable
        """
        ticket = await self._get_ticket_for_staff(ticket_id, actor)
        await self._assert_staff_can_handle(actor, ticket)

        if ticket.service_id == target_service_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"code": "SAME_SERVICE", "message": "Le ticket est déjà dans ce service"},
            )
        target = await self._get_service(target_service_id, ticket.agency_id, ticket.org_id)
        if not target.is_active:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"code": "SERVICE_INACTIVE", "message": "Le service cible n'est pas disponible"},
            )

        source_service_id = ticket.service_id
        old_number = ticket.number

        # 1. Sortie de l'ancien service (journalisée avec l'ancien service_id)
        await self._transition(
            ticket, TicketStatus.TRANSFERRED,
            actor_id=actor.id, actor_role=actor.role.value,
            extra={
                "from_service_id": source_service_id,
                "to_service_id": target.id,
                "from_number": old_number,
                "reason": reason,
            },
        )
        await EtaEstimator(self.db).record_interrupted_ticket(ticket, "transferred")
        await self._release_counter(ticket)

        # 2. Nouvelle identité dans le service cible
        sequence = await self._get_next_sequence(ticket.agency_id, target.ticket_prefix)
        ticket.prefix = target.ticket_prefix
        ticket.sequence = sequence
        ticket.number = f"{target.ticket_prefix}-{sequence:03d}"
        ticket.service_id = target.id
        ticket.counter_id = None
        ticket.counter_name = None
        ticket.called_at = None
        ticket.served_at = None

        # 3. Entrée dans la file cible (ancienneté conservée)
        await self._transition(
            ticket, TicketStatus.WAITING,
            actor_id=actor.id, actor_role=actor.role.value,
            extra={"transferred_from": source_service_id},
        )
        await AuditService(self.db).log(
            org_id=ticket.org_id, action=AuditAction.TICKET_TRANSFERRED,
            actor_id=actor.id, actor_role=actor.role.value,
            target_type="ticket", target_id=ticket.id,
            extra={"from_service_id": source_service_id, "to_service_id": target.id,
                   "from_number": old_number, "to_number": ticket.number, "reason": reason},
            commit=False,
        )
        await self.db.commit()

        await _facade.clear_deadlines(ticket.org_id, ticket.id)
        try:
            position = await _facade.add_to_queue(
                ticket.org_id, ticket.agency_id, ticket.service_id, ticket.id,
                PRIORITY_SCORES[ticket.priority],
                sequence=ticket.queue_sequence,
            )
        except Exception as exc:  # la file sera reconstruite (auto-réparation) au prochain accès
            logger.error(f"Transfert {ticket.number}: ajout Redis échoué ({exc}) — auto-réparation attendue")
            position = 0

        await _facade.publish_event(ticket.org_id, {
            "type": EventType.TICKET_TRANSFERRED.value,
            "ticket_id": ticket.id,
            "ticket_number": ticket.number,
            "agency_id": ticket.agency_id,
            "service_id": target.id,
            "service_name": target.name,
            "position": position,
        })
        await self._publish_queue_snapshot(ticket.org_id, ticket.agency_id, source_service_id)
        await self._publish_queue_snapshot(ticket.org_id, ticket.agency_id, target.id)

        # Le client doit connaître son nouveau guichet, sinon il attend au
        # mauvais endroit. Best-effort, comme pour l'appel de ticket.
        try:
            from app.services.notification_service import NotificationService
            await NotificationService(self.db).notify_ticket_transferred(ticket)
        except Exception as e:
            logger.error(f"Notification TICKET_TRANSFERRED échouée (non bloquant): {e}")

        logger.info(f"Ticket transféré: {old_number} → {ticket.number} ({target.name}) par {actor.id}")
        return {
            "success": True,
            "ticket_id": ticket.id,
            "ticket_number": ticket.number,
            "service_id": target.id,
            "position": position,
        }

    async def decide_priority(
        self,
        ticket_id: str,
        actor: User,
        *,
        approve: bool = True,
        priority: str | None = None,
    ) -> dict:
        """
        Un agent confirme, attribue ou rejette la priorité d'un ticket en attente.

        La position est recalculée SANS faire perdre l'ancienneté : le score Redis
        reprend la date de création réelle du ticket.

        Args:
            ticket_id: Ticket WAITING concerné
            actor: Agent / superviseur / admin de la branch
            approve: False = rejette la demande du client (reste en standard)
            priority: Priorité à attribuer ; omise = priorité demandée par le client

        Returns:
            Dict avec la priorité effective et la nouvelle position.

        Raises:
            HTTPException 400: Ticket non WAITING, ou aucune priorité à appliquer/rejeter
            HTTPException 403: Hors de la branch de l'agent
            HTTPException 404: Ticket introuvable
        """
        ticket = await self._get_ticket_for_staff(ticket_id, actor)
        await self._assert_staff_in_branch(actor, ticket)

        if ticket.status != TicketStatus.WAITING:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "code": "PRIORITY_NOT_CHANGEABLE",
                    "message": "La priorité ne peut être modifiée que pour un ticket en attente",
                },
            )

        previous = ticket.priority
        requested = ticket.requested_priority
        if not approve:
            if requested is None:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail={"code": "NO_PRIORITY_REQUEST", "message": "Aucune demande de priorité à rejeter"},
                )
            new_priority = previous
            audit_action = AuditAction.PRIORITY_REJECTED
        else:
            new_priority = TicketPriority(priority) if priority else requested
            if new_priority is None:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail={
                        "code": "NO_PRIORITY_REQUEST",
                        "message": "Aucune priorité demandée : précisez la priorité à attribuer",
                    },
                )
            audit_action = (
                AuditAction.PRIORITY_APPROVED
                if requested is not None and new_priority == requested
                else AuditAction.PRIORITY_SET
            )

        ticket.priority = new_priority
        ticket.requested_priority = None
        await AuditService(self.db).log(
            org_id=ticket.org_id, action=audit_action,
            actor_id=actor.id, actor_role=actor.role.value,
            target_type="ticket", target_id=ticket.id,
            extra={"previous": previous.value, "new": new_priority.value,
                   "requested": requested.value if requested else None},
            commit=False,
        )
        await self.db.commit()

        # Repositionnement : même ancienneté, nouvelle priorité
        position = await _facade.add_to_queue(
            ticket.org_id, ticket.agency_id, ticket.service_id, ticket.id,
            PRIORITY_SCORES[new_priority],
            sequence=ticket.queue_sequence,
        )

        await _facade.publish_event(ticket.org_id, {
            "type": EventType.PRIORITY_UPDATED.value,
            "ticket_id": ticket.id,
            "ticket_number": ticket.number,
            "agency_id": ticket.agency_id,
            "priority": new_priority.value,
            "approved": approve,
            "position": position,
        })
        await self._publish_queue_snapshot(ticket.org_id, ticket.agency_id, ticket.service_id)
        return {
            "success": True,
            "ticket_id": ticket.id,
            "priority": new_priority.value,
            "position": position,
        }

    async def requeue_ticket(self, ticket_id: str, actor: User) -> dict:
        """
        Un agent remet en file un ticket INCOMPLETE : INCOMPLETE → WAITING.

        Le ticket garde sa priorité et son ancienneté (le service interrompu n'est pas
        la faute du client).

        Raises:
            HTTPException 400: Transition interdite (ticket non INCOMPLETE)
            HTTPException 403: Hors de la branch de l'agent
            HTTPException 404: Ticket introuvable
        """
        ticket = await self._get_ticket_for_staff(ticket_id, actor)
        await self._assert_staff_in_branch(actor, ticket)
        await self._transition(
            ticket, TicketStatus.WAITING,
            actor_id=actor.id, actor_role=actor.role.value,
            extra={"requeued_from": "incomplete"},
        )
        ticket.called_at = None
        ticket.served_at = None
        ticket.counter_id = None
        ticket.counter_name = None
        await AuditService(self.db).log(
            org_id=ticket.org_id, action=AuditAction.TICKET_REQUEUED,
            actor_id=actor.id, actor_role=actor.role.value,
            target_type="ticket", target_id=ticket.id, commit=False,
        )
        await self.db.commit()

        position = await _facade.add_to_queue(
            ticket.org_id, ticket.agency_id, ticket.service_id, ticket.id,
            PRIORITY_SCORES[ticket.priority],
            sequence=ticket.queue_sequence,
        )
        # Même raison que dans `return_to_queue` : l'annonce doit décrire la
        # file telle qu'elle est, donc après l'insertion.
        await self._announce_queue_change(ticket, "ticket_requeued")
        await self._publish_queue_snapshot(ticket.org_id, ticket.agency_id, ticket.service_id)
        return {"success": True, "ticket_id": ticket.id, "position": position}

    async def close_ticket(self, ticket_id: str, actor: User, reason: str | None = None) -> dict:
        """
        Un agent clôture un ticket WAITING, ABSENT ou INCOMPLETE : → CANCELLED.

        Libère le client (règle « 1 ticket actif ») quand le ticket est abandonné.

        Raises:
            HTTPException 400: Transition interdite (ticket déjà terminé, appelé ou en service)
            HTTPException 403: Hors de la branch de l'agent
            HTTPException 404: Ticket introuvable
        """
        ticket = await self._get_ticket_for_staff(ticket_id, actor)
        await self._assert_staff_in_branch(actor, ticket)
        await self._transition(
            ticket, TicketStatus.CANCELLED,
            actor_id=actor.id, actor_role=actor.role.value,
            extra={"reason": reason} if reason else None,
        )
        await self.db.commit()
        await self._leave_queue(ticket)

        # Le client doit savoir pourquoi son ticket a quitté la file. Sans cela
        # il voit son numéro disparaître, conclut à un bug et reprend un ticket
        # sans comprendre — le défaut déjà corrigé pour l'expiration.
        #
        # La raison saisie par l'agent reste dans le journal d'audit : elle peut
        # contenir une note interne (« n'est jamais revenu ») que le client n'a
        # pas à lire telle quelle. Le motif qui lui est envoyé est neutre.
        await self._notify_expired(ticket, "clôture par l'agence")
        return {"success": True, "ticket_id": ticket.id}

    # ══ Machine à états ════════════════════════════════════════════════════════

    async def _transition(
        self,
        ticket: Ticket,
        new_status: TicketStatus,
        actor_id: str | None = None,
        actor_role: str | None = None,
        counter_id: str | None = None,
        counter_name: str | None = None,
        extra: dict | None = None,
    ) -> None:
        """
        Applique une transition d'état sur un ticket.
        Vérifie que la transition est autorisée selon ALLOWED_TRANSITIONS.
        Crée une ligne QueueLog (audit trail + source Analytics).

        Args:
            ticket: Le ticket à faire évoluer
            new_status: Nouveau statut cible
            actor_id: ID de l'acteur (agent, client) — optionnel
            actor_role: Rôle de l'acteur — optionnel
            counter_id: ID du guichet impliqué — optionnel
            counter_name: Nom du guichet — optionnel
            extra: Détails JSON ajoutés à la ligne d'audit (motif, services source/cible…)

        Raises:
            HTTPException 400: Si la transition est interdite
        """
        allowed = ALLOWED_TRANSITIONS.get(ticket.status, [])
        if new_status not in allowed:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "code": "INVALID_TRANSITION",
                    "message": (
                        f"Transition interdite : {ticket.status.value} → {new_status.value}. "
                        f"Transitions autorisées depuis {ticket.status.value} : "
                        f"{[s.value for s in allowed] or 'aucune (état terminal)'}"
                    ),
                },
            )

        from_status = ticket.status
        ticket.status = new_status

        await self._log_action(
            ticket=ticket,
            action=STATUS_TO_LOG_ACTION.get(new_status, QueueLogAction.TICKET_CREATED),
            from_status=from_status,
            to_status=new_status,
            actor_id=actor_id,
            actor_role=actor_role,
            counter_id=counter_id,
            counter_name=counter_name,
            extra=extra,
        )

        # Les écrans de guichet de l'agence apprennent le changement en temps réel.
        # Diffuser ici plutôt que chez chaque appelant garantit qu'AUCUNE
        # transition n'est oubliée — c'est le point unique par lequel passe tout
        # changement d'état. Contrepartie assumée : une transition ensuite
        # annulée par un rollback produit un événement de trop. Le client y réagit
        # en relisant l'état, donc l'annonce de trop est sans effet ; une
        # transition MANQUÉE, elle, laisserait le poste muet jusqu'au prochain
        # sondage — c'est le défaut qu'on corrige.
        await self._publish_counter_activity(
            ticket, new_status.value, counter_id=counter_id, counter_name=counter_name
        )

    # ══ Helpers privés ═════════════════════════════════════════════════════════

    async def _leave_queue(self, ticket: Ticket) -> None:
        """Retire un ticket de la file Redis, annule ses échéances et rediffuse les positions."""
        try:
            await _facade.remove_from_queue(ticket.org_id, ticket.agency_id, ticket.service_id, ticket.id)
            await _facade.clear_deadlines(ticket.org_id, ticket.id)
        except Exception as exc:  # noqa: BLE001 — l'entrée périmée sera sautée par call_next
            logger.error(f"Retrait de la file échoué pour {ticket.number}: {exc}")
        await self._publish_queue_snapshot(ticket.org_id, ticket.agency_id, ticket.service_id)
        # Deuxième annonce, APRÈS le retrait de Redis. `_transition` a déjà
        # prévenu les guichets, mais à cet instant le ticket était encore dans
        # la file : le poste relisait donc une file qui le contenait toujours et
        # affichait comme « en attente » un ticket que le client venait
        # d'annuler. L'agent l'appelait, recevait un refus, et croyait à un
        # doublon. Cette annonce-ci décrit l'état réellement observable.
        await self._announce_queue_change(ticket, "ticket_left_queue")

    async def _release_counter(self, ticket: Ticket) -> None:
        """
        Libère le guichet quand son ticket courant est terminé, absent ou transféré.

        N'efface current_ticket_id que s'il pointe encore sur CE ticket : un
        guichet qui a déjà rappelé quelqu'un d'autre n'est pas touché.
        """
        if not ticket.counter_id:
            return
        await self.db.execute(
            update(Counter)
            .where(
                Counter.id == ticket.counter_id,
                Counter.current_ticket_id == ticket.id,
            )
            .values(current_ticket_id=None)
        )
