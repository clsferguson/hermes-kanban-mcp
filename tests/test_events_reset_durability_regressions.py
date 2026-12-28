"""Durability / reset / replay regressions for the ChatGPT P30 audit (card t_736c9be8).

The three reproduced defects plus the production wiring gap, each pinned by a
test that was RED on the exact base source 8f67c73:

1. Final-save fault: a ``save()`` raising at the outer ``end_batch(commit=True)``
   used to leave the in-memory store ahead of the file (memory 11 / disk 10).
   The commit now fails closed: the pre-batch snapshot is restored and the
   exception propagates, so an unrelated later save and a restart both see the
   pre-batch state, and the replay lands exactly once.
2. Acknowledged-replay dedup: re-feeding a delivered row used to re-enqueue it
   (pending=1 despite the same eventId retained). Acks are now recorded in a
   bounded per-subscriber delivered set; ambiguous (unacknowledged) sends stay
   at-least-once, including across a crash/restart.
3. Board reset: a durable per-board generation makes recreated-board row ids
   collision-free; the dead generation is archived (never dropped or relabeled);
   reset + resync re-baseline atomically; poll returns the new generation with
   no stale-history ambiguity.

Plus: empty/new board, multiple boards, legacy-store migration, and the
production fetcher wiring (``server.main`` passes a board-specific
``latest_event_fetcher``) exercised over the real websockets protocol.
"""

from __future__ import annotations

import asyncio
import inspect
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


def _hub(store, **kw):
    return EventHub(store, boards=("default",), base_url="http://h.test", token="t", **kw)


# --- 1. final-save fault: fail closed, memory == disk ---------------------------

def test_final_save_fault_restores_pre_batch_state(tmp_path):
    """Audit defect 1: the final store.save() raises at the outer
    end_batch(commit=True) — memory 11/disk 10, expected both 10. Restore or
    fail closed on the commit exception; a subsequent unrelated save and a
    restart must both see the pre-batch state."""
    path = str(tmp_path / "s.json")
    store = SubscriberStore(path)
    store.record_batch_cursor("default", 10)
    hub = _hub(store)
    sub = store.upsert(principal=None, delivery="webhook",
                       callback_url="https://a.test/h", secret=generate_secret())
    real_save = store.save
    fail = {"done": False}

    def flaky_save():
        if not fail["done"] and store._batch_depth == 0:
            fail["done"] = True
            raise OSError("simulated disk failure at commit")
        return real_save()

    store.save = flaky_save
    with pytest.raises(OSError):
        hub._on_batch("default", [_row(11)], 11)
    # The failed commit left memory exactly at the pre-batch state.
    assert store.board_cursor("default") == 10
    assert len(store._boards["default"]["events"]) == 0
    assert store.pending(sub.id) == []
    # A subsequent unrelated save and a restart see the pre-batch state.
    store.upsert(principal=None, delivery="poll")
    reloaded = SubscriberStore(path)
    assert reloaded.board_cursor("default") == 10
    assert reloaded.pending(sub.id) == []
    # Recovery: the replay lands exactly once (at-least-once).
    store.save = real_save
    hub.feed_rows("default", [_row(11)])
    reloaded2 = SubscriberStore(path)
    assert reloaded2.board_cursor("default") == 11
    assert [i["event_id"] for i in reloaded2.pending(sub.id)] == ["hbkmcp:default:11"]


def test_mid_batch_fault_then_restart_is_idempotent(tmp_path):
    """Existing F6 contract re-pinned with a restart in between: a batch that
    fails mid-route persists nothing; after crash/restart the replay lands
    exactly once."""
    path = str(tmp_path / "s.json")
    store = SubscriberStore(path)
    hub = _hub(store)
    sub = store.upsert(principal=None, delivery="webhook",
                       callback_url="https://a.test/h", secret=generate_secret())
    real_route = hub._route

    def flaky_route(envelope):
        real_route(envelope)
        if envelope["data"]["cursor"] == 2:
            raise RuntimeError("simulated crash mid-batch")

    hub._route = flaky_route
    with pytest.raises(RuntimeError):
        hub._on_batch("default", [_row(1), _row(2)], 2)
    hub._route = real_route
    reloaded = SubscriberStore(path)   # crash: rebuild from disk
    assert reloaded.board_cursor("default") == 0
    assert reloaded.pending(sub.id) == []
    hub2 = _hub(reloaded)
    hub2._on_batch("default", [_row(1), _row(2)], 2)   # replay
    reloaded2 = SubscriberStore(path)
    assert reloaded2.board_cursor("default") == 2
    assert [i["event_id"] for i in reloaded2.pending(sub.id)] == ["hbkmcp:default:1",
                                                                 "hbkmcp:default:2"]


