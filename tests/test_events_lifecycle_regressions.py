"""Failure-path regression tests for the events lifecycle audit (card t_014e042c).

One test group per confirmed finding. Synthetic events only: scripted fake WS
connections, mock HTTP transports and tmp_path stores — no live callbacks, no
production state, no real SQLite/dashboard writes.

Findings under test:
F1 tailer resume cursor never advances on acknowledged batches; hub discards
   the batch cursor; replays must be idempotent (outbox + board log).
F2 store.poll pages the LAST ``limit`` matches but reports the board
   high-water cursor, silently skipping older matching records forever.
F3 hub.drain snapshots pending items and delivers after a mid-drain
   revocation/expiry during an earlier awaited send.
F4 webhook.deliver trusts the persistent ``verified`` flag, so an expired
   proof skips the fresh challenge and transmits unverified.
F5 ``max_attempts`` is configured but the hub retry path ignores it
   (runaway retries), and quota-blocked retries consume the retry budget.
F6 board-log persistence and outbox fan-out are separate writes: a crash
   between phases leaves a partially persisted batch (silent webhook loss).
"""

from __future__ import annotations

import asyncio
import json
import time
import urllib.parse

import httpx
import pytest

from hermes_kanban_mcp.events.envelope import make_envelope
from hermes_kanban_mcp.events.filters import SubscriptionScope
from hermes_kanban_mcp.events.hub import EventHub
from hermes_kanban_mcp.events.store import SubscriberStore, generate_secret
from hermes_kanban_mcp.events.tailer import EventTail
from hermes_kanban_mcp.events.webhook import WebhookSender


def _row(row_id, kind="completed", task_id="t_0001"):
    return {"id": row_id, "task_id": task_id, "run_id": None, "kind": kind,
            "payload": None, "created_at": 1_700_000_000 + row_id}


def _env(row_id=1, kind="completed", task_id="t_0001"):
    return make_envelope("default", _row(row_id, kind, task_id))


def _hub(store, **kw):
    return EventHub(store, boards=("default",), base_url="http://h.test", token="t", **kw)


def _resolver(*ips):
    return lambda host, port: [(2, 1, 6, "", (ip, 0)) for ip in ips]


def _envelope(event_id="hbkmcp:default:1", cursor=1):
    return {"eventId": event_id, "name": "kanban.task.completed", "timestamp": "t",
            "data": {"board": "default", "cursor": cursor}, "cursor": f"default:{cursor}"}


# --- F1: resume cursor advances on acknowledged batches ------------------------

class _Closed(Exception):
    def __init__(self, code):
        self.code = code


class SeqWS:
    """One scripted connection: yields queued batches, then disconnects."""

    def __init__(self, batches, close_code=1006):
        self._batches = list(batches)
        self._close_code = close_code

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def recv(self):
        if self._batches:
            return json.dumps(self._batches.pop(0))
        raise _Closed(self._close_code)


@pytest.mark.anyio
async def test_f1_tailer_advances_cursor_and_reconnect_resumes():
    """First connect with a null cursor; after each acknowledged batch the
    resume cursor advances, so a fresh tail reconnect neither omits ``since``
    (losing intervening events) nor replays the stale range."""
    urls: list[str] = []
    conns = [SeqWS([{"events": [_row(1), _row(2)], "cursor": 2}]),
             SeqWS([{"events": [_row(3)], "cursor": 3}])]

    def factory(url):
        urls.append(url)
        return conns[len(urls) - 1]

    seen: list = []
    tail = EventTail(base_url="http://h.test:9119", board="default", since=None,
                     on_batch=lambda events, cursor: seen.append(cursor),
                     ws_factory=factory, backoff_base=0.01)
    stop = asyncio.Event()
    sleeps = []

    async def sleep_hook(delay):
        sleeps.append(delay)
        if len(sleeps) >= 2:
            stop.set()

    tail._sleep = sleep_hook
    await asyncio.wait_for(tail.run(stop), timeout=3)
    assert len(urls) == 2
    first_query = urllib.parse.parse_qs(urllib.parse.urlparse(urls[0]).query)
    second_query = urllib.parse.parse_qs(urllib.parse.urlparse(urls[1]).query)
    assert "since" not in first_query                      # null cursor: tail
    assert second_query.get("since") == ["2"]              # resumed at the acked cursor
    assert tail.since == 3
    assert seen == [2, 3]


