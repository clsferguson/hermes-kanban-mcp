"""Consolidated dev-baseline regressions (Vera t_6803e80b findings N1–N4).

Each test below was RED on the exact reviewed baseline
``c5eb1f6b67eadea950ba3bbd48ccde3ee4026d46`` and pins the corrected contract
with synthetic local events, mocked services and in-memory/injected state only
(no live system, no provider, no network beyond the injected mocks):

N1 (P1) subscription transaction isolation — a documented subscribe/refresh
  opens a *store-wide* batch, publishes the provisional record in live memory,
  then awaits the HTTPS challenge; concurrent independent writes land in the
  same deferred batch and a rejected challenge rolls them all back. The fix
  stages the grant without touching live state, commits only the intended
  grant + bounded replay after verification, and keeps independent writes.
N2 (P1) source reset detection — the production tail probe treats socket
  silence as authoritative low-water evidence (a quiet feed rebases an
  unchanged board), and the reset decision re-fetches instead of using one
  observation. The fix: probe returns a tail only when batches were observed;
  the reset re-baselines at the single observed tail.
N3 (P1) client generation recovery — after a committed reset a stale cursor
  returns empty with ``truncated=false`` and ``next_cursor`` stuck above the
  dead generation, and successive resets reuse the same marker ``eventId`` so
  a deduplicating consumer discards the second. The fix: ``truncated`` for an
  ahead-of-tail cursor plus the board ``generation`` in every poll (independent
  of the application event filter), and generation-specific marker identity.
N4 (P2) native bounded replay — a replay exceeding outbox capacity queues a
  silent head-truncation while reporting ``truncated=false`` and the tail.
  The fix: bounded capacity-aware replay with an explicit ``replay`` summary
  (queued/remaining/complete/resumeCursor) so a partial replay is never
  claimed complete and the backlog continues from a usable position.
"""

from __future__ import annotations

import asyncio
import base64
import os
from unittest.mock import patch

import pytest
from mcp.shared.exceptions import MCPError

from hermes_kanban_mcp.events.extension import KanbanEventsExtension
from hermes_kanban_mcp.events.filters import SubscriptionScope
from hermes_kanban_mcp.events.hub import EventHub
from hermes_kanban_mcp.events.store import OUTBOX_MAX, SubscriberStore
from hermes_kanban_mcp.events.store import generate_secret

OPS_CRED = "tok123"
NAME = "kanban.task.completed"
URL_A = "https://a.test/hook"
URL_B = "https://b.test/hook"
URL_C = "https://c.test/hook"
DOC_SECRET = "whsec_" + base64.b64encode(b"01234567890123456789012345678901").decode()
DOC_SECRET_2 = "whsec_" + base64.b64encode(b"abcdefgh0123456789012345678901234").decode()
DOC_SEC = DOC_SECRET_2


def _row(row_id, kind="completed", task_id="t_0001"):
    return {"id": row_id, "task_id": task_id, "run_id": None, "kind": kind,
            "payload": None, "created_at": 1_700_000_000 + row_id}


def _hub(store, **kw):
    return EventHub(store, boards=("default",), base_url="http://h.test", token="t", **kw)


def _ext(hub, sender=None, credentials=None):
    return KanbanEventsExtension(hub,
                                 credentials=credentials if credentials is not None
                                 else {"ops": OPS_CRED},
                                 sender=sender)


async def _call(ext, method, **params):
    binding = {m.method: m for m in ext.methods()}
    handler = binding[method]
    return await handler.handler(None, handler.params_type(**params))


def _doc(url=URL_A, secret=DOC_SECRET, **kw):
    return {"name": NAME, "delivery": {"mode": "webhook", "url": url, "secret": secret}, **kw}


class FakeSender:
    """Scripted verification outcome; ``on_verify`` hooks run inside the call."""

    def __init__(self, ok=True, reason="verified", on_verify=None):
        self.ok = ok
        self.reason = reason
        self.on_verify = on_verify

    async def verify_endpoint(self, subscriber):
        if self.on_verify is not None:
            self.on_verify(subscriber)
        return self.ok, self.reason, 200 if self.ok else None


class GatedSender:
    """Verification blocks on ``release`` and then rejects."""

    def __init__(self):
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def verify_endpoint(self, subscriber):
        self.entered.set()
        await self.release.wait()
        return False, "challenge_failed", 400


class _Closed(Exception):
    code = 1006