# --- 2. acknowledged-replay dedup; ambiguous sends stay at-least-once -----------

def test_acked_replay_deduped_and_persisted_across_restart(tmp_path):
    """Audit defect 2: the ack survives a crash/restart (delivered set is
    persisted), the acknowledged replay is deduped, and an unacknowledged
    (ambiguous) send stays queued — at-least-once preserved."""
    path = str(tmp_path / "s.json")
    store = SubscriberStore(path)
    hub = _hub(store)
    sub = store.upsert(principal=None, delivery="webhook",
                       callback_url="https://a.test/h", secret=generate_secret())
    hub.feed_rows("default", [_row(1)])
    store.mark_delivered(sub.id, "hbkmcp:default:1", 200)
    reloaded = SubscriberStore(path)      # crash/restart after the ack
    assert reloaded.pending(sub.id) == []
    hub2 = _hub(reloaded)
    hub2.feed_rows("default", [_row(1)])  # replay of the acknowledged row
    assert reloaded.pending(sub.id) == []  # deduped: not redelivered
    # An unacknowledged (ambiguous) send stays queued: at-least-once.
    hub2.feed_rows("default", [_row(2)])
    reloaded.schedule_retry(sub.id, "hbkmcp:default:2", 0.0, 500)
    hub2.feed_rows("default", [_row(1), _row(2)])
    assert [i["event_id"] for i in reloaded.pending(sub.id)] == ["hbkmcp:default:2"]


# --- 3. board reset: generation, archive, atomic re-baseline, poll --------------

def test_board_reset_generation_ids_collision_free(tmp_path):
    """Audit defect 3: after a reset, the same row ids on the recreated board
    produce collision-free generation-2 identities; the dead generation is
    archived (never relabeled) and a durable reset marker is recorded."""
    path = str(tmp_path / "s.json")
    store = SubscriberStore(path)
    hub = _hub(store, latest_event_fetcher=lambda _board: 5)
    hub.feed_rows("default", [_row(i) for i in range(1, 12)])
    assert store.board_generation("default") == 1
    asyncio.run(hub._on_reset("default", 11))
    assert store.board_generation("default") == 2
    assert store.board_cursor("default") == 5
    assert len(store._boards["default"]["history"]) == 11    # archived, not dropped
    assert store._boards["default"]["reset_at"] is not None  # reset marker
    hub.feed_rows("default", [_row(i) for i in range(1, 6)])  # recreated board, same ids
    ids = sorted(e["eventId"] for e in store._boards["default"]["events"])
    assert ids == sorted([f"hbkmcp:default:g2:{i}" for i in range(1, 6)]
                         + ["hbkmcp:default:resync:11"])
    # Old-generation payloads no longer win the new row ids; the archived
    # generation keeps its original identity (never relabeled).
    old = [e for e in store._boards["default"]["history"] if e["data"]["cursor"] == 4][0]
    assert old["eventId"] == "hbkmcp:default:4"


def test_board_reset_poll_has_no_stale_history_ambiguity(tmp_path):
    """After a reset, poll returns exactly the new generation: a stale
    old-generation cursor matches only the resync boundary, and the full
    window walks the new generation ascending."""
    path = str(tmp_path / "s.json")
    store = SubscriberStore(path)
    hub = _hub(store, latest_event_fetcher=lambda _board: 5)
    hub.feed_rows("default", [_row(i) for i in range(1, 12)])
    asyncio.run(hub._on_reset("default", 11))
    hub.feed_rows("default", [_row(i) for i in range(1, 6)])
    res = store.poll("default", 7, SubscriptionScope(), limit=50)
    assert [e["data"]["cursor"] for e in res["events"]] == [11]  # only the resync notice
    assert res["next_cursor"] == 11                # stable: never moves backwards
    res0 = store.poll("default", 0, SubscriptionScope(), limit=50)
    assert [e["data"]["cursor"] for e in res0["events"]] == [1, 2, 3, 4, 5, 11]
    assert res0["retained"] == 6


def test_reset_batch_is_atomic(tmp_path):
    """Re-baseline and resync commit atomically: a save failure mid-reset
    rolls the whole reset back (no generation bump, no archive, no resync)."""
    path = str(tmp_path / "s.json")
    store = SubscriberStore(path)
    hub = _hub(store, latest_event_fetcher=lambda _board: 5)
    hub.feed_rows("default", [_row(i) for i in range(1, 12)])
    real_save = store.save
    fail = {"done": False}

    def flaky_save():
        if not fail["done"] and store._batch_depth == 0:
            fail["done"] = True
            raise OSError("commit failed mid-reset")
        return real_save()

    store.save = flaky_save
    with pytest.raises(OSError):
        hub.emit_resync("default", 11, rebase_to=5)
    assert store.board_generation("default") == 1       # rolled back
    assert store.board_cursor("default") == 11
    assert len(store._boards["default"]["history"]) == 0
    store.save = real_save
    reloaded = SubscriberStore(path)
    assert reloaded.board_generation("default") == 1
    assert reloaded.board_cursor("default") == 11