def test_f1_hub_persists_batch_cursor_for_suppressed_only_batches(tmp_path):
    """Empty/filtered/suppressed batches still advance the persisted cursor,
    so a restart never loses the intervening position."""
    store = SubscriberStore(str(tmp_path / "s.json"))
    hub = _hub(store)
    hub._on_batch("default", [_row(1, kind="heartbeat"), _row(2, kind="heartbeat")], 2)
    assert store.board_cursor("default") == 2
    assert hub.counters.get("normalized", 0) == 0          # heartbeats suppressed
    hub._on_batch("default", [], 9)                        # empty batch, cursor only
    assert store.board_cursor("default") == 9


def test_f1_multi_board_cursors_independent(tmp_path):
    store = SubscriberStore(str(tmp_path / "s.json"))
    hub = EventHub(store, boards=("alpha", "beta"), base_url="http://h.test")
    hub._on_batch("alpha", [_row(1)], 1)
    hub._on_batch("beta", [_row(5)], 5)
    assert store.board_cursor("alpha") == 1
    assert store.board_cursor("beta") == 5
    assert hub._tail_for("alpha").since == 1
    assert hub._tail_for("beta").since == 5


def test_f1_replay_is_idempotent(tmp_path):
    """A stale-cursor replay re-feeds already processed rows: the outbox and
    the board log keep exactly one entry per eventId (at-least-once dedup)."""
    store = SubscriberStore(str(tmp_path / "s.json"))
    hub = _hub(store)
    sub = store.upsert(principal=None, delivery="webhook", callback_url="https://a.test/h",
                       secret=generate_secret())
    hub.feed_rows("default", [_row(1), _row(2)])
    hub.feed_rows("default", [_row(1), _row(2)])           # replay
    assert [i["event_id"] for i in store.pending(sub.id)] == ["hbkmcp:default:1",
                                                              "hbkmcp:default:2"]
    assert len(store._boards["default"]["events"]) == 2    # no duplicate log rows


# --- F2: ascending paging / resume semantics -----------------------------------

def test_f2_poll_pages_ascending_without_skipping(tmp_path):
    """Synthetic cursors 1..5, since=1, limit=2 must return 2,3 (not 4,5 with
    a high-water cursor that loses 2,3 forever)."""
    store = SubscriberStore(str(tmp_path / "s.json"))
    for i in range(1, 6):
        store.record_board_event("default", _env(row_id=i))
    scope = SubscriptionScope(boards=("default",))
    first = store.poll("default", since=1, scope=scope, limit=2)
    assert [e["data"]["cursor"] for e in first["events"]] == [2, 3]
    assert first["next_cursor"] == 3
    assert first["truncated"] is False
    second = store.poll("default", since=first["next_cursor"], scope=scope, limit=2)
    assert [e["data"]["cursor"] for e in second["events"]] == [4, 5]
    assert second["next_cursor"] == 5
    third = store.poll("default", since=second["next_cursor"], scope=scope, limit=2)
    assert third["events"] == []


def test_f2_scope_page_does_not_skip_later_matches(tmp_path):
    """Scope-filtered polling advances past filtered rows only after the
    matching page is exhausted — never jump to the board high-water."""
    store = SubscriberStore(str(tmp_path / "s.json"))
    for row_id, task in ((1, "t_x"), (2, "t_y"), (3, "t_x")):
        store.record_board_event("default", _env(row_id=row_id, task_id=task))
    scope = SubscriptionScope(boards=("default",), task_id="t_x")
    first = store.poll("default", since=0, scope=scope, limit=1)
    assert [e["data"]["cursor"] for e in first["events"]] == [1]
    assert first["next_cursor"] == 1                       # old code: board high-water 3
    second = store.poll("default", since=first["next_cursor"], scope=scope, limit=1)
    assert [e["data"]["cursor"] for e in second["events"]] == [3]


