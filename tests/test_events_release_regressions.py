"""Release-correction regressions for the portable callback review (card t_b5e49672).

Two release-critical cursor paths demonstrated by independent review:

1. ``end_batch(False)`` left the failed batch's advanced in-memory state
   (board cursor, partial outbox fan-out, audit rows) live, so any later
   unrelated ``save()`` persisted it: the disk said cursor 10 while the next
   save wrote cursor 11 with an empty outbox. This is the same-process
   variant of the F6 crash atomicity — the F6 reload test cannot see it
   because no save happens there.
2. Board-reset re-baselining kept ``max()`` cursor semantics: a reset from
   11 to 1 retained cursor 11, the hub emitted the resync notice with the
   previous cursor and restarted the tail from the stale cursor, so every
   new low-id event was skipped until ids exceeded the stale cursor.

Plus the replay-dedup contract after delivered-outbox removal (ChatGPT audit
2026-12-27, defect 2): an ALREADY-ACKNOWLEDGED replay is deduped (the ack is
recorded in a bounded per-subscriber delivered set), while unacknowledged
(ambiguous) sends stay queued — at-least-once is preserved.

Synthetic events only: scripted fake WS connections and tmp_path stores —
no live callbacks, no production state.
"""

from __future__ import annotations

import asyncio
import json
import urllib.parse

import pytest

from hermes_kanban_mcp.events.envelope import make_envelope
from hermes_kanban_mcp.events.filters import SubscriptionScope
from hermes_kanban_mcp.events.hub import EventHub
from hermes_kanban_mcp.events.store import SubscriberStore, generate_secret


def _row(row_id, kind="completed", task_id="t_0001"):
    return {"id": row_id, "task_id": task_id, "run_id": None, "kind": kind,
            "payload": None, "created_at": 1_700_000_000 + row_id}


def _env(row_id=1, kind="completed", task_id="t_0001"):
    return make_envelope("default", _row(row_id, kind, task_id))


def _hub(store, **kw):
    return EventHub(store, boards=("default",), base_url="http://h.test", token="t", **kw)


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


# --- 1. a failed batch must not leak into a later unrelated save -------------

def test_failed_batch_does_not_persist_advanced_cursor(tmp_path, monkeypatch):
    """Disk at cursor 10; a batch whose fan-out fails mid-way ends with
    ``end_batch(False)``. An unrelated ``save()`` must persist the PRE-batch
    state (cursor 10, empty outbox), not the leaked cursor 11."""
    path = str(tmp_path / "s.json")
    store = SubscriberStore(path)
    store.record_batch_cursor("default", 10)          # committed baseline
    hub = _hub(store)                                 # no webhook subscribers
    real_route = hub._route

    def flaky_route(envelope):
        real_route(envelope)
        if envelope["data"]["cursor"] == 11:
            raise RuntimeError("simulated failure mid-batch")

    monkeypatch.setattr(hub, "_route", flaky_route)
    with pytest.raises(RuntimeError):
        hub._on_batch("default", [_row(11)], 11)
    store.upsert(principal=None, delivery="poll")     # unrelated save
    reloaded = SubscriberStore(path)
    assert reloaded.board_cursor("default") == 10     # old code: 11
    assert reloaded.poll("default", None, SubscriptionScope())["events"] == []


def test_failed_batch_rolls_back_partial_fanout(tmp_path, monkeypatch):
    """Same defect with a webhook subscriber: the failed batch's outbox entry
    must not survive into the next unrelated save (all-or-nothing fan-out)."""
    path = str(tmp_path / "s.json")
    store = SubscriberStore(path)
    store.record_batch_cursor("default", 10)
    hub = _hub(store)
    sub = store.upsert(principal=None, delivery="webhook",
                       callback_url="https://a.test/h", secret=generate_secret())
    real_route = hub._route

    def flaky_route(envelope):
        real_route(envelope)
        raise RuntimeError("simulated failure mid-batch")

    monkeypatch.setattr(hub, "_route", flaky_route)
    with pytest.raises(RuntimeError):
        hub.feed_rows("default", [_row(11)])
    store.upsert(principal=None, delivery="poll")     # unrelated save
    reloaded = SubscriberStore(path)
    assert reloaded.board_cursor("default") == 10     # old code: 11
    assert reloaded.pending(sub.id) == []             # old code: [hbkmcp:default:11]


