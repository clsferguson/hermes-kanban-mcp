"""Standalone tests of the second audit correction; no real receivers."""
from __future__ import annotations

import asyncio
import json
import time
import pytest

from hermes_kanban_mcp.events import store as sm
from hermes_kanban_mcp.events.envelope import make_envelope
from hermes_kanban_mcp.events.extension import KanbanEventsExtension
from hermes_kanban_mcp.events.filters import SubscriptionScope
from hermes_kanban_mcp.events.hub import EventHub
from hermes_kanban_mcp.events.store import StoreLoadError, SubscriberStore
from hermes_kanban_mcp.events.tailer import EventTail, RetainedTail
from hermes_kanban_mcp.client import HermesClient
from hermes_kanban_mcp.server import build_server
from tests.test_vera_audit_regressions import row, subscribe
from tests.test_events_tailer import FakeWS


@pytest.mark.anyio
async def test_live_drain_does_not_wait_for_slow_grant_or_bridge(tmp_path):
    store = SubscriberStore(str(tmp_path / "s.json"))
    slow, fast = subscribe(store, "slow"), subscribe(store, "fast")
    slow_started, bridge_started, fast_second = asyncio.Event(), asyncio.Event(), asyncio.Event()
    release = asyncio.Event()
    delivered = []

    class SlowBridge:
        async def push(self, envelope):
            bridge_started.set()
            await release.wait()
            return True

    class Sender:
        async def deliver(self, sub, envelope):
            if sub.id == slow.id:
                slow_started.set()
                await release.wait()
            else:
                delivered.append(envelope["data"]["cursor"])
                if len(delivered) == 2:
                    fast_second.set()
            return "delivered", 200

    hub = EventHub(store, boards=("default",), base_url="http://fixture.test",
                   sender=Sender(), bridges=[SlowBridge()], drain_interval=0.01)
    hub.feed_rows("default", [row(1)])
    task = asyncio.create_task(hub._drain_loop())
    try:
        await asyncio.wait_for(slow_started.wait(), 1)
        await asyncio.wait_for(bridge_started.wait(), 1)
        hub.feed_rows("default", [row(2)])
        await asyncio.wait_for(fast_second.wait(), 1)
        assert delivered == [1, 2] and store.outbox_pending_count(slow.id) == 2
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def test_shared_capacity_is_not_terminal_and_recovers(tmp_path, monkeypatch):
    monkeypatch.setattr(sm, "GLOBAL_OUTBOX_MAX", 1)
    path = str(tmp_path / "s.json")
    store = SubscriberStore(path)
    slow, fast = subscribe(store, "one"), subscribe(store, "two")
    event = make_envelope("default", row(1))
    store.initialize_board_cursor("default", 0)
    store.record_board_event("default", event)
    assert store.enqueue(slow.id, event)
    assert not store.enqueue(fast.id, event)
    store = SubscriberStore(path)
    rec = store.get(fast.id)
    diagnostics = store.subscription_diagnostics(rec.id)
    assert diagnostics["loss_evidence"] and diagnostics["queue"]["free_slots"] == 0
    assert diagnostics["queue"]["local_free_slots"] > 0 and diagnostics["queue"]["shared_free_slots"] == 0
    ext = KanbanEventsExtension(EventHub(store, boards=("default",), base_url="http://fixture.test"))
    paused = ext._replay_retained(rec, ("default", 0))
    assert paused["sharedCapacityBlocked"] and not paused.get("terminalCapacityBlocked")
    store.mark_delivered(slow.id, event["eventId"], 200)
    assert ext._replay_retained(rec, ("default", 0))["complete"]


@pytest.mark.parametrize("mutation", [
    lambda d: d["boards"]["default"].update(coverage_floor="bad"),
    lambda d: d["boards"]["default"].update(evicted_through=999),
    lambda d: d["boards"]["default"].update(initialized="yes"),
    lambda d: d["boards"]["default"]["events"][0].update(data=[]),
    lambda d: next(iter(d["outbox"].values()))[0].update(next_try=float("nan")),
    lambda d: next(iter(d["outbox"].values()))[0].update(attempts=-1),
    lambda d: next(iter(d["outbox"].values()))[0].update(event_id="different"),
])
def test_nested_invalid_state_is_preserved(tmp_path, mutation):
    p = tmp_path / "s.json"
    store = SubscriberStore(str(p))
    rec = subscribe(store)
    event = make_envelope("default", row(1))
    store.record_board_event("default", event)
    store.enqueue(rec.id, event)
    data = json.loads(p.read_text())
    mutation(data)
    p.write_text(json.dumps(data))
    before = p.read_bytes()
    with pytest.raises(StoreLoadError):
        SubscriberStore(str(p))
    assert p.read_bytes() == before


