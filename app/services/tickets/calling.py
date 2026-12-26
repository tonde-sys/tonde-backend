"""Appel, service et absence des tickets — extrait de `app/services/ticket_service.py` (B-04, lot 8).

Mixin sans état : il ne suppose que `self.db` (AsyncSession), posé par
`TicketService.__init__`. Les méthodes gardent leur nom, donc aucun appelant
n'est modifié. Les appels aux helpers Redis et à la publication d'événements
sont routés via la façade `app.services.ticket_service` pour rester compatibles
avec les tests qui patchent `app.services.ticket_service.<nom>`.
"""
import logging
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException, status
from sqlalchemy import func, select, update

# Résolution via la façade pour rester compatible avec les tests qui patchent
# `app.services.ticket_service.<nom>` (la façade réexporte ces noms).
import app.services.ticket_service as _facade
from app.core.config import settings
from app.core.redis import DEADLINE_ABSENT, DEADLINE_WARNING
from app.models.audit_log import AuditAction, AuditLog
from app.models.counter import Counter
from app.models.queue_log import QueueLogAction
from app.models.ticket import Ticket, TicketStatus
from app.models.user import User
from app.services.audit_service import AuditService
from app.services.eta_service import EtaEstimator
from app.services.tickets.access import ANY_COUNTER_ROLES
from app.services.tickets.time_rules import as_utc, iso_utc as _iso
from app.websocket.events import EventType

logger = logging.getLogger(__name__)

# Nombre maximum d'entrées périmées sautées par appel (ticket annulé/supprimé
# mais resté dans la file Redis). Évite une boucle infinie sur une file corrompue.
MAX_STALE_QUEUE_ENTRIES = 25


