"""
Contrôles d'accès du moteur de file — extrait de `app/services/ticket_service.py`
(B-04, lot 4).

Mixin sans état : il ne suppose que `self.db` (AsyncSession). Les méthodes
gardent leur nom, donc aucun appelant n'est modifié.
"""
from fastapi import HTTPException, status
from sqlalchemy import select

from app.core.access import ORG_WIDE_ROLES, forbidden, get_staff_branch_ids
from app.models.counter import Counter
from app.models.employee import Employee, EmployeeStatus
from app.models.ticket import Ticket, TicketStatus
from app.models.user import User, UserRole

# Rôles autorisés à appeler depuis n'importe quel guichet de leur organisation.
# Un AGENT, lui, ne peut appeler que depuis le guichet qui lui est affecté.
ANY_COUNTER_ROLES: set[UserRole] = {
    UserRole.SUPERVISOR,
    UserRole.ADMIN_AGENCY,
    UserRole.ADMIN_ORG,
    UserRole.SUPER_ADMIN,
}


class TicketAccessMixin:
    """Vérifie qui peut appeler, depuis quel guichet, et sur quel ticket."""

    async def _get_callable_counter(
        self, counter_id: str, agency_id: str, org_id: str, *, for_update: bool = False
    ) -> Counter:
        """
        Récupère un guichet depuis lequel on peut appeler un ticket.

        Le guichet doit appartenir à l'organisation ET à la branch demandée,
        être actif et ouvert.

        Args:
            counter_id: Guichet visé
            agency_id: Branch attendue
            org_id: Organisation attendue
            for_update: Pose un verrou de ligne (SELECT … FOR UPDATE) pour sérialiser
                        deux appels simultanés depuis le même guichet. Sans effet
                        sur SQLite (tests), qui ne connaît pas cette clause.

        Raises:
            HTTPException 404: Guichet introuvable dans cette org/branch
            HTTPException 400: Guichet fermé
        """
        query = select(Counter).where(
            Counter.id == counter_id,
            Counter.org_id == org_id,
            Counter.agency_id == agency_id,
            Counter.is_active == True,  # noqa: E712
        )
        if for_update:
            query = query.with_for_update()
        result = await self.db.execute(query)
        counter = result.scalar_one_or_none()
        if not counter:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={"code": "COUNTER_NOT_FOUND", "message": "Guichet introuvable dans cette agence"},
            )
        if not counter.is_open:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"code": "COUNTER_CLOSED", "message": "Ce guichet est fermé. Ouvrez-le avant d'appeler un ticket"},
            )
        if counter.is_paused:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"code": "COUNTER_PAUSED", "message": "Ce guichet est en pause"},
            )
        return counter

    async def _verify_agent_assignment(self, actor: User, counter: Counter) -> None:
        """
        Vérifie que l'appelant a le droit d'utiliser ce guichet.

        Superviseurs et au-dessus : n'importe quel guichet de leur organisation.
        AGENT : uniquement le guichet qui lui est affecté (Employee actif).

        Raises:
            HTTPException 403: Agent non affecté à ce guichet
        """
        if actor.role in ANY_COUNTER_ROLES:
            return

        result = await self.db.execute(
            select(Employee.id).where(
                Employee.user_id == actor.id,
                Employee.org_id == counter.org_id,
                Employee.counter_id == counter.id,
                Employee.status == EmployeeStatus.ACTIVE,
            )
        )
        if result.scalar_one_or_none() is None:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "code": "COUNTER_NOT_ASSIGNED",
                    "message": "Vous n'êtes pas affecté à ce guichet",
                },
            )

    async def _assert_counter_free(self, counter: Counter) -> None:
        """
        Refuse un nouvel appel tant que le guichet traite encore un client.

        `Counter.current_ticket_id` est la seule trace du client en cours au guichet.
        S'il pointe sur un ticket CALLED ou SERVING, appeler le suivant laisserait ce
        client sans guichet : il resterait CALLED et serait déclaré ABSENT par le
        scheduler au bout de ABSENT_TIMEOUT_SECONDS, alors qu'il est présent.

        Un `current_ticket_id` périmé (ticket terminé, annulé, transféré) ne bloque
        pas : le statut réel est relu en base, jamais supposé.

        Raises:
            HTTPException 409: Le guichet traite déjà un ticket
        """
        if not counter.current_ticket_id:
            return

        row = (await self.db.execute(
            select(Ticket.number, Ticket.status).where(Ticket.id == counter.current_ticket_id)
        )).first()
        if row is None:
            return

        number, ticket_status = row
        if ticket_status not in (TicketStatus.CALLED, TicketStatus.SERVING):
            return

        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "COUNTER_BUSY",
                "message": (
                    f"Le guichet traite déjà {number}. Terminez ce ticket, "
                    "marquez-le absent ou transférez-le avant d'appeler le suivant."
                ),
                "ticket_number": number,
                "ticket_status": ticket_status.value,
            },
        )

    async def _assert_staff_can_handle(self, actor: User, ticket: Ticket) -> None:
        """
        Vérifie qu'un membre du staff peut agir sur un ticket appelé / en service.

        - SUPER_ADMIN, ADMIN_ORG : tout ticket de leur périmètre.
        - SUPERVISOR, ADMIN_AGENCY : tickets de leurs branches.
        - AGENT : uniquement les tickets de SON guichet (ticket.counter_id affecté).

        Raises:
            HTTPException 403: Ticket d'un autre guichet / d'une autre branch
        """
        if actor.role in ORG_WIDE_ROLES:
            return
        if actor.role == UserRole.AGENT:
            result = await self.db.execute(
                select(Employee.counter_id).where(
                    Employee.user_id == actor.id,
                    Employee.org_id == ticket.org_id,
                    Employee.status == EmployeeStatus.ACTIVE,
                    Employee.counter_id.isnot(None),
                )
            )
            assigned = {c for (c,) in result.all()}
            if ticket.counter_id is None or ticket.counter_id not in assigned:
                raise forbidden("Ce ticket n'est pas à votre guichet", code="TICKET_NOT_YOURS")
            return
        await self._assert_staff_in_branch(actor, ticket)

    async def _assert_staff_in_branch(self, actor: User, ticket: Ticket) -> None:
        """
        Vérifie que le ticket appartient à une branch où le staff est affecté.

        ADMIN_ORG / SUPER_ADMIN : toutes les branches de leur périmètre.

        Raises:
            HTTPException 403: Ticket d'une autre branch
        """
        if actor.role in ORG_WIDE_ROLES:
            return
        if ticket.agency_id not in await get_staff_branch_ids(self.db, actor):
            raise forbidden("Ce ticket appartient à une autre agence", code="BRANCH_FORBIDDEN")