def _closing_factory():
    """A WS factory whose single recv raises a disconnect (no batches)."""

    def factory(url):
        class WS:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def recv(self):
                raise _Closed()
        return WS()

    return factory


def _stop_on_sleep(tail):
    stop = asyncio.Event()

    async def sleep_hook(delay):
        stop.set()

    tail._sleep = sleep_hook
    return stop


# --- N1: subscription transaction isolation -------------------------------------

@pytest.mark.anyio
async def test_n1_failed_refresh_preserves_independent_writes(tmp_path):
    """A rejected refresh challenge must not undo the independent writes that
    landed during the awaited verification (other grant, owner unsubscribe,
    ingested batch) — in memory, on disk during the challenge, and after
    reopen. The documented revoke ordering holds: a concurrent unsubscribe
    during verification stays revoked."""
    path = str(tmp_path / "s.json")
    store = SubscriberStore(path)
    hub = _hub(store)
    a = store.upsert(principal="credential:ops", delivery="webhook", callback_url=URL_A,
                     secret=generate_secret(), scope=SubscriptionScope(boards=("default",),
                                                        event_types=(NAME,)))
    a_secret = a.secret
    gated = GatedSender()
    gated_ext = _ext(hub, sender=gated)
    ok_ext = _ext(hub, sender=FakeSender())

    async def attempt():
        try:
            await _call(gated_ext, "events/subscribe", credential=OPS_CRED,
                        **_doc(secret=generate_secret()))
            return "accepted"
        except MCPError:
            return "rejected"

    task = asyncio.create_task(attempt())
    await asyncio.wait_for(gated.entered.wait(), timeout=2)
    # Independent writes during the challenge.
    b = await _call(ok_ext, "events/subscribe", credential=OPS_CRED, **_doc(url=URL_B))
    await _call(ok_ext, "events/unsubscribe", credential=OPS_CRED, name=NAME,
                arguments={}, delivery={"mode": "webhook", "url": URL_A})
    hub._on_batch("default", [_row(1)], 1)
    mid = SubscriberStore(path)  # disk state while the challenge is pending
    gated.release.set()
    outcome = await asyncio.wait_for(task, timeout=3)

    assert outcome == "rejected"
    # During the challenge: the independent grant, the revoke and the batch
    # are already durable — nothing is deferred behind the pending await.
    assert mid.get(b["id"]) is not None and mid.get(b["id"]).revoked is False
    assert mid.get(a.id).revoked is True
    assert mid.board_cursor("default") == 1
    # After completion: the rejected refresh changed nothing of its own and
    # undid nothing of the independent writers.
    assert hub.store.get(b["id"]) is not None
    assert hub.store.get(a.id).revoked is True          # documented ordering
    assert hub.store.get(a.id).secret == a_secret       # no provisional secret
    assert hub.store.board_cursor("default") == 1
    # After reopen: identical durable state.
    reread = SubscriberStore(path)
    assert reread.get(b["id"]) is not None
    assert reread.get(a.id).revoked is True
    assert reread.get(a.id).secret == a_secret
    assert reread.board_cursor("default") == 1


@pytest.mark.anyio
async def test_n1_cancelled_refresh_discards_staged_grant(tmp_path):
    """A cancelled verification leaves no staged record and undoes no
    independent write (failure/cancel parity with the rejected path)."""
    path = str(tmp_path / "s.json")
    store = SubscriberStore(path)
    hub = _hub(store)
    gated = GatedSender()
    gated_ext = _ext(hub, sender=gated)
    ok_ext = _ext(hub, sender=FakeSender())

    async def attempt():
        try:
            await _call(gated_ext, "events/subscribe", credential=OPS_CRED,
                        **_doc(url=URL_C, secret=generate_secret()))
            return "accepted"
        except MCPError:
            return "rejected"

    task = asyncio.create_task(attempt())
    await asyncio.wait_for(gated.entered.wait(), timeout=2)
    b = await _call(ok_ext, "events/subscribe", credential=OPS_CRED, **_doc(url=URL_B))
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert hub.store.get(b["id"]) is not None           # independent write intact
    sid_c = store.subscriber_id("credential:ops", "webhook", URL_C,
                                SubscriptionScope(boards=("default",), event_types=(NAME,)))
    assert store.get(sid_c) is None                     # staged grant discarded
    reread = SubscriberStore(path)
    assert reread.get(sid_c) is None
    assert reread.get(b["id"]) is not None


