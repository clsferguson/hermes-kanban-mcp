from __future__ import annotations

import json
import time

import pytest
from mcp import Client

from hermes_kanban_mcp.client import HermesClient
from hermes_kanban_mcp.events.filters import SubscriptionScope
from hermes_kanban_mcp.events.hub import EventHub
from hermes_kanban_mcp.events.store import SubscriberStore
from hermes_kanban_mcp.server import build_server
from tests.conftest import call


def create_sub(store, task, *, boards=("default",), events=("kanban.task.completed",)):
    return store.upsert(
        principal="credential:synthetic-private-name", delivery="webhook",
        callback_url=f"https://receiver.invalid/{task or 'all'}/private-path",
        secret="synthetic-not-a-real-signing-secret",
        scope=SubscriptionScope(boards=boards, task_id=task, event_types=events),
        verified=True, ttl_seconds=3600, refresh_window=300,
    )


def event(cursor):
    from hermes_kanban_mcp.events.envelope import make_envelope
    envelope = make_envelope("default", {"id": cursor, "kind": "completed",
                                         "task_id": "t_test", "run_id": None,
                                         "created_at": 1700000000})
    envelope["data"]["summary"] = "private-synthetic-event-body"
    return envelope


@pytest.mark.anyio
async def test_scoped_diagnostics_and_pagination(hermes, tmp_path):
    path = tmp_path / "store.json"
    store = SubscriberStore(str(path))
    chosen = create_sub(store, "t_test")
    other = create_sub(store, "t_other")
    create_sub(store, "t_test", boards=("elsewhere",))
    create_sub(store, "t_test", events=("kanban.task.blocked",))
    broad = create_sub(store, None)
    revoked = create_sub(store, "t_test", events=("kanban.task.*",))
    store.revoke(revoked.id)
    for cursor in range(1, 5):
        store.enqueue(chosen.id, event(cursor))
    store.mark_delivered(chosen.id, event(1)["eventId"], 200)
    store.note_delivery(chosen.id, "delivered", 200)
    store.schedule_retry(chosen.id, event(2)["eventId"], 600, 503)
    store.note_delivery(chosen.id, "retry", 503)
    store.drop(chosen.id, event(3)["eventId"], 400)
    store.audit(chosen.id, event(5)["eventId"], "dropped_overflow", None, 0,
                "private-synthetic-audit-detail")
    store.audit(other.id, event(6)["eventId"], "retry", 503, 1)
    before = path.read_bytes()
    http = HermesClient("http://hermes.test", transport=hermes.transport)
    hub = EventHub(store, boards=("default", "elsewhere"), base_url="http://h.test", token="fake-test-token")
    async with Client(build_server(http, events=hub)) as client:
        err, result = await call(client, "kanban_events_list", {
            "board": "default", "task_id": "t_test", "event_types": ["kanban.task.completed"],
            "include_revoked": False, "diagnostics": True, "limit": 1,
        })
        assert not err, result
        assert result["subscriptions_total"] == 2
        assert result["subscriptions_truncated"] is True
        assert result["subscriptions"][0]["id"] == chosen.id
        entry = result["subscriptions"][0]
        diag = entry["diagnostics"]
        assert entry["last_cursor"] == 1
        assert diag["state"] == "active"
        assert diag["deliveryStatus"]["lastDeliveryAt"]
        assert diag["deliveryStatus"]["lastError"] == "http_5xx"
        assert diag["queue"]["pending"] == 2
        assert diag["queue"]["ready"] == 1
        assert diag["queue"]["deferred"] == 1
        assert diag["queue"]["terminal_slots"] == 1
        assert diag["queue"]["next_deferred_at"] > time.time()
        assert diag["retained_audit"]["dropped_overflow"] == 1
        assert diag["retained_audit"]["dropped_retry_bound"] == 1
        assert diag["retained_audit"]["retry"] == 0
        assert diag["loss_evidence"] is True
        dumped = json.dumps(result)
        for private in ("receiver.invalid", "private-path", "synthetic-private-name",
                        "synthetic-not-a-real-signing-secret", "private-synthetic-event-body",
                        "private-synthetic-audit-detail"):
            assert private not in dumped
        err, page2 = await call(client, "kanban_events_list", {
            "board": "default", "task_id": "t_test", "event_types": ["kanban.task.completed"],
            "include_revoked": False, "limit": 1, "skip": 1,
        })
        assert not err, page2
        assert page2["subscriptions"][0]["id"] == broad.id
        assert page2["subscriptions_truncated"] is False
        assert "diagnostics" not in page2["subscriptions"][0]
        err, by_category = await call(client, "kanban_events_list", {
            "board": "default", "task_id": "t_test", "categories": ["attention"],
            "include_revoked": False,
        })
        assert not err, by_category
        assert len(by_category["subscriptions"]) == 1
        assert by_category["subscriptions"][0]["event_types"] == ["kanban.task.blocked"]
    assert path.read_bytes() == before