def test_multiple_boards_independent_generations(tmp_path):
    """Board-specific fetcher and per-board generation: resetting one board
    never touches another board's cursor, generation or identities."""
    path = str(tmp_path / "s.json")
    store = SubscriberStore(path)
    hub_a = EventHub(store, boards=("alpha",), base_url="http://h.test", token="t",
                     latest_event_fetcher=lambda b: 4 if b == "alpha" else 0)
    hub_b = EventHub(store, boards=("beta",), base_url="http://h.test", token="t")
    hub_a.feed_rows("alpha", [_row(i) for i in range(1, 8)])
    hub_b.feed_rows("beta", [_row(i) for i in range(1, 4)])
    asyncio.run(hub_a._on_reset("alpha", 7))
    assert store.board_generation("alpha") == 2
    assert store.board_generation("beta") == 1               # untouched
    assert store.board_cursor("beta") == 3
    hub_a.feed_rows("alpha", [_row(1)])                      # new-gen id on alpha
    assert store._boards["alpha"]["events"][-1]["eventId"] == "hbkmcp:alpha:g2:1"
    assert store._boards["beta"]["events"][-1]["eventId"] == "hbkmcp:beta:3"


def test_empty_and_new_board_poll_contract(tmp_path):
    """Empty/new board: poll contract stable, generation 1, no reset query for
    a tail without a persisted cursor."""
    store = SubscriberStore(str(tmp_path / "s.json"))
    res = store.poll("brand-new", None, SubscriptionScope(), limit=50)
    assert res["events"] == []
    assert res["next_cursor"] == 0
    assert res["truncated"] is False
    assert res["retained"] == 0
    assert store.board_generation("brand-new") == 1
    assert store.oldest_cursor("brand-new") is None
    hub = _hub(store, latest_event_fetcher=lambda _board: pytest.fail("must not be queried"))
    tail = hub._tail_for("brand-new")
    assert tail.since is None


def test_legacy_store_migration(tmp_path):
    """A pre-generation store file loads with normalized defaults: existing
    events keep their ids (never relabeled), generation 1, empty history; the
    migrated store still resets cleanly."""
    path = str(tmp_path / "s.json")
    legacy = {
        "version": 1,
        "subscribers": [],
        "boards": {"default": {"events": [make_envelope("default", _row(1))], "cursor": 1}},
        "outbox": {},
        "audit": [],
        "verification_cache": {},
    }
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(legacy, fh)
    store = SubscriberStore(path)
    assert store.board_generation("default") == 1
    assert store._boards["default"]["history"] == []
    assert store._boards["default"]["reset_at"] is None
    assert store.oldest_cursor("default") == 1
    store.reset_board("default", 0)
    assert store.board_generation("default") == 2
    assert len(store._boards["default"]["history"]) == 1


def test_make_envelope_generation_ids():
    assert make_envelope("b", _row(7))["eventId"] == "hbkmcp:b:7"           # gen 1 legacy
    assert make_envelope("b", _row(7), generation=1)["eventId"] == "hbkmcp:b:7"
    assert make_envelope("b", _row(7), generation=2)["eventId"] == "hbkmcp:b:g2:7"
    assert make_envelope("b", _row(7), generation=3)["eventId"] == "hbkmcp:b:g3:7"
    hb = dict(_row(8), kind="heartbeat")
    assert make_envelope("b", hb, generation=2) is None                     # suppressed


# --- live reset recovery over the real websockets protocol ----------------------

class _Closed(Exception):
    def __init__(self, code=1006):
        self.code = code