@pytest.mark.anyio
async def test_n1_staged_grant_not_exposed_during_challenge(tmp_path):
    """While the challenge is pending, the provisional record is neither live
    (listings, routing, outbox) nor durable — a rejected/never-returning
    verification cannot expose prospective credentials or grants."""
    path = str(tmp_path / "s.json")
    store = SubscriberStore(path)
    hub = _hub(store)
    gated = GatedSender()
    ext = _ext(hub, sender=gated)

    task = asyncio.create_task(
        _call(ext, "events/subscribe", credential=OPS_CRED, **_doc(secret=DOC_SEC)))
    await asyncio.wait_for(gated.entered.wait(), timeout=2)
    import contextlib
    try:
        sid = store.subscriber_id("credential:ops", "webhook", URL_A,
                                  SubscriptionScope(boards=("default",), event_types=(NAME,)))
        assert store.get(sid) is None                   # not live during the await
        assert all(s.id != sid for s in store.list())   # not in listings
        hub.feed_rows("default", [_row(1)])             # concurrent ingest
        assert store.pending(sid) == []                 # no unverified delivery
        if os.path.exists(path):
            assert DOC_SEC not in open(path).read()    # no durable provisional secret
    finally:
        gated.release.set()
        with contextlib.suppress(MCPError):
            await asyncio.wait_for(task, timeout=3)


@pytest.mark.anyio
async def test_n1_commit_failure_reports_no_success(tmp_path):
    """A commit-batch failure (including the replay's) propagates before the
    RPC can report success, and the grant does not land without its replay:
    the commit is all-or-nothing, not half-landed."""
    path = str(tmp_path / "s.json")
    store = SubscriberStore(path)
    hub = _hub(store)
    hub._on_batch("default", [_row(1)], 1)
    ext = _ext(hub, sender=FakeSender())

    real_enqueue = store.enqueue

    def flaky_enqueue(sid, envelope):
        real_enqueue(sid, envelope)
        raise RuntimeError("simulated commit-phase failure")

    store.enqueue = flaky_enqueue
    with pytest.raises(RuntimeError):
        await _call(ext, "events/subscribe", credential=OPS_CRED, cursor="default:0",
                    **_doc())
    store.enqueue = real_enqueue
    # The failed commit rolled the whole transaction back: no record, no
    # replay, and the retry lands atomically.
    sid = store.subscriber_id("credential:ops", "webhook", URL_A,
                              SubscriptionScope(boards=("default",), event_types=(NAME,)))
    assert store.get(sid) is None
    result = await _call(_ext(hub, sender=FakeSender()), "events/subscribe",
                         credential=OPS_CRED, cursor="default:0", **_doc())
    assert [i["event_id"] for i in store.pending(result["id"])] == ["hbkmcp:default:1"]


@pytest.mark.anyio
async def test_n1_unsubscribe_during_new_record_verification_marks_staged_revoked(tmp_path):
    """F1 regression: an unsubscribe landing during a NEW (never-committed)
    subscription's verification must mark the staged copy revoked so the
    committed record stays revoked and no event delivers after the
    acknowledged stop. The documented revoke ordering (design §12) applies
    to new records as well as existing ones."""
    path = str(tmp_path / "s.json")
    store = SubscriberStore(path)
    hub = _hub(store)

    class AcceptingGatedSender:
        """Blocks on release, then accepts verification."""
        def __init__(self):
            self.entered = asyncio.Event()
            self.release = asyncio.Event()
        async def verify_endpoint(self, subscriber):
            self.entered.set()
            await self.release.wait()
            return True, "verified", 200

    gated = AcceptingGatedSender()
    gated_ext = _ext(hub, sender=gated)
    ok_ext = _ext(hub, sender=FakeSender())

    async def attempt():
        return await _call(gated_ext, "events/subscribe", credential=OPS_CRED,
                           **_doc(secret=DOC_SECRET_2))

    task = asyncio.create_task(attempt())
    await asyncio.wait_for(gated.entered.wait(), timeout=2)

    # Owner unsubscribe during verification — must mark the staged copy revoked.
    uns = await _call(ok_ext, "events/unsubscribe", credential=OPS_CRED, name=NAME,
                      arguments={}, delivery={"mode": "webhook", "url": URL_A})
    assert uns == {}  # acknowledged (idempotent)

    gated.release.set()
    await asyncio.wait_for(task, timeout=3)

    # After commit: the record must be revoked.
    sid = store.subscriber_id("credential:ops", "webhook", URL_A,
                              SubscriptionScope(boards=("default",), event_types=(NAME,)))
    rec = store.get(sid)
    assert rec is not None
    assert rec.revoked is True  # documented ordering holds for new records

    # No event delivers after the acknowledged stop.
    hub._on_batch("default", [_row(2)], 2)
    assert len(store.pending(sid)) == 0  # revoked → no delivery


