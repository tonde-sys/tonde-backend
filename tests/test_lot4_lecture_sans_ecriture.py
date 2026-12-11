"""
Lot 4 — sortir l'écriture du chemin de lecture.

Constat (audit 22/11) : `GET /tickets/{id}` sur un ticket WAITING persistait sa
prévision (`persist_forecast=True`) puis faisait `commit()`. À 30 clients en
attente, cela sérialisait chaque lecture sur un `SELECT ... FOR UPDATE` de la
ligne `services`, soit ~2 écritures/seconde par service, pour une simple lecture.

Le test central compte donc les ordres SQL réellement émis pendant la lecture :
la réponse doit être calculée en mémoire, sans aucun INSERT/UPDATE. Le contrat
`estimated_wait_minutes: null` (« aucune prévision fiable ») reste intact.
"""
import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import event, select

from app.models.counter import Counter
from app.models.eta import EtaPrediction
from app.models.ticket import TicketStatus
from app.models.user import User, UserRole
from app.schemas.ticket import CreateTicketRequest
from app.services.eta_service import EtaEstimator
from app.services.queue_scheduler import QueueScheduler
from app.services.ticket_service import TicketService
from tests.test_ticket_service import (
    _create_test_agency,
    _create_test_org,
    _create_test_service,
)


class WriteCounter:
    """Compte les ordres SQL d'écriture émis sur le moteur pendant un bloc."""

    def __init__(self, engine):
        self.engine = engine
        self.writes: list[str] = []
        self.locks: list[str] = []

    def __enter__(self):
        event.listen(self.engine.sync_engine, "before_cursor_execute", self._record)
        return self

    def __exit__(self, *exc_info):
        event.remove(self.engine.sync_engine, "before_cursor_execute", self._record)
        return False

    def _record(self, conn, cursor, statement, parameters, context, executemany):
        head = statement.lstrip().upper()
        if head.startswith(("INSERT", "UPDATE", "DELETE")):
            self.writes.append(statement)
        # Le verrou coûteux du lot 4 est un `SELECT ... FOR UPDATE` sur services.
        if head.startswith("SELECT") and "FOR UPDATE" in statement.upper():
            self.locks.append(statement)


def _client(user_id: str = "client-lot4") -> User:
    return User(id=user_id, role=UserRole.CLIENT, org_id=None)


async def _world(db):
    org = await _create_test_org(db)
    agency = await _create_test_agency(db, org.id)
    service = await _create_test_service(db, agency.id, org.id)
    counter = Counter(
        org_id=org.id, agency_id=agency.id, name="Guichet 1", is_open=True, is_active=True
    )
    db.add(counter)
    await db.commit()
    return org, agency, service, counter


@pytest.fixture
def file_lisible(mock_redis):
    """File Redis disponible : on isole bien l'écriture SQL du repli Redis."""
    with patch("app.services.ticket_service.add_to_queue", new_callable=AsyncMock, return_value=1), \
         patch("app.services.ticket_service.get_queue_size", new_callable=AsyncMock, return_value=1), \
         patch("app.services.ticket_service.get_queue_position", new_callable=AsyncMock, return_value=1):
        yield


@pytest.mark.asyncio
async def test_get_ticket_ne_declenche_aucune_ecriture_sql(
    db_session, db_engine, ticket_service, file_lisible
):
    """Le reproducer du lot 4 : une lecture n'émet aucun INSERT/UPDATE.

    On retire la prévision écrite à la création : sans le correctif, le GET la
    recalcule et l'INSERT à nouveau (aucune déduplication possible), précisément
    le défaut mesuré en production quand la file change.
    """
    _org, agency, service, _counter = await _world(db_session)
    ticket = await ticket_service.create_ticket(
        CreateTicketRequest(
            agency_id=agency.id, service_id=service.id
        ),
        "client-lot4",
        None,
    )
    # La création a légitimement écrit une première prévision. On la supprime
    # pour que le chemin de lecture n'ait aucune excuse pour ne pas écrire.
    for prediction in (await db_session.execute(select(EtaPrediction))).scalars().all():
        await db_session.delete(prediction)
    await db_session.commit()

    with WriteCounter(db_engine) as writes:
        vue = await ticket_service.get_ticket(ticket.id, _client())

    assert vue.status == TicketStatus.WAITING.value
    assert vue.estimated_wait_minutes is not None, "la prévision reste calculée en mémoire"
    assert writes.writes == [], (
        "GET /tickets/{id} ne doit aucune écriture SQL :\n" + "\n".join(writes.writes)
    )
    assert writes.locks == [], (
        "GET /tickets/{id} ne doit aucun SELECT ... FOR UPDATE :\n" + "\n".join(writes.locks)
    )


@pytest.mark.asyncio
async def test_deux_lectures_ne_creent_pas_de_nouvelle_prediction(
    db_session, ticket_service, file_lisible
):
    """Rien ne bouge : la valeur et le nombre de prévisions restent identiques."""
    _org, _agency, service, _counter = await _world(db_session)
    ticket = await ticket_service.create_ticket(
        CreateTicketRequest(
            agency_id=_agency.id, service_id=service.id
        ),
        "client-lot4",
        None,
    )
    avant = (await db_session.execute(select(EtaPrediction))).scalars().all()
    vues = [await ticket_service.get_ticket(ticket.id, _client()) for _ in range(2)]
    apres = (await db_session.execute(select(EtaPrediction))).scalars().all()

    assert vues[0].estimated_wait_minutes == vues[1].estimated_wait_minutes
    assert len(apres) == len(avant), "aucune nouvelle prévision écrite par une lecture"