def test_failed_batch_recovers_by_replay(tmp_path, monkeypatch):
    """After the rolled-back failed batch, re-feeding the whole batch lands
    exactly once: recovery is idempotent with no double delivery."""
    path = str(tmp_path / "s.json")
    store = SubscriberStore(path)
    store.record_batch_cursor("default", 10)
    hub = _hub(store)
    sub = store.upsert(principal=None, delivery="webhook",
                       callback_url="https://a.test/h", secret=generate_secret())
    real_route = hub._route

    def flaky_route(envelope):
        real_route(envelope)
        raise RuntimeError("simulated failure mid-batch")

    monkeypatch.setattr(hub, "_route", flaky_route)
    with pytest.raises(RuntimeError):
        hub.feed_rows("default", [_row(11)])
    monkeypatch.setattr(hub, "_route", real_route)
    store.upsert(principal=None, delivery="poll")     # persists pre-batch state
    hub.feed_rows("default", [_row(11)])              # recovery replay
    reloaded = SubscriberStore(path)
    assert reloaded.board_cursor("default") == 11
    assert [i["event_id"] for i in reloaded.pending(sub.id)] == ["hbkmcp:default:11"]


# --- 2. board reset must re-baseline at the new tail --------------------------

def _upstream_factory(new_rows, seen_urls):
    """Dashboard ``/events`` semantics: an explicit ``since`` replays
    ``id > since`` ascending; the factory records every connect URL."""
    def factory(url):
        seen_urls.append(url)
        query = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        since = int(query["since"][0]) if query.get("since") else None
        rows = [r for r in new_rows if since is None or r["id"] > since]
        cursor = rows[-1]["id"] if rows else 0
        return SeqWS([{"events": rows, "cursor": cursor}])
    return factory


@pytest.mark.anyio
async def test_board_reset_rebaselines_tail_and_delivers_new_low_ids(tmp_path):
    """Old generation filled the log to cursor 11; the board reset and five
    new rows exist. Reset detection (persisted since 11 > new tail 3, via the
    board-specific tail query) must re-baseline the persisted cursor at the
    new tail and bump the board generation, so the restarted tail resumes
    there and the new low-id events 4 and 5 are delivered under collision-free
    generation-2 identities."""
    path = str(tmp_path / "s.json")
    store = SubscriberStore(path)
    for row_id in range(1, 12):
        store.record_board_event("default", _env(row_id=row_id))
    hub = _hub(store, latest_event_fetcher=lambda _board: 3)
    sub = store.upsert(principal=None, delivery="webhook",
                       callback_url="https://a.test/h", secret=generate_secret())

    new_rows = [_row(1), _row(2), _row(3), _row(4), _row(5)]
    urls: list[str] = []
    tail = hub._tail_for("default")                   # since = 11 (persisted)
    tail._ws_factory = _upstream_factory(new_rows, urls)

    stop = asyncio.Event()

    async def sleep_hook(delay):
        stop.set()

    tail._sleep = sleep_hook
    # Connection 1: the pre-connect tail query reports the new tail (3) below
    # the persisted cursor (11) -> reset detected -> one resync notice, the
    # generation bumped, the old generation archived -> the tail returns.
    await asyncio.wait_for(tail.run(stop), timeout=3)
    # The hub restarts the tail at the (re-baselined) persisted cursor.
    tail.since = store.board_cursor("default") or None
    assert store.board_cursor("default") == 3         # old code: 11 (stale)
    assert store.board_generation("default") == 2     # new generation: collision-free ids
    assert len(store._boards["default"]["history"]) == 11  # old generation archived, not dropped
    # Connection 2 resumes at the new baseline: new low-id events flow.
    await asyncio.wait_for(tail.run(stop), timeout=3)
    reloaded = SubscriberStore(path)
    assert reloaded.board_cursor("default") == 5      # old code: 11
    # The resync notice plus both new low-id events reach the subscriber.
    assert sorted(i["event_id"] for i in reloaded.pending(sub.id)) == [
        "hbkmcp:default:g2:4", "hbkmcp:default:g2:5", "hbkmcp:default:g2:resync:11"]
    assert urllib.parse.parse_qs(urllib.parse.urlparse(urls[-1]).query).get("since") == ["3"]


