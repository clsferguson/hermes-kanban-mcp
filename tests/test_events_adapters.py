"""Contract tests for the portable opt-in delivery adapter interface (v1, design §12).

Covers: spec parsing fail-closed rules, dotted-module loading (no discovery,
no remote code), the reference fake adapter, operator-scoped filters, bounded
per-target delivery (max_pending drop-oldest + audit; abandoned pushes stay
counted until real completion), per-push timeout isolation from the native
webhook drain (independent adapter lane), the practical timeout cap, the
per-pass flush cap, raw-bridge backward compatibility, owner-loop v1
ownership contract (pre-call scan, no retry replay), lane shutdown
cancellation, cancellation-resistant cleanup
abandonment (survives cancellation; shutdown/exit never held open),
unrelated-thread daemon-state locality, cooperative executor retirement,
sender close on its owning loop, EventsConfig parsing and main() wiring. No
external services or provider credentials.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextvars
import gc
import subprocess
import sys
import threading
import time
import warnings

import pytest

from hermes_kanban_mcp.events.adapters import (
    ADAPTER_CONTRACT_VERSION,
    FLUSH_MAX_PER_TARGET,
    MAX_PUSH_TIMEOUT,
    AdapterLoadError,
    BridgeTarget,
    load_adapter,
    load_adapters,
    parse_adapter_specs,
)
from hermes_kanban_mcp.events.bridge import Bridge, RecordingBridge, build_recording_adapter
from hermes_kanban_mcp.events.config import EventsConfig
from hermes_kanban_mcp.events.hub import EventHub
from hermes_kanban_mcp.events.store import SubscriberStore, generate_secret

import hermes_kanban_mcp.server as srv


def _row(row_id, kind="completed", task_id="t_0001"):
    return {"id": row_id, "task_id": task_id, "run_id": None, "kind": kind,
            "payload": None, "created_at": 1_700_000_000 + row_id}


def _hub(store, **kw):
    return EventHub(store, boards=("default",), base_url="http://h.test", token="t", **kw)


# --- test-local adapter factories (dotted targets for load tests) ------------

def build_fake(context):
    """Reference-shaped factory: names itself from the context."""
    return RecordingBridge(context.name)


class HangingBridge:
    name = "hanging"

    async def push(self, envelope):
        await asyncio.sleep(30)  # exceeds the configured push timeout
        return True


class BrokenBridge:
    """Exposes neither .name nor .push."""
    pass


def build_broken(context):
    return BrokenBridge()


# --- contract version and reference fake --------------------------------------

def test_contract_version_is_pinned():
    assert ADAPTER_CONTRACT_VERSION == 1


def test_recording_bridge_satisfies_bridge_protocol():
    assert isinstance(RecordingBridge("x"), Bridge)
    adapter = build_recording_adapter(type("C", (), {"name": "demo"})())
    assert adapter.name == "demo"
    assert isinstance(adapter, Bridge)


# --- spec parsing (fail closed) ------------------------------------------------

def test_parse_empty_and_defaults():
    assert parse_adapter_specs(None) == ()
    assert parse_adapter_specs("") == ()
    (spec,) = parse_adapter_specs("mypkg.mod:build")
    assert spec.name == "mypkg.mod"  # unnamed entry defaults to the module path
    assert spec.target == "mypkg.mod:build"
    assert spec.build_scope() is None  # no filters -> hub wake-default scope
    assert spec.max_pending == 64 and spec.push_timeout == 5.0


def test_parse_full_spec_with_filters_and_bounds():
    (spec,) = parse_adapter_specs(
        "demo=tests.test_events_adapters:build_fake"
        "?boards=default|eng&task_id=t_0001&events=kanban.task.*&categories=attention"
        "&max_pending=5&timeout=0.5")
    assert spec.name == "demo"
    assert spec.boards == ("default", "eng")
    assert spec.task_id == "t_0001"
    assert spec.event_types == ("kanban.task.*",)
    assert spec.categories == ("attention",)
    assert spec.max_pending == 5 and spec.push_timeout == 0.5
    scope = spec.build_scope()
    assert scope is not None
    assert scope.boards == ("default", "eng")
    assert scope.task_id == "t_0001"


def test_parse_rejects_defects():
    for entry in ("no-colon-here", ":missing-module", "mod:", "=mod:build",
                  "a=mod:build?bogus=1", "a=mod:build?max_pending=0",
                  "a=mod:build?timeout=-1", "a=mod:build?task_id=",
                  "dup=mod:build,dup=other:build"):
        with pytest.raises(AdapterLoadError):
            parse_adapter_specs(entry)


def test_parse_rejects_nonfinite_timeout():
    # nan/inf/1e999 slip past a bare `<= 0` check (nan <= 0 and inf <= 0 are
    # both False); a non-finite timeout starves asyncio.wait_for at push time,
    # so parse must require a finite positive number.
    for entry in ("a=mod:build?timeout=nan", "a=mod:build?timeout=inf",
                  "a=mod:build?timeout=-inf", "a=mod:build?timeout=Infinity",
                  "a=mod:build?timeout=1e999"):
        with pytest.raises(AdapterLoadError):
            parse_adapter_specs(entry)


# --- dotted loading (no discovery, no remote code) -----------------------------

def test_load_reference_adapter_by_dotted_path():
    (spec,) = parse_adapter_specs("demo=tests.test_events_adapters:build_fake")
    target = load_adapter(spec)
    assert isinstance(target, BridgeTarget)
    assert target.name == "demo"
    assert target.scope is None
    assert isinstance(target.bridge, RecordingBridge)


def test_load_fails_closed():
    with pytest.raises(AdapterLoadError) as exc:
        load_adapter(parse_adapter_specs("x=no.such.module:build")[0])
    assert exc.value.reason == "import"
    with pytest.raises(AdapterLoadError) as exc:
        load_adapter(parse_adapter_specs("x=tests.test_events_adapters:nope")[0])
    assert exc.value.reason == "factory"
    with pytest.raises(AdapterLoadError) as exc:
        load_adapter(parse_adapter_specs("x=tests.test_events_adapters:build_broken")[0])
    assert exc.value.reason == "contract"


def test_no_automatic_discovery():
    # Only explicitly configured specs load; nothing is scanned or auto-activated.
    assert load_adapters(()) == []


# --- hub delivery: scoped filters, bounds, timeout isolation -------------------

@pytest.mark.anyio
async def test_adapter_scope_filters_delivery(tmp_path):
    store = SubscriberStore(str(tmp_path / "s.json"))
    (spec,) = parse_adapter_specs("demo=tests.test_events_adapters:build_fake?task_id=t_keep")
    hub = _hub(store, bridges=[load_adapter(spec)])
    hub.feed_rows("default", [_row(1, task_id="t_keep"), _row(2, task_id="t_other")])
    await hub._flush_bridges()  # the independent adapter lane's flush pass
    assert [e["data"]["task_id"] for e in hub.bridges[0].bridge.received] == ["t_keep"]


@pytest.mark.anyio
async def test_pending_bound_drops_oldest_and_audits(tmp_path):
    store = SubscriberStore(str(tmp_path / "s.json"))
    (spec,) = parse_adapter_specs("demo=tests.test_events_adapters:build_fake?max_pending=3")
    hub = _hub(store, bridges=[load_adapter(spec)])
    hub.feed_rows("default", [_row(i) for i in range(1, 11)])
    assert len(hub._pending_bridges) == 3
    drops = [a for a in store._audit if a["outcome"] == "bridge_dropped"]
    assert len(drops) == 7  # 10 queued, 3 retained, oldest 7 dropped + audited
    assert {a["detail"] for a in drops} == {"demo"}


@pytest.mark.anyio
async def test_timeout_does_not_block_webhook_drain(tmp_path):
    """A hung adapter cannot delay the native drain at all (adapters are
    pushed by the independent lane, never awaited inside ``drain()``); the
    lane's own bounded flush pass audits the hang as ``bridge_timeout``."""
    store = SubscriberStore(str(tmp_path / "s.json"))
    store.upsert(principal=None, delivery="webhook", callback_url="https://a.test/h",
                 secret=generate_secret())

    class FakeSender:
        max_attempts = 5

        def __init__(self):
            self.delivered = []

        async def deliver(self, subscriber, envelope):
            self.delivered.append(envelope["eventId"])
            return "delivered", 200

        def retry_delay(self, attempts):
            return 0.0

    sender = FakeSender()
    hanging = HangingBridge()
    target = BridgeTarget(hanging, push_timeout=0.05)
    hub = _hub(store, sender=sender, bridges=[target])
    envs = hub.feed_rows("default", [_row(1)])
    await hub.drain()
    assert sender.delivered == [envs[0]["eventId"]]
    # The native pass never touched the adapter: no timeout audit yet.
    assert not [a for a in store._audit if a["outcome"] == "bridge_timeout"]
    await hub._flush_bridges()  # the lane's flush pass: bounded, audited
    timeouts = [a for a in store._audit if a["outcome"] == "bridge_timeout"]
    assert len(timeouts) == 1 and timeouts[0]["detail"] == "hanging"


@pytest.mark.anyio
async def test_repeated_native_drains_never_wait_on_hung_adapter(tmp_path):
    """Queued repeated native events while the adapter is waiting: every
    drain pass delivers within a short bounded test budget (the lane is
    independent), and the pending adapter queue stays bounded meanwhile."""
    store = SubscriberStore(str(tmp_path / "s.json"))
    store.upsert(principal=None, delivery="webhook", callback_url="https://a.test/h",
                 secret=generate_secret())

    class FakeSender:
        max_attempts = 5

        def __init__(self):
            self.delivered = []

        async def deliver(self, subscriber, envelope):
            self.delivered.append(envelope["eventId"])
            return "delivered", 200

        def retry_delay(self, attempts):
            return 0.0

    class NeverBridge:
        name = "never"

        async def push(self, envelope):
            await asyncio.Event().wait()  # never completes on its own
            return True

    sender = FakeSender()
    hub = _hub(store, sender=sender, bridges=[BridgeTarget(NeverBridge())])
    envs = hub.feed_rows("default", [_row(i) for i in range(1, 11)])
    # Every pass must deliver without waiting on the never-returning adapter.
    await asyncio.wait_for(
        asyncio.gather(*(hub.drain() for _ in range(3))), timeout=2.0)
    assert sender.delivered == [e["eventId"] for e in envs]
    assert not [a for a in store._audit if a["outcome"] == "bridge_timeout"]
    # The adapter side accumulated its queue untouched (bounded by max_pending).
    assert len(hub._pending_bridges) == 10


@pytest.mark.anyio
async def test_flush_cap_defers_remainder(tmp_path):
    store = SubscriberStore(str(tmp_path / "s.json"))
    hub = _hub(store, bridges=[RecordingBridge("demo")])
    hub.feed_rows("default", [_row(i) for i in range(1, FLUSH_MAX_PER_TARGET + 5)])
    await hub._flush_bridges()
    assert len(hub.bridges[0].bridge.received) == FLUSH_MAX_PER_TARGET
    assert len(hub._pending_bridges) == 4  # remainder waits for the next pass


@pytest.mark.anyio
async def test_raw_bridge_injection_backward_compatible(tmp_path):
    """EventHub(bridges=[raw]) keeps working: normalized to a default-bounded
    target with the wake-default scope (design §12 migration note)."""
    store = SubscriberStore(str(tmp_path / "s.json"))
    good = RecordingBridge("good")
    hub = _hub(store, bridges=[good])
    assert hub.bridges[0].max_pending == 64 and hub.bridges[0].scope is None
    envs = hub.feed_rows("default", [_row(1)])
    await hub._flush_bridges()
    assert good.received == envs


def test_extreme_finite_timeout_clamped_to_practical_cap():
    """A finite but extreme timeout (1e308) passes the isfinite gate yet would
    leave asyncio.wait_for waiting effectively forever: parse and raw
    BridgeTarget injection both clamp to the documented practical cap."""
    (spec,) = parse_adapter_specs("a=mod:build?timeout=1e308")
    assert spec.push_timeout == MAX_PUSH_TIMEOUT
    (spec2,) = parse_adapter_specs("a=mod:build?timeout=31")
    assert spec2.push_timeout == MAX_PUSH_TIMEOUT  # above the cap: clamped
    (spec3,) = parse_adapter_specs("a=mod:build?timeout=29.5")
    assert spec3.push_timeout == 29.5  # below the cap: preserved
    target = BridgeTarget(RecordingBridge("x"), push_timeout=1e308)
    assert target.push_timeout == MAX_PUSH_TIMEOUT  # raw-injection defence


