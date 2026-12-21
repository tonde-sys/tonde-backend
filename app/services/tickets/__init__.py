"""Modules internes du moteur de file (découpage de `TicketService`, tâche B-04).

`app/services/ticket_service.py` reste le point d'entrée : il réexporte les noms
publics de ces modules pour ne pas casser les imports existants (routers,
scheduler, services voisins, tests). Ne pas le supprimer.
"""
