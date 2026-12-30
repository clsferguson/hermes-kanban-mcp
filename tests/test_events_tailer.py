"""Tests for the EventTail WS client and the hub routing (design §9 items 10, 13)."""

from __future__ import annotations

import asyncio
import json

import pytest

from hermes_kanban_mcp.events.filters import SubscriptionScope
from hermes_kanban_mcp.events.hub import EventHub
from hermes_kanban_mcp.events.store import SubscriberStore, generate_secret
from hermes_kanban_mcp.events.tailer import BoardGone, EventTail, ws_url_for


def test_ws_url_for():
    url = ws_url_for("http://hermes.test:9119", board="default", since=5, token="t0k")
    assert url.startswith("ws://hermes.test:9119/api/plugins/kanban/events?")
    assert "board=default" in url and "since=5" in url and "token=t0k" in url
    assert ws_url_for("https://x.test/mount/", board="b", since=None, token=None) == (
        "wss://x.test/mount/api/plugins/kanban/events?board=b")


class _Closed(Exception):
    def __init__(self, code):
        self.code = code


class FakeWS:
    """Yields queued batches then raises a disconnect."""

    def __init__(self, batches: list[dict], close_code: int | None = None):
        self._batches = list(batches)
        self._close_code = close_code

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def recv(self):
        if self._batches:
            return json.dumps(self._batches.pop(0))
        raise _Closed(self._close_code if self._close_code is not None else 1006)


def _tail(ws, **kw):
    return EventTail(base_url="http://h.test:9119", board="default", ws_factory=lambda url: ws, **kw)


@pytest.mark.anyio
async def test_tail_processes_batches():
    seen = []
    ws = FakeWS([{"events": [{"id": 1, "kind": "completed", "task_id": "t", "created_at": 1,
                              "payload": None, "run_id": None}], "cursor": 1}])
    tail = _tail(ws, since=0, on_batch=lambda events, cursor: seen.append((events, cursor)))
    stop = asyncio.Event()

    async def cancel_soon(_):
        stop.set()

    tail._sleep = cancel_soon
    await asyncio.wait_for(tail.run(stop), timeout=2)
    assert seen and seen[0][1] == 1


@pytest.mark.anyio
async def test_tail_board_reset_detection():
    resets = []
    ws = FakeWS([{"events": [], "cursor": 0}])
    tail = _tail(ws, since=900,
                 on_batch=lambda events, cursor: None,
                 on_reset=lambda prev, observed: resets.append(prev),
                 latest_event_fetcher=lambda: 3)
    stop = asyncio.Event()

    async def cancel_soon(_):
        stop.set()

    tail._sleep = cancel_soon
    await asyncio.wait_for(tail.run(stop), timeout=2)
    assert resets == [900]


@pytest.mark.anyio
async def test_tail_board_gone_stops():
    ws = FakeWS([], close_code=1008)
    tail = _tail(ws, on_batch=lambda events, cursor: None)
    stop = asyncio.Event()
    with pytest.raises(BoardGone):
        await asyncio.wait_for(tail.run(stop), timeout=2)


@pytest.mark.anyio
async def test_tail_backoff_with_jitter():
    delays = []

    class BoomWS:
        async def __aenter__(self):
            raise ConnectionError("refused")

        async def __aexit__(self, *exc):
            return False

    stop = asyncio.Event()

    async def fake_sleep(delay):
        delays.append(delay)
        if len(delays) >= 3:
            stop.set()

    tail = EventTail(base_url="http://h.test", board="default",
                     ws_factory=lambda url: BoomWS(),
                     on_batch=lambda events, cursor: None,
                     backoff_base=1.0, backoff_max=4.0,
                     sleep=fake_sleep, rng=lambda: 1.0)  # jitter at max (+25%)
    await asyncio.wait_for(tail.run(stop), timeout=3)
    assert len(delays) >= 3
    # attempts 1..3 -> min(4, 2**n) * 1.25 => 2.5, 5.0, 5.0 (capped base*2^3=8->4)
    assert all(2.5 <= d <= 5.0 for d in delays)


# --- hub routing ---------------------------------------------------------------

@pytest.fixture
def hub(tmp_path):
    store = SubscriberStore(str(tmp_path / "store.json"))
    return EventHub(store, boards=("default",), base_url="http://h.test", token="t",
                    default_ttl=3600, refresh_window=300)


def _row(row_id, kind, task_id="t_0001"):
    return {"id": row_id, "task_id": task_id, "run_id": None, "kind": kind,
            "payload": None, "created_at": 1_700_000_000 + row_id}