@pytest.mark.anyio
async def test_adapter_lane_delivers_queued_envelopes(tmp_path):
    """The independent lane itself delivers: start() + feed + one cadence
    wait pushes queued envelopes with no drain() involvement."""
    store = SubscriberStore(str(tmp_path / "s.json"))
    hub = _hub(store, bridges=[RecordingBridge("demo")], drain_interval=0.05)
    envs = hub.feed_rows("default", [_row(1)])
    await hub.start()
    await asyncio.sleep(0.2)  # the lane flushes on its own cadence
    assert hub.bridges[0].bridge.received == envs
    await asyncio.wait_for(hub.stop(), timeout=1.0)


@pytest.mark.anyio
async def test_adapter_lane_shutdown_cancels_hung_flush(tmp_path):
    """stop() cancels the independent lane mid-flush: a never-returning push
    cannot keep shutdown waiting past its bounded budget."""
    store = SubscriberStore(str(tmp_path / "s.json"))

    class NeverBridge:
        name = "never"

        async def push(self, envelope):
            await asyncio.Event().wait()
            return True

    hub = _hub(store, bridges=[BridgeTarget(NeverBridge())])
    hub.feed_rows("default", [_row(1)])
    await hub.start()
    await asyncio.sleep(0.05)  # let the lane enter its bounded push wait
    await asyncio.wait_for(hub.stop(), timeout=1.0)
    assert hub._adapter_task.done()


@pytest.mark.anyio
async def test_concurrent_ingress_never_exceeds_max_pending(tmp_path):
    """Vera release blocker 2: ingress arriving while pushes are in flight must
    not grow the per-target backlog past ``max_pending``. Queued, deferred and
    in-flight envelopes are all counted until settled, and every shed is
    audited exactly once (never both ``bridge_dropped`` and ``bridge_pushed``).

    The probe measures the hub's TRUE outstanding backlog: queued envelopes
    plus any envelope already handed to the adapter but not yet settled.
    """
    store = SubscriberStore(str(tmp_path / "s.json"))
    gate = asyncio.Event()
    observed: list[int] = []

    class GatedBridge:
        name = "gated"
        detached = False  # True while a push is in flight OUTSIDE the queue

        async def push(self, envelope):
            self.detached = not any(e is envelope for _t, e in hub._pending_bridges)
            observed.append(len(hub._pending_bridges) + int(self.detached))
            try:
                await gate.wait()  # block mid-push: the lane stays in flight
            finally:
                self.detached = False
            return True

    bridge = GatedBridge()
    hub = _hub(store, bridges=[BridgeTarget(bridge, max_pending=4)],
               drain_interval=0.02)
    hub.feed_rows("default", [_row(i) for i in range(1, 5)])  # fills the bound
    await hub.start()
    await asyncio.sleep(0.05)  # the lane is now blocked inside push()
    for batch in range(4):
        hub.feed_rows("default", [_row(100 + batch * 4 + i) for i in range(4)])
        observed.append(len(hub._pending_bridges) + int(bridge.detached))
    assert max(observed) <= 4, f"backlog exceeded max_pending: {max(observed)}"
    assert len(hub._pending_bridges) == 4
    assert hub._bridge_inflight  # the probe observed a genuinely in-flight push
    gate.set()
    await asyncio.wait_for(hub.stop(), timeout=1.0)
    sheds = [a for a in store._audit if a["outcome"] == "bridge_dropped"]
    assert sheds and {a["detail"] for a in sheds} == {"gated"}
    ids = [a["event_id"] for a in store._audit if a["outcome"].startswith("bridge_")]
    assert len(ids) == len(set(ids))  # each envelope audited exactly once


@pytest.mark.anyio
async def test_concurrent_ingress_bounds_each_target_independently(tmp_path):
    """The bound is per target: a saturated adapter cannot consume another
    target's ``max_pending`` slots, and a flush retires each lane separately."""
    store = SubscriberStore(str(tmp_path / "s.json"))
    gate = asyncio.Event()

    class GatedBridge:
        def __init__(self, name):
            self.name = name

        async def push(self, envelope):
            await gate.wait()
            return True

    class CountingBridge:
        def __init__(self):
            self.name = "counting"
            self.received: list[dict] = []

        async def push(self, envelope):
            self.received.append(envelope)
            return True

    slow = BridgeTarget(GatedBridge("slow"), max_pending=2, push_timeout=0.05)
    fast = BridgeTarget(CountingBridge(), max_pending=3)
    hub = _hub(store, bridges=[slow, fast])
    hub.feed_rows("default", [_row(i) for i in range(1, 12)])
    per_target: dict[int, int] = {}
    for t, _e in hub._pending_bridges:
        per_target[id(t)] = per_target.get(id(t), 0) + 1
    assert per_target == {id(slow): 2, id(fast): 3}  # each bound enforced alone
    await hub._flush_bridges()
    assert len(fast.bridge.received) == 3  # the healthy lane delivered everything
    assert sum(1 for a in store._audit if a["outcome"] == "bridge_timeout") == 2
    # The bound counts genuinely outstanding work (Vera P1, t_1b2d9068): the
    # slow target's two abandoned pushes stay counted until they actually
    # complete (the gate is never released), while the healthy target retired
    # exactly once and delivered everything.
    assert len(hub._pending_bridges) == 2
    assert all(t is slow for t, _ in hub._pending_bridges)
    assert hub._bridge_inflight  # the slow target's pushes are outstanding


@pytest.mark.anyio
async def test_stop_is_bounded_when_adapter_cleanup_hangs(tmp_path):
    """Vera release blocker 3: an adapter ``aclose`` and the sender's close
    that never complete must not hold shutdown open. Both run inside one
    bounded budget; their timeouts are swallowed and ``stop()`` returns."""
    store = SubscriberStore(str(tmp_path / "s.json"))

    class HangingCloseBridge:
        name = "hangclose"

        async def push(self, envelope):
            return True

        async def aclose(self):
            await asyncio.Event().wait()  # cleanup that never finishes

    class HangingCloseSender:
        max_attempts = 3

        async def deliver(self, subscriber, envelope):
            return "delivered", 200

        def retry_delay(self, attempts):
            return 0.0

        async def aclose(self):
            await asyncio.Event().wait()

    hub = _hub(store, sender=HangingCloseSender(),
               bridges=[HangingCloseBridge()], drain_interval=0.02)
    envs = hub.feed_rows("default", [_row(1)])
    await hub.start()
    await asyncio.sleep(0.05)  # let the lane push before shutdown
    started = time.monotonic()
    await hub.stop(timeout=0.2)
    assert time.monotonic() - started < 1.0  # bounded, not hung
    assert hub._tasks == []
    assert [a["outcome"] for a in store._audit
            if a["event_id"] == envs[0]["eventId"]
            and a["outcome"].startswith("bridge_")] == ["bridge_pushed"]


@pytest.mark.anyio
async def test_stop_abandons_a_task_that_ignores_cancellation(tmp_path):
    """A lane task that swallows ``CancelledError`` must not hold shutdown
    open either: ``stop()`` waits its budget, abandons the task and completes.
    """
    store = SubscriberStore(str(tmp_path / "s.json"))
    release = asyncio.Event()

    class ImmuneBridge:
        name = "immune"

        async def push(self, envelope):
            while not release.is_set():
                try:
                    await asyncio.sleep(0.01)
                except asyncio.CancelledError:
                    continue  # ignores cancellation: the task never ends
            return True

    hub = _hub(store, bridges=[BridgeTarget(ImmuneBridge(), push_timeout=0.05)],
               drain_interval=0.02)
    hub.feed_rows("default", [_row(1)])
    await hub.start()
    lane = hub._adapter_task
    await asyncio.sleep(0.05)  # the lane is inside its immune push
    started = time.monotonic()
    await hub.stop(timeout=0.2)
    assert time.monotonic() - started < 1.0
    assert hub._tasks == []
    release.set()  # let the abandoned task finish so the loop closes clean
    await asyncio.wait([lane], timeout=0.5)
    assert lane.done()


#: Subprocess fixture for the process-exit boundary proof: adapter work in
#: flight at shutdown, both ``push`` and ``aclose`` cancellation-resistant and
#: never released — the real lifespan must complete and the process must exit.
_RESISTANT_LIFESPAN_SCRIPT = """
import anyio
import asyncio
import sys
import threading
import time

from hermes_kanban_mcp.events.hub import EventHub
from hermes_kanban_mcp.events.store import SubscriberStore
from hermes_kanban_mcp.server import _events_lifespan


class ResistantAdapter:
    name = "resistant"

    async def push(self, envelope):
        entered.set()
        while True:  # swallows every cancellation; never returns
            try:
                await asyncio.sleep(0.02)
            except asyncio.CancelledError:
                pass

    async def aclose(self):
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await asyncio.Event().wait()  # resistant forever


entered = threading.Event()


async def main(store_path):
    hub = EventHub(SubscriberStore(store_path), boards=[],
                   base_url="http://127.0.0.1:9",
                   bridges=[ResistantAdapter()])
    hub._queue_bridge(hub.bridges[0], {"eventId": "0"})
    async with _events_lifespan(hub)(None):
        # Vera t_5fe1c433: assert actual in-flight work, not a fixed sleep.
        for _ in range(200):
            if entered.is_set():
                break
            await asyncio.sleep(0.01)
        assert entered.is_set(), "push never entered"
        started = time.monotonic()
    print(f"lifespan returned after {time.monotonic() - started:.3f}s")


anyio.run(main, sys.argv[1], backend="asyncio")
print("runner exited")
"""


@pytest.mark.anyio
async def test_cancellation_resistant_cleanup_survives_cancellation(tmp_path):
    """Vera shutdown blocker, property 1: an ``aclose`` that catches
    ``CancelledError`` and finishes post-cancel work must have that work
    completed (cleanup survives cancellation) while ``stop()`` returns inside
    its budget (shutdown is not held open by it)."""
    store = SubscriberStore(str(tmp_path / "s.json"))
    cancelled = threading.Event()

    class ResistantCloseBridge:
        name = "resistant-close"

        async def push(self, envelope):
            return True

        async def aclose(self):
            try:
                await asyncio.Event().wait()  # hangs until cancelled
            except asyncio.CancelledError:
                cancelled.set()  # post-cancel cleanup work survives

    hub = _hub(store, bridges=[ResistantCloseBridge()], drain_interval=0.02)
    await hub.start()
    started = time.monotonic()
    await hub.stop(timeout=0.05)
    assert time.monotonic() - started < 0.5  # bounded, not held open
    assert await asyncio.to_thread(cancelled.wait, 1.0)  # survived cancellation


@pytest.mark.anyio
async def test_stop_bounded_when_cleanup_never_returns_after_cancellation(tmp_path):
    """Vera shutdown blocker, property 2: an ``aclose`` that ignores its
    cancellation forever must not hold shutdown open — ``stop()`` abandons it
    at the shared deadline and returns."""
    store = SubscriberStore(str(tmp_path / "s.json"))

    class NeverCloseBridge:
        name = "never-close"

        async def push(self, envelope):
            return True

        async def aclose(self):
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                await asyncio.Event().wait()  # resistant forever

    hub = _hub(store, bridges=[NeverCloseBridge()], drain_interval=0.02)
    await hub.start()
    started = time.monotonic()
    await hub.stop(timeout=0.1)
    assert time.monotonic() - started < 1.0
    assert hub._tasks == []


def test_subprocess_exits_with_resistant_push_and_cleanup(tmp_path):
    """Vera's boundary proof at the process level: with adapter work in
    flight and resistant fixtures never manually released, the real server
    lifespan must complete AND the AnyIO runner's process must exit within
    the watchdog — cleanup abandonment must not leave tracked tasks behind."""
    proc = subprocess.run(
        [sys.executable, "-c", _RESISTANT_LIFESPAN_SCRIPT,
         str(tmp_path / "s.json")],
        capture_output=True, text=True, timeout=15, check=False)
    assert proc.returncode == 0, proc.stderr
    assert "lifespan returned" in proc.stdout
    assert "runner exited" in proc.stdout