@pytest.mark.anyio
async def test_n1_foreign_principal_unsubscribe_during_new_record_verification(tmp_path):
    """Q-A1/P1c regression: a foreign principal trying to unsubscribe a NEW
    (never-committed) subscription during verification should get FORBIDDEN
    (not a silent no-op {}), because the staged record belongs to another
    principal. The foreign principal's own sid is not in _provisional."""
    path = str(tmp_path / "s.json")
    store = SubscriberStore(path)
    hub = _hub(store)

    class AcceptingGatedSender:
        """Blocks on release, then accepts verification."""
        def __init__(self):
            self.entered = asyncio.Event()
            self.release = asyncio.Event()
        async def verify_endpoint(self, subscriber):
            self.entered.set()
            await self.release.wait()
            return True, "verified", 200

    gated = AcceptingGatedSender()
    gated_ext = _ext(hub, sender=gated, credentials={"ops": OPS_CRED, "other": "tok999"})
    ok_ext = _ext(hub, sender=FakeSender(), credentials={"ops": OPS_CRED, "other": "tok999"})

    async def attempt():
        return await _call(gated_ext, "events/subscribe", credential=OPS_CRED,
                           **_doc(url=URL_B, secret=DOC_SECRET_2))

    task = asyncio.create_task(attempt())
    await asyncio.wait_for(gated.entered.wait(), timeout=2)

    # Foreign principal ("other") tries to unsubscribe — should get FORBIDDEN
    # because the staged record belongs to "ops", not "other".
    with pytest.raises(MCPError) as exc_info:
        await _call(ok_ext, "events/unsubscribe", credential="tok999", name=NAME,
                    arguments={}, delivery={"mode": "webhook", "url": URL_B})
    assert exc_info.value.error.code == -32024  # FORBIDDEN_ERROR

    gated.release.set()
    await asyncio.wait_for(task, timeout=3)

    # After commit: the record should be ACTIVE (not revoked by the foreign principal).
    sid = store.subscriber_id("credential:ops", "webhook", URL_B,
                              SubscriptionScope(boards=("default",), event_types=(NAME,)))
    rec = store.get(sid)
    assert rec is not None
    assert rec.revoked is False  # foreign principal's FORBIDDEN didn't revoke


# --- N2: source reset detection ---------------------------------------------------

@pytest.mark.anyio
async def test_n2_partial_feed_does_not_rebase_unchanged_board(tmp_path):
    """A delayed partial replay cannot override the authoritative board tail."""
    import httpx
    from hermes_kanban_mcp.client import HermesClient
    from hermes_kanban_mcp.server import _make_latest_event_fetcher

    async def snapshot(request):
        assert request.url.path.endswith("/board")
        assert request.url.params["board"] == "default"
        return httpx.Response(200, json={"latest_event_id": 250})

    client = HermesClient("http://fixture.invalid", transport=httpx.MockTransport(snapshot))
    try:
        fetch = _make_latest_event_fetcher(client)
        store = SubscriberStore(str(tmp_path / "s.json"))
        hub = _hub(store, latest_event_fetcher=fetch)
        hub._on_batch("default", [_row(250)], 250)
        tail = hub._tail_for("default")
        tail._ws_factory = _closing_factory()
        stop = _stop_on_sleep(tail)
        await asyncio.wait_for(tail.run(stop), timeout=3)
        assert store.board_generation("default") == 1
        assert store.board_cursor("default") == 250
    finally:
        await client.aclose()


@pytest.mark.anyio
async def test_n2_idle_established_tail_probes_for_reset(tmp_path):
    """The real stream has no empty batches: idle must trigger a snapshot."""
    store = SubscriberStore(str(tmp_path / "s.json"))
    values = iter([250, 0])
    hub = _hub(store, latest_event_fetcher=lambda _board: next(values))
    hub._on_batch("default", [_row(250)], 250)
    tail = hub._tail_for("default")
    tail.reset_probe_interval = 0.01

    class Quiet:
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            return False
        async def recv(self):
            await asyncio.sleep(60)

    tail._ws_factory = lambda _url: Quiet()
    await asyncio.wait_for(tail.run(asyncio.Event()), timeout=3)
    assert store.board_generation("default") == 2
    assert store.board_cursor("default") == 0


