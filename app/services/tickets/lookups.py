"""
Lecture d'un ticket en base — extrait de `app/services/ticket_service.py` (B-04, lot 3).

Mixin sans état : il ne suppose que `self.db` (AsyncSession), posé par
`TicketService.__init__`. Les méthodes gardent leur nom, donc aucun appelant
n'est modifié.
"""
from fastapi import HTTPException, status
from sqlalchemy import select

from app.models.branch import Branch, Service
from app.models.employee import Employee, EmployeeStatus
from app.models.ticket import Ticket
from app.models.user import User, UserRole
from app.services.tickets.statuses import ACTIVE_STATUSES


class TicketLookupsMixin:
    """Accès en lecture aux branches, services et tickets, dans le périmètre du tenant."""

    async def _get_agency_for_creation(
        self, agency_id: str, user_org_id: str | None
    ) -> Branch:
        """
        Récupère une branch pour la création de ticket.

        Si user_org_id est fourni, vérifie l'appartenance à cette organisation.
        Si user_org_id est None (client OTP sans affiliation), cherche la branch globalement.
        """
        query = select(Branch).where(Branch.id == agency_id)
        if user_org_id:
            query = query.where(Branch.org_id == user_org_id)

        result = await self.db.execute(query)
        branch = result.scalar_one_or_none()
        if not branch:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={"code": "BRANCH_NOT_FOUND", "message": "Branch introuvable"},
            )
        return branch

    async def _get_agency(self, agency_id: str, org_id: str) -> Branch:
        """Récupère une branch en vérifiant son appartenance à l'organisation."""
        result = await self.db.execute(
            select(Branch).where(
                Branch.id == agency_id,
                Branch.org_id == org_id,
            )
        )
        branch = result.scalar_one_or_none()
        if not branch:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={"code": "BRANCH_NOT_FOUND", "message": "Branch introuvable"},
            )
        return branch

    async def _get_service(
        self, service_id: str, agency_id: str, org_id: str | None
    ) -> Service:
        """Récupère un service en vérifiant son appartenance à la branch et l'org."""
        query = select(Service).where(
            Service.id == service_id,
            Service.branch_id == agency_id,
        )
        if org_id:
            query = query.where(Service.org_id == org_id)

        result = await self.db.execute(query)
        service = result.scalar_one_or_none()
        if not service:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={"code": "SERVICE_NOT_FOUND", "message": "Service introuvable"},
            )
        return service

    async def _get_service_row(self, service_id: str, org_id: str | None = None) -> Service | None:
        """Récupère un service dans son tenant lorsque celui-ci est connu."""
        query = select(Service).where(Service.id == service_id)
        if org_id:
            query = query.where(Service.org_id == org_id)
        result = await self.db.execute(query)
        return result.scalar_one_or_none()

    async def _get_ticket_by_id(self, ticket_id: str, org_id: str) -> Ticket:
        """Récupère un ticket en vérifiant son org_id (isolation multi-tenant)."""
        result = await self.db.execute(
            select(Ticket).where(
                Ticket.id == ticket_id,
                Ticket.org_id == org_id,
            )
        )
        ticket = result.scalar_one_or_none()
        if not ticket:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={"code": "TICKET_NOT_FOUND", "message": "Ticket introuvable"},
            )
        return ticket

    async def _get_ticket_for_owner(self, ticket_id: str, user_id: str) -> Ticket:
        """
        Récupère un ticket par son ID ET son propriétaire (client sans organisation).

        Les clients OTP ont User.org_id = NULL : on ne peut pas filtrer par org_id
        de l'utilisateur. L'isolation vient du filtre user_id — un client ne peut
        jamais atteindre le ticket d'un autre. Retourne 404 (jamais 403) pour ne
        pas révéler l'existence d'un ticket appartenant à quelqu'un d'autre.

        Raises:
            HTTPException 404: Ticket introuvable ou appartenant à un autre user
        """
        result = await self.db.execute(
            select(Ticket).where(
                Ticket.id == ticket_id,
                Ticket.user_id == user_id,
            )
        )
        ticket = result.scalar_one_or_none()
        if not ticket:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={"code": "TICKET_NOT_FOUND", "message": "Ticket introuvable"},
            )
        return ticket

    async def _get_ticket_for_staff(self, ticket_id: str, actor: User) -> Ticket:
        """
        Récupère un ticket pour un membre du staff, dans le périmètre de son organisation.

        SUPER_ADMIN (équipe Tonde) peut atteindre le ticket de n'importe quelle organisation.
        Les autres sont limités à la leur : un ticket d'une autre org est « introuvable ».

        Raises:
            HTTPException 404: Ticket introuvable dans le périmètre de l'acteur
        """
        if actor.role == UserRole.SUPER_ADMIN:
            result = await self.db.execute(select(Ticket).where(Ticket.id == ticket_id))
            ticket = result.scalar_one_or_none()
            if not ticket:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail={"code": "TICKET_NOT_FOUND", "message": "Ticket introuvable"},
                )
            return ticket
        return await self._get_ticket_by_id(ticket_id, actor.org_id or "")

    async def _find_ticket(self, ticket_id: str, org_id: str) -> Ticket | None:
        """Récupère un ticket par ID dans l'org, ou None s'il n'existe pas (sans lever d'erreur)."""
        result = await self.db.execute(
            select(Ticket).where(Ticket.id == ticket_id, Ticket.org_id == org_id)
        )
        return result.scalar_one_or_none()

    async def _find_by_client_action(self, user_id: str, client_action_id: str) -> Ticket | None:
        """Retrouve le ticket déjà créé pour (user, client_action_id), s'il existe."""
        result = await self.db.execute(
            select(Ticket).where(
                Ticket.user_id == user_id,
                Ticket.client_action_id == client_action_id,
            )
        )
        return result.scalar_one_or_none()

    async def _get_active_ticket(self, user_id: str) -> Ticket | None:
        """
        Vérifie si l'utilisateur possède un ticket actif sur toute la plateforme.

        Règle DÉCISION 1 : vérification globale, sans filtre sur agency_id.
        Les statuts bloquants sont définis par ACTIVE_STATUSES.

        Args:
            user_id: ID de l'utilisateur à vérifier.

        Returns:
            Le ticket actif trouvé, ou None si l'utilisateur est libre.
        """
        result = await self.db.execute(
            select(Ticket).where(
                Ticket.user_id == user_id,
                Ticket.status.in_(ACTIVE_STATUSES),
            )
        )
        return result.scalars().first()