def test_unrelated_thread_keeps_explicit_daemon_state(monkeypatch):
    """Vera P2 (t_6d6e0583 finding 4): the adapter pool's worker daemonization
    stays pool-local. The worker start window is held open deterministically;
    an unrelated thread constructed inside it through the MODULE LOOKUP keeps
    its exact original type and explicit ``daemon=False``, and the main
    thread's ``isinstance(threading.current_thread(), threading.Thread)``
    contract survives the window. A process-wide constructor patch would
    fail the identity assertions here (pre-captured comparison, not the
    patched attribute)."""
    import concurrent.futures.thread as _ft
    from hermes_kanban_mcp.events.hub import _DaemonThreadPoolExecutor

    original = threading.Thread
    real_start = original.start
    spawning = threading.Event()
    resume = threading.Event()

    def gated_start(self):
        if self.name.startswith("kanban-events-io_"):
            spawning.set()
            assert resume.wait(5), "worker start window fixture did not release"
        return real_start(self)

    monkeypatch.setattr(original, "start", gated_start)
    pool = _DaemonThreadPoolExecutor(max_workers=1)
    results: list = []

    def submitter():
        # A NON-daemon caller: inheritance alone cannot daemonize the
        # workers, so the assertions below pin the pool-local creation.
        results.append(pool.submit(lambda: 42).result(timeout=5))

    worker = threading.Thread(target=submitter, daemon=False)
    worker.start()
    assert spawning.wait(5)
    try:
        ordinary = threading.Thread(target=lambda: None, daemon=False)
        ordinary.start()
        ordinary.join(timeout=5)
        assert ordinary.daemon is False, (
            "pool startup daemonized an unrelated explicit daemon=False")
        assert type(ordinary) is original, (
            "pool startup replaced the process-wide thread constructor")
        assert isinstance(threading.current_thread(), original)
    finally:
        resume.set()
    worker.join(timeout=5)
    assert results == [42]
    assert threading.Thread is original  # the process-wide constructor is restored
    workers = list(pool._threads)
    assert workers and all(w.daemon for w in workers)
    assert all(w not in _ft._threads_queues for w in workers)
    pool.shutdown(wait=True)


@pytest.mark.anyio
async def test_resistant_pushes_accumulate_against_the_bound(tmp_path):
    """Vera P1 (t_1b2d9068): a cancellation-suppressing adapter must not let
    abandoned pushes accumulate behind a bounded pending queue. With
    ``max_pending=1`` the genuinely outstanding work stays at one push: the
    later envelopes are shed and audited while the first is still running."""
    store = SubscriberStore(str(tmp_path / "s.json"))
    lock = threading.Lock()
    release = threading.Event()
    live: set = set()
    peak = 0

    class AccumulatingBridge:
        name = "accumulating"

        async def push(self, envelope):
            nonlocal peak
            key = envelope["eventId"]
            with lock:
                live.add(key)
                peak = max(peak, len(live))
            try:
                while not release.is_set():
                    try:
                        await asyncio.sleep(0.01)
                    except asyncio.CancelledError:
                        pass
                return True
            finally:
                with lock:
                    live.discard(key)

    hub = _hub(store,
               bridges=[BridgeTarget(AccumulatingBridge(), max_pending=1,
                                     push_timeout=0.035)],
               drain_interval=0.01)
    target = hub.bridges[0]
    await hub.start()
    for i in range(6):
        hub._queue_bridge(target, {"eventId": str(i)})
        await asyncio.sleep(0.08)
    assert peak == 1, f"abandoned pushes accumulated: peak={peak}"
    assert len(hub._pending_bridges) == 1  # the outstanding push stays counted
    sheds = [a for a in store._audit if a["outcome"] == "bridge_dropped"]
    assert len(sheds) == 5  # every later envelope shed exactly once
    release.set()
    # the running lane settles the completed push on its next pass; stop()'s
    # final settle is the backstop if the push completed but was not yet
    # polled (a push abandoned at loop close stays counted, conservatively).
    for _ in range(200):
        if not hub._pending_bridges:
            break
        await asyncio.sleep(0.01)
    await asyncio.wait_for(hub.stop(), timeout=1.0)
    assert hub._pending_bridges == []  # the completed push retired on settle


@pytest.mark.anyio
async def test_owner_loop_v1_adapter_keeps_loop_affinity(tmp_path):
    """Vera P1 (t_1b2d9068): the same cooperative raw bridge awaiting a
    Future owned by its host loop must still be ``bridge_pushed``: the hub
    repairs such a push on the host loop inside the per-push budget, so the
    v1 injection signature keeps its loop affinity without a version bump."""
    store = SubscriberStore(str(tmp_path / "s.json"))
    loop = asyncio.get_running_loop()

    class OwnerLoopBridge:
        name = "owner-loop-v1"

        async def push(self, envelope):
            if asyncio.get_running_loop() is loop:
                loop.call_soon(self.pending.set_result, True)
            return await self.pending

    bridge = OwnerLoopBridge()
    bridge.pending = loop.create_future()
    hub = _hub(store, bridges=[bridge], drain_interval=0.01)
    hub._queue_bridge(hub.bridges[0], {"eventId": "affinity"})
    await hub.start()
    for _ in range(200):
        if not hub._pending_bridges:
            break
        await asyncio.sleep(0.01)
    outcomes = [a["outcome"] for a in store._audit]
    await asyncio.wait_for(hub.stop(timeout=0.5), timeout=1.0)
    assert outcomes == ["bridge_pushed"]


@pytest.mark.anyio
async def test_owner_affine_push_is_delivered_once_on_its_owner_loop(tmp_path):
    """Vera P1 (t_6d6e0583 finding 2): an adapter whose pending host-loop
    future lives in its own attributes is delivered exactly once on the
    owner loop. Ownership is decided BEFORE user code runs (the hub scans
    the bridge's reachable state for owner-bound futures), so the push is
    never run twice and no pre-await side effect is repeated."""
    store = SubscriberStore(str(tmp_path / "s.json"))
    loop = asyncio.get_running_loop()

    class OwnerLoopBridge:
        name = "owner-once"

        def __init__(self):
            self.pending = loop.create_future()
            self.calls: list = []

        async def push(self, envelope):
            self.calls.append(envelope["eventId"])
            if not self.pending.done():
                loop.call_soon(self.pending.set_result, True)
            return await self.pending

    bridge = OwnerLoopBridge()
    hub = _hub(store, bridges=[bridge], drain_interval=0.01)
    hub._queue_bridge(hub.bridges[0], {"eventId": "once"})
    await hub.start()
    for _ in range(200):
        if not hub._pending_bridges:
            break
        await asyncio.sleep(0.01)
    outcomes = [a["outcome"] for a in store._audit]
    await asyncio.wait_for(hub.stop(timeout=0.5), timeout=1.0)
    assert bridge.calls == ["once"], f"push ran {len(bridge.calls)} times"
    assert outcomes == ["bridge_pushed"]


@pytest.mark.anyio
async def test_owner_affine_closure_future_is_delivered_once(tmp_path):
    """Vera P1 (t_6d6e0583 finding 2): the same exactly-once guarantee for a
    host-loop future held in the adapter's CLOSURE rather than its
    attributes: the pre-call state scan still finds it, so the push runs on
    the owner loop once instead of being rejected off-loop."""
    store = SubscriberStore(str(tmp_path / "s.json"))
    loop = asyncio.get_running_loop()
    pending = loop.create_future()
    calls: list = []

    class OwnerLoopBridge:
        name = "owner-closure"

        async def push(self, envelope):
            calls.append(envelope["eventId"])
            if not pending.done():
                loop.call_soon(pending.set_result, True)
            return await pending

    hub = _hub(store, bridges=[OwnerLoopBridge()], drain_interval=0.01)
    hub._queue_bridge(hub.bridges[0], {"eventId": "once"})
    await hub.start()
    for _ in range(200):
        if not hub._pending_bridges:
            break
        await asyncio.sleep(0.01)
    outcomes = [a["outcome"] for a in store._audit]
    await asyncio.wait_for(hub.stop(timeout=0.5), timeout=1.0)
    assert calls == ["once"], f"push ran {len(calls)} times"
    assert outcomes == ["bridge_pushed"]


@pytest.mark.anyio
async def test_cooperative_cancel_then_restart_does_not_replay(tmp_path):
    """Vera P2 (t_6d6e0583 finding 3): an envelope whose push a cooperative
    stop abandons is settled at cancellation, not replayed by the restart:
    the same hub delivers the new envelope once and never re-pushes the
    cancelled one."""
    store = SubscriberStore(str(tmp_path / "s.json"))
    entered = asyncio.Event()
    cancelled = asyncio.Event()
    accepted = asyncio.Event()
    calls: list = []

    class RestartableBridge:
        name = "restartable"

        async def push(self, envelope):
            calls.append(envelope["eventId"])
            if len(calls) == 1:
                entered.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    cancelled.set()
            if envelope["eventId"] == "new":
                accepted.set()
            return True

    hub = _hub(store, bridges=[RestartableBridge()], drain_interval=0.01)
    target = hub.bridges[0]
    target.push_timeout = 2
    hub._queue_bridge(target, {"eventId": "old"})
    await hub.start()
    await asyncio.wait_for(entered.wait(), timeout=2)
    await hub.stop(timeout=0.5)
    await asyncio.wait_for(cancelled.wait(), timeout=2)
    queued = [row["eventId"] for _, row in hub._pending_bridges]
    await hub.start()
    hub._queue_bridge(target, {"eventId": "new"})
    await asyncio.wait_for(accepted.wait(), timeout=2)
    await hub.stop(timeout=0.5)
    assert queued == [], f"cancelled envelope was never settled: {queued}"
    assert calls == ["old", "new"], f"restart replayed work: {calls}"


@pytest.mark.anyio
async def test_owner_affine_resistant_push_does_not_hold_process_exit(tmp_path):
    """Vera P1 (t_6d6e0583 finding 1): the process-exit guarantee holds on
    the owner-affinity path. An owner-affine push that swallows every
    cancellation in a loop is force-finished at its await point when the
    lane is cancelled, so the runner's exit gather never waits on it and
    the subprocess exits within the watchdog."""
    script = """
import anyio
import asyncio
import sys
import threading
import time

from hermes_kanban_mcp.events.hub import EventHub
from hermes_kanban_mcp.events.store import SubscriberStore
from hermes_kanban_mcp.server import _events_lifespan

entered = threading.Event()


class ResistantOwnerAffineAdapter:
    name = "resistant-owner-affine"

    def __init__(self, ready):
        self.ready = ready

    async def push(self, envelope):
        entered.set()
        await self.ready
        while True:  # swallows every cancellation; never returns
            try:
                await asyncio.sleep(0.02)
            except asyncio.CancelledError:
                pass


async def main(store_path):
    loop = asyncio.get_running_loop()
    adapter = ResistantOwnerAffineAdapter(loop.create_future())
    hub = EventHub(SubscriberStore(store_path), boards=[],
                   base_url="http://127.0.0.1:9",
                   bridges=[adapter])
    hub.bridges[0].push_timeout = 0.4
    hub._queue_bridge(hub.bridges[0], {"eventId": "0"})
    async with _events_lifespan(hub)(None):
        for _ in range(200):
            if entered.is_set():
                break
            await asyncio.sleep(0.01)
        assert entered.is_set(), "owner-affine push never entered"
        loop.call_soon(adapter.ready.set_result, None)
        await asyncio.sleep(0.05)  # the push is now in its resistance loop
        started = time.monotonic()
    print(f"lifespan returned after {time.monotonic() - started:.3f}s")


anyio.run(main, sys.argv[1], backend="asyncio")
print("runner exited")
"""
    proc = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path / "s.json")],
        capture_output=True, text=True, timeout=15, check=False)
    assert proc.returncode == 0, proc.stderr
    assert "lifespan returned" in proc.stdout
    assert "runner exited" in proc.stdout


@pytest.mark.anyio
async def test_cooperative_stop_retires_executor_threads(tmp_path):
    """Vera P2 (t_1b2d9068): cooperative shutdown retires the executor loop
    thread and its idle pool workers inside the shared budget — repeated
    stop cycles retain no ``kanban-events-*`` threads."""
    names = ("kanban-events-adapter", "kanban-events-io")
    before = {t.ident for t in threading.enumerate() if t.name.startswith(names)}
    closed: list = []

    class CooperativeBridge:
        name = "cooperative"

        async def push(self, envelope):
            return True

        async def aclose(self):
            closed.append(True)

    for i in range(3):
        hub = _hub(SubscriberStore(str(tmp_path / f"s{i}.json")),
                   bridges=[CooperativeBridge()], drain_interval=0.01)
        hub._queue_bridge(hub.bridges[0], {"eventId": f"cooperative-{i}"})
        await hub.start()
        for _ in range(200):
            if not hub._pending_bridges:
                break
            await asyncio.sleep(0.01)
        await asyncio.wait_for(hub.stop(timeout=0.5), timeout=1.0)
        assert hub._tasks == []
    await asyncio.sleep(0.2)
    after = {t.ident for t in threading.enumerate() if t.name.startswith(names)}
    assert len(closed) == 3
    assert not after - before, "cooperative EventHub.stop leaked executor threads"


