"""
Tests unitaires — QueueWebSocketManager

Note : Les tests du Redis Pub/Sub listener sont exclus car ils nécessitent
une infrastructure de test asyncio spécifique (Event + timeout) qui peut
varier selon la version de pytest-asyncio. Ces tests seront ajoutés dans
une PR dédiée avec la bonne configuration.

Les tests actuels couvrent les méthodes synchrones et utilitaires du manager.
"""
import asyncio
import pytest
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from app.core.config import settings
from app.websocket.queue_ws import QueueWebSocketManager, _send_to_connections
from app.websocket.events import EventType


# ── Tests méthodes utilitaires ───────────────────────────────────────────────

def test_ws_manager_initializes_empty():
    """Le manager démarre avec des collections vides."""
    manager = QueueWebSocketManager()
    assert manager.connections_by_ticket == {}
    assert manager.connections_by_agency == {}
    assert manager.display_connections_by_agency == {}
    assert manager.counter_connections == {}
    assert manager.counters_by_agency == {}


def test_get_stats_empty():
    """get_stats() retourne 0 pour un manager sans connexions."""
    manager = QueueWebSocketManager()
    stats = manager.get_stats()
    assert stats["clients_by_ticket"] == 0
    assert stats["agencies_tracked"] == 0
    assert stats["counter_connections"] == 0
    assert stats["display_connections"] == 0
    assert stats["total_clients"] == 0


def test_disconnect_client_removes_from_ticket_index():
    """disconnect_client() retire la connexion de connections_by_ticket."""
    manager = QueueWebSocketManager()
    mock_ws = MagicMock()
    mock_ws.client_state.name = "CONNECTED"

    manager.connections_by_ticket["ticket-1"] = {mock_ws}
    manager.connections_by_agency["agency-1"] = {mock_ws}

    manager.disconnect_client("ticket-1", "agency-1")

    assert "ticket-1" not in manager.connections_by_ticket


@pytest.mark.asyncio
async def test_send_to_ticket_no_connection_does_nothing():
    """send_to_ticket() sur un ticket sans connexion ne lève pas d'exception."""
    manager = QueueWebSocketManager()
    # Ne doit pas lever d'exception
    await manager.send_to_ticket("ticket-inexistant", {"type": "test"})


@pytest.mark.asyncio
async def test_broadcast_to_agency_no_connections_does_nothing():
    """broadcast_to_agency() sans connexions ne lève pas d'exception."""
    manager = QueueWebSocketManager()
    await manager.broadcast_to_agency("agency-inexistante", {"type": "test"})


@pytest.mark.asyncio
async def test_send_to_counter_no_connection_does_nothing():
    """send_to_counter() sans connexion ne lève pas d'exception."""
    manager = QueueWebSocketManager()
    await manager.send_to_counter("counter-inexistant", {"type": "test"})


@pytest.mark.asyncio
async def test_agency_broadcast_sends_to_connections_concurrently():
    manager = QueueWebSocketManager()
    all_started = asyncio.Event()
    release = asyncio.Event()
    started = 0

    async def delayed_send(_message):
        nonlocal started
        started += 1
        if started == 3:
            all_started.set()
        await release.wait()

    sockets = [AsyncMock() for _ in range(3)]
    for socket in sockets:
        socket.send_text = delayed_send
    manager.connections_by_agency["agency-1"] = set(sockets)
    broadcast = asyncio.create_task(
        manager.broadcast_to_agency("agency-1", {"type": "ticket_called"})
    )
    try:
        await asyncio.wait_for(all_started.wait(), timeout=0.5)
    finally:
        release.set()
    await broadcast
    assert started == 3


@pytest.mark.asyncio
async def test_broadcast_cleanup_preserves_new_connections():
    manager = QueueWebSocketManager()
    send_started = asyncio.Event()
    release = asyncio.Event()
    old_socket = AsyncMock()

    async def delayed_send(_message):
        send_started.set()
        await release.wait()

    old_socket.send_text = delayed_send
    manager.connections_by_agency["agency-1"] = {old_socket}
    broadcast = asyncio.create_task(
        manager.broadcast_to_agency("agency-1", {"type": "ticket_called"})
    )
    try:
        await asyncio.wait_for(send_started.wait(), timeout=0.5)
        manager.disconnect_client("old-ticket", "agency-1", old_socket)
        new_socket = AsyncMock()
        manager.connections_by_agency.setdefault("agency-1", set()).add(new_socket)
    finally:
        release.set()
    await broadcast

    assert manager.connections_by_agency["agency-1"] == {new_socket}


