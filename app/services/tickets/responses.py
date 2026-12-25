"""Sérialisation enrichie d'un ticket — extrait de `app/services/ticket_service.py` (B-04, lot 5).

Mixin sans état : il ne suppose que `self.db` (AsyncSession), posé par
`TicketService.__init__`. Les méthodes gardent leur nom, donc aucun appelant
n'est modifié. Elles appellent d'autres helpers de `TicketService`
(`_get_service_row`, `_count_waiting_in_db`, `estimate_ticket_wait_minutes`,
`_to_response`) qui restent sur la façade.
"""
import logging

from fastapi import HTTPException, status
from sqlalchemy import func, or_, select

from app.models.branch import Branch, Service
from app.models.eta import EtaPrediction
from app.models.organization import Organization
from app.models.ticket import Ticket, TicketStatus
from app.models.user import User
from app.schemas.ticket import TicketResponse
from app.services.eta_service import ServiceQueueEstimate
# Résolution via la façade pour rester compatible avec les tests qui patchent
# `app.services.ticket_service.<fonction_redis>` (la façade réexporte ces noms).
import app.services.ticket_service as _facade
from app.models.ticket import PRIORITY_SCORES

logger = logging.getLogger(__name__)


class TicketResponsesMixin:
    """Construit et enrichit les réponses `TicketResponse` (position, ETA, noms, identité)."""

    async def _build_response(self, ticket: Ticket) -> TicketResponse:
        """
        Construit la réponse complète d'un ticket (position, total, ETA).

        Auto-réparation : un ticket WAITING absent de Redis est réinséré à sa place d'origine.

        Dégradation : si Redis est indisponible, la position exacte est inconnue mais
        la lecture ne doit PAS échouer. On renvoie alors la position 0 (inconnue) et
        le nombre d'attente lu en base. L'AWTE calcule son estimation depuis l'état
        PostgreSQL et renvoie null si elle ne peut pas établir une capacité fiable.
        """
        position = 0
        total = 0
        eta = ticket.estimated_wait_minutes
        estimate: ServiceQueueEstimate | None = None
        service = await self._get_service_row(ticket.service_id, ticket.org_id)

        if ticket.status == TicketStatus.WAITING:
            try:
                position = await _facade.get_queue_position(
                    ticket.org_id, ticket.agency_id, ticket.service_id, ticket.id
                )
                if position == 0:
                    position = await _facade.add_to_queue(
                        ticket.org_id, ticket.agency_id, ticket.service_id, ticket.id,
                        PRIORITY_SCORES[ticket.priority],
                        sequence=ticket.queue_sequence,
                    )
                    logger.warning(f"Ticket {ticket.number} absent de Redis : remis en file (auto-réparation)")
                total = await _facade.get_queue_size(ticket.org_id, ticket.agency_id, ticket.service_id)
                result = await self.estimate_ticket_wait_minutes(
                    ticket, service, return_estimate=True
                )
                if isinstance(result, ServiceQueueEstimate):
                    estimate = result
                    eta = result.ticket_minutes.get(ticket.id)
                else:
                    eta = result
            except Exception as exc:  # noqa: BLE001 — Redis ne doit jamais casser une lecture
                logger.warning(
                    f"File indisponible pour {ticket.number} ({exc}) : position inconnue, "
                    "repli sur la base"
                )
                position = 0
                total = await self._count_waiting_in_db(ticket.service_id)
                result = await self.estimate_ticket_wait_minutes(
                    ticket, service, return_estimate=True
                )
                if isinstance(result, ServiceQueueEstimate):
                    estimate = result
                    eta = result.ticket_minutes.get(ticket.id)
                else:
                    eta = result

        response = self._to_response(ticket, position=max(0, position), total=total, eta=eta)
        # Lot 4 : la lecture ne persiste plus rien. Les métadonnées ETA viennent
        # du calcul en mémoire, sinon elles décriraient une prévision périmée.
        await self._fill_eta_metadata(response, ticket, estimate)
        # Signature à 3 arguments introduite par AWTE (org_id requis pour
        # l'isolation multi-tenant des noms d'affichage).
        await self._fill_context_names(response, ticket.service_id, ticket.org_id)
        # Anti-fraude (QAPE/main) : identité du client pour le guichetier.
        await self._fill_client_identity(response, ticket.user_id)
        return response

    async def _fill_eta_metadata(
        self,
        response: TicketResponse,
        ticket: Ticket,
        estimate: ServiceQueueEstimate | None = None,
    ) -> None:
        """Attache les métadonnées de la prévision calculée pour cette lecture.

        Lot 4 : la confiance et l'horodatage viennent du `ServiceQueueEstimate`
        en mémoire, sinon ils décriraient une prévision périmée et non la valeur
        `estimated_wait_minutes` effectivement renvoyée au client.

        `eta_version` garde sa sémantique historique de numéro de séquence issu
        de `EtaPrediction` : le mobile compare ce champ entre deux lectures,
        et un timestamp ms (utilisé côté WebSocket/public) casserait cette
        comparaison. On ne surcharge donc pas ce champ avec `estimate.version`.
        """
        if estimate is not None and ticket.id in estimate.ticket_details:
            detail = estimate.ticket_details[ticket.id]
            response.estimated_wait_confidence = detail.confidence
            response.eta_calculated_at = estimate.calculated_at
        if not ticket.org_id:
            return
        prediction = (await self.db.execute(
            select(EtaPrediction)
            .where(
                EtaPrediction.ticket_id == ticket.id,
                EtaPrediction.org_id == ticket.org_id,
                EtaPrediction.branch_id == ticket.agency_id,
                EtaPrediction.service_id == ticket.service_id,
            )
            .order_by(EtaPrediction.version.desc())
            .limit(1)
        )).scalar_one_or_none()
        if prediction is None:
            return
        response.eta_version = prediction.version

    async def _fill_context_names(
        self, response: TicketResponse, service_id: str, org_id: str | None = None
    ) -> None:
        """
        Renseigne les noms lisibles (organisation, agence, service) d'une réponse.

        Une seule requête, en LEFT JOIN : `services.org_id` et `branches.org_id`
        sont nullables. Un INNER JOIN ferait disparaître les tickets rattachés à
        une agence sans organisation — cas hérité, mais qui existe en base.

        N'échoue jamais : un nom manquant dégrade l'affichage (le mobile retombe
        sur son cache local), il ne doit pas empêcher la consultation du ticket.
        """
        try:
            query = (
                select(
                    Service.name,
                    Branch.name,
                    Organization.id,
                    Organization.name,
                )
                .select_from(Service)
                .outerjoin(Branch, Branch.id == Service.branch_id)
                .outerjoin(Organization, Organization.id == Branch.org_id)
                .where(Service.id == service_id)
            )
            if org_id:
                # A legacy branch may have lost its org link while its service
                # still carries the ticket's tenant. Keep display names in that
                # case without exposing a different tenant's service row.
                query = query.where(or_(Branch.org_id == org_id, Service.org_id == org_id))
            row = (await self.db.execute(query)).first()
        except Exception as exc:  # noqa: BLE001 — l'affichage ne casse pas la lecture
            logger.warning(
                f"Noms d'affichage indisponibles pour le service {service_id} : {exc}"
            )
            return
        if row is None:
            return
        service_name, branch_name, org_id, org_name = row
        response.service_name = service_name
        response.agency_name = branch_name
        response.organization_id = org_id
        response.organization_name = org_name

    async def _fill_context_names_bulk(self, responses: list[TicketResponse]) -> None:
        """
        Variante de `_fill_context_names` pour une page de tickets.

        Une seule requête (LEFT JOIN, mêmes raisons que la version unitaire)
        filtrée sur l'ensemble des services de la page. Tous les tickets d'une
        page appartiennent au même client, donc à des services qu'il a
        réellement fréquentés : aucun nom d'un autre tenant ne peut fuiter.
        N'échoue jamais — un nom manquant dégrade seulement l'affichage.
        """
        service_ids = {r.service_id for r in responses if r.service_id}
        if not service_ids:
            return
        try:
            rows = (await self.db.execute(
                select(
                    Service.id,
                    Service.name,
                    Branch.name,
                    Organization.id,
                    Organization.name,
                )
                .select_from(Service)
                .outerjoin(Branch, Branch.id == Service.branch_id)
                .outerjoin(Organization, Organization.id == Branch.org_id)
                .where(Service.id.in_(service_ids))
            )).all()
        except Exception as exc:  # noqa: BLE001 — l'affichage ne casse pas la lecture
            logger.warning(f"Noms d'affichage de l'historique indisponibles : {exc}")
            return
        names = {row[0]: row[1:] for row in rows}
        for response in responses:
            found = names.get(response.service_id)
            if found is None:
                continue
            service_name, branch_name, org_id, org_name = found
            response.service_name = service_name
            response.agency_name = branch_name
            response.organization_id = org_id
            response.organization_name = org_name

    async def _fill_client_identity(self, response: TicketResponse, user_id: str) -> None:
        """
        Renseigne l'identité du client (nom, téléphone) sur la réponse.

        Anti-fraude : le guichetier voit qui a pris le ticket quand il l'appelle,
        pour vérifier que la personne présente au guichet correspond à celle qui
        a réservé. Sans cela, un fraudeur pouvait vendre un ticket : le guichetier
        n'avait aucun moyen de savoir à qui il appartenait.

        N'échoue jamais : un user supprimé ou sans nom dégrade l'affichage (le
        guichetier voit « Client » au lieu d'un nom), il ne doit pas empêcher
        la consultation du ticket.
        """
        try:
            user = (await self.db.execute(
                select(User.name, User.phone).where(User.id == user_id)
            )).first()
        except Exception as exc:  # noqa: BLE001 — l'affichage ne casse pas la lecture
            logger.warning(
                f"Identité client indisponible pour user {user_id} : {exc}"
            )
            return
        if user is None:
            return
        response.client_name = user.name or None
        response.client_phone = user.phone or None