@pytest.mark.anyio
async def test_n2_reset_uses_single_observation(tmp_path):
    """One accepted reset observation per committed operation: the tail's
    pre-connect fetch result is the re-baseline evidence — the hub must not
    discard it and re-fetch (which could disagree or return unknown)."""
    path = str(tmp_path / "s.json")
    store = SubscriberStore(path)
    values = iter([5, None])
    calls: list = []

    async def fetch(board):
        calls.append(board)
        return next(values)

    hub = _hub(store, latest_event_fetcher=fetch)
    hub._on_batch("default", [_row(100)], 100)
    tail = hub._tail_for("default")                     # since = 100 > observed 5

    tail._ws_factory = _closing_factory()
    stop = _stop_on_sleep(tail)
    await asyncio.wait_for(tail.run(stop), timeout=3)
    assert len(calls) == 1                              # single observation
    assert store.board_generation("default") == 2       # committed at the observed tail
    assert store.board_cursor("default") == 5


@pytest.mark.anyio
async def test_n2_reset_to_zero_resumes_with_known_zero(tmp_path):
    """A committed reset to zero is a KNOWN zero: the restarted tail resumes
    with ``since=0`` (replay every restarted id), never tail-only ``None``."""
    path = str(tmp_path / "s.json")
    store = SubscriberStore(path)
    hub = _hub(store, latest_event_fetcher=lambda _board: 0)
    hub._on_batch("default", [_row(i) for i in range(1, 12)], 11)

    tail = hub._tail_for("default")
    tail._ws_factory = _closing_factory()
    stop = _stop_on_sleep(tail)
    await asyncio.wait_for(tail.run(stop), timeout=3)
    assert store.board_generation("default") == 2
    assert store.board_cursor("default") == 0
    assert store.resume_cursor("default") == 0          # known zero, not unseen
    assert hub._tail_for("default").since == 0          # restart replays id > 0


# --- N3: client generation recovery ------------------------------------------------

@pytest.mark.anyio
async def test_n3_stale_cursor_after_reset_explicit_gap(tmp_path):
    """A stale scoped cursor past a committed reset produces a usable explicit
    gap signal in every poll — independent of the application event filter —
    plus the board generation for reconciliation."""
    path = str(tmp_path / "s.json")
    store = SubscriberStore(path)
    hub = _hub(store, latest_event_fetcher=lambda _board: 5)
    hub._on_batch("default", [_row(i) for i in range(1, 12)], 11)
    hub.emit_resync("default", 11, rebase_to=5)
    hub._on_batch("default", [_row(1), _row(2)], 2)

    res = store.poll("default", 11, SubscriptionScope(), limit=50)
    assert res["truncated"] is True                     # baseline: False, stuck
    assert res["generation"] == 2
    task_scoped = store.poll("default", 11,
                             SubscriptionScope(boards=("default",), task_id="t_0001"),
                             limit=50)
    assert task_scoped["truncated"] is True             # scope-independent signal
    assert task_scoped["generation"] == 2


@pytest.mark.anyio
async def test_n3_successive_reset_markers_distinct_ids(tmp_path):
    """Two genuine generations resetting from the same row id get distinct
    stable marker eventIds, so a deduplicating consumer sees the second reset
    after acknowledging the first."""
    path = str(tmp_path / "s.json")
    store = SubscriberStore(path)
    hub = _hub(store, latest_event_fetcher=lambda _board: 0)
    hub._on_batch("default", [_row(i) for i in range(1, 101)], 100)
    sub = store.upsert(principal=None, delivery="webhook", callback_url=URL_A,
                       secret=generate_secret())
    first = hub.emit_resync("default", 100, rebase_to=0)
    hub._on_batch("default", [_row(1), _row(2)], 2)     # generation-2 rows
    second = hub.emit_resync("default", 100, rebase_to=0)
    assert first["eventId"] != second["eventId"]        # baseline: identical

    store.mark_delivered(sub.id, first["eventId"], 200)  # consumer acks the first
    pending = {i["event_id"] for i in store.pending(sub.id)}
    assert second["eventId"] in pending                 # baseline: deduped away