@pytest.mark.asyncio
async def test_counter_agency_index_tracks_last_connection():
    manager = QueueWebSocketManager()
    first, second = AsyncMock(), AsyncMock()

    await manager.connect_counter(first, "counter-1", "agency-1")
    await manager.connect_counter(second, "counter-1", "agency-1")
    assert manager.counters_by_agency == {"agency-1": {"counter-1"}}

    manager.disconnect_counter("counter-1", first)
    assert manager.counters_by_agency == {"agency-1": {"counter-1"}}
    manager.disconnect_counter("counter-1", second)
    assert manager.counters_by_agency == {}


@pytest.mark.asyncio
async def test_send_to_ticket_cleans_dead_connection():
    """send_to_ticket() nettoie automatiquement une connexion morte."""
    manager = QueueWebSocketManager()
    dead_ws = AsyncMock()
    dead_ws.send_text = AsyncMock(side_effect=Exception("connexion fermée"))
    manager.connections_by_ticket["ticket-dead"] = {dead_ws}

    # Ne lève pas d'exception
    await manager.send_to_ticket("ticket-dead", {"type": "test"})

    # La connexion morte est retirée
    assert "ticket-dead" not in manager.connections_by_ticket


@pytest.mark.asyncio
async def test_publish_event_calls_redis_publish():
    """publish_event() publie dans le bon canal Redis."""
    manager = QueueWebSocketManager()
    mock_redis = AsyncMock()

    with patch("app.core.redis.get_redis", return_value=mock_redis):
        await manager.publish_event("org-123", {"type": "your_turn", "ticket_id": "t-1"})

    mock_redis.publish.assert_called_once()
    call_args = mock_redis.publish.call_args
    channel = call_args.args[0]
    payload = json.loads(call_args.args[1])

    assert "org-123" in channel
    assert payload["type"] == "your_turn"
    assert payload["ticket_id"] == "t-1"


@pytest.mark.asyncio
async def test_dispatch_event_routes_your_turn():
    """_dispatch_event() route YOUR_TURN vers send_to_ticket()."""
    manager = QueueWebSocketManager()

    with patch.object(manager, "send_to_ticket", new_callable=AsyncMock) as mock_send:
        await manager._dispatch_event({
            "type": EventType.YOUR_TURN,
            "ticket_id": "ticket-123",
            "ticket_number": "A-5",
            "counter_name": "Guichet 1",
        })

    mock_send.assert_called_once_with("ticket-123", {
        "type": EventType.YOUR_TURN,
        "ticket_id": "ticket-123",
        "ticket_number": "A-5",
        "counter_name": "Guichet 1",
    })


@pytest.mark.asyncio
async def test_dispatch_event_routes_ticket_called():
    """_dispatch_event() route TICKET_CALLED vers broadcast_to_agency()."""
    manager = QueueWebSocketManager()

    with patch.object(manager, "broadcast_to_agency", new_callable=AsyncMock) as mock_broadcast, \
         patch.object(manager, "send_to_agency_displays", new_callable=AsyncMock) as mock_displays:
        await manager._dispatch_event({
            "type": EventType.TICKET_CALLED,
            "called_number": "A-5",
            "agency_id": "agency-xyz",
        })

    event = {
        "type": EventType.TICKET_CALLED,
        "called_number": "A-5",
        "agency_id": "agency-xyz",
    }
    mock_broadcast.assert_awaited_once_with("agency-xyz", event)
    mock_displays.assert_awaited_once_with("agency-xyz", event)


@pytest.mark.asyncio
async def test_dispatch_event_unknown_type_does_nothing():
    """_dispatch_event() avec type inconnu ne lève pas d'exception."""
    manager = QueueWebSocketManager()
    # Ne doit pas lever d'exception
    await manager._dispatch_event({"type": "type_inconnu_xyz"})