def test_f2_truncated_cursor_pages_through_retained_window(tmp_path, monkeypatch):
    """A cursor older than the retained window returns truncated=True
    (informational: rows before ``oldest`` may have been evicted) while
    resume still walks the retained window ascending — nothing retained is
    skipped (advertised SEP-3415-style contract)."""
    from hermes_kanban_mcp.events import store as store_module
    monkeypatch.setattr(store_module, "POLL_LOG_MAX", 5)
    store = SubscriberStore(str(tmp_path / "s.json"))
    for i in range(1, 7):
        store.record_board_event("default", _env(row_id=i))
    res = store.poll("default", since=0, scope=SubscriptionScope(), limit=2)
    assert res["truncated"] is True
    assert [e["data"]["cursor"] for e in res["events"]] == [2, 3]
    assert res["next_cursor"] == 3
    assert res["retained"] == 5
    assert res["nextPollMs"] >= 1000
    # Ascending resume walks every retained match exactly once.
    walked = []
    cursor = res["next_cursor"]
    for _ in range(5):
        page = store.poll("default", since=cursor, scope=SubscriptionScope(), limit=2)
        walked.extend(e["data"]["cursor"] for e in page["events"])
        cursor = page["next_cursor"]
        if not page["events"]:
            break
    assert walked == [4, 5, 6]


# --- F3: delivery-time eligibility rechecks ------------------------------------

class _MidDrainSender:
    """Delivers the first item, then revokes (or expires) the subscriber
    mid-drain; a correct hub must not send the second item."""

    max_attempts = 5

    def __init__(self, store, mode):
        self.store = store
        self.mode = mode
        self.calls: list[str] = []

    async def deliver(self, subscriber, envelope):
        self.calls.append(envelope["eventId"])
        if len(self.calls) == 1:
            if self.mode == "revoke":
                self.store.revoke(subscriber.id)
            else:
                self.store.get(subscriber.id).expires_at = time.time() - 1.0
        return "delivered", 200

    def retry_delay(self, attempts):
        return 0.0


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["revoke", "expire"])
async def test_f3_mid_drain_revocation_or_expiry_stops_sending(tmp_path, mode):
    store = SubscriberStore(str(tmp_path / "s.json"))
    hub = _hub(store)
    sub = store.upsert(principal=None, delivery="webhook", callback_url="https://a.test/h",
                       secret=generate_secret())
    sender = _MidDrainSender(store, mode)
    hub.sender = sender
    hub.feed_rows("default", [_row(1), _row(2)])
    await hub.drain()
    assert sender.calls == ["hbkmcp:default:1"]            # old code sends both
    # The unsent item is not lost from the store: it stays pending (revoke pops
    # the outbox; expiry is reclaimed by the next sweep).
    if mode == "expire":
        assert [i["event_id"] for i in store.pending(sub.id)] == ["hbkmcp:default:2"]


# --- F4: bounded verification cache ---------------------------------------------

@pytest.mark.anyio
async def test_f4_expired_verification_is_rechallenged(tmp_path):
    """A proof older than the bounded cache must not skip the fresh challenge:
    the persistent ``verified`` flag alone never authorizes transmission."""
    store = SubscriberStore(str(tmp_path / "s.json"))
    clock = [1_000_000.0]
    counts = {"verification": 0, "delivery": 0}

    def handler(request):
        body = json.loads(request.content)
        if body.get("type") == "verification":
            counts["verification"] += 1
            return httpx.Response(200, json={"challenge": body["challenge"]})
        counts["delivery"] += 1
        return httpx.Response(200, json={"ok": True})

    sender = WebhookSender(store=store, inner_transport=httpx.MockTransport(handler),
                           resolver=_resolver("52.94.236.24"),
                           clock=lambda: clock[0], verification_ttl=3600.0)
    sub = store.upsert(principal=None, delivery="webhook", callback_url="https://a.test/h",
                       secret=generate_secret())
    outcome, _status = await sender.deliver(sub, _envelope())
    assert outcome == "delivered"
    assert counts == {"verification": 1, "delivery": 1}
    clock[0] += 7200.0                                     # bounded cache expired
    outcome, _status = await sender.deliver(sub, _envelope())
    assert outcome == "delivered"
    assert counts["verification"] == 2                     # old code: 1 (stale proof)
    assert counts["delivery"] == 2
    await sender.aclose()