@pytest.mark.anyio
async def test_n3_ahead_of_tail_cursor_is_explicit_gap(tmp_path):
    """A cursor above the current tail (dead generation) is flagged truncated
    even when the retained window holds only the resync marker."""
    path = str(tmp_path / "s.json")
    store = SubscriberStore(path)
    hub = _hub(store, latest_event_fetcher=lambda _board: 0)
    hub._on_batch("default", [_row(i) for i in range(1, 11)], 10)
    hub.emit_resync("default", 10, rebase_to=0)         # reset to an empty board
    res = store.poll("default", 10, SubscriptionScope(), limit=50)
    assert res["truncated"] is True
    assert res["generation"] == 2
    assert res["next_cursor"] == 0
    # A control notice does not create a fake retained row or move the cursor.
    res0 = store.poll("default", 0, SubscriptionScope(), limit=50)
    assert [e["name"] for e in res0["events"]] == ["kanban.board.resynced"]
    assert res0["truncated"] is False
    assert res0["next_cursor"] == 0
    hub.feed_rows("default", [_row(1)])
    following = store.poll("default", res0["next_cursor"], SubscriptionScope(),
                           limit=1, generation=res0["generation"])
    assert [e["data"]["cursor"] for e in following["events"]] == [1]
    assert following["next_cursor"] == 1

    # Existing stores may contain old resync envelopes carrying dead row ids.
    # Their control type, rather than their numeric value, controls paging.
    marker = store._boards["default"]["events"][0]
    marker["data"]["cursor"] = 250
    old_shape = store.poll("default", 0, SubscriptionScope(), limit=1)
    assert old_shape["next_cursor"] == 1
    assert store.oldest_cursor("default") == 1


# --- N4: native bounded replay -------------------------------------------------------

@pytest.mark.anyio
async def test_n4_replay_over_capacity_explicit_partial(tmp_path):
    """A replay exceeding outbox capacity is explicitly partial with a usable
    continuation: never silently head-truncated behind ``truncated=false``."""
    path = str(tmp_path / "s.json")
    store = SubscriberStore(path)
    hub = _hub(store)
    hub._on_batch("default", [_row(i) for i in range(1, 211)], 210)
    ext = _ext(hub, sender=FakeSender())
    result = await _call(ext, "events/subscribe", credential=OPS_CRED,
                         cursor="default:1", **_doc())
    assert result["truncated"] is False                 # position within window
    queued = [i["envelope"]["data"]["cursor"] for i in store.pending(result["id"])]
    assert len(queued) == OUTBOX_MAX
    replay = result.get("replay")
    assert replay is not None                           # baseline: absent
    assert replay["complete"] is False
    assert replay["remaining"] == 209 - OUTBOX_MAX
    assert replay["resumeCursor"] == f"default:{queued[-1]}"
    # Bounded continuation: re-subscribing from the resume position replays
    # the deferred backlog to completion.
    result2 = await _call(_ext(hub, sender=FakeSender()), "events/subscribe",
                          credential=OPS_CRED, cursor=replay["resumeCursor"],
                          **_doc(url=URL_B))
    assert result2["replay"]["complete"] is True
    assert result2["replay"]["remaining"] == 0
    assert len(store.pending(result2["id"])) == 209 - OUTBOX_MAX
    # Restart durability: the queued replay survives a reopen.
    reread = SubscriberStore(path)
    assert len(reread.pending(result["id"])) == OUTBOX_MAX


@pytest.mark.anyio
async def test_n4_replay_prefilled_outbox_capacity(tmp_path):
    """Existing pending rows, retry state and acknowledged deliveries reduce
    the replay capacity — the summary accounts for them exactly."""
    path = str(tmp_path / "s.json")
    store = SubscriberStore(path)
    hub = _hub(store)
    hub._on_batch("default", [_row(i) for i in range(1, 211)], 210)
    scope = SubscriptionScope(boards=("default",), event_types=(NAME,))
    record = store.upsert(principal="credential:ops", delivery="webhook",
                          callback_url=URL_A, secret=generate_secret(), scope=scope)
    for i in range(150):                                # pre-filled, dedup-distinct
        store.enqueue(record.id, {"eventId": f"pre:{i}", "name": NAME, "timestamp": "t",
                                  "data": {"board": "default", "cursor": -1 - i},
                                  "cursor": f"default:{-1 - i}"})
    result = await _call(_ext(hub, sender=FakeSender()), "events/subscribe",
                         credential=OPS_CRED, cursor="default:1", **_doc())
    capacity = OUTBOX_MAX - 150
    replay = result["replay"]
    assert replay["complete"] is False
    assert replay["remaining"] == 209 - capacity
    new_queue = [i for i in store.pending(record.id) if not i["event_id"].startswith("pre:")]
    assert len(new_queue) == capacity
    assert [i["envelope"]["data"]["cursor"] for i in new_queue] == list(range(2, 2 + capacity))


