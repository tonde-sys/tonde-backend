"""Consultation des tickets — extrait de `app/services/ticket_service.py` (B-04, lot 6).

Mixin sans état : il ne suppose que `self.db` (AsyncSession), posé par
`TicketService.__init__`. Les méthodes gardent leur nom, donc aucun appelant
n'est modifié. Elles appellent des helpers de `TicketService`
(`_build_response`, `_get_ticket_for_owner`, `_assert_staff_in_branch`,
`_to_response`, etc.) qui restent sur la façade ou dans les autres mixins.
"""
import logging
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException, status
from sqlalchemy import func, select

from app.core.access import ORG_WIDE_ROLES, ROLE_RANK, forbidden, get_staff_branch_ids
from app.core.config import settings
from app.models.branch import Service
from app.models.ticket import PRIORITY_SCORES, Ticket, TicketStatus
from app.models.user import User, UserRole
from app.schemas.ticket import (
    HeldTicketEntry,
    HeldTicketsResponse,
    QueueEntry,
    QueueListResponse,
    TicketHistoryResponse,
    TicketResponse,
)
# Résolution via la façade pour rester compatible avec les tests qui patchent
# `app.services.ticket_service.<fonction_redis>` (la façade réexporte ces noms).
import app.services.ticket_service as _facade
from app.services.broadcast_service import current_broadcast
from app.services.tickets.time_rules import as_utc, iso_utc as _iso
from app.websocket.events import EventType

logger = logging.getLogger(__name__)