@pytest.mark.anyio
async def test_sender_close_runs_on_its_owning_loop(tmp_path):
    """Vera P2 (t_1b2d9068): the native sender's close stays on its owning
    loop — an injected sender bound to the server loop is never silently
    skipped when shutdown invokes it off-loop."""
    store = SubscriberStore(str(tmp_path / "s.json"))

    class OwnerLoopSender:
        max_attempts = 3

        def __init__(self):
            self.pending = None
            self.closed = False

        async def deliver(self, subscriber, envelope):
            self.pending = asyncio.get_running_loop().create_future()
            return "delivered", 200

        def retry_delay(self, attempts):
            return 0.0

        async def aclose(self):
            assert self.pending is not None, "sender was not used"
            owner = asyncio.get_running_loop() is self.pending.get_loop()
            if owner:
                self.pending.get_loop().call_soon(self.pending.set_result, None)
            await self.pending
            self.closed = True

    sender = OwnerLoopSender()
    assert await sender.deliver(None, {}) == ("delivered", 200)
    hub = _hub(store, sender=sender, drain_interval=0.01)
    await hub.start()
    await asyncio.wait_for(hub.stop(timeout=0.5), timeout=1.0)
    assert sender.closed, "webhook sender cleanup was silently skipped/failed"


#: Subprocess fixture for the thread-backed exit boundary (Vera P1,
#: t_1b2d9068): the adapter's push delegates to ``asyncio.to_thread`` for a
#: never-returning blocked operation and swallows the cancellation. The hub
#: abandons the coroutine at the deadline, but the adapter-owned thread must
#: not join at interpreter exit — the daemon default executor closes that
#: boundary. Pairs with the pure-async proof above; together they pin BOTH
#: execution shapes at the process-exit boundary.
_THREAD_IO_LIFESPAN_SCRIPT = """
import anyio
import asyncio
import sys
import threading
import time

from hermes_kanban_mcp.events.hub import EventHub
from hermes_kanban_mcp.events.store import SubscriberStore
from hermes_kanban_mcp.server import _events_lifespan


class ResistantThreadIoAdapter:
    name = "resistant-thread-io"

    def blocked_io(self):
        entered.set()
        threading.Event().wait()  # never released: fully resistant

    async def push(self, envelope):
        try:
            await asyncio.to_thread(self.blocked_io)
        except asyncio.CancelledError:
            await asyncio.Event().wait()  # resistant forever


entered = threading.Event()


async def main(store_path):
    hub = EventHub(SubscriberStore(store_path), boards=[],
                   base_url="http://127.0.0.1:9",
                   bridges=[ResistantThreadIoAdapter()])
    hub._queue_bridge(hub.bridges[0], {"eventId": "0"})
    async with _events_lifespan(hub)(None):
        # Vera t_5fe1c433: assert actual in-flight work, not a fixed sleep.
        for _ in range(200):
            if entered.is_set():
                break
            await asyncio.sleep(0.01)
        assert entered.is_set(), "thread-backed push never entered"
        started = time.monotonic()
    print(f"lifespan returned after {time.monotonic() - started:.3f}s")


anyio.run(main, sys.argv[1], backend="asyncio")
print("runner exited")
"""


def test_subprocess_exits_with_thread_backed_resistant_io(tmp_path):
    """Vera's thread-backed boundary proof at the process level: an adapter
    whose push blocks in ``asyncio.to_thread`` and swallows cancellation must
    not hold interpreter exit open — the abandoned coroutine's thread work is
    daemonized and unjoined at exit."""
    proc = subprocess.run(
        [sys.executable, "-c", _THREAD_IO_LIFESPAN_SCRIPT,
         str(tmp_path / "s.json")],
        capture_output=True, text=True, timeout=15, check=False)
    assert proc.returncode == 0, proc.stderr
    assert "lifespan returned" in proc.stdout
    assert "runner exited" in proc.stdout


# --- config and main() wiring ---------------------------------------------------

def test_config_parses_adapter_env():
    config = EventsConfig.from_env(
        {"HERMES_KANBAN_EVENTS": "1",
         "HERMES_KANBAN_EVENTS_ADAPTERS": "demo=tests.test_events_adapters:build_fake"},
        default_board=None)
    assert [s.name for s in config.adapter_specs] == ["demo"]
    with pytest.raises(AdapterLoadError):
        EventsConfig.from_env({"HERMES_KANBAN_EVENTS": "1",
                               "HERMES_KANBAN_EVENTS_ADAPTERS": "broken-entry"},
                              default_board=None)


def test_main_wires_configured_adapter(monkeypatch, capsys, tmp_path):
    monkeypatch.setenv("HERMES_URL", "http://hermes.test:9119")
    monkeypatch.setenv("HERMES_TOKEN", "secret")
    monkeypatch.setenv("HERMES_KANBAN_EVENTS", "1")
    monkeypatch.setenv("HERMES_KANBAN_EVENTS_BOARDS", "default")
    monkeypatch.setenv("HERMES_KANBAN_EVENTS_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("HERMES_KANBAN_EVENTS_ADAPTERS",
                       "demo=tests.test_events_adapters:build_fake")
    monkeypatch.setattr(srv.MCPServer, "run", lambda self, *a, **k: None)
    srv.main([])
    err = capsys.readouterr().err
    assert "events: on for boards default" in err
    assert "events adapters: demo" in err


