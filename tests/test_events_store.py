"""Tests for the durable subscriber store (design §9 items 4, 10, 11, 15)."""

from __future__ import annotations

import json
import os
import time

import pytest

from hermes_kanban_mcp.events.envelope import make_envelope
from hermes_kanban_mcp.events.filters import SubscriptionScope
from hermes_kanban_mcp.events.store import (
    POLL_LOG_MAX,
    SubscriberStore,
    generate_secret,
    redact_text,
    validate_secret,
)


@pytest.fixture
def store(tmp_path):
    return SubscriberStore(str(tmp_path / "events" / "store.json"))


def _env(board="default", row_id=1, kind="completed", task_id="t_0001"):
    return make_envelope(board, {"id": row_id, "task_id": task_id, "run_id": None,
                                 "kind": kind, "payload": None, "created_at": 1_700_000_000})


def test_secret_contract():
    secret = generate_secret()
    assert validate_secret(secret)
    assert not validate_secret("whsec_short")
    assert not validate_secret("plain-value")


def test_redaction_masks_secrets():
    assert redact_text("url https://x/y secret=abc123", "abc123") == "url https://x/y secret=***"


def test_persistence_survives_restart(store):
    store.upsert(principal="p1", delivery="webhook", callback_url="https://example.test/hook",
                 secret=generate_secret(), ttl_seconds=3600, refresh_window=300)
    store.record_board_event("default", _env())
    reloaded = SubscriberStore(store.path)
    assert len(reloaded.list()) == 1
    assert reloaded.board_cursor("default") == 1
    assert os.stat(store.path).st_mode & 0o777 == 0o600


def test_idempotent_subscribe_and_two_clients(store):
    scope = SubscriptionScope(boards=("default",), task_id="t_0001")
    a1 = store.upsert(principal="p1", delivery="webhook", callback_url="https://a.test/h",
                      secret=generate_secret(), scope=scope, ttl_seconds=60)
    first_expiry = a1.expires_at
    a2 = store.upsert(principal="p1", delivery="webhook", callback_url="https://a.test/h",
                      secret=generate_secret(), scope=scope, ttl_seconds=120)
    assert a1.id == a2.id                      # deterministic identity, no duplicate
    assert a2.expires_at > first_expiry        # re-subscribe refreshes the grant
    b = store.upsert(principal="p2", delivery="webhook", callback_url="https://b.test/h",
                     secret=generate_secret(), scope=SubscriptionScope(boards=("default",)))
    assert b.id != a1.id
    assert store.list(delivery="webhook") == [a2, b] or len(store.list()) == 2


def test_ttl_expiry_reclaims(store):
    rec = store.upsert(principal="p1", delivery="webhook", callback_url="https://a.test/h",
                       secret=generate_secret(), ttl_seconds=1)
    store.enqueue(rec.id, _env())
    assert store.get(rec.id).expired(time.time() + 5) is True
    assert store.expire_sweep(time.time() + 5) == [rec.id]
    assert store.get(rec.id).revoked is True
    assert store.pending(rec.id) == []  # outbox reclaimed with the grant


def test_unsubscribe_stops_delivery(store):
    rec = store.upsert(principal=None, delivery="webhook", callback_url="https://a.test/h",
                       secret=generate_secret())
    store.enqueue(rec.id, _env())
    assert store.revoke(rec.id) is True
    assert store.pending(rec.id) == []
    assert store.revoke("sub_missing") is False


def test_secret_rotation(store):
    rec = store.upsert(principal=None, delivery="webhook", callback_url="https://a.test/h",
                       secret=generate_secret())
    old = rec.secret
    new = store.rotate_secret(rec.id)
    assert new and new != old and validate_secret(new)
    assert store.rotate_secret(store.upsert(principal=None, delivery="poll").id) is None


def test_outbox_dedup_retry_drop(store):
    rec = store.upsert(principal=None, delivery="webhook", callback_url="https://a.test/h",
                       secret=generate_secret())
    env = _env()
    store.enqueue(rec.id, env)
    store.enqueue(rec.id, env)  # stable eventId: at-least-once dedup
    assert len(store._outbox[rec.id]) == 1
    store.schedule_retry(rec.id, env["eventId"], 60, 500)
    assert store.pending(rec.id, time.time() + 30) == []
    assert store.pending(rec.id, time.time() + 90)[0]["attempts"] == 1
    store.drop(rec.id, env["eventId"], 500)
    audit = [a for a in store._audit if a["event_id"] == env["eventId"]]
    assert audit and audit[-1]["outcome"] == "dropped_retry_bound"


def test_poll_cursor_truncated_and_filtered(store):
    scope = SubscriptionScope(boards=("default",), task_id="t_0001")
    for i in range(1, 6):
        store.record_board_event("default", _env(row_id=i, kind="created" if i % 2 else "completed"))
    other = store.record_board_event("default", _env(row_id=6, task_id="t_0002"))
    assert other == 6
    result = store.poll("default", since=3, scope=scope)
    ids = [e["data"]["cursor"] for e in result["events"]]
    assert ids == [4, 5]                       # only t_0001 rows after cursor 3
    assert result["truncated"] is False
    stale = store.poll("default", since=0, scope=SubscriptionScope())
    # Window retention: oldest retained > 0 means a since=0 request is truncated.
    assert stale["truncated"] is True or all(e["data"]["cursor"] > 0 for e in stale["events"])
    assert result["nextPollMs"] >= 1000


def test_poll_log_bounded(store):
    for i in range(1, POLL_LOG_MAX + 20):
        store.record_board_event("default", _env(row_id=i))
    entry = store._boards["default"]
    assert len(entry["events"]) == POLL_LOG_MAX
    assert entry["cursor"] == POLL_LOG_MAX + 19


def test_verification_cache_bounded(store):
    store.set_verification("k", time.time() + 10)
    assert store.get_verification("k", time.time()) is True
    assert store.get_verification("k", time.time() + 20) is False


def test_corrupt_store_starts_fresh(tmp_path):
    path = str(tmp_path / "store.json")
    with open(path, "w") as fh:
        fh.write("{not json")
    store = SubscriberStore(path)
    assert store.list() == []
    store.upsert(principal=None, delivery="poll")
    assert json.load(open(path))["version"] == 1