@pytest.mark.anyio
async def test_f4_failed_challenge_blocks_transmission(tmp_path):
    """Unverified endpoints never receive a delivery POST (fail closed)."""
    store = SubscriberStore(str(tmp_path / "s.json"))
    counts = {"delivery": 0}

    def handler(request):
        body = json.loads(request.content)
        if body.get("type") == "verification":
            return httpx.Response(200, json={"challenge": "wrong"})
        counts["delivery"] += 1
        return httpx.Response(200)

    sender = WebhookSender(store=store, inner_transport=httpx.MockTransport(handler),
                           resolver=_resolver("52.94.236.24"))
    sub = store.upsert(principal=None, delivery="webhook", callback_url="https://a.test/h",
                       secret=generate_secret())
    outcome, _status = await sender.deliver(sub, _envelope())
    assert outcome == "drop"
    assert counts["delivery"] == 0
    await sender.aclose()


# --- F5: finite retry bounds + quota handling ------------------------------------

class _FailSender:
    def __init__(self, outcome="retry", status=500, max_attempts=3):
        self.calls = 0
        self.outcome = outcome
        self.status = status
        self.max_attempts = max_attempts

    async def deliver(self, subscriber, envelope):
        self.calls += 1
        return self.outcome, self.status

    def retry_delay(self, attempts):
        return 0.0


@pytest.mark.anyio
@pytest.mark.parametrize("outcome,status", [("retry", 500), ("retry", 429), ("retry", None)])
async def test_f5_persistent_failure_stops_at_max_attempts(tmp_path, outcome, status):
    """5xx, 429 and transport failures all stop at the configured bound:
    exactly ``max_attempts`` sends, then drop-and-audit (no runaway retries)."""
    store = SubscriberStore(str(tmp_path / "s.json"))
    hub = _hub(store)
    sub = store.upsert(principal=None, delivery="webhook", callback_url="https://a.test/h",
                       secret=generate_secret())
    sender = _FailSender(outcome, status, max_attempts=3)
    hub.sender = sender
    hub.feed_rows("default", [_row(1)])
    for _ in range(10):
        await hub.drain()
        await asyncio.sleep(0)
    assert sender.calls == 3                               # old code: 10 (runaway)
    assert store.pending(sub.id) == []
    outcomes = [a["outcome"] for a in store._audit]
    assert outcomes.count("retry") == 2 and "dropped_retry_bound" in outcomes


@pytest.mark.anyio
async def test_f5_attempt_count_beyond_bound_drops_without_retry(tmp_path):
    """Synthetic attempt count 100 with a bound of 3: the next failure drops
    the item instead of scheduling another retry."""
    store = SubscriberStore(str(tmp_path / "s.json"))
    hub = _hub(store)
    sub = store.upsert(principal=None, delivery="webhook", callback_url="https://a.test/h",
                       secret=generate_secret())
    hub.feed_rows("default", [_row(1)])
    store._outbox[sub.id][0]["attempts"] = 100
    sender = _FailSender(max_attempts=3)
    hub.sender = sender
    await hub.drain()
    assert store.pending(sub.id) == []                     # old code: rescheduled (101)
    assert any(a["outcome"] == "dropped_retry_bound" for a in store._audit)