@pytest.mark.anyio
@pytest.mark.parametrize("baseline", [0, 7])
async def test_tail_recovers_after_many_unavailable_snapshots(tmp_path, baseline):
    attempts = 0
    stop = asyncio.Event()
    urls = []
    store = SubscriberStore(str(tmp_path / "s.json"))

    def fetch():
        nonlocal attempts
        attempts += 1
        return None if attempts <= 1100 else RetainedTail(baseline)

    def factory(url):
        urls.append(url)
        return FakeWS([])

    async def wait(delay):
        assert 0 <= delay <= 60
        if urls:
            stop.set()

    tail = EventTail(base_url="http://fixture.test", board="default", on_batch=lambda *_: None,
                     latest_event_fetcher=fetch, on_baseline=lambda cursor: store.initialize_board_cursor("default", cursor),
                     ws_factory=factory, sleep=wait)
    await asyncio.wait_for(tail.run(stop), 2)
    assert store.resume_cursor("default") == baseline and f"since={baseline}" in urls[0]


@pytest.mark.anyio
@pytest.mark.parametrize("disabled,meta", [((), False), (("kanban_events_poll",), False),
                                         (("kanban_events_*",), False), ((), True)])
async def test_negotiated_extension_matches_tools(tmp_path, hermes, disabled, meta):
    from mcp import Client
    store = SubscriberStore(str(tmp_path / "s.json"))
    hub = EventHub(store, boards=("default",), base_url="http://fixture.test")
    server = build_server(HermesClient("http://fixture.test", transport=hermes.transport),
                          events=hub, disabled=disabled, meta_tools=meta)
    async with Client(server) as client:
        settings = client.server_capabilities.extensions["io.modelcontextprotocol/events"]
        names = {t.name for t in (await client.session.list_tools()).tools}
        for hint, name in (("pollTool", "kanban_events_poll"), ("listTool", "kanban_events_list")):
            assert (settings.get(hint) == name) == (name in names)
        assert settings["delivery"] == ["webhook"]


def test_coverage_unknown_before_initialization(tmp_path):
    store = SubscriberStore(str(tmp_path / "s.json"))
    for cursor in (None, 0, 7):
        assert store.poll("default", cursor, SubscriptionScope())["coverage"] == store.replay_coverage("default", cursor) == "unknown"
    store.initialize_board_cursor("default", 0)
    assert store.poll("default", 7, SubscriptionScope())["coverage"] == "gap"
    assert store.poll("default", 0, SubscriptionScope())["coverage"] == "contiguous"


def test_effective_proof_consistency(tmp_path):
    store = SubscriberStore(str(tmp_path / "s.json"))
    rec = subscribe(store)
    now = time.time()
    assert store.effective_verification_until(rec, now) is None
    rec.verified = True
    rec.verified_until = now + 20
    assert store.effective_verification_until(rec, now) == now + 20
    assert store.subscription_diagnostics(rec.id, now)["verification_effective"]
    assert not store.subscription_diagnostics(rec.id, now + 21)["verification_effective"]
    store.set_verification(rec.verification_key(), now + 30)
    assert store.effective_verification_until(rec, now + 21) == now + 30


@pytest.mark.anyio
async def test_legacy_refresh_reports_persisted_proof(tmp_path):
    from hermes_kanban_mcp.events.extension import EventsSubscribeParams
    store = SubscriberStore(str(tmp_path / "s.json"))
    hub = EventHub(store, boards=("default",), base_url="http://fixture.test")
    ext = KanbanEventsExtension(hub, credentials={"fixture": "test-credential"})
    args = EventsSubscribeParams(callback_url="https://receiver.example/hook",
                                 board="default", credential="test-credential")
    first = await ext._subscribe_legacy(None, args)
    assert first["verificationStatus"] == "pending"
    rec = store.get(first["subscriptionId"])
    rec.verified = True
    rec.verified_until = time.time() + 60
    store.save()
    store = SubscriberStore(store.path)
    ext = KanbanEventsExtension(EventHub(store, boards=("default",), base_url="http://fixture.test"),
                                credentials={"fixture": "test-credential"})
    second = await ext._subscribe_legacy(None, args)
    assert second["verificationStatus"] == "verified"


@pytest.mark.anyio
async def test_hub_restart_backoff_remains_finite(tmp_path):
    store = SubscriberStore(str(tmp_path / "s.json"))
    store.initialize_board_cursor("default", 0)
    observed = []
    hub = EventHub(store, boards=("default",), base_url="http://fixture.test")

    class Tail:
        attempts = 1100
        backoff_base = 1
        since = None
        async def run(self, stop):
            raise RuntimeError("fixture tail failure")

    async def sleep(delay):
        observed.append(delay)
        hub._stop.set()

    hub._sleep = sleep
    await hub._run_tail(Tail(), "default")
    assert observed == [30.0]


def test_reset_sets_new_coverage_floor(tmp_path):
    store = SubscriberStore(str(tmp_path / "s.json"))
    store.initialize_board_cursor("default", 10)
    store.record_board_event("default", make_envelope("default", row(11)))
    store.reset_board("default", 0)
    again = SubscriberStore(store.path)
    assert again.poll("default", 0, SubscriptionScope())["coverage"] == "contiguous"
