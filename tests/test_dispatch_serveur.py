"""
D1 — le serveur arbitre le service à appeler.

Constat (backlog §5) : `CallNextRequest.service_id` est obligatoire, donc le
desktop porte la règle « choisir la file la plus chargée ». Un guichet peut
appeler n'importe quel service de sa branch, hors de sa compétence.

Le serveur doit choisir le service quand `service_id` est omis, selon la priorité
puis l'ancienneté — codées dans le score Redis de chaque file — puis déléguer au
`pop_next_ticket` existant, sans modifier le moteur de file.
"""
import uuid
from unittest.mock import AsyncMock, patch

import pytest

from app.models.branch import Service
from app.models.user import UserRole
from app.schemas.ticket import CallNextRequest
from app.services.ticket_service import TicketService
from tests.test_queue_atomicity import _world


def _agent(org_id: str, user_id: str | None = None) -> object:
    """Un super-viseur passe `_verify_agent_assignment` sans Employee dédié."""
    from app.models.user import User
    return User(
        id=user_id or f"agent-{uuid.uuid4().hex[:8]}",
        role=UserRole.SUPERVISOR,
        org_id=org_id,
    )


async def _service(db_session, org_id: str, agency_id: str, name: str, prefix: str) -> Service:
    service = Service(
        org_id=org_id,
        branch_id=agency_id,
        name=name,
        ticket_prefix=prefix,
        avg_duration_minutes=5,
    )
    db_session.add(service)
    await db_session.commit()
    await db_session.refresh(service)
    return service


@pytest.mark.asyncio
async def test_call_next_sans_service_id_choisit_la_file_la_plus_ancienne(
    db_session, mock_redis
):
    """Sans service_id, le serveur choisit la tête de file au score le plus bas."""
    org, agency, service_a, counter, _agent_user = await _world(db_session, counter_open=True)
    service_b = await _service(db_session, org.id, agency.id, "Crédit", "B")

    # Deux têtes de file : B créé avant A (score plus bas) → B doit être servi.
    scores = {
        service_a.id: ("ticket-A", 2000.0),
        service_b.id: ("ticket-B", 1000.0),
    }
    with patch("app.services.ticket_service.peek_next_ticket",
               new_callable=AsyncMock, side_effect=lambda o, a, s: scores.get(s)):
        with patch.object(TicketService, "_get_service", new_callable=AsyncMock):
            with patch.object(TicketService, "_pop_and_call",
                      new_callable=AsyncMock, return_value=None) as pop:
                await TicketService(db_session).call_next(
                    agency_id=agency.id,
                    service_id=None,
                    counter_id=counter.id,
                    org_id=org.id,
                    actor=_agent(org.id),
                )

    assert pop.await_count == 1
    assert pop.await_args.args[3] == service_b.id, (
        "le dispatch doit appeler la file dont la tête est la plus ancienne"
    )


@pytest.mark.asyncio
async def test_call_next_sans_service_id_file_vide_garde_le_contrat(
    db_session, mock_redis
):
    """Aucune file en attente → 200 success=False, comme aujourd'hui."""
    org, agency, service, counter, _agent_user = await _world(db_session, counter_open=True)
    with patch("app.services.ticket_service.peek_next_ticket",
               new_callable=AsyncMock, return_value=None):
        with patch.object(TicketService, "_get_service", new_callable=AsyncMock):
            result = await TicketService(db_session).call_next(
                agency_id=agency.id,
                service_id=None,
                counter_id=counter.id,
                org_id=org.id,
                actor=_agent(org.id),
            )

    assert result == {"success": False, "message": "Aucun ticket en attente"}