# --- 3. replay dedup of already-acknowledged events (audit defect 2) ------------

def test_replay_after_delivered_removal_dedups_acknowledged(tmp_path):
    """ChatGPT audit 2026-12-27 (defect 2): ``mark_delivered`` removes the
    delivered entry, so re-feeding a delivered row used to re-enqueue it
    (pending=1 despite the same eventId already retained). The ack is now
    recorded in a bounded per-subscriber delivered set: the acknowledged
    replay is deduped, while the unacknowledged row stays queued —
    at-least-once on ambiguous sends is preserved."""
    path = str(tmp_path / "s.json")
    store = SubscriberStore(path)
    hub = _hub(store)
    sub = store.upsert(principal=None, delivery="webhook",
                       callback_url="https://a.test/h", secret=generate_secret())
    hub.feed_rows("default", [_row(1), _row(2)])
    store.mark_delivered(sub.id, "hbkmcp:default:1", 200)
    hub.feed_rows("default", [_row(1), _row(2)])      # replay after ack removal
    pending = [i["event_id"] for i in store.pending(sub.id)]
    assert pending == ["hbkmcp:default:2"]            # row 1 deduped (acknowledged)
    assert len(store._boards["default"]["events"]) == 2  # board log still deduped



@pytest.mark.anyio
async def test_delivery_outcome_batched_commit_and_rollback(tmp_path, monkeypatch):
    """One durable receipt/health/audit commit; failed commit preserves retry."""
    path = str(tmp_path / "s.json")
    store = SubscriberStore(path)
    sub = store.upsert(principal="fixture", delivery="webhook",
                       callback_url="https://receiver.example/hook",
                       secret=generate_secret(),
                       scope=SubscriptionScope(boards=("default",),
                                               event_types=("kanban.task.completed",)))
    sent = []
    class Sender:
        async def deliver(self, subscriber, envelope):
            sent.append(envelope["eventId"])
            return "delivered", 200

    hub = _hub(store, sender=Sender())
    hub._on_batch("default", [_row(1)], 1)
    real_save = store.save
    durable_writes = []
    should_fail = True

    def fail_once():
        if store._batch_depth == 0:
            durable_writes.append(1)
            if should_fail:
                raise OSError("fixture disk write failed")
        return real_save()

    monkeypatch.setattr(store, "save", fail_once)
    with pytest.raises(OSError, match="fixture disk write failed"):
        await hub.drain()
    assert len(durable_writes) == 1
    assert len(sent) == 1
    for persisted in (store, SubscriberStore(path)):
        assert persisted.outbox_pending_count(sub.id) == 1
        assert persisted.get(sub.id).last_cursor is None
        assert persisted.subscription_diagnostics(sub.id)["retained_audit"]["delivered"] == 0
    # The receiver may have accepted the first attempt. The same event ID is
    # retried after rollback, not silently lost or acknowledged.
    should_fail = False
    await hub.drain()
    assert len(durable_writes) == 2 and sent[0] == sent[1]
    reopened = SubscriberStore(path)
    assert reopened.outbox_pending_count(sub.id) == 0
    assert reopened.get(sub.id).last_cursor == 1
    assert reopened.subscription_diagnostics(sub.id)["retained_audit"]["delivered"] == 1
