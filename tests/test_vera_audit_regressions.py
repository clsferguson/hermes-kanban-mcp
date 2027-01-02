"""Regression checks for the independent post-release audit, all synthetic."""
from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

import httpx
import pytest
from jsonschema import validate

from hermes_kanban_mcp.events import store as store_module
from hermes_kanban_mcp.events.catalog import event_definitions
from hermes_kanban_mcp.events.envelope import make_envelope, make_resync_envelope
from hermes_kanban_mcp.events.filters import SubscriptionScope
from hermes_kanban_mcp.events.hub import EventHub
from hermes_kanban_mcp.events.store import StoreLoadError, SubscriberStore, generate_secret
from hermes_kanban_mcp.events.tailer import EventTail, RetainedTail
from hermes_kanban_mcp.events.webhook import SsrfSafeTransport, WebhookSender, sign
from tests.test_events_tailer import FakeWS


def row(n):
    return {"id": n, "kind": "completed", "task_id": "t_fixture", "run_id": None,
            "payload": None, "created_at": 1700000000 + n}


def subscribe(store, principal="fixture"):
    return store.upsert(principal=principal, delivery="webhook",
                        callback_url="https://receiver.example/hook",
                        secret=generate_secret(), scope=SubscriptionScope(boards=("default",)))


def test_atomic_revoke_and_pending_reservation(tmp_path, monkeypatch):
    path = tmp_path / "store.json"
    store = SubscriberStore(str(path))
    record = subscribe(store)
    event = make_envelope("default", row(1))
    store.enqueue(record.id, event)
    pending = store.stage_upsert(principal=record.principal, delivery=record.delivery,
                                callback_url=record.callback_url, secret=generate_secret(),
                                scope=record.scope, ttl_seconds=60, refresh_window=5, no_expiry=False)
    before = path.read_bytes()
    with monkeypatch.context() as patch:
        def fail(*args):
            raise OSError("fixture write failure")
        patch.setattr(store_module.os, "replace", fail)
        with pytest.raises(OSError):
            store.revoke(record.id)
    assert path.read_bytes() == before
    assert not pending.revoked
    assert not store.get(record.id).revoked
    assert store.outbox_pending_count(record.id) == 1
    assert not SubscriberStore(str(path)).get(record.id).revoked
    store.discard_staged(pending)
    store.record_batch_cursor("default", 5)
    assert not SubscriberStore(str(path)).get(record.id).revoked


def test_atomic_legacy_upsert(tmp_path, monkeypatch):
    path = tmp_path / "store.json"
    store = SubscriberStore(str(path))
    old = subscribe(store)
    before = path.read_bytes()
    with monkeypatch.context() as patch:
        def fail(*args):
            raise OSError("fixture write failure")
        patch.setattr(store_module.os, "replace", fail)
        with pytest.raises(OSError):
            subscribe(store, "other")
    assert path.read_bytes() == before
    assert [item.id for item in store.list()] == [old.id]
    store.record_batch_cursor("default", 2)
    assert [item.id for item in SubscriberStore(str(path)).list()] == [old.id]


@pytest.mark.parametrize("data", ["{}", "[]", '{"version":99}', '{"version":1,"boards":[]}', "{bad json"])
def test_incompatible_store_is_preserved(tmp_path, data):
    path = tmp_path / "events.json"
    path.write_text(data)
    with pytest.raises(StoreLoadError):
        SubscriberStore(str(path))
    assert path.read_text() == data


@pytest.mark.anyio
async def test_revoked_pending_send_never_leaves_after_challenge(tmp_path):
    store = SubscriberStore(str(tmp_path / "store.json"))
    sub = subscribe(store)
    received = []

    async def handler(request):
        data = json.loads(request.content)
        received.append(data.get("type", "event"))
        if data.get("type") == "verification":
            store.revoke(sub.id)
            return httpx.Response(200, json={"challenge": data["challenge"]})
        return httpx.Response(200)

    sender = WebhookSender(store=store, inner_transport=httpx.MockTransport(handler),
                           resolver=lambda *_: [(2, 1, 6, "", ("93.184.216.34", 443))])
    try:
        hub = EventHub(store, boards=("default",), base_url="http://fixture.test", sender=sender)
        hub.feed_rows("default", [row(1)])
        await hub.drain()
        assert received == ["verification"]
        assert store.get(sub.id).revoked
    finally:
        await sender.aclose()