def test_main_fails_closed_on_unknown_adapter(monkeypatch, capsys, tmp_path):
    monkeypatch.setenv("HERMES_URL", "http://hermes.test:9119")
    monkeypatch.setenv("HERMES_TOKEN", "secret")
    monkeypatch.setenv("HERMES_KANBAN_EVENTS", "1")
    monkeypatch.setenv("HERMES_KANBAN_EVENTS_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("HERMES_KANBAN_EVENTS_ADAPTERS", "demo=no.such.module:build")
    monkeypatch.setattr(srv.MCPServer, "run", lambda self, *a, **k: None)
    with pytest.raises(SystemExit):
        srv.main([])
    assert "events adapters" in capsys.readouterr().err

# --- Vera t_8e57adf7 regressions: runtime compatibility, the explicit v1
# --- ownership contract, the compositional exit boundary and shared-waiter
# --- hygiene (F1-F4). ---------------------------------------------------------

def test_daemon_pool_completes_real_jobs():
    """Vera F1 (t_8e57adf7): the pool-local daemon worker must complete a
    REAL submitted job on every supported runtime. CPython 3.11-3.13 use a
    different stdlib ``_worker`` signature and lack ``_create_worker_context``
    (the Dockerfile target is 3.12), so the mirror must not depend on either.
    Pinned here on the running interpreter; the full suite additionally runs
    under CPython 3.12 itself."""
    from hermes_kanban_mcp.events.hub import _DaemonThreadPoolExecutor
    with _DaemonThreadPoolExecutor(max_workers=1) as pool:
        fut = pool.submit(lambda: (threading.current_thread().daemon, 42))
        assert fut.result(timeout=5) == (True, 42)


@pytest.mark.anyio
async def test_owner_affine_slotted_adapter_is_delivered_once(tmp_path):
    """Vera F2 (t_8e57adf7): a slotted v1 adapter — its pending owner future
    lives in ``__slots__``, invisible to a ``__dict__``-only scan — is still
    decided owner-first BEFORE user code: exactly one entry on the owner
    loop, audited ``bridge_pushed``, no pre-await side effect repeated."""
    store = SubscriberStore(str(tmp_path / "s.json"))
    loop = asyncio.get_running_loop()

    class SlottedOwnerBridge:
        name = "slotted-owner"
        __slots__ = ("ready", "calls")

        def __init__(self):
            self.calls: list = []
            self.ready = loop.create_future()

        async def push(self, envelope):
            self.calls.append(asyncio.get_running_loop() is loop)
            if not self.ready.done():
                loop.call_soon(self.ready.set_result, True)
            return await self.ready

    bridge = SlottedOwnerBridge()
    hub = _hub(store, bridges=[bridge], drain_interval=0.01)
    hub._queue_bridge(hub.bridges[0], {"eventId": "slots"})
    await hub.start()
    for _ in range(200):
        if not hub._pending_bridges:
            break
        await asyncio.sleep(0.01)
    outcomes = [a["outcome"] for a in store._audit]
    await asyncio.wait_for(hub.stop(timeout=0.5), timeout=1.0)
    assert bridge.calls == [True], f"owner entries: {bridge.calls}"
    assert outcomes == ["bridge_pushed"], outcomes


@pytest.mark.anyio
async def test_application_runtime_error_is_not_retried_as_affinity(tmp_path):
    """Vera F2 (t_8e57adf7): an ordinary application ``RuntimeError`` whose
    TEXT merely mentions a different loop is a refusal, not an asyncio
    affinity error: ownership is decided before user code, the push runs
    once, and NO retry replays its pre-error side effects."""
    store = SubscriberStore(str(tmp_path / "s.json"))
    loop = asyncio.get_running_loop()

    class SpoofBridge:
        name = "spoof"
        __slots__ = ("ready", "calls")

        def __init__(self):
            self.calls: list = []
            self.ready = loop.create_future()

        async def push(self, envelope):
            self.calls.append(asyncio.get_running_loop() is loop)
            raise RuntimeError("business validator refused: different loop selection")

    bridge = SpoofBridge()
    hub = _hub(store, bridges=[bridge], drain_interval=0.01)
    hub._queue_bridge(hub.bridges[0], {"eventId": "spoof"})
    await hub.start()
    for _ in range(200):
        if not hub._pending_bridges:
            break
        await asyncio.sleep(0.01)
    outcomes = [a["outcome"] for a in store._audit]
    await asyncio.wait_for(hub.stop(timeout=0.5), timeout=1.0)
    assert bridge.calls == [True], f"push ran {len(bridge.calls)} times: {bridge.calls}"
    assert outcomes == ["bridge_rejected"], outcomes


@pytest.mark.anyio
async def test_abandoned_owner_push_does_not_poison_a_shared_future(tmp_path):
    """Vera F4 (t_8e57adf7): force-finishing an abandoned owner push must
    not complete a borrowed host future with the abandonment exception —
    an unrelated consumer awaiting the SAME future keeps its ordinary
    result (the future stays pending until the consumer's own loop sets
    it)."""
    store = SubscriberStore(str(tmp_path / "s.json"))
    loop = asyncio.get_running_loop()
    shared = loop.create_future()
    entered = asyncio.Event()

    class SharedWaitBridge:
        name = "shared-wait"

        def __init__(self):
            self.ready = loop.create_future()

        async def push(self, envelope):
            await self.ready
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return await shared

    async def ordinary_consumer():
        try:
            return await shared
        except BaseException as exc:
            return type(exc).__name__

    bridge = SharedWaitBridge()
    hub = _hub(store, bridges=[bridge], drain_interval=0.01)
    hub.bridges[0].push_timeout = 0.4
    hub._queue_bridge(hub.bridges[0], {"eventId": "shared"})
    consumer = asyncio.ensure_future(ordinary_consumer())
    await hub.start()
    bridge.ready.set_result(None)
    await asyncio.wait_for(entered.wait(), timeout=2)
    await asyncio.sleep(0.05)  # the push is now suspended on the shared future
    await asyncio.wait_for(hub.stop(timeout=0.5), timeout=1.0)
    assert not shared.done(), "abandonment completed the borrowed future"
    shared.set_result("independent-result")
    assert await asyncio.wait_for(consumer, 2) == "independent-result"


#: Vera F3 (t_8e57adf7) compositional exit probes, run as real subprocesses
#: so the assertion is ACTUAL process exit, not just lifespan return. Both
#: shapes are owner-affine (pending host future in the adapter's attributes):
#: ``thread`` blocks in ``asyncio.to_thread`` on a never-released worker;
#: ``child`` awaits a cancellation-resistant asyncio.Task.
_COMPOSITIONAL_EXIT_SCRIPT = """
import anyio
import asyncio
import sys
import threading

from hermes_kanban_mcp.events.hub import EventHub
from hermes_kanban_mcp.events.store import SubscriberStore
from hermes_kanban_mcp.server import _events_lifespan

mode = sys.argv[2]
entered = asyncio.Event()
worker_entered = threading.Event()
never = threading.Event()
calls = []


def io():
    worker_entered.set()
    never.wait()  # never released: fully resistant


async def child():
    entered.set()
    while True:
        try:
            await asyncio.sleep(.012)
        except asyncio.CancelledError:
            pass


class Affine:
    name = "affine"
    owner = None
    ready = None

    async def push(self, envelope):
        calls.append(asyncio.get_running_loop() is Affine.owner)
        await Affine.ready
        if mode == "thread":
            return await asyncio.to_thread(io)
        if mode == "child":
            return await asyncio.create_task(child())
        if mode == "shielded":
            return await asyncio.shield(asyncio.create_task(child()))
        return True


async def main():
    owner = asyncio.get_running_loop()
    ready = owner.create_future()
    Affine.owner = owner
    Affine.ready = ready
    adapter = Affine()
    adapter.affinity_marker = ready
    hub = EventHub(SubscriberStore(sys.argv[1]), boards=[],
                   base_url="http://127.0.0.1:9",
                   bridges=[adapter], drain_interval=.01)
    hub.bridges[0].push_timeout = .4
    hub._queue_bridge(hub.bridges[0], {"eventId": "boundary"})
    async with _events_lifespan(hub)(None):
        for _ in range(200):
            if calls:
                break
            await asyncio.sleep(.003)
        assert calls, "owner-affine push never entered"
        ready.set_result(None)
        gate = worker_entered if mode == "thread" else entered
        for _ in range(200):
            if gate.is_set():
                break
            await asyncio.sleep(.003)
        await asyncio.sleep(.02)
    print("lifespan returned", "calls=", calls)


anyio.run(main, backend="asyncio")
print("runner exited")
"""


@pytest.mark.parametrize("mode", ["thread", "child", "shielded"])
def test_owner_affine_compositional_push_exits_process(tmp_path, mode):
    """Vera F3 (t_8e57adf7): a supported owner-affine push that blocks in
    ``asyncio.to_thread`` or awaits/shields a resistant child TASK must not
    hold process exit open: its thread I/O runs on the hub's daemon pool
    (never the host default executor), and the resistant chain is
    force-finished at its await point without mutating borrowed awaitables
    (Vera P1, t_bb5dc8dd finding 3: the shielded child is a push-owned
    child, completed at the abandonment boundary)."""
    proc = subprocess.run(
        [sys.executable, "-c", _COMPOSITIONAL_EXIT_SCRIPT,
         str(tmp_path / "s.json"), mode],
        capture_output=True, text=True, timeout=15, check=False)
    assert proc.returncode == 0, proc.stderr
    assert "lifespan returned" in proc.stdout
    assert "runner exited" in proc.stdout


# --- Vera t_bb5dc8dd regressions: host-thread scoping, borrowed-outcome
# --- preservation, shielded-child exit, supported slot owner-selection,
# --- owner-only pool retirement and push-cancellation lane survival. --------

@pytest.mark.anyio
async def test_unrelated_host_thread_work_is_not_intercepted(tmp_path):
    """Vera P1 (t_bb5dc8dd finding 1): the owner-first push window must NOT
    replace the host default executor. Unrelated ``asyncio.to_thread`` work
    submitted while the affine push awaits runs on the configured host pool
    (which ``asyncio.run`` joins at exit), while the adapter's OWN thread I/O
    stays on the hub's daemon pool."""
    store = SubscriberStore(str(tmp_path / "s.json"))
    loop = asyncio.get_running_loop()
    host = concurrent.futures.ThreadPoolExecutor(thread_name_prefix="native-fixture")
    loop.set_default_executor(host)
    entered = asyncio.Event()
    worker_names: dict = {}
    release = threading.Event()

    def native_work():
        worker_names["native"] = threading.current_thread().name
        release.wait(5)
        return True

    class AffineBridge:
        name = "affine"

        def __init__(self):
            self.ready = loop.create_future()
            self.hold = loop.create_future()

        async def push(self, envelope):
            entered.set()
            await self.ready
            await asyncio.to_thread(
                lambda: worker_names.setdefault("adapter",
                                                threading.current_thread().name))
            await self.hold  # keep the window open for the unrelated work
            return True

    bridge = AffineBridge()
    hub = _hub(store, bridges=[bridge], drain_interval=0.01)
    hub.bridges[0].push_timeout = 3
    hub._queue_bridge(hub.bridges[0], {"eventId": "x"})
    await hub.start()
    try:
        for _ in range(200):
            if entered.is_set():
                break
            await asyncio.sleep(0.01)
        assert entered.is_set(), "owner-affine push never entered"
        bridge.ready.set_result(None)
        for _ in range(200):
            if "adapter" in worker_names:
                break
            await asyncio.sleep(0.01)
        assert worker_names.get("adapter", "").startswith("kanban-events-io"), (
            f"adapter thread I/O left the hub pool: {worker_names}")
        unrelated = asyncio.create_task(asyncio.to_thread(native_work))
        for _ in range(200):
            if "native" in worker_names:
                break
            await asyncio.sleep(0.01)
        assert "native" in worker_names, "unrelated worker never started"
        assert loop._default_executor is host, (
            "the push window replaced the host default executor")
        assert worker_names["native"].startswith("native-fixture"), (
            f"unrelated host thread work was intercepted: {worker_names}")
        release.set()
        assert await asyncio.wait_for(unrelated, 2)
        bridge.hold.set_result(None)
        for _ in range(200):
            if store._audit:
                break
            await asyncio.sleep(0.01)
        assert [a["outcome"] for a in store._audit] == ["bridge_pushed"]
        await asyncio.wait_for(hub.stop(timeout=0.5), timeout=1.0)
        assert loop._default_executor is host
    finally:
        if not bridge.hold.done():
            bridge.hold.set_result(None)
        host.shutdown(wait=True)


@pytest.mark.anyio
async def test_borrowed_task_outcome_is_preserved(tmp_path):
    """Vera P1 (t_bb5dc8dd finding 2, borrowed_task): abandoning an
    owner-affine push that awaits an independently created
    cancellation-resistant Task must NOT force-finish the borrowed task with
    the abandonment exception — its own observer receives its ordinary
    result. An await edge does not establish ownership."""
    store = SubscriberStore(str(tmp_path / "s.json"))
    loop = asyncio.get_running_loop()
    release = asyncio.Event()

    async def independent():
        while not release.is_set():
            try:
                await release.wait()
            except asyncio.CancelledError:
                pass
        return "independent-result"

    borrowed = asyncio.create_task(independent())  # created BEFORE the window

    class AffineBridge:
        name = "affine"

        def __init__(self):
            self.ready = loop.create_future()
            self.calls = 0

        async def push(self, envelope):
            self.calls += 1
            await self.ready
            return await borrowed

    bridge = AffineBridge()
    hub = _hub(store, bridges=[bridge], drain_interval=0.01)
    hub.bridges[0].push_timeout = 0.05
    hub._queue_bridge(hub.bridges[0], {"eventId": "x"})
    await hub.start()
    try:
        for _ in range(200):
            if bridge.calls:
                break
            await asyncio.sleep(0.01)
        assert bridge.calls == 1, f"push entries: {bridge.calls}"
        bridge.ready.set_result(None)
        for _ in range(200):
            if store._audit:
                break
            await asyncio.sleep(0.01)
        assert [a["outcome"] for a in store._audit] == ["bridge_timeout"]
        assert not borrowed.done(), "the borrowed task was force-finished"
        release.set()
        assert await asyncio.wait_for(borrowed, 2) == "independent-result"
    finally:
        if not borrowed.done():
            release.set()
        await asyncio.wait_for(hub.stop(timeout=0.5), timeout=1.0)


@pytest.mark.anyio
async def test_borrowed_future_is_not_cancelled_by_stop(tmp_path):
    """Vera P1 (t_bb5dc8dd finding 2, borrowed_future): a shared pending
    future the push awaits directly must survive the owner task's
    cancellation at stop — the first ``task.cancel()`` must not cancel an
    awaited borrowed future; its other consumer receives the ordinary
    result."""
    store = SubscriberStore(str(tmp_path / "s.json"))
    loop = asyncio.get_running_loop()
    shared = loop.create_future()

    async def other_consumer():
        return await shared

    other = asyncio.create_task(other_consumer())
    await asyncio.sleep(0)  # the consumer is now awaiting the shared future

    class AffineBridge:
        name = "affine"

        def __init__(self):
            self.ready = loop.create_future()
            self.calls = 0

        async def push(self, envelope):
            self.calls += 1
            await self.ready
            return await shared

    bridge = AffineBridge()
    hub = _hub(store, bridges=[bridge], drain_interval=0.01)
    hub.bridges[0].push_timeout = 2
    hub._queue_bridge(hub.bridges[0], {"eventId": "x"})
    await hub.start()
    try:
        for _ in range(200):
            if bridge.calls:
                break
            await asyncio.sleep(0.01)
        assert bridge.calls == 1, f"push entries: {bridge.calls}"
        bridge.ready.set_result(None)
        await asyncio.sleep(0.05)  # the push is suspended on the shared future
        await asyncio.wait_for(hub.stop(timeout=0.5), timeout=1.0)
        assert not shared.cancelled(), "stop cancelled the borrowed future"
        assert not other.done()
        shared.set_result("independent-result")
        assert await asyncio.wait_for(other, 2) == "independent-result"
    finally:
        if not shared.done():
            shared.set_result("independent-result")


@pytest.mark.parametrize("slots,attr", [
    ("ready", "ready"),                      # single-string public slot
    (("__pending",), "__pending"),           # tuple private (mangled) slot
    ("__pending", "__pending"),              # single-string private slot
    ("__pending__", "__pending__"),          # dunder slot: never mangled
])
@pytest.mark.anyio
async def test_supported_slot_forms_are_owner_selected(tmp_path, slots, attr):
    """Vera P2 (t_bb5dc8dd finding 4): ordinary supported slot declarations —
    single-string ``__slots__`` and private (mangled) slot names — are
    selected owner-first exactly like tuple-public slots: one entry on the
    owner loop, audited ``bridge_pushed``, no pre-await side effect repeated.
    The dunder case pins that mangling is never applied to ``__x__`` names."""
    store = SubscriberStore(str(tmp_path / "s.json"))
    loop = asyncio.get_running_loop()
    marker = loop.create_future()
    calls: list = []
    name = ("_SlotAffine" + attr
            if attr.startswith("__") and not attr.endswith("__") else attr)

    async def push(self, envelope):
        calls.append(asyncio.get_running_loop() is loop)
        await getattr(self, name)
        return True

    cls = type("SlotAffine", (), {"name": "slot-affine", "__slots__": slots,
                                  "push": push})
    adapter = cls()
    setattr(adapter, name, marker)
    hub = _hub(store, bridges=[adapter], drain_interval=0.01)
    hub.bridges[0].push_timeout = 2
    hub._queue_bridge(hub.bridges[0], {"eventId": "slots"})
    await hub.start()
    try:
        for _ in range(200):
            if calls:
                break
            await asyncio.sleep(0.01)
        marker.set_result(None)
        for _ in range(200):
            if store._audit:
                break
            await asyncio.sleep(0.01)
        assert calls == [True], f"owner entries: {calls}"
        assert [a["outcome"] for a in store._audit] == ["bridge_pushed"]
    finally:
        await asyncio.wait_for(hub.stop(timeout=0.5), timeout=1.0)


@pytest.mark.anyio
async def test_owner_only_pool_retires_with_the_hub(tmp_path):
    """Vera P2 (t_bb5dc8dd finding 5): a hub whose owner-first push created
    its daemon pool WITHOUT an adapter loop must retire those workers inside
    ``stop()`` — repeated cleanly stopped hubs leave no idle
    ``kanban-events-io`` threads behind."""
    store = SubscriberStore(str(tmp_path / "s.json"))
    loop = asyncio.get_running_loop()
    names = ("kanban-events-adapter", "kanban-events-io")
    before = {t.ident for t in threading.enumerate() if t.name.startswith(names)}

    class ThreadIoBridge:
        name = "thread-io"

        def __init__(self):
            self.ready = loop.create_future()
            self.calls = 0

        async def push(self, envelope):
            self.calls += 1
            await self.ready
            await asyncio.to_thread(lambda: None)
            return True

    for i in range(4):
        bridge = ThreadIoBridge()
        hub = _hub(SubscriberStore(str(tmp_path / f"s{i}.json")),
                   bridges=[bridge], drain_interval=0.01)
        hub.bridges[0].push_timeout = 2
        hub._queue_bridge(hub.bridges[0], {"eventId": f"r{i}"})
        await hub.start()
        for _ in range(200):
            if bridge.calls:
                break
            await asyncio.sleep(0.01)
        assert bridge.calls == 1, f"push entries: {bridge.calls}"
        bridge.ready.set_result(None)
        for _ in range(200):
            if any(a["event_id"] == f"r{i}" for a in hub.store._audit):
                break
            await asyncio.sleep(0.01)
        await asyncio.wait_for(hub.stop(timeout=0.5), timeout=1.0)
    await asyncio.sleep(0.2)
    leaked = [t.name for t in threading.enumerate()
              if t.name.startswith(names) and t.ident not in before]
    assert not leaked, f"stopped owner-only hubs leaked idle pool workers: {leaked}"


@pytest.mark.anyio
async def test_push_cancellation_keeps_the_lane_alive(tmp_path):
    """Vera P2 (t_bb5dc8dd finding 6): an adapter raising ``CancelledError``
    for one envelope settles it as an audited refusal and the shared lane
    keeps serving the next envelope — push cancellation is defined separately
    from a lane stop; only ``stop()`` cancels the lane itself."""
    store = SubscriberStore(str(tmp_path / "s.json"))
    loop = asyncio.get_running_loop()

    class FlakyBridge:
        name = "flaky"

        def __init__(self):
            self.ready = loop.create_future()
            self.calls = []

        async def push(self, envelope):
            self.calls.append(envelope["eventId"])
            await self.ready
            if envelope["eventId"] == "first":
                raise asyncio.CancelledError
            return True

    bridge = FlakyBridge()
    hub = _hub(store, bridges=[bridge], drain_interval=0.01)
    hub.bridges[0].push_timeout = 2
    target = hub.bridges[0]
    hub._queue_bridge(target, {"eventId": "first"})
    hub._queue_bridge(target, {"eventId": "second"})
    await hub.start()
    try:
        for _ in range(200):
            if bridge.calls:
                break
            await asyncio.sleep(0.01)
        assert bridge.calls == ["first"], f"push entries: {bridge.calls}"
        bridge.ready.set_result(None)
        for _ in range(200):
            if any(a["event_id"] == "second" for a in store._audit):
                break
            await asyncio.sleep(0.01)
        outcomes = {a["event_id"]: a["outcome"] for a in store._audit}
        assert outcomes.get("first") == "bridge_rejected", outcomes
        assert outcomes.get("second") == "bridge_pushed", outcomes
        assert not hub._adapter_task.cancelled(), (
            "the push cancellation killed the shared lane")
        assert hub._pending_bridges == []
    finally:
        await asyncio.wait_for(hub.stop(timeout=0.5), timeout=1.0)


# --- Vera t_562ce646 regressions: FIFO window restoration, owned-descendant
# --- thread I/O exit, transitive/host-callback borrowed preservation,
# --- cleanup-created descendants, leading-underscore private slots. ---------

_VERA_FIFO_SCRIPT = '''
import asyncio, sys, tempfile
from pathlib import Path
from hermes_kanban_mcp.events import hub
from hermes_kanban_mcp.events.store import SubscriberStore


async def main():
    root = Path(tempfile.mkdtemp())
    loop = asyncio.get_running_loop()
    original = (loop.create_task, loop.run_in_executor)
    items = []
    for n in range(2):
        gate = loop.create_future()
        entered = asyncio.Event()

        class B:
            name = "owner"

            async def push(self, env):
                entered.set()
                await gate
                return True

        b = B()
        h = hub.EventHub(SubscriberStore(str(root / (str(n) + ".json"))),
                         boards=[], base_url="http://127.0.0.1:9",
                         bridges=[b], drain_interval=.005)
        h.bridges[0].push_timeout = 2
        h._queue_bridge(h.bridges[0], {"eventId": str(n)})
        await h.start()
        await asyncio.wait_for(entered.wait(), .75)
        items.append((h, b, gate))
    for h, b, gate in items:  # FIFO: the OLDEST window closes first
        gate.set_result(None)
        for _ in range(750):
            if h.store._audit:
                break
            await asyncio.sleep(.001)
        await h.stop(timeout=.1)
    print("methods restored",
          (loop.create_task, loop.run_in_executor) == original)


asyncio.run(main())
print("runner exited")
'''

_VERA_NESTED_SCRIPT = '''
import asyncio, sys, tempfile, threading
from pathlib import Path
from hermes_kanban_mcp.events import hub
from hermes_kanban_mcp.events.store import SubscriberStore

mode = sys.argv[2]


async def until(pred):
    async with asyncio.timeout(1):
        while not pred():
            await asyncio.sleep(.001)


async def main():
    root = Path(tempfile.mkdtemp())
    loop = asyncio.get_running_loop()
    shared = loop.create_future()
    entered = asyncio.Event()
    started = threading.Event()
    thread_release = threading.Event()
    workers = []

    async def observe():
        try:
            return await shared
        except asyncio.CancelledError:
            return "CANCELLED"

    observer = asyncio.create_task(observe())

    def io():
        workers.append((threading.current_thread().name,
                        threading.current_thread().daemon))
        started.set()
        thread_release.wait(15)

    async def child():
        if mode == "transitive":
            entered.set()
            return await shared
        if mode in {"child_io", "direct_io", "eager_io"}:
            return await asyncio.to_thread(io)
        while True:
            try:
                await asyncio.sleep(.01)
            except asyncio.CancelledError:
                pass

    class B:
        name = "owner"

        def __init__(self):
            self.affinity = loop.create_future()

        async def push(self, env):
            if mode == "eager_io":
                await child()
                return await self.affinity
            await self.affinity
            if mode == "direct_borrow":
                entered.set()
                await shared
            elif mode == "late_child":
                try:
                    entered.set()
                    await shared
                finally:
                    asyncio.create_task(child())
            elif mode == "transitive":
                await asyncio.create_task(child())
            elif mode == "child_io":
                await asyncio.shield(asyncio.create_task(child()))
            elif mode == "direct_io":
                await child()
            return True

    if mode == "eager_io":
        loop.set_task_factory(asyncio.eager_task_factory)
    b = B()
    h = hub.EventHub(SubscriberStore(str(root / "s.json")), boards=[],
                     base_url="http://127.0.0.1:9", bridges=[b],
                     drain_interval=.005)
    h.bridges[0].push_timeout = .20
    h._queue_bridge(h.bridges[0], {"eventId": mode})
    await h.start()
    if mode != "eager_io":
        await asyncio.sleep(.025)
        b.affinity.set_result(True)
    if mode.endswith("_io"):
        await until(started.is_set)
    else:
        await asyncio.wait_for(entered.wait(), .75)
    await until(lambda: h.store._audit)
    print("audit", h.store._audit[-1]["outcome"])
    await h.stop(timeout=.2)
    print("stop returned; shared cancelled", shared.cancelled(),
          "workers", workers)
    if not shared.done():
        shared.set_result("SHARED_RESULT")
    try:
        print("observer", await observer)
    except BaseException as exc:
        print("observer raised", type(exc).__name__)


asyncio.run(main())
print("runner exited")
'''


def _run_vera_script(tmp_path, script, mode, timeout=8):
    try:
        proc = subprocess.run(
            [sys.executable, "-c", script, str(tmp_path / "s.json"), mode],
            capture_output=True, text=True, timeout=timeout, check=False,
            cwd=str(tmp_path))
    except subprocess.TimeoutExpired:
        pytest.fail(f"process exit watchdog held by {mode}")
    assert proc.returncode == 0, f"{mode}: rc={proc.returncode}\n{proc.stderr}"
    assert "runner exited" in proc.stdout, proc.stdout
    return proc


@pytest.mark.anyio
async def test_fifo_overlapping_windows_restore_loop_methods(tmp_path):
    """Vera N1 (t_562ce646): two owner-first push windows on a SHARED host
    loop closing out of LIFO order (FIFO) must still restore the loop's
    ``create_task``/``run_in_executor`` to their exact originals — no stale
    wrapper may survive, and ``asyncio.run`` teardown must exit rc=0."""
    proc = _run_vera_script(tmp_path, _VERA_FIFO_SCRIPT, "fifo")
    assert "methods restored True" in proc.stdout, proc.stdout


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["child_io", "direct_io", "late_child",
                                  "transitive"])
