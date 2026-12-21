"""
Sérialisation d'un ticket — extrait de `app/services/ticket_service.py` (B-04, lot 2).

Trois fonctions pures, sans accès base ni Redis :
  - `presentation_deadline` : heure limite de présentation d'un ticket appelé ;
  - `queue_entry` : une ligne de la liste de file ;
  - `to_response` : un `TicketResponse` complet.

`ticket_service.py` garde les mêmes méthodes statiques et délègue ici, donc les
appelants (`TicketService.presentation_deadline`, tests de contrat) ne changent pas.
"""
from datetime import datetime, timedelta

from app.core.config import settings
from app.models.ticket import Ticket, TicketSource, TicketStatus
from app.schemas.ticket import QueueEntry, TicketResponse
from app.services.tickets.time_rules import as_utc


def presentation_deadline(ticket: Ticket) -> datetime | None:
    """
    Heure limite de présentation au guichet d'un ticket APPELÉ.

    Le compte à rebours repart à chaque annonce : à l'appel (`called_at`)
    puis à chaque relance. La dernière annonce se lit dans
    `grace_expires_at`, que l'appel ET la relance posent à
    `annonce + GRACE_PERIOD_SECONDS` — c'est donc la même ancre que
    `_schedule_absent_deadlines`, sans dépendre de Redis.

    Exposée pour que le mobile affiche le compte à rebours même après un
    redémarrage (le message `your_turn`, lui, n'est pas rejoué). None hors
    de l'état CALLED : il n'y a alors aucune échéance à tenir.
    """
    if ticket.status != TicketStatus.CALLED:
        return None
    if ticket.grace_expires_at is not None:
        anchor = as_utc(ticket.grace_expires_at) - timedelta(
            seconds=settings.GRACE_PERIOD_SECONDS
        )
    elif ticket.called_at is not None:
        anchor = as_utc(ticket.called_at)
    else:
        return None
    return anchor + timedelta(seconds=settings.ABSENT_TIMEOUT_SECONDS)


def queue_entry(ticket: Ticket, *, position: int, now: datetime) -> QueueEntry:
    """Sérialise un ticket pour la liste de file (aucun objet ORM en sortie)."""
    # L'ancienneté se mesure depuis l'entrée dans l'état courant, pas depuis
    # la création : un ticket rappelé après une absence ne doit pas afficher
    # 40 minutes d'attente alors qu'il vient de revenir en file.
    if ticket.status == TicketStatus.SERVING:
        since = ticket.served_at or ticket.called_at or ticket.created_at
    elif ticket.status == TicketStatus.CALLED:
        since = ticket.called_at or ticket.created_at
    else:
        since = ticket.created_at
    minutes = max(0, int((now - as_utc(since)).total_seconds() // 60))
    return QueueEntry(
        ticket_id=ticket.id,
        number=ticket.number,
        status=ticket.status.value,
        priority=ticket.priority.value,
        requested_priority=(
            ticket.requested_priority.value if ticket.requested_priority else None
        ),
        position=position,
        waiting_since_minutes=minutes,
        created_at=ticket.created_at,
        counter_name=ticket.counter_name,
    )


def to_response(
    ticket: Ticket, *, position: int, total: int, eta: int | None
) -> TicketResponse:
    """Sérialise un Ticket ORM en TicketResponse (jamais d'objet ORM brut en sortie)."""
    return TicketResponse(
        id=ticket.id,
        number=ticket.number,
        status=ticket.status.value,
        priority=ticket.priority.value,
        requested_priority=ticket.requested_priority.value if ticket.requested_priority else None,
        agency_id=ticket.agency_id,
        service_id=ticket.service_id,
        qr_token=ticket.qr_token,
        position=position,
        total_in_queue=total,
        estimated_wait_minutes=eta,
        created_at=ticket.created_at,
        counter_name=ticket.counter_name,
        called_at=ticket.called_at,
        served_at=ticket.served_at,
        done_at=ticket.done_at,
        grace_expires_at=ticket.grace_expires_at,
        recovery_expires_at=ticket.recovery_expires_at,
        missed_count=ticket.missed_count or 0,
        recovery_allowed=(
            (ticket.missed_count or 0) < settings.MAX_MISSED_COUNT
            if ticket.status == TicketStatus.ABSENT else None
        ),
        missed_limit=settings.MAX_MISSED_COUNT,
        source=ticket.source or TicketSource.APP.value,
        queue_sequence=ticket.queue_sequence,
        present_before=presentation_deadline(ticket),
    )