@pytest.mark.anyio
async def test_n4_replay_within_capacity_complete(tmp_path):
    """199 and 200 matches (the boundary) replay completely and are honestly
    reported complete."""
    for n, matches in ((200, 199), (201, 200)):
        path = str(tmp_path / f"s{n}.json")
        store = SubscriberStore(path)
        hub = _hub(store)
        hub._on_batch("default", [_row(i) for i in range(1, n + 1)], n)
        result = await _call(_ext(hub, sender=FakeSender()), "events/subscribe",
                             credential=OPS_CRED, cursor="default:1", **_doc())
        replay = result["replay"]
        assert replay["complete"] is True, n
        assert replay["remaining"] == 0, n
        assert len(store.pending(result["id"])) == matches, n

@pytest.mark.anyio
async def test_n4_full_queue_of_known_matches_is_complete(tmp_path):
    store = SubscriberStore(str(tmp_path / "s.json"))
    hub = _hub(store)
    hub._on_batch("default", [_row(i) for i in range(1, OUTBOX_MAX + 2)], OUTBOX_MAX + 1)
    ext = _ext(hub, sender=FakeSender())
    initial = await _call(ext, "events/subscribe", credential=OPS_CRED,
                          cursor="default:1", **_doc())
    assert initial["replay"]["complete"] is True
    assert len(store.pending(initial["id"])) == OUTBOX_MAX
    retry = await _call(ext, "events/subscribe", credential=OPS_CRED,
                        cursor="default:1", **_doc())
    assert retry["replay"] == {"queued": 0, "remaining": 0, "complete": True,
                               "resumeCursor": f"default:{OUTBOX_MAX + 1}"}
    assert len(store.pending(initial["id"])) == OUTBOX_MAX

@pytest.mark.anyio
async def test_n1_same_subscription_attempt_conflict_is_explicit(tmp_path):
    store = SubscriberStore(str(tmp_path / "s.json"))
    hub = _hub(store)

    class Gated:
        def __init__(self):
            self.entered = asyncio.Event()
            self.release = asyncio.Event()
        async def verify_endpoint(self, candidate):
            self.entered.set()
            await self.release.wait()
            return True, "verified", 200

    gated = Gated()
    ext = _ext(hub, sender=gated)
    first = asyncio.create_task(_call(ext, "events/subscribe", credential=OPS_CRED, **_doc()))
    await asyncio.wait_for(gated.entered.wait(), timeout=2)
    try:
        with pytest.raises(MCPError) as exc:
            await _call(_ext(hub, sender=FakeSender()), "events/subscribe",
                        credential=OPS_CRED, **_doc())
        assert exc.value.error.code == -32025
        assert store.list() == []
    finally:
        gated.release.set()
        result = await asyncio.wait_for(first, timeout=2)
    assert store.get(result["id"]) is not None
    # Once the reservation is released, normal sequential refresh works.
    retry = await _call(_ext(hub, sender=FakeSender()), "events/subscribe",
                        credential=OPS_CRED, **_doc())
    assert retry["id"] == result["id"]


@pytest.mark.anyio
@pytest.mark.parametrize("retained_max", [0, 2])
async def test_retention_regression_is_ambiguous_not_a_reset(tmp_path, retained_max):
    import httpx
    from hermes_kanban_mcp.client import HermesClient
    from hermes_kanban_mcp.server import _make_latest_event_fetcher
    client = HermesClient("http://fixture.invalid", transport=httpx.MockTransport(
        lambda request: httpx.Response(200, json={"latest_event_id": retained_max})))
    try:
        store = SubscriberStore(str(tmp_path / "s.json"))
        hub = _hub(store, latest_event_fetcher=_make_latest_event_fetcher(client))
        hub._on_batch("default", [_row(250)], 250)
        tail = hub._tail_for("default")
        tail._ws_factory = _closing_factory()
        await asyncio.wait_for(tail.run(_stop_on_sleep(tail)), timeout=3)
        assert store.board_generation("default") == 1
        assert store.board_cursor("default") == 250
        assert hub.reset_probe_status("default") == "reconciliation_required"
        hub._on_batch("default", [_row(251)], 251)
        assert store.board_cursor("default") == 251
        assert store.board_generation("default") == 1
    finally:
        await client.aclose()