async def test_vera_nested_shapes_exit_process(tmp_path, mode):
    """Vera N2/F3-open/F4-open (t_562ce646): owned-descendant thread I/O,
    cleanup-created resistant descendants and transitive borrowed futures
    must all let the runner exit rc=0 with borrowed outcomes preserved."""
    proc = _run_vera_script(tmp_path, _VERA_NESTED_SCRIPT, mode)
    assert "audit bridge_timeout" in proc.stdout, proc.stdout
    assert "observer SHARED_RESULT" in proc.stdout, proc.stdout
    assert "shared cancelled False" in proc.stdout, proc.stdout
    if mode in {"child_io", "direct_io"}:
        assert "('kanban-events-io_0', True)" in proc.stdout, proc.stdout


@pytest.mark.skipif(sys.version_info < (3, 12),
                    reason="asyncio.eager_task_factory is 3.12+")
@pytest.mark.anyio
async def test_eager_io_runs_on_the_daemon_pool_and_exits(tmp_path):
    """Vera N2 (t_562ce646): the stdlib eager task factory runs root I/O
    synchronously BEFORE any instrumentation could start; owned work must
    still be scoped from its first submission, land on the daemon pool and
    exit rc=0."""
    proc = _run_vera_script(tmp_path, _VERA_NESTED_SCRIPT, "eager_io")
    assert "audit bridge_timeout" in proc.stdout, proc.stdout
    assert "('kanban-events-io_0', True)" in proc.stdout, proc.stdout
    assert "observer SHARED_RESULT" in proc.stdout, proc.stdout


@pytest.mark.anyio
async def test_host_callback_task_is_not_owned_by_empty_window_map(tmp_path):
    """Vera F4-open (t_562ce646, callback_borrow): an independent host
    callback creating a task during an otherwise unrecorded window must NOT
    be claimed as an owned child by window co-occurrence — the borrowed task
    and its shared future survive the abandonment untouched."""
    store = SubscriberStore(str(tmp_path / "s.json"))
    loop = asyncio.get_running_loop()
    shared = loop.create_future()
    published = loop.create_future()
    gate = loop.create_future()

    async def unrelated():
        return await shared

    def from_host_callback():
        assert asyncio.current_task() is None
        published.set_result(loop.create_task(unrelated()))

    class HostCallbackBridge:
        name = "owner"

        def __init__(self):
            self.gate = gate

        async def push(self, env):
            await self.gate
            return await (await published)

    hub = _hub(store, bridges=[HostCallbackBridge()], drain_interval=0.005)
    hub.bridges[0].push_timeout = 0.05
    hub._queue_bridge(hub.bridges[0], {"eventId": "cb"})
    flush = asyncio.create_task(hub._flush_bridges())
    await asyncio.sleep(0)  # the lane has installed its window
    loop.call_soon(from_host_callback)
    borrowed = await published
    gate.set_result(True)
    await flush
    assert [a["outcome"] for a in store._audit] == ["bridge_timeout"]
    assert not borrowed.cancelled(), "the host callback's task was cancelled"
    assert not shared.cancelled(), "the shared future was cancelled"
    shared.set_result("SHARED_RESULT")
    assert await asyncio.wait_for(borrowed, 2) == "SHARED_RESULT"
    await asyncio.wait_for(hub.stop(timeout=0.5), timeout=1.0)


@pytest.mark.anyio
async def test_underscore_private_slot_is_owner_selected(tmp_path):
    """Vera F2-open (t_562ce646): a private slot on a class whose name
    starts with ``_`` mangles to ``_Priv__ready`` (CPython strips the
    class name's leading underscores), not ``__Priv__ready`` — the scan
    must find it and deliver exactly once on the owner loop."""
    store = SubscriberStore(str(tmp_path / "s.json"))
    loop = asyncio.get_running_loop()
    marker = loop.create_future()
    calls: list = []

    async def push(self, envelope):
        calls.append(asyncio.get_running_loop() is loop)
        await self._Priv__ready
        return True

    cls = type("_Priv", (), {"name": "underslot", "__slots__": "__ready",
                             "push": push})
    adapter = cls()
    adapter._Priv__ready = marker
    hub = _hub(store, bridges=[adapter], drain_interval=0.01)
    hub.bridges[0].push_timeout = 2
    hub._queue_bridge(hub.bridges[0], {"eventId": "slots"})
    await hub.start()
    try:
        for _ in range(200):
            if calls:
                break
            await asyncio.sleep(0.01)
        marker.set_result(None)
        for _ in range(200):
            if store._audit:
                break
            await asyncio.sleep(0.01)
        assert calls == [True], f"owner entries: {calls}"
        assert [a["outcome"] for a in store._audit] == ["bridge_pushed"]
    finally:
        await asyncio.wait_for(hub.stop(timeout=0.5), timeout=1.0)