def test_last_ack_cursor_survives_immediate_reload(tmp_path):
    path = tmp_path / "store.json"
    store = SubscriberStore(str(path))
    sub = create_sub(store, "t_test")
    store.enqueue(sub.id, event(42))
    store.mark_delivered(sub.id, event(42)["eventId"], 200)
    reopened = SubscriberStore(str(path))
    assert reopened.get(sub.id).last_cursor == 42
    assert reopened.outbox_pending_count(sub.id) == 0


def test_diagnostics_retention_and_expired_state(tmp_path):
    path = tmp_path / "store.json"
    store = SubscriberStore(str(path))
    sub = create_sub(store, "t_test")
    now = sub.expires_at + 1
    assert store.subscription_diagnostics(sub.id, now)["state"] == "expired"
    assert store.subscription_diagnostics(sub.id, sub.refresh_before + 1)["state"] == "refresh_due"
    store.revoke(sub.id)
    reopened = SubscriberStore(str(path))
    assert reopened.subscription_diagnostics(sub.id, now)["state"] == "revoked"
    assert reopened.subscription_diagnostics(sub.id)["queue"]["pending"] == 0



def test_diagnostics_only_counts_retained_audit_and_never_calls_network(tmp_path):
    path = tmp_path / "store.json"
    store = SubscriberStore(str(path))
    sub = create_sub(store, "t_test")
    store.begin_batch()
    try:
        store.audit(sub.id, "old-loss", "dropped_overflow", None, 0)
        for i in range(1000):
            store.audit(sub.id, str(i), "delivered", 200, 1)
    finally:
        store.end_batch()
    before = path.read_bytes()
    diag = SubscriberStore(str(path)).subscription_diagnostics(sub.id)
    assert diag["retained_audit"]["delivered"] == 1000
    assert diag["retained_audit"]["dropped_overflow"] == 0
    assert diag["loss_evidence"] is False
    assert path.read_bytes() == before



@pytest.mark.anyio
@pytest.mark.parametrize("mutation", ["overflow", "revoke"])
@pytest.mark.parametrize("cursor", [42, None])
async def test_inflight_acknowledgement_survives_outbox_mutation(tmp_path, monkeypatch, mutation, cursor):
    import anyio
    from hermes_kanban_mcp.events import store as store_module

    path = tmp_path / "store.json"
    store = SubscriberStore(str(path))
    from hermes_kanban_mcp.events.envelope import make_resync_envelope
    sub = create_sub(store, None, events=("kanban.task.completed", "kanban.board.resynced"))
    store.enqueue(sub.id, event(7))
    store.mark_delivered(sub.id, event(7)["eventId"], 200)
    monkeypatch.setattr(store_module, "OUTBOX_MAX", 1)
    acknowledged = (event(cursor) if cursor is not None else
                    make_resync_envelope("default", 7, "synthetic reset", generation=2))
    store.enqueue(sub.id, acknowledged)
    calls = []

    class Sender:
        async def deliver(self, subscriber, envelope):
            calls.append(envelope["eventId"])
            await anyio.sleep(0)
            if mutation == "overflow":
                store.enqueue(subscriber.id, event(43))
            else:
                store.revoke(subscriber.id)
            return "delivered", 200

    hub = EventHub(store, boards=("default",), base_url="http://h.test", sender=Sender())
    await hub.drain()
    reopened = SubscriberStore(str(path))
    record = reopened.get(sub.id)
    assert calls == [acknowledged["eventId"]]
    assert record.last_cursor == cursor
    assert record.last_delivery_at is not None
    assert reopened.subscription_diagnostics(sub.id)["retained_audit"]["delivered"] == 1
    assert reopened.outbox_pending_count(sub.id) == (1 if mutation == "overflow" else 0)
    assert record.revoked is (mutation == "revoke")