def test_hub_feed_suppresses_heartbeat_and_routes_matches(hub):
    hub.store.upsert(principal="p1", delivery="webhook", callback_url="https://a.test/h",
                     secret=generate_secret(), scope=SubscriptionScope(boards=("default",)))
    envs = hub.feed_rows("default", [_row(1, "heartbeat"), _row(2, "completed")])
    assert len(envs) == 1  # heartbeat suppressed at normalization
    sub = hub.store.list(delivery="webhook")[0]
    assert [i["event_id"] for i in hub.store.pending(sub.id)] == ["hbkmcp:default:2"]


def test_hub_two_clients_independent(hub):
    a = hub.store.upsert(principal="pa", delivery="webhook", callback_url="https://a.test/h",
                         secret=generate_secret(), scope=SubscriptionScope(task_id="t_0001"))
    b = hub.store.upsert(principal="pb", delivery="webhook", callback_url="https://b.test/h",
                         secret=generate_secret(), scope=SubscriptionScope(task_id="t_0002"))
    hub.feed_rows("default", [_row(1, "completed", task_id="t_0001"),
                              _row(2, "completed", task_id="t_0002")])
    assert [i["event_id"] for i in hub.store.pending(a.id)] == ["hbkmcp:default:1"]
    assert [i["event_id"] for i in hub.store.pending(b.id)] == ["hbkmcp:default:2"]


def test_hub_cross_board_denial(hub):
    alpha = hub.store.upsert(principal=None, delivery="webhook", callback_url="https://a.test/h",
                             secret=generate_secret(),
                             scope=SubscriptionScope(boards=("alpha",)))
    hub.feed_rows("default", [_row(1, "completed")])
    assert hub.store.pending(alpha.id) == []


class FakeSender:
    def __init__(self, outcome="delivered", status=200):
        self.outcome = outcome
        self.status = status
        self.calls = []

    async def deliver(self, subscriber, envelope):
        self.calls.append(envelope["eventId"])
        return self.outcome, self.status

    def retry_delay(self, attempts):
        return 0.0


@pytest.mark.anyio
async def test_hub_drain_delivered(hub):
    sender = FakeSender("delivered", 200)
    hub.sender = sender
    sub = hub.store.upsert(principal=None, delivery="webhook", callback_url="https://a.test/h",
                           secret=generate_secret())
    hub.feed_rows("default", [_row(1, "completed")])
    await hub.drain()
    assert sender.calls == ["hbkmcp:default:1"]
    assert hub.store.pending(sub.id) == []


@pytest.mark.anyio
async def test_hub_drain_retry_then_drop(hub):
    sender = FakeSender("retry", 500)
    hub.sender = sender
    sub = hub.store.upsert(principal=None, delivery="webhook", callback_url="https://a.test/h",
                           secret=generate_secret())
    hub.feed_rows("default", [_row(1, "completed")])
    await hub.drain()  # scheduled for retry at now+0
    await asyncio.sleep(0.01)
    sender.outcome = "drop"
    await hub.drain()
    assert hub.store.pending(sub.id) == []
    outcomes = [a["outcome"] for a in hub.store._audit]
    assert "retry" in outcomes and "dropped_retry_bound" in outcomes


def test_hub_resync_notice(hub):
    sub = hub.store.upsert(principal=None, delivery="webhook", callback_url="https://a.test/h",
                           secret=generate_secret())
    hub.emit_resync("default", 900)
    pending = hub.store.pending(sub.id)
    assert pending and pending[0]["envelope"]["name"] == "kanban.board.resynced"

@pytest.mark.anyio
async def test_real_websockets_tail_against_local_fake_dashboard():
    """EventTail with the real websockets library against a local fake
    dashboard WS server (no injected factory): batch ingestion end to end."""
    websockets = pytest.importorskip("websockets")
    batch = {"events": [{"id": 7, "kind": "completed", "task_id": "t_real", "run_id": None,
                         "payload": None, "created_at": 1_700_000_007}], "cursor": 7}

    async def handler(ws):
        await ws.send(json.dumps(batch))

    server = await websockets.serve(handler, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    seen: list = []
    tail = EventTail(base_url=f"http://127.0.0.1:{port}", board="default", since=0,
                     on_batch=lambda events, cursor: seen.append((events, cursor)),
                     backoff_base=0.05)
    stop = asyncio.Event()
    run = asyncio.create_task(tail.run(stop))
    for _ in range(200):
        if seen:
            break
        await asyncio.sleep(0.01)
    stop.set()
    await asyncio.wait_for(run, timeout=3)
    server.close()
    await asyncio.wait_for(server.wait_closed(), timeout=3)
    assert seen and seen[0][0][0]["id"] == 7 and seen[0][1] == 7