@pytest.mark.asyncio
async def test_dispatch_queue_change_notifies_counters_and_public_displays():
    """Une invalidation de file atteint les guichets et les écrans de salle."""
    manager = QueueWebSocketManager()
    event = {
        "type": EventType.COUNTER_QUEUE_CHANGED.value,
        "agency_id": "agency-1",
        "reason": "ticket_created",
    }

    with patch.object(manager, "send_to_agency_counters", new_callable=AsyncMock) as counters, \
         patch.object(manager, "send_to_agency_displays", new_callable=AsyncMock) as displays:
        await manager._dispatch_event(event)

    counters.assert_awaited_once_with("agency-1", event)
    displays.assert_awaited_once_with("agency-1", event)


@pytest.mark.asyncio
async def test_dispatch_counter_status_notifies_desktop_and_public_displays():
    """Les changements d'état guichet sont poussés à l'agent et à la salle."""
    manager = QueueWebSocketManager()
    event = {
        "type": EventType.COUNTER_PAUSE.value,
        "agency_id": "agency-1",
        "counter_id": "counter-1",
        "counter_name": "Guichet 1",
    }

    with patch.object(manager, "broadcast_to_agency", new_callable=AsyncMock) as agency, \
         patch.object(manager, "send_to_agency_counters", new_callable=AsyncMock) as counters, \
         patch.object(manager, "send_to_agency_displays", new_callable=AsyncMock) as displays:
        await manager._dispatch_event(event)

    agency.assert_awaited_once_with("agency-1", event)
    counters.assert_awaited_once_with("agency-1", event)
    displays.assert_awaited_once_with("agency-1", event)


@pytest.mark.asyncio
async def test_display_connections_are_removed_individually():
    """Déconnecter un écran ne retire pas les autres écouteurs de l'agence."""
    manager = QueueWebSocketManager()
    display_a = AsyncMock()
    display_b = AsyncMock()
    display_a.client = SimpleNamespace(host="10.0.0.1")
    display_b.client = SimpleNamespace(host="10.0.0.2")

    assert await manager.connect_display(display_a, "agency-1")
    assert await manager.connect_display(display_b, "agency-1")
    manager.disconnect_display("agency-1", display_a)

    assert manager.display_connections_by_agency == {"agency-1": {display_b}}
    assert manager.display_connection_ips == {display_b: "10.0.0.2"}


@pytest.mark.asyncio
async def test_display_connections_enforce_agency_and_ip_caps(monkeypatch):
    """Les admissions concurrentes ne dépassent pas le plafond par agence/IP."""
    manager = QueueWebSocketManager()
    monkeypatch.setattr(settings, "WS_MAX_DISPLAY_CONNECTIONS_PER_AGENCY", 2)
    monkeypatch.setattr(settings, "WS_MAX_DISPLAY_CONNECTIONS_PER_IP", 1)

    first = AsyncMock()
    first.client = SimpleNamespace(host="10.0.0.1")
    same_ip = AsyncMock()
    same_ip.client = SimpleNamespace(host="10.0.0.1")
    other_ip = AsyncMock()
    other_ip.client = SimpleNamespace(host="10.0.0.2")
    fourth = AsyncMock()
    fourth.client = SimpleNamespace(host="10.0.0.3")

    assert await manager.connect_display(first, "agency-1")
    assert not await manager.connect_display(same_ip, "agency-1")
    assert await manager.connect_display(other_ip, "agency-1")
    assert not await manager.connect_display(fourth, "agency-1")

    manager.disconnect_display("agency-1", first)
    assert await manager.connect_display(fourth, "agency-1")


@pytest.mark.asyncio
async def test_slow_websocket_send_times_out_and_is_reported(monkeypatch):
    """Un socket bloqué n'empêche pas la diffusion aux autres connexions."""
    monkeypatch.setattr(settings, "WS_SEND_TIMEOUT_SECONDS", 0.02)
    slow = AsyncMock()
    healthy = AsyncMock()
    finished = asyncio.Event()

    async def block_forever(_message):
        await asyncio.Event().wait()

    async def send_immediately(_message):
        finished.set()

    slow.send_text = block_forever
    healthy.send_text = send_immediately

    failures = await _send_to_connections([slow, healthy], "{}")

    assert failures.keys() == {slow}
    assert finished.is_set()