class TicketCallingMixin:
    """Appel du prochain ticket, service, absence et relance."""

    async def call_next(
        self,
        agency_id: str,
        service_id: str | None,
        counter_id: str,
        org_id: str,
        actor: User,
    ) -> dict:
        """
        Le guichetier appelle le prochain ticket de la file du service.

        Depuis D1, `service_id` peut être omis : le serveur arbitre alors entre
        les services éligibles du guichet (score Redis = priorité puis ancienneté).
        Le choix est fait à partir d'une lecture des têtes de file : un autre
        guichet peut dépiler la file élue entre cette lecture et le ZPOPMIN. On
        retente alors l'arbitrage une fois ; si aucune file n'a plus de ticket,
        on répond `success=False` plutôt que de fabriquer un ticket ailleurs.
        L'atomicité ZPOPMIN + CAS garantit qu'un ticket n'est jamais servi deux
        fois, mais elle est par file, pas entre toutes les files.

        Garanties :
          - Atomicité Redis : le ticket est retiré de la file par une seule commande
            (ZPOPMIN). Deux guichets simultanés ne peuvent pas obtenir le même ticket.
          - Atomicité PostgreSQL : le passage WAITING → CALLED est un compare-and-set
            (UPDATE … WHERE status = 'waiting'). Même si Redis et la base se
            désynchronisent, un ticket ne peut jamais être appelé deux fois.
          - Cohérence : si l'écriture échoue, le ticket est remis dans la file à sa
            place d'origine.
          - Auto-réparation : file Redis vide alors que la base a des tickets WAITING
            → la file est reconstruite depuis PostgreSQL puis l'appel est retenté.
          - Contrôle du guichet : il doit exister dans l'org et la branch, être actif
            et ouvert ; un AGENT doit y être affecté. Le nom du guichet vient de la
            base, jamais du client.
          - Un guichet ne peut pas appeler un nouveau ticket tant qu'il traite le
            précédent (CALLED ou SERVING) : sinon le client en cours restait
            CALLED sans personne pour le servir, et le scheduler le déclarait
            ABSENT 3 minutes plus tard alors qu'il était présent.
          - Échéances : l'avertissement et le passage automatique en ABSENT sont
            programmés (ABSENT_WARNING_SECONDS / ABSENT_TIMEOUT_SECONDS).

        Args:
            agency_id: ID de l'agence du guichetier
            service_id: ID du service, ou None pour laisser le serveur arbitrer (D1)
            counter_id: ID du guichet appelant
            org_id: ID de l'organisation (isolation multi-tenant)
            actor: Utilisateur qui appelle (contrôle d'affectation et audit)

        Returns:
            Dict avec ticket_id, ticket_number, counter_name, user_id.
            {"success": False, ...} si la file est vide.

        Raises:
            HTTPException 400: Guichet fermé
            HTTPException 403: Agent non affecté, ou service hors compétence du guichet
                (COUNTER_SERVICE_NOT_ALLOWED)
            HTTPException 404: Guichet ou service introuvable dans cette branch/org
            HTTPException 409: Le guichet traite déjà un client (COUNTER_BUSY)
        """
        # Verrou de ligne sur le guichet : deux appels simultanés depuis le même
        # poste (double clic, deux onglets) ne peuvent pas franchir le contrôle
        # « guichet libre » tous les deux. Le verrou est relâché au premier commit.
        counter = await self._get_callable_counter(counter_id, agency_id, org_id, for_update=True)
        await self._verify_agent_assignment(actor, counter)
        eligible = await self._eligible_service_ids(counter_id, agency_id, org_id)
        dispatched = service_id is None
        if dispatched:
            service_id = await self._resolve_dispatch_service(
                agency_id, org_id, eligible
            )
            if service_id is None:
                # Toutes les files sont vides : on garde le contrat historique
                # du mobile (200 success=False), pas une erreur HTTP.
                return {"success": False, "message": "Aucun ticket en attente"}
        elif eligible is not None and service_id not in eligible:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "code": "COUNTER_SERVICE_NOT_ALLOWED",
                    "message": "Ce guichet n'est pas habilité à servir ce service",
                },
            )
        await self._get_service(service_id, agency_id, org_id)
        await self._assert_counter_free(counter)

        # Valeurs simples capturées AVANT toute boucle : un rollback expire les objets ORM
        counter_name = counter.name
        actor_id, actor_role = actor.id, actor.role.value

        ticket: Ticket | None = None
        for attempt in range(2):  # 2e tentative après reconstruction ou arbitrage périmé
            ticket = await self._pop_and_call(
                counter_id, counter_name, agency_id, service_id, org_id, actor_id, actor_role
            )
            if ticket is not None:
                break
            if attempt == 0 and await self.rebuild_queue(org_id, agency_id, service_id) > 0:
                logger.warning(
                    f"File Redis vide mais tickets WAITING en base : file reconstruite "
                    f"(branch={agency_id} service={service_id})"
                )
                continue
            # TOCTOU : entre la lecture des têtes et le ZPOPMIN, un autre guichet
            # a pu vider la file élue. On réarbitre une fois plutôt que de répondre
            # "Aucun ticket" alors qu'une autre file attend peut-être encore.
            if dispatched and attempt == 0:
                reelu = await self._resolve_dispatch_service(agency_id, org_id, eligible)
                if reelu is not None and reelu != service_id:
                    service_id = reelu
                    continue
            return {"success": False, "message": "Aucun ticket en attente"}

        assert ticket is not None
        logger.info(f"Ticket appelé: {ticket.number} → guichet {counter_name} | org={org_id}")

        # Identité du client pour le guichetier (anti-fraude : vérification visuelle)
        client_name: str | None = None
        client_phone: str | None = None
        try:
            client_user = (await self.db.execute(
                select(User.name, User.phone).where(User.id == ticket.user_id)
            )).first()
            if client_user:
                client_name = client_user.name or None
                client_phone = client_user.phone or None
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Identité client indisponible pour ticket {ticket.id}: {exc}")

        # Échéances : avertissement puis passage automatique en ABSENT
        await self._schedule_absent_deadlines(ticket)

        # Notifier le client (SMS + FCM) — fire and forget
        try:
            from app.services.notification_service import NotificationService
            notif_svc = NotificationService(self.db)
            await notif_svc.notify_ticket_called(ticket, counter_name)
        except Exception as e:
            logger.error(f"Notification TICKET_CALLED échouée (non bloquant): {e}")

        # Temps réel : « votre tour » (personnel) + « numéro appelé » (salle) + positions
        await _facade.publish_event(ticket.org_id, {
            "type": EventType.YOUR_TURN.value,
            "ticket_id": ticket.id,
            "ticket_number": ticket.number,
            "agency_id": ticket.agency_id,
            "counter_name": counter_name,
            "message": f"Présentez-vous au {counter_name}",
            "timeout_seconds": settings.ABSENT_TIMEOUT_SECONDS,
        })
        await _facade.publish_event(ticket.org_id, {
            "type": EventType.TICKET_CALLED.value,
            "called_number": ticket.number,
            "counter_name": counter_name,
            "agency_id": ticket.agency_id,
        })
        await self._publish_queue_snapshot(ticket.org_id, ticket.agency_id, ticket.service_id)

        return {
            "success": True,
            "ticket_id": ticket.id,
            "ticket_number": ticket.number,
            "counter_name": counter_name,
            # Depuis D1 le serveur peut choisir la file : le guichet doit
            # savoir quel service a été servi (affichage, repli hors ligne).
            "service_id": ticket.service_id,
            "user_id": ticket.user_id,
            "client_name": client_name,
            "client_phone": client_phone,
        }

    async def recall(self, ticket_id: str, actor: User) -> dict:
        """
        Relance l'annonce d'un ticket DÉJÀ appelé.

        Pourquoi ce endpoint existe : quand un client n'entend pas son numéro (salle
        bruyante, il était dehors), l'agent n'avait aucun moyen de le rappeler. Sa
        seule option était de le déclarer ABSENT, ce qui renvoyait le client
        derrière tout le monde — une punition pour un problème d'audition. Le poste
        desktop a donc dû masquer son bouton « Rappeler » hors mode démonstration.

        Ce que fait une relance :
          - rediffuse `your_turn` (téléphone du client) et `ticket_called` (salle) ;
          - renvoie le SMS / push d'appel ;
          - **remet le compte à rebours à zéro** (avertissement + passage en ABSENT),
            sans quoi la relance serait un bruit sans effet ;
          - prévient les écrans de guichet ;
          - laisse une trace d'audit.

        Limite : `MAX_RECALLS_PER_TICKET` (défaut 2). Chaque relance envoie un SMS
        réel ; sans plafond, un agent qui s'acharne sur le bouton fait exploser la
        facture et harcèle un client qui a peut-être simplement quitté la salle.

        Args:
            ticket_id: Ticket concerné
            actor: Agent ou superviseur qui relance

        Returns:
            Dict avec ticket_number, counter_name, recall_count, recalls_left,
            timeout_seconds.

        Raises:
            HTTPException 404: Ticket introuvable dans le périmètre de l'acteur
            HTTPException 403: Ticket d'un autre guichet / d'une autre branch
            HTTPException 409: Ticket pas en état CALLED, ou plafond de relances atteint
        """
        ticket = await self._get_ticket_for_staff(ticket_id, actor)
        await self._assert_staff_can_handle(actor, ticket)

        if ticket.status != TicketStatus.CALLED:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": "TICKET_NOT_CALLED",
                    "message": (
                        f"Seul un ticket appelé peut être relancé "
                        f"(statut actuel : {ticket.status.value})"
                    ),
                },
            )

        if not ticket.counter_id:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": "TICKET_WITHOUT_COUNTER",
                    "message": "Ce ticket n'est associé à aucun guichet : rien à relancer",
                },
            )

        counter = (await self.db.execute(
            select(Counter).where(Counter.id == ticket.counter_id)
        )).scalar_one_or_none()
        if counter is None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"code": "COUNTER_NOT_FOUND", "message": "Guichet du ticket introuvable"},
            )
        await self._verify_agent_assignment(actor, counter)

        # Plafond : compté sur le journal d'audit, pas sur un compteur Redis. Le
        # journal est la source durable — un redémarrage de Redis ne doit pas
        # rouvrir le droit d'envoyer trois SMS de plus au même client.
        recall_count = (await self.db.execute(
            select(func.count(AuditLog.id)).where(
                AuditLog.action == AuditAction.TICKET_RECALLED,
                AuditLog.target_id == ticket.id,
            )
        )).scalar() or 0
        if recall_count >= settings.MAX_RECALLS_PER_TICKET:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": "RECALL_LIMIT_REACHED",
                    "message": (
                        f"Ce ticket a déjà été relancé {recall_count} fois. "
                        "Déclarez le client absent s'il ne s'est pas présenté."
                    ),
                    "recall_count": recall_count,
                    "max_recalls": settings.MAX_RECALLS_PER_TICKET,
                },
            )

        counter_name = counter.name
        ticket_number = ticket.number

        # 1. Le compte à rebours repart de zéro : une relance sans nouveau délai
        #    serait une annonce dans le vide (le ticket passerait ABSENT pendant
        #    que le client arrive).
        await self._schedule_absent_deadlines(ticket)

        #    Le délai de GRÂCE repart aussi : l'agent vient de réannoncer, il ne
        #    peut pas déclarer absent dans la seconde. Sans cela, relancer puis
        #    déclarer absent immédiatement aurait été un contournement du contrôle.
        ticket.grace_expires_at = datetime.now(timezone.utc) + timedelta(
            seconds=settings.GRACE_PERIOD_SECONDS
        )
        await self.db.commit()

        # 2. Le client : téléphone (your_turn) puis SMS / push.
        await _facade.publish_event(ticket.org_id, {
            "type": EventType.YOUR_TURN.value,
            "ticket_id": ticket.id,
            "ticket_number": ticket_number,
            "agency_id": ticket.agency_id,
            "counter_name": counter_name,
            "message": f"Rappel : présentez-vous au {counter_name}",
            "timeout_seconds": settings.ABSENT_TIMEOUT_SECONDS,
            "recall": True,
        })
        await _facade.publish_event(ticket.org_id, {
            "type": EventType.TICKET_CALLED.value,
            "called_number": ticket_number,
            "counter_name": counter_name,
            "agency_id": ticket.agency_id,
            "recall": True,
        })

        try:
            from app.services.notification_service import NotificationService
            await NotificationService(self.db).notify_ticket_called(ticket, counter_name)
        except Exception as exc:  # noqa: BLE001 — jamais bloquant
            logger.error(f"Notification de relance échouée ({ticket_number}): {exc}")

        # 3. Les autres écrans du guichet (et ceux de l'agence) voient la relance.
        await self._publish_counter_activity(
            ticket, "ticket_recalled", counter_id=counter.id, counter_name=counter_name
        )

        # 4. Trace : qui a relancé, combien de fois, à quel guichet.
        await AuditService(self.db).log(
            org_id=ticket.org_id,
            action=AuditAction.TICKET_RECALLED,
            actor_id=actor.id,
            actor_role=actor.role.value,
            target_type="ticket",
            target_id=ticket.id,
            extra={
                "ticket_number": ticket_number,
                "counter_id": counter.id,
                "counter_name": counter_name,
                "recall_number": recall_count + 1,
            },
        )

        logger.info(
            f"Ticket relancé: {ticket_number} au {counter_name} "
            f"({recall_count + 1}/{settings.MAX_RECALLS_PER_TICKET}) par {actor.id}"
        )
        return {
            "success": True,
            "ticket_id": ticket.id,
            "ticket_number": ticket_number,
            "counter_name": counter_name,
            "recall_count": recall_count + 1,
            "recalls_left": settings.MAX_RECALLS_PER_TICKET - (recall_count + 1),
            "timeout_seconds": settings.ABSENT_TIMEOUT_SECONDS,
        }

    async def start_serving(self, ticket_id: str, actor: User) -> dict:
        """
        Le guichetier confirme que le client est présent et le service commence.
        Transition : CALLED → SERVING

        Raises:
            HTTPException 400: Transition interdite
            HTTPException 403: Ticket d'un autre guichet / d'une autre branch
            HTTPException 404: Ticket introuvable
        """
        ticket = await self._get_ticket_for_staff(ticket_id, actor)
        await self._assert_staff_can_handle(actor, ticket)
        await self._transition(
            ticket, TicketStatus.SERVING,
            actor_id=actor.id, actor_role=actor.role.value,
        )
        ticket.served_at = datetime.now(timezone.utc)
        await self.db.commit()
        await _facade.clear_deadlines(ticket.org_id, ticket.id)  # présenté : plus d'absence possible
        await self._publish_queue_snapshot(ticket.org_id, ticket.agency_id, ticket.service_id)
        return {"success": True, "ticket_id": ticket.id}

    async def complete_ticket(self, ticket_id: str, actor: User) -> dict:
        """
        Service terminé avec succès.
        Transition : SERVING → DONE

        Enregistre la durée réelle du service (alimente l'ETA) et libère le guichet.

        Raises:
            HTTPException 400: Transition interdite
            HTTPException 403: Ticket d'un autre guichet / d'une autre branch
            HTTPException 404: Ticket introuvable
        """
        ticket = await self._get_ticket_for_staff(ticket_id, actor)
        await self._assert_staff_can_handle(actor, ticket)
        await self._transition(
            ticket, TicketStatus.DONE,
            actor_id=actor.id, actor_role=actor.role.value,
        )
        ticket.done_at = datetime.now(timezone.utc)

        # Durée réelle de service (secondes) : source de l'EWMA AWTE
        if ticket.served_at:
            ticket.service_seconds = max(
                0, int((ticket.done_at - as_utc(ticket.served_at)).total_seconds())
            )

        await EtaEstimator(self.db).record_completed_ticket(ticket)
        await self._release_counter(ticket)
        await self.db.commit()

        # Notifier le client (in-app) — fire and forget
        try:
            from app.services.notification_service import NotificationService
            notif_svc = NotificationService(self.db)
            await notif_svc.notify_ticket_done(ticket)
        except Exception as e:
            logger.error(f"Notification TICKET_DONE échouée (non bloquant): {e}")

        await _facade.publish_event(ticket.org_id, {
            "type": EventType.TICKET_DONE.value,
            "ticket_id": ticket.id,
            "ticket_number": ticket.number,
            "agency_id": ticket.agency_id,
            # Bilan affiché par le mobile (« 23 min d'attente, 6 min au
            # guichet ») sans requête supplémentaire après la clôture.
            "created_at": _iso(ticket.created_at),
            "called_at": _iso(ticket.called_at),
            "served_at": _iso(ticket.served_at),
            "done_at": _iso(ticket.done_at),
        })
        await self._publish_queue_snapshot(ticket.org_id, ticket.agency_id, ticket.service_id)
        return {"success": True, "ticket_id": ticket.id}

    async def mark_incomplete(self, ticket_id: str, actor: User, reason: str | None = None) -> dict:
        """
        Le service est interrompu sans être terminé : SERVING → INCOMPLETE.

        Le ticket reste « actif » (le client n'est pas libéré) jusqu'à ce qu'un agent le
        remette en file (requeue_ticket) ou le clôture (close_ticket), ou qu'il expire.

        Raises:
            HTTPException 400: Transition interdite (ticket non SERVING)
            HTTPException 403: Ticket d'un autre guichet / d'une autre branch
            HTTPException 404: Ticket introuvable
        """
        ticket = await self._get_ticket_for_staff(ticket_id, actor)
        await self._assert_staff_can_handle(actor, ticket)
        await self._transition(
            ticket, TicketStatus.INCOMPLETE,
            actor_id=actor.id, actor_role=actor.role.value,
            extra={"reason": reason} if reason else None,
        )
        await EtaEstimator(self.db).record_interrupted_ticket(ticket, "incomplete")
        await self._release_counter(ticket)
        await self.db.commit()
        return {"success": True, "ticket_id": ticket.id}

    async def mark_absent(self, ticket_id: str, actor: User) -> dict:
        """
        Le client ne s'est pas présenté après timeout (manuel : par l'agent).
        Transition : CALLED → ABSENT

        Le délai de grâce (spécification §3.1) est vérifié ici : un agent ne peut
        pas déclarer absent un client qu'il vient d'appeler. Sans ce contrôle, le
        bouton « Client absent » était cliquable immédiatement après l'annonce —
        et un client qui traversait la salle se retrouvait derrière tout le monde
        pour avoir marché trop lentement.

        Un superviseur et au-dessus peut passer outre : c'est la dérogation prévue
        par la spécification, et elle est auditée avec son motif. Un agent, non —
        il n'a pas autorité pour raccourcir le délai qu'on lui impose.

        Raises:
            HTTPException 400: Transition interdite (ticket non CALLED)
            HTTPException 403: Ticket d'un autre guichet / d'une autre branch
            HTTPException 404: Ticket introuvable
            HTTPException 409: Délai de grâce non écoulé (agent)
        """
        ticket = await self._get_ticket_for_staff(ticket_id, actor)
        await self._assert_staff_can_handle(actor, ticket)

        deadline = self._grace_deadline(ticket)
        override = False
        seconds_left = 0
        if deadline is not None:
            now = datetime.now(timezone.utc)
            if now < deadline:
                seconds_left = int((deadline - now).total_seconds()) + 1
                if actor.role not in ANY_COUNTER_ROLES:
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail={
                            "code": "GRACE_PERIOD_NOT_ELAPSED",
                            "message": (
                                "Le client vient d'être appelé : attendez la fin du délai "
                                "de grâce avant de le déclarer absent."
                            ),
                            "seconds_left": seconds_left,
                            "grace_period_seconds": settings.GRACE_PERIOD_SECONDS,
                        },
                    )
                override = True
                logger.warning(
                    f"Dérogation : {actor.role.value} {actor.id} déclare absent "
                    f"{ticket.number} avec {seconds_left}s de grâce restantes"
                )
                await AuditService(self.db).log(
                    org_id=ticket.org_id,
                    action=AuditAction.TICKET_ABSENT_OVERRIDE,
                    actor_id=actor.id,
                    actor_role=actor.role.value,
                    target_type="ticket",
                    target_id=ticket.id,
                    extra={
                        "ticket_number": ticket.number,
                        "seconds_left": seconds_left,
                        "grace_period_seconds": settings.GRACE_PERIOD_SECONDS,
                    },
                )

        await self._set_absent(
            ticket, actor_id=actor.id, actor_role=actor.role.value,
            extra={"override_grace": True, "grace_seconds_left": seconds_left} if override else None,
        )
        logger.info(f"Ticket absent: {ticket.number}{' (dérogation)' if override else ''}")
        return {
            "success": True,
            "ticket_id": ticket.id,
            "missed_count": ticket.missed_count,
            "recovery_allowed": ticket.missed_count < settings.MAX_MISSED_COUNT,
            "recovery_expires_at": (
                ticket.recovery_expires_at.isoformat() if ticket.recovery_expires_at else None
            ),
        }

    def _grace_deadline(self, ticket: Ticket) -> datetime | None:
        """
        Fin du délai de grâce de l'appel en cours.

        `grace_expires_at` est la donnée de référence (migration 011). Les tickets
        appelés avant cette migration ne l'ont pas : on la reconstitue depuis
        `called_at`, qui est exactement la valeur qu'utilisait le code précédent.
        Retourne None si le ticket n'a jamais été appelé — auquel cas il n'y a
        rien à protéger, et la machine à états refusera la transition de toute façon.
        """
        if ticket.grace_expires_at is not None:
            return as_utc(ticket.grace_expires_at)
        if ticket.called_at is None:
            return None
        return as_utc(ticket.called_at) + timedelta(seconds=settings.GRACE_PERIOD_SECONDS)
    async def auto_mark_absent(self, org_id: str, ticket_id: str) -> bool:
        """
        Passe automatiquement un ticket CALLED en ABSENT (échéance dépassée).

        Idempotent : si le client s'est présenté entre-temps (SERVING) ou si l'agent a
        déjà agi, ne fait rien.

        Returns:
            True si le ticket est passé en ABSENT, False sinon.
        """
        ticket = await self._find_ticket(ticket_id, org_id)
        if ticket is None or ticket.status != TicketStatus.CALLED:
            return False
        await self._set_absent(ticket, actor_id=None, actor_role="system")
        logger.info(f"Ticket {ticket.number} passé ABSENT automatiquement (délai dépassé)")
        return True

    async def send_absent_warning(self, org_id: str, ticket_id: str) -> bool:
        """
        Avertit le client appelé qu'il va être déclaré absent s'il ne se présente pas.

        Returns:
            True si l'avertissement a été émis (ticket toujours CALLED), False sinon.
        """
        ticket = await self._find_ticket(ticket_id, org_id)
        if ticket is None or ticket.status != TicketStatus.CALLED:
            return False
        seconds_left = max(0, settings.ABSENT_TIMEOUT_SECONDS - settings.ABSENT_WARNING_SECONDS)
        await _facade.publish_event(ticket.org_id, {
            "type": EventType.ABSENT_WARNING.value,
            "ticket_id": ticket.id,
            "ticket_number": ticket.number,
            "agency_id": ticket.agency_id,
            "counter_name": ticket.counter_name,
            "seconds_left": seconds_left,
            "message": f"Présentez-vous au {ticket.counter_name} dans {seconds_left} secondes",
        })
        try:
            from app.services.notification_service import NotificationService
            await NotificationService(self.db).notify_absent_warning(ticket, seconds_left)
        except Exception as e:
            logger.error(f"Notification ABSENT_WARNING échouée (non bloquant): {e}")
        return True
    async def _pop_and_call(
        self,
        counter_id: str,
        counter_name: str,
        agency_id: str,
        service_id: str,
        org_id: str,
        actor_id: str,
        actor_role: str,
    ) -> Ticket | None:
        """
        Retire le prochain ticket valide de la file et le passe à CALLED.

        Retourne None si la file est vide. Les entrées périmées (ticket annulé/supprimé
        resté dans Redis, ou déjà appelé ailleurs) sont sautées. Si l'écriture échoue
        après le pop, le ticket est remis à sa place d'origine avant de relancer l'erreur.

        Les paramètres sont des valeurs simples (str), pas des objets ORM : un
        rollback expire tous les objets de la session, et relire leurs attributs en
        async lèverait MissingGreenlet.
        """
        for _ in range(MAX_STALE_QUEUE_ENTRIES):
            popped = await _facade.pop_next_ticket(org_id, agency_id, service_id)
            if popped is None:
                return None
            candidate_id, score = popped

            try:
                now = datetime.now(timezone.utc)
                # Compare-and-set : une seule transaction peut faire passer ce ticket
                # de WAITING à CALLED, quelle que soit l'état de Redis.
                claimed = await self.db.execute(
                    update(Ticket)
                    .where(
                        Ticket.id == candidate_id,
                        Ticket.org_id == org_id,
                        Ticket.agency_id == agency_id,
                        Ticket.service_id == service_id,
                        Ticket.status == TicketStatus.WAITING,
                    )
                    .values(
                        status=TicketStatus.CALLED,
                        called_at=now,
                        # Délai de grâce : pendant ce temps, l'agent ne peut pas
                        # encore déclarer le client absent (il vient de l'appeler).
                        # Persisté et non recalculé, pour que l'échéance reste
                        # vérifiable même après un redémarrage ou une reprise.
                        grace_expires_at=now + timedelta(seconds=settings.GRACE_PERIOD_SECONDS),
                        # Un ticket appelé n'est plus en récupération : l'échéance
                        # de reprise est effacée, une future absence en reposera une.
                        recovery_expires_at=None,
                        counter_id=counter_id,
                        counter_name=counter_name,
                    )
                    .execution_options(synchronize_session=False)
                )
                if claimed.rowcount != 1:
                    # Rien n'a été modifié : pas de rollback (il expirerait inutilement
                    # tous les objets de la session). On passe à l'entrée suivante.
                    logger.warning(f"Entrée périmée ignorée dans la file: ticket={candidate_id}")
                    continue

                ticket = (await self.db.execute(
                    select(Ticket).where(Ticket.id == candidate_id)
                    .execution_options(populate_existing=True)
                )).scalar_one()

                # Attente réelle : création → appel
                ticket.actual_wait_minutes = max(
                    0, int((now - as_utc(ticket.created_at)).total_seconds() // 60)
                )
                await EtaEstimator(self.db).record_prediction_at_call(ticket, now)
                await self._log_action(
                    ticket=ticket,
                    action=QueueLogAction.TICKET_CALLED,
                    from_status=TicketStatus.WAITING,
                    to_status=TicketStatus.CALLED,
                    actor_id=actor_id,
                    actor_role=actor_role,
                    counter_id=counter_id,
                    counter_name=counter_name,
                )
                await self.db.execute(
                    update(Counter)
                    .where(Counter.id == counter_id)
                    .values(current_ticket_id=ticket.id)
                )
                await self.db.commit()
                return ticket
            except Exception:
                # Le ticket a été retiré de Redis mais n'est pas passé à CALLED :
                # on le remet exactement à sa place pour qu'il ne soit pas perdu.
                await self.db.rollback()
                await _facade.restore_to_queue(org_id, agency_id, service_id, candidate_id, score)
                raise
        return None

    async def _schedule_absent_deadlines(self, ticket: Ticket) -> None:
        """Programme l'avertissement et le passage automatique en ABSENT. Ne lève jamais."""
        try:
            base = datetime.now(timezone.utc).timestamp()
            await _facade.set_deadline(DEADLINE_WARNING, ticket.org_id, ticket.id, base + settings.ABSENT_WARNING_SECONDS)
            await _facade.set_deadline(DEADLINE_ABSENT, ticket.org_id, ticket.id, base + settings.ABSENT_TIMEOUT_SECONDS)
        except Exception as exc:  # noqa: BLE001
            logger.error(f"Échéances non programmées pour {ticket.number}: {exc}")

    async def _set_absent(
        self,
        ticket: Ticket,
        *,
        actor_id: str | None,
        actor_role: str,
        extra: dict | None = None,
    ) -> None:
        """CALLED → ABSENT : libère le guichet, annule les échéances, notifie le client."""
        # Les trois valeurs qui portent l'algorithme d'absence. Elles étaient
        # recalculées à la volée depuis `called_at` : la fenêtre de récupération
        # partait donc de l'APPEL (180 s d'écart), et un nouvel appel écrasait
        # `called_at`, repoussant silencieusement l'échéance. Une échéance est une
        # donnée, pas un calcul refait à chaque lecture.
        now = datetime.now(timezone.utc)
        missed_count = (ticket.missed_count or 0) + 1
        recovery_expires_at = now + timedelta(minutes=settings.ABSENT_RETURN_WINDOW_MINUTES)
        ticket.missed_count = missed_count
        ticket.last_missed_at = now
        ticket.recovery_expires_at = recovery_expires_at
        ticket.grace_expires_at = None  # la grâce concerne l'appel, pas l'absence

        await self._transition(
            ticket, TicketStatus.ABSENT, actor_id=actor_id, actor_role=actor_role,
            extra={
                "missed_count": missed_count,
                "recovery_expires_at": recovery_expires_at.isoformat(),
                "recovery_allowed": missed_count < settings.MAX_MISSED_COUNT,
                **(extra or {}),
            },
        )
        await EtaEstimator(self.db).record_interrupted_ticket(ticket, "absent")
        await self._release_counter(ticket)
        await self.db.commit()
        await _facade.clear_deadlines(ticket.org_id, ticket.id)

        try:
            from app.services.notification_service import NotificationService
            await NotificationService(self.db).notify_ticket_absent(ticket)
        except Exception as e:
            logger.error(f"Notification TICKET_ABSENT échouée (non bloquant): {e}")

        await _facade.publish_event(ticket.org_id, {
            "type": EventType.TICKET_ABSENT.value,
            "ticket_id": ticket.id,
            "ticket_number": ticket.number,
            "agency_id": ticket.agency_id,
            "message": "Vous avez été déclaré absent. Vous pouvez revenir en file.",
            "return_window_minutes": settings.ABSENT_RETURN_WINDOW_MINUTES,
            # Le client doit savoir s'il lui reste une chance : au-delà du
            # plafond, revenir est refusé et il devra prendre un nouveau ticket.
            "missed_count": missed_count,
            "recovery_allowed": missed_count < settings.MAX_MISSED_COUNT,
            "missed_limit": settings.MAX_MISSED_COUNT,
            "recovery_expires_at": recovery_expires_at.isoformat(),
        })