@pytest.mark.asyncio
async def test_lecture_recalcule_quand_la_file_change(
    db_session, ticket_service, file_lisible
):
    """La réponse suit l'état courant de la file, sans écriture.

    On ajoute un second ticket WAITING entre deux lectures : le total de la file
    et le `next_ticket_minutes` doivent suivre, et l'ETA du premier ticket reste
    égal au calcul en mémoire fait au même instant.
    """
    org, agency, service, _counter = await _world(db_session)
    ticket = await ticket_service.create_ticket(
        CreateTicketRequest(
            agency_id=agency.id, service_id=service.id
        ),
        "client-lot4",
        None,
    )
    avant = await ticket_service.get_ticket(ticket.id, _client())
    estimate_avant = (await EtaEstimator(db_session).estimate_many([service])).get(service.id)
    assert avant.estimated_wait_minutes == estimate_avant.ticket_minutes.get(ticket.id)

    second = await ticket_service.create_ticket(
        CreateTicketRequest(agency_id=agency.id, service_id=service.id),
        "client-lot4-bis",
        None,
    )
    with patch("app.services.ticket_service.get_queue_size",
               new_callable=AsyncMock, return_value=2):
        apres = await ticket_service.get_ticket(ticket.id, _client())
    estimate_apres = (await EtaEstimator(db_session).estimate_many([service])).get(service.id)
    assert apres.total_in_queue == 2, "la file a bien changé entre les deux lectures"
    assert apres.estimated_wait_minutes == estimate_apres.ticket_minutes.get(ticket.id)


@pytest.mark.asyncio
async def test_absence_de_capacite_donne_null_pas_zero(
    db_session, ticket_service, file_lisible
):
    """`null` signifie « aucune prévision fiable » et ne doit jamais devenir 0."""
    org, agency, service, counter = await _world(db_session)
    ticket = await ticket_service.create_ticket(
        CreateTicketRequest(
            agency_id=agency.id, service_id=service.id
        ),
        "client-lot4",
        None,
    )
    counter.is_open = False
    await db_session.commit()

    vue = await ticket_service.get_ticket(ticket.id, _client())
    assert vue.estimated_wait_minutes is None, "pas de capacité fiable : null, jamais 0"
    detail = (await EtaEstimator(db_session).estimate_many([service])).get(service.id)
    assert detail is not None
    assert detail.ticket_details.get(ticket.id, None) is None or (
        detail.ticket_details[ticket.id].wait_seconds is None
    ), "la prévision indisponible reste marquée comme telle dans le calcul"


@pytest.mark.asyncio
async def test_metadata_viennent_du_calcul_en_memoire(
    db_session, ticket_service, file_lisible
):
    """Sur GET, les métadonnées décrivent la prévision calculée, pas une vieille ligne."""
    _org, _agency, service, _counter = await _world(db_session)
    ticket = await ticket_service.create_ticket(
        CreateTicketRequest(
            agency_id=_agency.id, service_id=service.id
        ),
        "client-lot4",
        None,
    )
    # On supprime toute prévision persistée : les métadonnées doivent quand même
    # être renseignées par le calcul en mémoire.
    for prediction in (await db_session.execute(select(EtaPrediction))).scalars().all():
        await db_session.delete(prediction)
    await db_session.commit()

    vue = await ticket_service.get_ticket(ticket.id, _client())
    assert vue.estimated_wait_confidence is not None
    assert vue.eta_calculated_at is not None
    assert isinstance(vue.eta_version, int)


@pytest.mark.asyncio
async def test_scheduler_persiste_les_previsions_en_tache_de_fond(db_session):
    """La persistance déplacée du GET est exécutée par une tâche de fond dédiée."""
    _org, _agency, service, _counter = await _world(db_session)
    ticket = await TicketService(db_session).create_ticket(
        CreateTicketRequest(agency_id=_agency.id, service_id=service.id),
        "client-lot4",
        None,
    )
    for prediction in (await db_session.execute(select(EtaPrediction))).scalars().all():
        await db_session.delete(prediction)
    await db_session.commit()

    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def factory():
        # On partage la session de la fixture : la fermer rendrait les objets
        # inutilisables pour les assertions qui suivent le run_once.
        yield db_session

    with patch("app.services.queue_scheduler.claim_due_deadlines", new_callable=AsyncMock, return_value=[]), \
         patch("app.services.queue_scheduler.mark_once", new_callable=AsyncMock, return_value=True):
        scheduler = QueueScheduler(session_factory=factory)
        await scheduler.run_once()

    predictions = (await db_session.execute(
        select(EtaPrediction).where(EtaPrediction.ticket_id == ticket.id)
    )).scalars().all()
    assert len(predictions) == 1, "la tâche de fond a persisté la prévision"


@pytest.mark.asyncio
async def test_persistance_rollback_si_calcul_interrompu(db_session, file_lisible):
    """Une estimation partiellement calculée ne laisse pas de transaction ouverte."""
    _org, agency, service, _counter = await _world(db_session)
    await TicketService(db_session).create_ticket(
        CreateTicketRequest(agency_id=agency.id, service_id=service.id),
        "client-rollback",
        None,
    )
    estimator = EtaEstimator(db_session)
    rollback = AsyncMock()
    db_session.rollback = rollback

    with patch.object(EtaEstimator, "estimate_many",
                      new_callable=AsyncMock, side_effect=RuntimeError("panne")):
        with pytest.raises(RuntimeError):
            await estimator.persist_due_forecasts()

    rollback.assert_awaited_once()