@pytest.mark.anyio
async def test_retry_exhausted_retained_event_not_complete(tmp_path):
    store = SubscriberStore(str(tmp_path / "s.json"))
    hub = _hub(store)
    hub._on_batch("default", [_row(250), _row(251), _row(252)], 252)
    ext = _ext(hub, sender=FakeSender())
    initial = await _call(ext, "events/subscribe", credential=OPS_CRED,
                          cursor="default:250", **_doc())
    store.drop(initial["id"], store.pending(initial["id"])[0]["event_id"], 503)
    retry = await _call(ext, "events/subscribe", credential=OPS_CRED,
                        cursor="default:250", **_doc())
    assert retry["truncated"] is False
    assert retry["replay"] == {"queued": 0, "remaining": 1, "complete": False,
                               "resumeCursor": "default:250", "unrecoverable": 1,
                               "terminalSlots": 1, "reconciliationRequired": True}


@pytest.mark.anyio
async def test_native_continuation_terminal_full_queue_reconciliation(tmp_path):
    """Real bounded drain, returned continuation, persisted stall, and owner recovery."""
    class ScriptedSender(FakeSender):
        max_attempts = 1
        failing = True

        async def deliver(self, subscriber, envelope):
            return ("retry", 503) if self.failing else ("delivered", 200)

    path = str(tmp_path / "terminal.json")
    sender = ScriptedSender()
    store = SubscriberStore(path)
    hub = _hub(store, sender=sender)
    end = 250 + OUTBOX_MAX + 1
    hub._on_batch("default", [_row(i) for i in range(250, end + 1)], end)
    ext = _ext(hub, sender=sender)
    first = await _call(ext, "events/subscribe", credential=OPS_CRED,
                        cursor="default:250", **_doc())
    sid = first["id"]
    checkpoint = first["replay"]["resumeCursor"]
    assert checkpoint == f"default:{end-1}"
    assert first["cursor"] == f"default:{end}"
    # Before exhaustion the same continuation is drainable, not terminal.
    waiting = await _call(ext, "events/subscribe", credential=OPS_CRED,
                          cursor=checkpoint, **_doc())
    assert waiting["replay"] == {
        "queued": 0, "remaining": 1, "complete": False, "resumeCursor": checkpoint}
    await hub.drain()
    assert store.outbox_pending_count(sid) == 0
    # Verify durable loss accounting without new source traffic.
    store = SubscriberStore(path)
    hub = _hub(store, sender=sender)
    ext = _ext(hub, sender=sender)
    for _ in range(2):
        stalled = await _call(ext, "events/subscribe", credential=OPS_CRED,
                              cursor=checkpoint, **_doc())
        assert stalled["truncated"] is False
        assert stalled["replay"] == {
            "queued": 0, "remaining": 1, "complete": False,
            "resumeCursor": checkpoint, "terminalSlots": OUTBOX_MAX,
            "reconciliationRequired": True, "terminalCapacityBlocked": True}
    # Even a tail cursor cannot hide the earlier retained terminal loss.
    tail = await _call(ext, "events/subscribe", credential=OPS_CRED,
                       cursor=f"default:{end}", **_doc())
    assert tail["replay"]["complete"] is True
    assert tail["replay"]["reconciliationRequired"] is True
    # After canonical-state reconciliation and receiver repair, the owning
    # principal can explicitly revoke and replay from the last confirmed
    # position. No automatic eviction or retry-budget reset occurs.
    await _call(ext, "events/unsubscribe", credential=OPS_CRED, name=NAME,
                arguments={}, delivery={"mode": "webhook", "url": URL_A})
    sender.failing = False
    recovered = await _call(ext, "events/subscribe", credential=OPS_CRED,
                            cursor="default:250", **_doc())
    assert recovered["id"] == sid
    assert recovered["replay"]["queued"] == OUTBOX_MAX
    assert "reconciliationRequired" not in recovered["replay"]
    await hub.drain()
    final = await _call(ext, "events/subscribe", credential=OPS_CRED,
                        cursor=recovered["replay"]["resumeCursor"], **_doc())
    assert final["replay"]["queued"] == 1
    assert final["replay"]["complete"] is True
    await hub.drain()
    assert store.outbox_pending_count(sid) == 0