@pytest.mark.anyio
async def test_f5_quota_deferral_does_not_consume_retry_budget(tmp_path):
    """A quota-blocked delivery defers without burning the finite retry
    budget (the event stays pending at attempts=0)."""
    store = SubscriberStore(str(tmp_path / "s.json"))
    hub = _hub(store)
    sub = store.upsert(principal=None, delivery="webhook", callback_url="https://a.test/h",
                       secret=generate_secret())

    def handler(request):
        body = json.loads(request.content)
        if body.get("type") == "verification":
            return httpx.Response(200, json={"challenge": body["challenge"]})
        return httpx.Response(200)

    sender = WebhookSender(store=store, inner_transport=httpx.MockTransport(handler),
                           resolver=_resolver("52.94.236.24"))
    now = time.time()
    sender._quota[sub.id] = [now] * 60                     # exhaust the window
    hub.sender = sender
    hub.feed_rows("default", [_row(1)])
    await hub.drain()
    queue = store._outbox.get(sub.id, [])
    assert queue and queue[0]["attempts"] == 0         # old code: 1 (budget spent)
    assert not queue[0]["dropped"]                     # deferred, not dropped
    assert any(a["outcome"] == "quota_deferred" for a in store._audit)
    await sender.aclose()


# --- F6: crash consistency between persistence phases ----------------------------

def test_f6_batch_is_atomic_between_record_and_fanout(tmp_path, monkeypatch):
    """Fault injection between the board-log write and the outbox fan-out:
    a crashed batch persists nothing (all-or-nothing), and the re-feed
    recovers the full batch idempotently."""
    store = SubscriberStore(str(tmp_path / "s.json"))
    hub = _hub(store)
    sub = store.upsert(principal=None, delivery="webhook", callback_url="https://a.test/h",
                       secret=generate_secret())
    real_route = hub._route

    def flaky_route(envelope):
        real_route(envelope)
        if envelope["data"]["cursor"] == 2:
            raise RuntimeError("simulated crash mid-batch")

    monkeypatch.setattr(hub, "_route", flaky_route)
    with pytest.raises(RuntimeError):
        hub.feed_rows("default", [_row(1), _row(2)])
    reloaded = SubscriberStore(str(tmp_path / "s.json"))
    # Old code persisted row 1 (+ its outbox entry) before the crash.
    assert reloaded.board_cursor("default") == 0
    assert reloaded.pending(sub.id) == []
    assert reloaded.poll("default", None, SubscriptionScope())["events"] == []
    # Recovery: re-feeding the whole batch yields exactly one entry per event.
    hub2 = _hub(reloaded)
    hub2.feed_rows("default", [_row(1), _row(2)])
    assert [i["event_id"] for i in reloaded.pending(sub.id)] == ["hbkmcp:default:1",
                                                                 "hbkmcp:default:2"]


def test_f6_cursor_persistence_commits_with_fanout(tmp_path, monkeypatch):
    """The batch cursor and the row/outbox fan-out commit together: a crash
    after fan-out but before cursor persistence leaves the file at the
    pre-batch state, so the replay is idempotent and nothing is lost."""
    store = SubscriberStore(str(tmp_path / "s.json"))
    hub = _hub(store)
    sub = store.upsert(principal=None, delivery="webhook", callback_url="https://a.test/h",
                       secret=generate_secret())
    monkeypatch.setattr(store, "record_batch_cursor",
                        lambda board, cursor: (_ for _ in ()).throw(
                            RuntimeError("crash before cursor persist")))
    with pytest.raises(RuntimeError):
        hub._on_batch("default", [_row(1)], 1)
    reloaded = SubscriberStore(str(tmp_path / "s.json"))
    assert reloaded.board_cursor("default") == 0
    assert reloaded.pending(sub.id) == []
    hub2 = _hub(reloaded)
    hub2._on_batch("default", [_row(1)], 1)
    assert reloaded.board_cursor("default") == 1
    assert [i["event_id"] for i in reloaded.pending(sub.id)] == ["hbkmcp:default:1"]