"""Statuts « actifs » du moteur de file — extrait de `ticket_service.py` (B-04).

`ticket_service.py` réexporte `ACTIVE_STATUSES` pour que les imports existants
(routers, `auth_service`, tests) continuent de fonctionner.
"""
from app.models.ticket import TicketStatus

# Statuts considérés comme "actifs" — bloquent la création d'un nouveau ticket.
# Règle MVP DÉCISION 1 : 1 seul ticket actif par utilisateur sur TOUTE la plateforme.
ACTIVE_STATUSES: list[TicketStatus] = [
    TicketStatus.WAITING,
    TicketStatus.CALLED,
    TicketStatus.SERVING,
    TicketStatus.ABSENT,
    TicketStatus.TRANSFERRED,
    TicketStatus.INCOMPLETE,
]