# --- Vera t_d7e36739 regressions: explicit-context exit hold (N2), the
# --- timeout/stop cleanup race (F3), FIFO overlap dispatch-through (N1a)
# --- and task-factory exception masking (factory-masking, P3). --------------

_VERA_RACE_SCRIPT = '''
import asyncio, concurrent.futures, contextvars, sys, tempfile, threading
from pathlib import Path
from hermes_kanban_mcp.events import hub
from hermes_kanban_mcp.events.store import SubscriberStore

mode = sys.argv[2]


async def until(pred):
    async with asyncio.timeout(1):
        while not pred():
            await asyncio.sleep(.001)


async def main():
    root = Path(tempfile.mkdtemp())
    loop = asyncio.get_running_loop()
    pool = concurrent.futures.ThreadPoolExecutor(
        thread_name_prefix="review-host")
    loop.set_default_executor(pool)

    if mode == "explicit_context":
        started = threading.Event()
        release = threading.Event()
        marker = contextvars.ContextVar("marker", default="ambient")
        ctx = contextvars.Context()
        ctx.run(marker.set, "explicit")

        def worker():
            print("WORKER", threading.current_thread().name,
                  threading.current_thread().daemon, marker.get(), flush=True)
            started.set()
            release.wait(15)

        class B:
            name = "owner"

            def __init__(self):
                self.affinity = loop.create_future()

            async def push(self, env):
                await asyncio.create_task(asyncio.to_thread(worker), context=ctx)
                return True

        b = B()
        h = hub.EventHub(SubscriberStore(str(root / "s.json")), boards=[],
                         base_url="http://127.0.0.1:9", bridges=[b],
                         drain_interval=.005)
        h.bridges[0].push_timeout = .4
        h._queue_bridge(h.bridges[0], {"eventId": mode})
        await h.start()
        await until(started.is_set)
        await until(lambda: h.store._audit)
        release.set()
        await h.stop(timeout=.2)
        print("STOPPED", flush=True)

    elif mode == "cleanup_race":
        finishing = asyncio.Event()
        children = []

        async def child():
            print("CHILD_ENTER", flush=True)
            while True:
                try:
                    await loop.create_future()
                except asyncio.CancelledError:
                    continue
                finally:
                    print("CHILD_FINALLY", flush=True)

        class B:
            name = "owner"

            def __init__(self):
                self.affinity = loop.create_future()

            async def push(self, env):
                try:
                    await self.affinity
                finally:
                    children.append(asyncio.create_task(child()))
                    finishing.set()

        b = B()
        h = hub.EventHub(SubscriberStore(str(root / "s.json")), boards=[],
                         base_url="http://127.0.0.1:9", bridges=[b],
                         drain_interval=.005)
        h.bridges[0].push_timeout = .15
        h._queue_bridge(h.bridges[0], {"eventId": mode})
        await h.start()
        await asyncio.wait_for(finishing.wait(), 1)
        await h.stop(timeout=.2)  # NO delay: race the force-finish cleanup
        print("RACE_CHILD_DONE", children[0].done(), flush=True)

    elif mode == "eager_explicit":
        # Vera N2 (t_3f409037): the stdlib eager task factory runs the
        # push-owned child synchronously BEFORE the creator map can record
        # it, and an explicit context= bypasses the inherited ancestry
        # stack — the first thread submission must still land on the hub
        # daemon pool (non-daemon host workers held exit open, rc124).
        started = threading.Event()
        release = threading.Event()
        marker = contextvars.ContextVar("marker", default="ambient")
        ctx = contextvars.Context()
        ctx.run(marker.set, "explicit")
        loop.set_task_factory(asyncio.eager_task_factory)

        def worker():
            print("WORKER", threading.current_thread().name,
                  threading.current_thread().daemon, marker.get(), flush=True)
            started.set()
            release.wait(15)

        class B:
            name = "eager-owner"

            def __init__(self):
                self.affinity = loop.create_future()

            async def push(self, env):
                await asyncio.create_task(asyncio.to_thread(worker), context=ctx)
                return True

        b = B()
        h = hub.EventHub(SubscriberStore(str(root / "s.json")), boards=[],
                         base_url="http://127.0.0.1:9", bridges=[b],
                         drain_interval=.005)
        h.bridges[0].push_timeout = .15
        h._queue_bridge(h.bridges[0], {"eventId": mode})
        await h.start()
        await until(started.is_set)
        await until(lambda: h.store._audit)
        release.set()
        await h.stop(timeout=.2)
        print("STOPPED", flush=True)

    elif mode == "cleanup_depth":
        # Vera F3 (t_3f409037): an ordinary finally that yields 40 sleep(0)
        # turns then creates a cancellation-resistant child must still
        # compose with bounded cleanup ownership — the fixed 34-round budget
        # gave up before the child existed, leaving it pending at the exit
        # gather (watchdog rc124).
        started = asyncio.Event()
        children = []

        async def child():
            started.set()
            while True:
                try:
                    await loop.create_future()
                except asyncio.CancelledError:
                    continue

        class B:
            name = "depth"

            def __init__(self):
                self.affinity = loop.create_future()

            async def push(self, env):
                try:
                    await self.affinity
                finally:
                    for _ in range(40):
                        await asyncio.sleep(0)
                    children.append(asyncio.create_task(child()))

        b = B()
        h = hub.EventHub(SubscriberStore(str(root / "s.json")), boards=[],
                         base_url="http://127.0.0.1:9", bridges=[b],
                         drain_interval=.005)
        h.bridges[0].push_timeout = .05
        h._queue_bridge(h.bridges[0], {"eventId": mode})
        await h.start()
        async with asyncio.timeout(1):
            await started.wait()
            while not h.store._audit:
                await asyncio.sleep(0)
        await h.stop(timeout=.2)
        print("DEPTH_CHILD_DONE", children[0].done(), flush=True)

    elif mode == "fifo_overlap":
        held = loop.create_future()
        children = []

        class A:
            name = "A"

            def __init__(self):
                self.affinity = loop.create_future()

            async def push(self, env):
                async def worker():
                    await held
                    return await asyncio.to_thread(
                        lambda: threading.current_thread().name)
                children.append(asyncio.create_task(worker()))
                await self.affinity
                return True

        class B:
            name = "B"

            def __init__(self):
                self.affinity = loop.create_future()
                self.entered = asyncio.Event()

            async def push(self, env):
                self.entered.set()
                await self.affinity
                return True

        a, b = A(), B()
        ha = hub.EventHub(SubscriberStore(str(root / "a.json")), boards=[],
                          base_url="http://127.0.0.1:9", bridges=[a],
                          drain_interval=.005)
        hb = hub.EventHub(SubscriberStore(str(root / "b.json")), boards=[],
                          base_url="http://127.0.0.1:9", bridges=[b],
                          drain_interval=.005)
        ha.bridges[0].push_timeout = 2
        hb.bridges[0].push_timeout = 2
        ha._queue_bridge(ha.bridges[0], {"eventId": "a"})
        hb._queue_bridge(hb.bridges[0], {"eventId": "b"})
        fa = asyncio.create_task(ha._flush_bridges())
        await until(lambda: bool(children))
        fb = asyncio.create_task(hb._flush_bridges())
        await b.entered.wait()
        a.affinity.set_result(True)
        await fa
        await ha.stop(timeout=.2)
        held.set_result(True)
        try:
            print("AFTER_A_STOP", await asyncio.wait_for(children[0], 1),
                  flush=True)
        except RuntimeError:
            print("AFTER_A_STOP RUNTIME_ERROR", flush=True)
        b.affinity.set_result(True)
        await fb
        await hb.stop(timeout=.2)

    pool.shutdown(wait=False)


asyncio.run(main())
print("runner exited")
'''


@pytest.mark.anyio
async def test_explicit_task_context_child_io_runs_on_daemon_pool_and_exits(
        tmp_path):
    """Vera N2 (t_d7e36739): a push-owned task created with an EXPLICIT
    ``context=`` does not inherit the ambient creation-ancestry stack; its
    first thread submission must still route to the hub daemon pool through
    creator-chain ownership, without altering the caller's context semantics
    (the explicit marker value survives), and the process must exit rc=0 —
    a blocked non-daemon host-pool worker previously held exit open."""
    proc = _run_vera_script(tmp_path, _VERA_RACE_SCRIPT, "explicit_context")
    assert "WORKER kanban-events-io_0 True explicit" in proc.stdout, proc.stdout
    assert "STOPPED" in proc.stdout, proc.stdout


@pytest.mark.anyio
async def test_stop_race_during_force_finish_detaches_cleanup_child(tmp_path):
    """Vera F3 (t_d7e36739): ``stop()`` racing a timeout abandonment must not
    leave the cleanup-created resistant child pending — force-finish
    ownership survives the concurrent cancellation (cancellation-resistant
    rounds, within the shutdown budget) and the runner exits rc=0 with the
    child completed."""
    proc = _run_vera_script(tmp_path, _VERA_RACE_SCRIPT, "cleanup_race")
    assert "RACE_CHILD_DONE True" in proc.stdout, proc.stdout


@pytest.mark.anyio
async def test_fifo_overlap_surviving_work_falls_back_to_host(tmp_path):
    """Vera N1a (t_d7e36739): with B's window still open, closing and
    stopping A first must not let an A-created surviving task dispatch
    through A's retired pool (``RuntimeError`` after shutdown) — the closed
    window stops participating in dispatch and creator tracking immediately
    and the work takes the deterministic host-default disposition."""
    proc = _run_vera_script(tmp_path, _VERA_RACE_SCRIPT, "fifo_overlap")
    assert "AFTER_A_STOP review-host_0" in proc.stdout, proc.stdout
    assert "RUNTIME_ERROR" not in proc.stdout, proc.stdout


@pytest.mark.anyio
async def test_task_factory_exception_propagates_and_instrumentation_restores(
        tmp_path):
    """Vera factory-masking (t_d7e36739, P3): a task factory raising inside
    a push window must propagate its ORIGINAL exception (not an unbound-local
    mask), record no uncreated task in the creator map, and the window close
    must restore the loop's exact original methods."""
    from hermes_kanban_mcp.events import hub
    store = SubscriberStore(str(tmp_path / "s.json"))
    loop = asyncio.get_running_loop()
    pool = hub._DaemonThreadPoolExecutor()
    before = (loop.create_task, loop.run_in_executor)

    def refusing(_loop, _coro, **_kwargs):
        raise ValueError("factory refused task")

    loop.set_task_factory(refusing)
    co = None
    holder: list = [None]
    try:
        async def noop():
            return True

        co = noop()
        with hub._push_window(loop, holder, pool) as (creators, tracked):
            assert tracked
            try:
                loop.create_task(co)
            except ValueError as exc:
                assert "refused" in str(exc), exc
            else:
                pytest.fail("the factory exception was masked")
            assert creators == {}, "an uncreated task was recorded"
    finally:
        if co is not None:
            co.close()
        loop.set_task_factory(None)
        pool.shutdown(wait=False)
    assert (loop.create_task, loop.run_in_executor) == before


@pytest.mark.skipif(sys.version_info < (3, 12),
                    reason="asyncio.eager_task_factory is 3.12+")
@pytest.mark.anyio
async def test_eager_explicit_context_child_io_runs_on_daemon_pool_and_exits(
        tmp_path):
    """Vera N2 (t_3f409037): the eager task factory + explicit ``context=``
    COMBINATION must still route the push-owned child's FIRST thread
    submission to the hub daemon pool. The eager factory runs the child
    synchronously before ``creators[created]`` is recorded, and the explicit
    context bypasses the inherited ancestry stack — the non-daemon host pool
    previously held process exit open (watchdog rc124 on 3.12/3.13)."""
    proc = _run_vera_script(tmp_path, _VERA_RACE_SCRIPT, "eager_explicit")
    assert "WORKER kanban-events-io_0 True explicit" in proc.stdout, proc.stdout
    assert "STOPPED" in proc.stdout, proc.stdout