class TicketReadingMixin:
    """Lecture d'un ticket, de l'historique, de la file et des tickets en suspens."""

    #: Au-delà, un ticket en suspens n'a plus rien à faire sur l'écran du
    #: guichet : il date d'une autre journée de travail.
    HELD_TICKETS_MAX_AGE = timedelta(hours=24)

    async def get_ticket(self, ticket_id: str, viewer: User) -> TicketResponse:
        """
        Retourne les informations actuelles d'un ticket, selon qui le demande.

        Deux chemins distincts, choisis sur le RÔLE et non sur la présence d'un
        org_id — c'était le défaut : un SUPER_ADMIN a `org_id = None` (il n'est
        rattaché à aucune organisation), tombait donc dans le chemin CLIENT et
        recevait 404 sur un ticket parfaitement valide.

        - CLIENT : uniquement ses propres tickets.
            * sans organisation (OTP) → recherche par propriétaire ;
            * avec organisation (code d'invitation) → recherche dans l'org puis
              contrôle de propriété (403).
        - STAFF (agent et au-dessus) : ticket de son organisation, et de sa
          branch pour les rôles non transverses (`_assert_staff_in_branch`).
          Sans ce contrôle, un agent de l'agence A lisait les tickets de
          l'agence B de la même organisation.

        Auto-réparation : si le ticket est WAITING mais absent de Redis (Redis vidé ou
        redémarré), il est remis en file à sa place d'origine avant de calculer sa position.

        Args:
            ticket_id: ID du ticket
            viewer: Utilisateur authentifié (client ou membre du staff)

        Raises:
            HTTPException 403: Ticket d'un autre client, ou d'une autre branch
            HTTPException 404: Ticket introuvable dans le périmètre du demandeur
        """
        if viewer.role == UserRole.CLIENT:
            if viewer.org_id is None:
                # _get_ticket_for_owner filtre déjà sur user_id : 404, jamais 403.
                ticket = await self._get_ticket_for_owner(ticket_id, viewer.id)
            else:
                ticket = await self._get_ticket_by_id(ticket_id, viewer.org_id)
                if ticket.user_id != viewer.id:
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail={
                            "code": "FORBIDDEN",
                            "message": "Accès non autorisé à ce ticket",
                        },
                    )
        else:
            # Staff : périmètre organisation (SUPER_ADMIN = toutes), puis branch.
            ticket = await self._get_ticket_for_staff(ticket_id, viewer)
            await self._assert_staff_in_branch(viewer, ticket)

        response = await self._build_response(ticket)
        if viewer.role == UserRole.CLIENT:
            # Le repli HTTP du mobile (WebSocket coupé) doit voir le même
            # message d'agence que le snapshot de connexion.
            response.agency_message = await current_broadcast(ticket.agency_id)
        return response

    async def get_active_ticket(self, user_id: str) -> TicketResponse | None:
        """
        Ticket encore actif du client, ou None s'il est libre.

        Miroir public de `_get_active_ticket`, exposé au mobile. Sans cette
        route, le poste devait deviner son état de deux manières également
        fausses : garder l'identifiant du ticket localement (perdu à la
        réinstallation, et périmé dès que le guichet clôture) ou filtrer
        `/history` (dont la pagination peut masquer le ticket actif s'il n'est
        pas sur la première page).

        Le statut retenu est celui de `ACTIVE_STATUSES` — la MÊME liste que
        l'invariant « un seul ticket actif ». Deux définitions divergentes
        produiraient un mobile qui propose de prendre un ticket que le serveur
        refusera en 409.

        Args:
            user_id: Propriétaire dont on cherche le ticket.

        Returns:
            Le ticket avec position et attente estimée, ou None.
        """
        ticket = await self._get_active_ticket(user_id)
        if ticket is None:
            return None
        response = await self._build_response(ticket)
        response.agency_message = await current_broadcast(ticket.agency_id)
        return response

    async def get_ws_snapshot(self, ticket_id: str, user_id: str) -> dict | None:
        """
        État courant d'un ticket au format d'un événement `queue_update`.

        Envoyé au client à chaque (re)connexion WebSocket : le WebSocket ne rejoue pas
        l'historique, ce snapshot lui donne immédiatement son état réel.

        Returns:
            Dict prêt à sérialiser, ou None si le ticket n'existe pas / n'appartient pas à l'user.
        """
        try:
            ticket = await self._get_ticket_for_owner(ticket_id, user_id)
        except HTTPException:
            return None
        response = await self._build_response(ticket)
        return {
            "type": EventType.QUEUE_UPDATE.value,
            "ticket_id": ticket.id,
            "ticket_number": ticket.number,
            "status": response.status,
            "position": response.position,
            "total_in_queue": response.total_in_queue,
            "estimated_wait_minutes": response.estimated_wait_minutes,
            "estimated_wait_confidence": response.estimated_wait_confidence,
            "eta_calculated_at": response.eta_calculated_at.isoformat() if response.eta_calculated_at else None,
            "eta_version": response.eta_version,
            "current_called_number": await self._current_called_number(ticket.service_id, ticket.org_id) or "",
            "counter_name": ticket.counter_name,
            # Échéance de présentation (CALLED seulement) et horodatages du
            # cycle de vie : le snapshot est envoyé à chaque (re)connexion, et
            # c'est le seul message qu'un mobile redémarré reçoit. Sans eux, il
            # perdait le compte à rebours d'appel et ne pouvait pas résumer
            # l'attente après le passage.
            "present_before": _iso(response.present_before),
            "created_at": _iso(response.created_at),
            "called_at": _iso(response.called_at),
            "served_at": _iso(response.served_at),
            "done_at": _iso(response.done_at),
            # Absence : fenêtre et droit de reprise, pour qu'un mobile
            # reconnecté pendant l'absence affiche le même écran que celui qui
            # a reçu `ticket_absent` en direct.
            "recovery_expires_at": _iso(response.recovery_expires_at),
            "missed_count": response.missed_count,
            "recovery_allowed": response.recovery_allowed,
            "missed_limit": response.missed_limit,
            # Message de l'agence en cours : un mobile qui se connecte après
            # l'annonce doit la voir, pas seulement ceux qui étaient en ligne.
            "agency_message": await current_broadcast(ticket.agency_id),
        }

    async def get_history(
        self, user_id: str, page: int = 1
    ) -> TicketHistoryResponse:
        """
        Retourne l'historique paginé des tickets d'un utilisateur.

        Args:
            user_id: ID de l'utilisateur
            page: Numéro de page (commence à 1)

        Returns:
            TicketHistoryResponse avec items, total, page, has_next
        """
        page_size = 20
        offset = (page - 1) * page_size

        count_result = await self.db.execute(
            select(func.count(Ticket.id)).where(Ticket.user_id == user_id)
        )
        total = count_result.scalar() or 0

        result = await self.db.execute(
            select(Ticket)
            .where(Ticket.user_id == user_id)
            .order_by(Ticket.created_at.desc())
            .limit(page_size)
            .offset(offset)
        )
        tickets = result.scalars().all()

        items = []
        for t in tickets:
            position, queue_total = 0, 0
            if t.status == TicketStatus.WAITING:
                # Un ticket encore en file doit afficher sa vraie position.
                # Avant, `get_history` renvoyait 0 pour tout le monde : le mobile
                # annonçait « position 0 » à un client qui attendait (P1-12).
                try:
                    position = await _facade.get_queue_position(
                        t.org_id, t.agency_id, t.service_id, t.id
                    )
                    queue_total = await _facade.get_queue_size(t.org_id, t.agency_id, t.service_id)
                except Exception as exc:
                    logger.warning(
                        f"File indisponible pour l'historique du ticket {t.number} ({exc}) "
                        ": position laissée à 0"
                    )
            eta = t.estimated_wait_minutes
            if t.status == TicketStatus.WAITING:
                service = await self._get_service_row(t.service_id, t.org_id)
                eta = await self.estimate_ticket_wait_minutes(
                    t,
                    service,
                )
            items.append(self._to_response(
                t, position=position, total=queue_total, eta=eta
            ))

        # Noms lisibles en UNE requête pour toute la page : sans eux, le
        # mobile ne peut afficher que « B-012, terminé » — ni l'agence ni le
        # service. Un appel par ticket ferait du N+1 ; on regroupe par service.
        await self._fill_context_names_bulk(items)

        return TicketHistoryResponse(
            items=items,
            total=total,
            page=page,
            page_size=page_size,
            has_next=(offset + page_size) < total,
        )

    async def list_queue(
        self,
        agency_id: str,
        service_id: str,
        actor: User,
    ) -> QueueListResponse:
        """
        File d'attente d'un service, vue par le staff (constat P1-8 de l'audit).

        Avant cet endpoint, le staff n'avait aucun moyen de voir qui attendait :
        il fallait connaître l'UUID d'un ticket pour le clôturer, et la
        supervision d'une agence bondée se faisait à l'aveugle.

        L'ordre est calculé depuis PostgreSQL, PAS depuis Redis :
          - la base est la source de vérité, l'ordre reste correct même si Redis
            est indisponible (or c'est précisément en cas d'incident qu'on a
            besoin de voir la file) ;
          - il reproduit exactement l'ordre d'appel, puisque `queue_score` classe
            par priorité puis par `created_at`, comme le tri ci-dessous.

        Args:
            agency_id: Branch dont on liste la file
            service_id: Service (chaque service a sa propre file)
            actor: Utilisateur authentifié, rôle ≥ AGENT

        Returns:
            QueueListResponse : compteurs + entrées WAITING (ordonnées), puis
            CALLED et SERVING.

        Raises:
            HTTPException 403: Rôle insuffisant ou branche hors périmètre
            HTTPException 404: Branche ou service introuvable dans l'organisation
        """
        # Un client n'a rien à faire ici, même si le routeur le filtre déjà :
        # la garde est dans le service pour protéger les appels internes.
        if ROLE_RANK[actor.role] < ROLE_RANK[UserRole.AGENT]:
            raise forbidden("Réservé au personnel d'agence", code="STAFF_ONLY")

        branch = await self._get_agency(agency_id, actor.org_id)

        # Périmètre : un agent/superviseur ne voit que ses branches d'affectation.
        if actor.role not in ORG_WIDE_ROLES:
            if branch.id not in await get_staff_branch_ids(self.db, actor):
                raise forbidden(
                    "Vous n'êtes pas affecté à cette agence", code="BRANCH_FORBIDDEN"
                )

        service = await self._get_service(service_id, branch.id, branch.org_id)

        rows = (
            await self.db.execute(
                select(Ticket).where(
                    Ticket.org_id == branch.org_id,
                    Ticket.agency_id == branch.id,
                    Ticket.service_id == service.id,
                    Ticket.status.in_(
                        [TicketStatus.WAITING, TicketStatus.CALLED, TicketStatus.SERVING]
                    ),
                )
            )
        ).scalars().all()

        now = datetime.now(timezone.utc)
        waiting = [t for t in rows if t.status == TicketStatus.WAITING]
        called = [t for t in rows if t.status == TicketStatus.CALLED]
        serving = [t for t in rows if t.status == TicketStatus.SERVING]

        # Même clé de tri que `queue_score` : priorité décroissante, puis FIFO.
        waiting.sort(key=lambda t: (-PRIORITY_SCORES[t.priority], as_utc(t.created_at)))
        called.sort(key=lambda t: as_utc(t.called_at or t.created_at))
        serving.sort(key=lambda t: as_utc(t.served_at or t.called_at or t.created_at))

        entries: list[QueueEntry] = []
        for index, ticket in enumerate(waiting, start=1):
            entries.append(self._queue_entry(ticket, position=index, now=now))
        for ticket in called + serving:
            # Position 0 = hors file d'attente : le ticket est déjà au guichet.
            entries.append(self._queue_entry(ticket, position=0, now=now))

        waits = [e.waiting_since_minutes for e in entries[: len(waiting)]]
        return QueueListResponse(
            agency_id=branch.id,
            service_id=service.id,
            service_name=service.name,
            waiting_count=len(waiting),
            called_count=len(called),
            serving_count=len(serving),
            average_wait_minutes=round(sum(waits) / len(waits)) if waits else None,
            entries=entries,
            generated_at=now,
        )

    async def list_held_tickets(self, agency_id: str, actor: User) -> HeldTicketsResponse:
        """
        Tickets en suspens d'une agence : ABSENT et INCOMPLETE.

        Une seule vérité pour tous les guichets. Chaque poste affichait jusque-là
        sa propre liste, tirée de son cache local : le client qui reprenait sa
        place depuis son téléphone restait « absent » au guichet, et un agent
        pouvait tenter de remettre en file un ticket déjà revenu.

        Même périmètre que `list_queue` : un agent ou un superviseur ne voit que
        ses agences d'affectation.
        """
        if ROLE_RANK[actor.role] < ROLE_RANK[UserRole.AGENT]:
            raise forbidden("Réservé au personnel d'agence", code="STAFF_ONLY")

        branch = await self._get_agency(agency_id, actor.org_id)
        if actor.role not in ORG_WIDE_ROLES:
            if branch.id not in await get_staff_branch_ids(self.db, actor):
                raise forbidden(
                    "Vous n'êtes pas affecté à cette agence", code="BRANCH_FORBIDDEN"
                )

        now = datetime.now(timezone.utc)
        rows = (
            await self.db.execute(
                select(Ticket).where(
                    Ticket.org_id == branch.org_id,
                    Ticket.agency_id == branch.id,
                    Ticket.status.in_([TicketStatus.ABSENT, TicketStatus.INCOMPLETE]),
                    Ticket.created_at >= now - self.HELD_TICKETS_MAX_AGE,
                )
            )
        ).scalars().all()

        service_names: dict[str, str] = {}
        service_ids = {ticket.service_id for ticket in rows}
        if service_ids:
            service_names = {
                row.id: row.name
                for row in (
                    await self.db.execute(
                        select(Service.id, Service.name).where(Service.id.in_(service_ids))
                    )
                ).all()
            }

        entries: list[HeldTicketEntry] = []
        for ticket in rows:
            missed = ticket.missed_count or 0
            if ticket.status == TicketStatus.ABSENT:
                deadline = self._recovery_deadline(ticket)
                allowed = (
                    missed < settings.MAX_MISSED_COUNT
                    and (deadline is None or now < deadline)
                )
                since = ticket.last_missed_at or ticket.called_at
            else:
                deadline = None
                allowed = True
                since = ticket.served_at or ticket.called_at
            entries.append(HeldTicketEntry(
                ticket_id=ticket.id,
                number=ticket.number,
                status=ticket.status.value,
                priority=ticket.priority.value,
                service_id=ticket.service_id,
                service_name=service_names.get(ticket.service_id),
                counter_name=ticket.counter_name,
                missed_count=missed,
                max_missed_count=settings.MAX_MISSED_COUNT,
                recovery_expires_at=deadline,
                recovery_allowed=allowed,
                held_since=since,
                created_at=ticket.created_at,
            ))

        entries.sort(
            key=lambda e: as_utc(e.held_since or e.created_at), reverse=True
        )
        return HeldTicketsResponse(agency_id=branch.id, entries=entries, generated_at=now)