@pytest.mark.anyio
async def test_slow_subscription_does_not_prevent_other_receiver_progress(tmp_path):
    store = SubscriberStore(str(tmp_path / "store.json"))
    slow, fast = subscribe(store, "slow"), subscribe(store, "fast")
    other_started = asyncio.Event()

    class Sender:
        async def deliver(self, subscriber, envelope):
            if subscriber.id == slow.id:
                await asyncio.wait_for(other_started.wait(), timeout=1)
            else:
                other_started.set()
            return "delivered", 200

    hub = EventHub(store, boards=("default",), base_url="http://fixture.test", sender=Sender())
    hub.feed_rows("default", [row(1)])
    await hub.drain()
    assert store.outbox_pending_count(slow.id) == store.outbox_pending_count(fast.id) == 0


@pytest.mark.anyio
async def test_webhook_transport_closes_inner():
    closed = False

    class Inner(httpx.AsyncBaseTransport):
        async def aclose(self):
            nonlocal closed
            closed = True

    transport = SsrfSafeTransport(inner=Inner())
    await transport.aclose()
    assert closed


def test_coverage_distinguishes_first_row_and_actual_retention(tmp_path, monkeypatch):
    monkeypatch.setattr(store_module, "POLL_LOG_MAX", 2)
    path = tmp_path / "store.json"
    store = SubscriberStore(str(path))
    store.initialize_board_cursor("default", 0)
    store.record_board_event("default", make_envelope("default", row(1)))
    result = store.poll("default", 0, SubscriptionScope())
    assert result["coverage"] == "contiguous" and not result["truncated"]
    for n in (2, 3):
        store.record_board_event("default", make_envelope("default", row(n)))
    again = SubscriberStore(str(path))
    assert again.poll("default", 0, SubscriptionScope())["coverage"] == "gap"
    assert again.poll("default", 1, SubscriptionScope())["coverage"] == "contiguous"


def test_unknown_history_before_initial_baseline(tmp_path):
    store = SubscriberStore(str(tmp_path / "s.json"))
    store.initialize_board_cursor("default", 10)
    store.record_batch_cursor("default", 12)
    assert store.poll("default", 9, SubscriptionScope())["coverage"] == "unknown"
    assert store.poll("default", 10, SubscriptionScope())["coverage"] == "contiguous"


@pytest.mark.anyio
async def test_initial_checkpoint_survives_first_disconnect(tmp_path):
    store = SubscriberStore(str(tmp_path / "s.json"))
    stop = asyncio.Event()
    urls = []

    def factory(url):
        urls.append(url)
        return FakeWS([])

    async def wait(_delay):
        if len(urls) == 2:
            stop.set()

    tail = EventTail(base_url="http://fixture.test", board="default",
                     on_batch=lambda *_: None, latest_event_fetcher=lambda: RetainedTail(7),
                     on_baseline=lambda cursor: store.initialize_board_cursor("default", cursor),
                     ws_factory=factory, sleep=wait)
    await asyncio.wait_for(tail.run(stop), timeout=2)
    assert store.resume_cursor("default") == 7
    assert len(urls) == 2 and all("since=7" in url for url in urls)


def test_reset_payload_schema_and_signing_representation():
    definition = next(d for d in event_definitions() if d["name"] == "kanban.board.resynced")
    for cursor in (0, None):
        event = make_resync_envelope("default", 7, "fixture", generation=2, resume_cursor=cursor)
        validate(event["data"], definition["payloadSchema"])
    padded = generate_secret()
    assert sign(padded, "msg_fixture", "1", b"{}") == sign(padded.rstrip("="), "msg_fixture", "1", b"{}")


def test_capacity_retirement_and_proof_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(store_module, "MAX_SUBSCRIBERS", 1)
    monkeypatch.setattr(store_module, "MAX_VERIFICATION_CACHE", 1)
    store = SubscriberStore(str(tmp_path / "s.json"))
    sub = subscribe(store)
    with pytest.raises(store_module.SubscriptionBusy):
        subscribe(store, "other")
    store.revoke(sub.id)
    store.expire_sweep(time.time() + store_module.RETIRED_SUBSCRIBER_SECONDS + 1)
    subscribe(store, "other")
    store.set_verification("first", time.time() + 10)
    store.set_verification("second", time.time() + 20)
    assert len(store._verification_cache) == 1


def test_latest_alias_only_after_candidate_smoke():
    workflow = (Path(__file__).resolve().parents[1] / ".github/workflows/ci.yml").read_text()
    publish = workflow.split("  publish:\n", 1)[1]
    build = publish.split("      - name: Verify candidate digest", 1)[0]
    assert ":latest" not in build.split("# Candidates", 1)[1].split("      - name: Build and push", 1)[1]
    assert publish.index("Smoke the immutable candidate image") < publish.index("Publish tested immutable image")
    assert publish.index("Events, contexts and discovery mode smoke") < publish.index("Publish tested immutable image")
    assert "scripts/check_stable_version.py" in workflow