class SeqWS:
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
async def test_live_reset_recovery_recreated_board(tmp_path):
    """End-to-end live reset recovery (the production wiring gap): the hub's
    board-specific tail query reports the recreated board's new tail, the
    reset re-baselines atomically (resync + generation + archive + cursor),
    and the restarted tail delivers the new generation's low-id events. The
    scripted dashboard reproduces the real contract: replay ``id > since``,
    empty batches are never sent — detection rides the tail query alone."""
    path = str(tmp_path / "s.json")
    store = SubscriberStore(path)
    for row_id in range(1, 12):
        store.record_board_event("default", make_envelope("default", _row(row_id)))
    hub = _hub(store, latest_event_fetcher=lambda _board: 3)   # recreated tail = 3
    sub = store.upsert(principal=None, delivery="webhook",
                       callback_url="https://a.test/h", secret=generate_secret())

    def factory(url):
        query = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        since = int(query["since"][0]) if query.get("since") else None
        rows = [r for r in (_row(i) for i in range(1, 6))
                if since is None or r["id"] > since]
        cursor = rows[-1]["id"] if rows else 0
        return SeqWS([{"events": rows, "cursor": cursor}])

    tail = hub._tail_for("default")            # since = 11 (persisted)
    tail._ws_factory = factory
    stop = asyncio.Event()

    async def sleep_hook(delay):
        stop.set()

    tail._sleep = sleep_hook
    await asyncio.wait_for(tail.run(stop), timeout=3)   # reset detected pre-connect
    assert store.board_cursor("default") == 3
    assert store.board_generation("default") == 2
    tail.since = store.board_cursor("default") or None
    await asyncio.wait_for(tail.run(stop), timeout=3)   # resumes at the new tail
    reloaded = SubscriberStore(path)
    assert reloaded.board_cursor("default") == 5
    assert sorted(i["event_id"] for i in reloaded.pending(sub.id)) == [
        "hbkmcp:default:g2:4", "hbkmcp:default:g2:5", "hbkmcp:default:resync:11"]


@pytest.mark.anyio
async def test_fetcher_tail_query_over_real_ws():
    """The production fetcher: replay the board from id 0 over the real
    websockets protocol until the stream goes idle; the last batch cursor is
    the board's current tail."""
    websockets = pytest.importorskip("websockets")
    from hermes_kanban_mcp.server import _make_latest_event_fetcher

    async def handler(ws):
        for i in (1, 2, 3, 4):
            await ws.send(json.dumps({"events": [{"id": i}], "cursor": i}))
        try:
            async for _ in ws:      # hold open until the client disconnects
                pass
        except Exception:
            pass

    server = await websockets.serve(handler, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    fetch = _make_latest_event_fetcher(f"http://127.0.0.1:{port}", None,
                                      idle_seconds=0.6, max_seconds=3.0)
    assert fetch is not None
    assert await fetch("default") == 4
    server.close()
    await asyncio.wait_for(server.wait_closed(), timeout=3)


@pytest.mark.anyio
async def test_fetcher_incomplete_replay_is_unknown():
    """A replay that never goes idle within the cap returns None (unknown
    tail) — it must never force a false reset from a partial high-water."""
    websockets = pytest.importorskip("websockets")
    from hermes_kanban_mcp.server import _make_latest_event_fetcher

    async def handler(ws):
        i = 0
        try:
            while True:
                i += 1
                await ws.send(json.dumps({"events": [{"id": i}], "cursor": i}))
                await asyncio.sleep(0.05)
        except Exception:
            pass

    server = await websockets.serve(handler, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    fetch = _make_latest_event_fetcher(f"http://127.0.0.1:{port}", None,
                                      idle_seconds=1.0, max_seconds=0.4)
    assert await fetch("default") is None
    server.close()
    await asyncio.wait_for(server.wait_closed(), timeout=3)


# --- production wiring ----------------------------------------------------------

def test_main_wires_board_specific_fetcher(monkeypatch, capsys, tmp_path):
    """server.main must pass a board-specific latest_event_fetcher into
    EventHub (the audit's wiring gap: the reset re-baseline path was dormant
    in live because no fetcher was supplied)."""
    import hermes_kanban_mcp.events.hub as hub_mod
    import hermes_kanban_mcp.server as srv

    monkeypatch.setenv("HERMES_URL", "http://hermes.test:9119")
    monkeypatch.setenv("HERMES_TOKEN", "secret")
    monkeypatch.setenv("HERMES_KANBAN_EVENTS", "1")
    monkeypatch.setenv("HERMES_KANBAN_EVENTS_BOARDS", "default")
    monkeypatch.setenv("HERMES_KANBAN_EVENTS_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(srv.MCPServer, "run", lambda self, *a, **k: None)
    captured: dict = {}
    real_hub = hub_mod.EventHub

    class CapturingHub(real_hub):
        def __init__(self, *a, **kw):
            captured.update(kw)
            super().__init__(*a, **kw)

    monkeypatch.setattr(hub_mod, "EventHub", CapturingHub)
    srv.main([])
    fetcher = captured.get("latest_event_fetcher")
    assert fetcher is not None                  # not dormant in live
    assert list(inspect.signature(fetcher).parameters) == ["board"]
    assert "reset detection: on" in capsys.readouterr().err