@pytest.mark.anyio
async def test_finite_yield_cleanup_child_completes_and_exits(tmp_path):
    """Vera F3 (t_3f409037): bounded cleanup ownership must COMPOSE over a
    supported finite async cleanup of any length — an ordinary finally that
    yields 40 sleep(0) turns then creates a cancellation-resistant child.
    The fixed round budget previously gave up before the child existed,
    leaving it pending at the runner's exit gather (watchdog rc124); the
    abandonment now runs until the task and every owned descendant complete
    (one round = one loop turn of cleanup progress), not to a ceiling."""
    proc = _run_vera_script(tmp_path, _VERA_RACE_SCRIPT, "cleanup_depth")
    assert "DEPTH_CHILD_DONE True" in proc.stdout, proc.stdout


@pytest.mark.anyio
async def test_public_stop_cancellation_during_force_finish_is_preserved(
        tmp_path, caplog):
    """Vera STOP-CANCEL (t_3f409037, P2 NEW regression): cancelling the
    PUBLIC ``stop()`` while the sender close is force-finishing must
    PRESERVE the cancellation — ``CancelledError`` propagates and the task
    ends cancelled — without abandoning the internal cleanup rounds and
    without restoring an unretrieved cleanup exception (the parent logged
    one; the candidate swallowed the cancellation entirely and returned
    normally with ``cancelling()==1``)."""
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release = asyncio.Event()

    class Sender:
        async def aclose(self):
            try:
                await loop.create_future()
            finally:
                entered.set()
                await release.wait()

    h = EventHub(SubscriberStore(str(tmp_path / "s.json")), boards=[],
                 base_url="http://127.0.0.1:9", sender=Sender())
    task = asyncio.create_task(h.stop(timeout=.05))
    async with asyncio.timeout(2):
        await entered.wait()
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert task.cancelled()
    assert task.cancelling() == 1
    assert "never retrieved" not in caplog.text


# --- Vera t_1ce65718 FINAL findings (shutdown lane, candidate a8217351) ------

@pytest.mark.anyio
async def test_shared_explicit_context_does_not_misroute_unrelated_host_io(
        tmp_path):
    """Vera t_1ce65718 F1 (P1 NEW REGRESSION): a PRE-EXISTING host task
    sharing its standard explicit Context with the push's owned child must
    keep HOST-default routing while the child is suspended; only the owned
    child routes to the hub daemon pool. The candidate seeded the creation
    ancestry into the SHARED context, so the host's ``to_thread`` was
    misrouted onto the daemon pool (parent: review-host_0; candidate:
    kanban-events-io_0). The user marker value survives either way."""
    from hermes_kanban_mcp.events import hub

    loop = asyncio.get_running_loop()
    pool = concurrent.futures.ThreadPoolExecutor(
        thread_name_prefix="review-host")
    loop.set_default_executor(pool)
    ctx = contextvars.Context()
    marker = contextvars.ContextVar("example", default="default")
    ctx.run(marker.set, "fixture")
    child_entered = asyncio.Event()
    release_child = asyncio.Event()
    host_ready = asyncio.Event()

    def identify():
        worker = threading.current_thread()
        return worker.name, worker.daemon, marker.get()

    async def host():
        host_ready.set()
        await child_entered.wait()
        return await asyncio.to_thread(identify)

    host_task = asyncio.create_task(host(), context=ctx)
    await host_ready.wait()

    class Bridge:
        name = "review-affine"

        def __init__(self):
            self.affinity = loop.create_future()

        async def push(self, env):
            async def child():
                child_entered.set()
                await release_child.wait()
                return await asyncio.to_thread(identify)

            await asyncio.create_task(child(), context=ctx)
            return True

    h = EventHub(SubscriberStore(str(tmp_path / "s.json")), boards=[],
                 base_url="http://127.0.0.1:9", bridges=[Bridge()])
    h.bridges[0].push_timeout = 1
    h._queue_bridge(h.bridges[0], {"eventId": "synthetic"})
    flush = asyncio.create_task(h._flush_bridges())
    async with asyncio.timeout(2):
        host_result = await host_task
        release_child.set()
        await flush
    await h.stop(timeout=.2)
    pool.shutdown(wait=False)
    assert host_result == ("review-host_0", False, "fixture"), host_result


@pytest.mark.skipif(sys.version_info < (3, 12),
                    reason="asyncio.eager_task_factory is 3.12+")
@pytest.mark.anyio
async def test_eager_shared_context_child_routes_first_submission_only(
        tmp_path):
    """Vera t_1ce65718 F1 control (eager factory): the eager synchronous
    start must route the OWNED child's FIRST thread submission to the hub
    daemon pool via TASK-LOCAL ancestry evidence, while the pre-existing
    host task sharing the same Context keeps host routing — the ancestry
    must not live in the caller's context (Vera N2 + t_1ce65718 F1)."""
    from hermes_kanban_mcp.events import hub

    loop = asyncio.get_running_loop()
    pool = concurrent.futures.ThreadPoolExecutor(
        thread_name_prefix="review-host")
    loop.set_default_executor(pool)
    loop.set_task_factory(asyncio.eager_task_factory)
    ctx = contextvars.Context()
    marker = contextvars.ContextVar("example", default="default")
    ctx.run(marker.set, "fixture")
    child_entered = asyncio.Event()
    release_child = asyncio.Event()
    host_ready = asyncio.Event()

    def identify():
        worker = threading.current_thread()
        return worker.name, worker.daemon, marker.get()

    async def host():
        host_ready.set()
        await child_entered.wait()
        return await asyncio.to_thread(identify)

    host_task = asyncio.create_task(host(), context=ctx)
    await host_ready.wait()

    child_results = []

    class Bridge:
        name = "review-affine"

        def __init__(self):
            self.affinity = loop.create_future()

        async def push(self, env):
            async def child():
                child_entered.set()
                await release_child.wait()
                return await asyncio.to_thread(identify)

            child_results.append(
                await asyncio.create_task(child(), context=ctx))
            return True

    h = EventHub(SubscriberStore(str(tmp_path / "s.json")), boards=[],
                 base_url="http://127.0.0.1:9", bridges=[Bridge()])
    h.bridges[0].push_timeout = 1
    h._queue_bridge(h.bridges[0], {"eventId": "synthetic"})
    flush = asyncio.create_task(h._flush_bridges())
    async with asyncio.timeout(2):
        host_result = await host_task
        release_child.set()
        await flush
    await h.stop(timeout=.2)
    pool.shutdown(wait=False)
    assert host_result == ("review-host_0", False, "fixture"), host_result
    assert child_results == [("kanban-events-io_0", True, "fixture")], \
        child_results


@pytest.mark.anyio
async def test_stop_deadline_bounds_cooperative_sender_cleanup(tmp_path):
    """Vera t_1ce65718 F2 (P1 NEW REGRESSION): ``stop(timeout)`` must
    enforce its elapsed-time budget over cooperative cleanup — a sender
    whose ordinary finally yields ~280 ms previously held the 20 ms stop
    open for ~300 ms (completion-driven rounds had NO time bound; the
    parent returned in ~21 ms with the cleanup abandoned). The deadline
    now cancels the cleanup best-effort at the budget; an IN-BUDGET
    cleanup still composes to completion."""
    loop = asyncio.get_running_loop()
    overrun = []

    class OverrunSender:
        async def aclose(self):
            try:
                await loop.create_future()
            finally:
                until = loop.time() + 0.28
                while loop.time() < until:
                    await asyncio.sleep(0)
                overrun.append(True)

    h = EventHub(SubscriberStore(str(tmp_path / "s.json")), boards=[],
                 base_url="http://127.0.0.1:9", sender=OverrunSender())
    started = loop.time()
    await h.stop(timeout=0.02)
    elapsed = loop.time() - started
    assert elapsed < 0.15, f"stop overran its 20ms budget: {elapsed:.3f}s"
    assert not overrun, "cleanup completed past the deadline"

    # In-budget control: a finite cooperative cleanup composes to completion.
    done = []

    class FiniteSender:
        async def aclose(self):
            await asyncio.sleep(0.01)
            done.append(True)

    h2 = EventHub(SubscriberStore(str(tmp_path / "s2.json")), boards=[],
                  base_url="http://127.0.0.1:9", sender=FiniteSender())
    started = loop.time()
    await h2.stop(timeout=0.5)
    assert done, "in-budget cleanup was abandoned"
    assert loop.time() - started < 0.5


@pytest.mark.anyio
async def test_cancelled_stop_still_retires_idle_worker(tmp_path):
    """Vera t_1ce65718 STOP-CANCEL neighboring (P2 NEW REGRESSION):
    cancelling the PUBLIC ``stop()`` during sender-close force-finish must
    PRESERVE the cancellation AND retire the hub workers in that SAME call
    — the candidate raised ``CancelledError`` but skipped retirement,
    leaving the idle worker alive until a second stop. The server lifespan
    calls ``stop()`` exactly once (server.py:340), so a caller retry must
    not be required."""
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release = asyncio.Event()
    worker = []

    class Bridge:
        name = "retirement"

        def __init__(self):
            self.affinity = loop.create_future()

        async def push(self, env):
            worker.append(await asyncio.to_thread(threading.current_thread))
            return True

    class Sender:
        async def aclose(self):
            try:
                await loop.create_future()
            finally:
                entered.set()
                await release.wait()

    h = EventHub(SubscriberStore(str(tmp_path / "s.json")), boards=[],
                 base_url="http://127.0.0.1:9",
                 bridges=[Bridge()], sender=Sender())
    h.bridges[0].push_timeout = 1
    h._queue_bridge(h.bridges[0], {"eventId": "synthetic"})
    await h._flush_bridges()
    assert worker and worker[0].name.startswith("kanban-events-io")
    stop = asyncio.create_task(h.stop(timeout=.04))
    async with asyncio.timeout(2):
        await entered.wait()
        stop.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await stop
    await asyncio.to_thread(worker[0].join, 0.15)
    assert not worker[0].is_alive(), \
        "idle worker survived a cancelled stop()"


@pytest.mark.anyio
async def test_create_task_validation_matches_stdlib_timing(tmp_path):
    """Vera t_1ce65718 TASK-VALIDATION (P3 NEW REGRESSION): during an open
    owner window a host ``asyncio.create_task(None)`` must raise TypeError
    SYNCHRONOUSLY (stdlib Task validation timing), not return a Task that
    fails on await — the wrapper coroutine layer deferred the check. A
    valid coroutine still creates and runs normally inside the window."""
    from hermes_kanban_mcp.events import hub

    loop = asyncio.get_running_loop()
    pool = hub._DaemonThreadPoolExecutor()
    holder: list = [None]
    before = (loop.create_task, loop.run_in_executor)
    try:
        with hub._push_window(loop, holder, pool) as (creators, tracked):
            assert tracked
            for bad in (None, 42, "x"):
                with pytest.raises(TypeError) as excinfo:
                    loop.create_task(bad)
                assert "a coroutine was expected" in str(excinfo.value)

            async def ok():
                return True

            good = loop.create_task(ok())
            assert await good is True
            assert len(creators) == 1
    finally:
        pool.shutdown(wait=False)
    assert (loop.create_task, loop.run_in_executor) == before


@pytest.mark.anyio
async def test_cancelled_unstarted_task_disposes_wrapper_silently(tmp_path):
    """Vera t_1ce65718 OBS-2 (P4 NEW diagnostic REGRESSION): a task
    cancelled BEFORE its first step must dispose the wrapper coroutine
    layer without a ``never awaited`` RuntimeWarning (candidate: 1 warning
    on 3.11-3.13; parent: 0) and the child must never start."""
    from hermes_kanban_mcp.events import hub

    loop = asyncio.get_running_loop()
    pool = hub._DaemonThreadPoolExecutor()
    holder: list = [None]
    started = []

    async def child():
        started.append(True)

    before = (loop.create_task, loop.run_in_executor)
    try:
        with hub._push_window(loop, holder, pool) as (creators, tracked):
            with warnings.catch_warnings(record=True) as log:
                warnings.simplefilter("always", RuntimeWarning)
                task = loop.create_task(child())
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
                del task
                await asyncio.sleep(0)
                gc.collect()
                never = [w for w in log
                         if "never awaited" in str(w.message)]
            assert not never, [str(w.message) for w in never]
            assert not started
    finally:
        pool.shutdown(wait=False)
    assert (loop.create_task, loop.run_in_executor) == before