@pytest.mark.asyncio
async def test_peek_next_ticket_lit_le_score_redis_reel(db_session, mock_redis):
    """Le dispatch lit de vraies clés Redis, pas un dict de scores fabriqué."""
    from app.core.redis import add_to_queue, peek_next_ticket, queue_score
    from app.models.ticket import PRIORITY_SCORES, TicketPriority

    org, agency, service_a, _counter, _ = await _world(db_session, counter_open=True)
    service_b = await _service(db_session, org.id, agency.id, "Crédit", "B")
    # B créé avant A → score plus bas, donc B doit être élu.
    priorite = PRIORITY_SCORES[TicketPriority.STANDARD]
    await add_to_queue(org.id, agency.id, service_b.id, "ticket-B", priorite, sequence=1)
    await add_to_queue(org.id, agency.id, service_a.id, "ticket-A", priorite, sequence=2)

    # Le mock Redis de conftest renvoie [] par défaut : on simule le ZRANGE
    # WITHSCORES réel, avec un membre en bytes pour vérifier le décodage.
    score_b = queue_score(priorite, 1)
    score_a = queue_score(priorite, 2)
    mock_redis.zrange.side_effect = [
        [(b"ticket-B", score_b)],
        [(b"ticket-A", score_a)],
    ]
    tete_b = await peek_next_ticket(org.id, agency.id, service_b.id)
    tete_a = await peek_next_ticket(org.id, agency.id, service_a.id)
    assert tete_b is not None and tete_a is not None
    assert tete_b[0] == "ticket-B" and tete_a[0] == "ticket-A"
    assert tete_b[1] == score_b
    assert tete_b[1] < tete_a[1]


def test_call_next_request_accepte_service_id_absent():
    """Le schéma accepte l'absence de service_id (plus de 422)."""
    body = CallNextRequest(agency_id="agency", counter_id="counter")
    assert body.service_id is None


def test_call_next_request_traite_service_id_vide_comme_absent():
    """`""` ou des espaces valent « non précisé », pas un identifiant."""
    for vide in ("", "   "):
        body = CallNextRequest(
            agency_id="agency", counter_id="counter", service_id=vide
        )
        assert body.service_id is None
    # Un vrai identifiant n'est évidemment pas touché.
    body = CallNextRequest(
        agency_id="agency", counter_id="counter", service_id="service-1"
    )
    assert body.service_id == "service-1"


@pytest.mark.asyncio
async def test_call_next_rearbitre_si_la_file_elue_est_videe_entre_temps(
    db_session, mock_redis
):
    """TOCTOU : la file élue est vidée entre la lecture et le ZPOPMIN.

    Le serveur doit réarbitrer une fois et appeler la file suivante au lieu de
    répondre « Aucun ticket » alors qu'une autre file attend encore.
    """
    org, agency, service_a, counter, _agent_user = await _world(
        db_session, counter_open=True
    )
    service_b = await _service(db_session, org.id, agency.id, "Crédit", "B")

    # 1er arbitrage : B (1000) devance A (2000). Un autre guichet vide B entre
    # la lecture et le ZPOPMIN, donc le 2e arbitrage ne voit plus que A.
    tetes: dict[str, tuple[str, float] | None] = {
        service_a.id: ("ticket-A", 2000.0),
        service_b.id: ("ticket-B", 1000.0),
    }

    async def pop_et_vide_la_file(*_args, **_kwargs):
        tetes[service_b.id] = None
        return None

    with patch(
        "app.services.ticket_service.peek_next_ticket",
        new_callable=AsyncMock,
        side_effect=lambda o, a, s: tetes.get(s),
    ):
        with patch.object(TicketService, "_get_service", new_callable=AsyncMock):
            with patch.object(
                TicketService, "rebuild_queue", new_callable=AsyncMock, return_value=0
            ):
                with patch.object(
                    TicketService,
                    "_pop_and_call",
                    new_callable=AsyncMock,
                    side_effect=pop_et_vide_la_file,
                ) as pop:
                    result = await TicketService(db_session).call_next(
                        agency_id=agency.id,
                        service_id=None,
                        counter_id=counter.id,
                        org_id=org.id,
                        actor=_agent(org.id),
                    )

    assert [call.args[3] for call in pop.await_args_list] == [
        service_b.id,
        service_a.id,
    ], "le 2e essai doit porter sur la file réarbitrée, pas sur la file vidée"
    assert result == {"success": False, "message": "Aucun ticket en attente"}
