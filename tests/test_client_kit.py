"""Offline conformance fixtures for the provider-neutral client kit.

The receiver is intentionally independent of the server SDK, signer and
envelope code; tests exercise the shipped wire format against both.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import importlib.util
import json
from pathlib import Path

import httpx
import jsonschema
import pytest
from mcp.shared.exceptions import MCPError

from hermes_kanban_mcp.events.envelope import make_envelope, make_resync_envelope
from hermes_kanban_mcp.events.extension import (EventsSubscribeParams, EventsUnsubscribeParams,
                                               KanbanEventsExtension)
from hermes_kanban_mcp.events.hub import EventHub
from hermes_kanban_mcp.events import store as store_module
from hermes_kanban_mcp.events.filters import SubscriptionScope, matches
from hermes_kanban_mcp.events.store import SubscriberStore
from hermes_kanban_mcp.events.webhook import WebhookSender

KIT = Path(__file__).resolve().parents[1] / "examples" / "events_client"


def _load(name):
    spec = importlib.util.spec_from_file_location("kit_" + name, KIT / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


receiver = _load("receiver")
client = _load("client")
inbox_module = _load("inbox")

NOW = 1_700_000_000
KEY = b"example fixture bytes only......"
SECRET = "whsec_" + base64.b64encode(KEY).decode()
ROTATED_KEY = b"second example fixture bytes...."
ROTATED = "whsec_" + base64.b64encode(ROTATED_KEY).decode()


def envelope(kind="completed", board="default", task="t_example", generation=1):
    return make_envelope(board, {"id": 12, "kind": kind, "task_id": task,
                                "run_id": 3, "created_at": NOW,
                                "payload": {"secret": "synthetic-private-marker",
                                            "body": "not a public event field"}},
                         generation=generation)


def signed(payload, *, message_id=None, timestamp=NOW, keys=(KEY,)):
    raw = json.dumps(payload, separators=(",", ":")).encode()
    ident = message_id or payload.get("eventId") or "msg_verification_fixture"
    signed_bytes = f"{ident}.{timestamp}.".encode() + raw
    signatures = ["v1," + base64.b64encode(hmac.new(key, signed_bytes, hashlib.sha256).digest()).decode()
                  for key in keys]
    return {"webhook-id": ident, "webhook-timestamp": str(timestamp),
            "webhook-signature": " ".join(signatures), "X-MCP-Subscription-Id": "sub_fixture"}, raw


def receive(headers, body, **kwargs):
    options = {"secrets": [SECRET], "board": "default", "task_id": "t_example",
               "event_name": "kanban.task.completed", "subscription_id": "sub_fixture",
               "now": NOW, "accept": lambda _: True}
    return receiver.receive(headers, body, **(options | kwargs))


def test_sdk_free_schema_matches_actual_normal_and_resync_envelopes():
    schema = json.loads((KIT / "envelope.schema.json").read_text())
    jsonschema.Draft202012Validator.check_schema(schema)
    validator = jsonschema.Draft202012Validator(schema, format_checker=jsonschema.FormatChecker())
    for payload in (envelope(), envelope(generation=2),
                    make_resync_envelope("default", 42, "fixture", generation=2),
                    make_resync_envelope("default", 42, "fixture", generation=2, resume_cursor=0)):
        validator.validate(payload)
    assert "synthetic-private-marker" not in json.dumps(envelope())
    assert "not a public event field" not in json.dumps(envelope())


def test_verification_authenticates_before_echo_and_never_calls_inbox():
    message = {"type": "verification", "challenge": "synthetic-challenge"}
    jsonschema.validate(message, json.loads((KIT / "verification.schema.json").read_text()))
    headers, body = signed(message)

    def never(_):
        pytest.fail("verification must never enter inbox")

    assert receive(headers, body, accept=never, subscription_id=None) == (200, {"challenge": "synthetic-challenge"})
    assert receive(headers | {"webhook-signature": "v1,bad"}, body, accept=never)[0] == 401
    assert receive(headers, body, now=NOW + 301, accept=never)[0] == 401


def test_tampered_payload_and_wrong_id_rejected_before_inbox():
    def never(_):
        pytest.fail("invalid request reached inbox")

    payload = envelope()
    h, b = signed(payload)
    assert receive(h, b + b" ", accept=never)[0] == 401
    h, b = signed(payload, message_id="another-event")
    assert receive(h, b, accept=never)[0] == 400


@pytest.mark.parametrize("change", ["wrong_board", "wrong_task", "wrong_event", "wrong_subscription"])
def test_authenticated_scope_mismatch(change):
    payload = {"wrong_board": envelope(board="other"), "wrong_task": envelope(task="other"),
               "wrong_event": envelope(kind="blocked"), "wrong_subscription": envelope()}[change]
    h, b = signed(payload)
    if change == "wrong_subscription":
        h["X-MCP-Subscription-Id"] = "different"
    assert receive(h, b, accept=lambda _: pytest.fail("scope mismatch reached inbox"))[0] == 403


def test_rotation_and_retry_idempotency_contract():
    payload = envelope()
    h, b = signed(payload, keys=(KEY, ROTATED_KEY))
    inbox = {}

    def accept(value):
        inbox.setdefault(value["eventId"], value)
        return True

    assert receive(h, b, secrets=[ROTATED], accept=accept)[0] == 200
    assert receive(h, b, secrets=[SECRET, ROTATED], accept=accept)[0] == 200
    assert len(inbox) == 1
    assert receive(h, b, accept=lambda _: False)[0] == 503

    def fail(_):
        raise OSError("synthetic private error detail")

    assert receive(h, b, accept=fail) == (503, {"error": "inbox_unavailable"})


def test_bounded_invalid_input_and_resync():
    h, b = signed(envelope())
    assert receive(h, b"x" * (receiver.MAX_BODY_BYTES + 1))[0] == 413
    assert receive(h | {"Webhook-Id": h["webhook-id"]}, b)[0] == 400
    h, b = signed(envelope(), timestamp=NOW - 301)
    assert receive(h, b)[0] == 401
    h, b = signed(make_resync_envelope("default", 42, "fixture", generation=2))
    assert receive(h, b, event_name="kanban.board.resynced", task_id=None)[0] == 200


def test_request_builders_match_documented_mcp_parameter_models():
    request = client.subscribe(1, name="kanban.task.completed", board="default",
                               task_id="t_example", url="https://receiver.example/hook",
                               secret=SECRET, cursor="default:12")
    assert request["method"] == "events/subscribe"
    parsed = EventsSubscribeParams.model_validate(request["params"])
    assert parsed.arguments == {"board": "default", "task_id": "t_example"}
    assert parsed.ttl_ms == 3_600_000 and parsed.cursor == "default:12"
    stop = client.unsubscribe(2, request)
    assert stop["method"] == "events/unsubscribe" and SECRET not in json.dumps(stop)
    parsed_stop = EventsUnsubscribeParams.model_validate(stop["params"])
    assert parsed_stop.arguments == parsed.arguments
    assert parsed_stop.delivery == {"mode": "webhook", "url": "https://receiver.example/hook"}
    with pytest.raises(ValueError):
        client.subscribe(3, name="kanban.task.completed", board="", url="https://receiver.example/hook", secret=SECRET)
    with pytest.raises(ValueError):
        client.subscribe(3, name="kanban.task.completed", board="default", url="https://receiver.example/hook", secret=SECRET, ttl_ms=0)


@pytest.mark.anyio
async def test_actual_sender_to_independent_receiver_with_filter_and_retry(tmp_path):
    store = SubscriberStore(str(tmp_path / "store.json"))
    scope = SubscriptionScope(boards=("default",), task_id="t_example",
                              event_types=("kanban.task.completed",))
    sub = store.upsert(principal="fixture", delivery="webhook", callback_url="https://receiver.example/hook",
                       secret=SECRET, scope=scope)
    inbox = {}
    unavailable = True

    def persist(event):
        if unavailable:
            return False
        inbox.setdefault(event["eventId"], event)
        return True

    def handle(request):
        status, response = receiver.receive(request.headers, request.content,
                                            secrets=[SECRET], board="default", task_id="t_example",
                                            event_name="kanban.task.completed", accept=persist,
                                            subscription_id=sub.id, now=NOW)
        return httpx.Response(status, json=response)

    sender = WebhookSender(store=store, inner_transport=httpx.MockTransport(handle),
                           resolver=lambda host, port: [(2, 1, 6, "", ("93.184.216.34", 0))],
                           clock=lambda: NOW)
    try:
        candidates = [envelope(board="other"), envelope(task="other"),
                      envelope(kind="commented"), envelope()]
        selected = [event for event in candidates if matches(scope, event)]
        assert selected == [envelope()]
        event = selected[0]
        assert await sender.deliver(sub, event) == ("retry", 503)
        assert not inbox
        unavailable = False
        assert await sender.deliver(sub, event) == ("delivered", 200)
        assert await sender.deliver(sub, event) == ("delivered", 200)
        assert list(inbox) == [event["eventId"]]
        assert "synthetic-private-marker" not in json.dumps(inbox)
    finally:
        await sender.aclose()


@pytest.mark.anyio
async def test_partial_replay_uses_continuation_not_source_tail(tmp_path, monkeypatch):
    """Actual extension, client builders, sender and receiver; same grant."""
    monkeypatch.setattr(store_module, "OUTBOX_MAX", 2)
    store = SubscriberStore(str(tmp_path / "replay.json"))
    inbox = {}
    sid = None

    def accept(event):
        inbox.setdefault(event["eventId"], event)
        return True

    def handle(request):
        status, response = receiver.receive(request.headers, request.content,
                                            secrets=[SECRET], board="default",
                                            task_id="t_example", event_name="kanban.task.completed",
                                            accept=accept, subscription_id=sid, now=NOW)
        return httpx.Response(status, json=response)

    sender = WebhookSender(store=store, inner_transport=httpx.MockTransport(handle),
                           resolver=lambda host, port: [(2, 1, 6, "", ("93.184.216.34", 0))],
                           clock=lambda: NOW)
    hub = EventHub(store, boards=("default",), base_url="http://fixture.invalid",
                   sender=sender)
    hub._on_batch("default", [dict(id=i, kind="completed", task_id="t_example",
                                   run_id=3, created_at=NOW) for i in range(1, 6)], 5)
    ext = KanbanEventsExtension(hub, credentials={"fixture": "fixture-only"}, sender=sender)
    binding = {method.method: method for method in ext.methods()}["events/subscribe"]

    async def register(cursor):
        req = client.subscribe(1, name="kanban.task.completed", board="default",
                               task_id="t_example", url="https://receiver.example/hook",
                               secret=SECRET, cursor=cursor, credential="fixture-only")
        return await binding.handler(None, binding.params_type.model_validate(req["params"]))

    try:
        first = await register("default:1")
        sid = first["id"]
        assert first["cursor"] == "default:5" and first["truncated"] is False
        assert first["replay"] == {"queued": 2, "remaining": 2, "complete": False,
                                   "resumeCursor": "default:3"}
        assert not inbox
        # Queue acceptance is not receiver acceptance. Drain before continuation.
        await hub.drain()
        assert len(inbox) == 2
        second = await register(first["replay"]["resumeCursor"])
        assert second["id"] == sid
        assert second["replay"] == {"queued": 2, "remaining": 0, "complete": True,
                                    "resumeCursor": "default:5"}
        assert len(inbox) == 2  # complete refers to replay, not delivery
        await hub.drain()
        assert [event["data"]["cursor"] for event in inbox.values()] == [2, 3, 4, 5]
    finally:
        await sender.aclose()


def test_board_resync_requires_separate_board_level_grant():
    notice = make_resync_envelope("default", 42, "fixture", generation=2)
    task_scope = SubscriptionScope(boards=("default",), task_id="t_example",
                                   event_types=("kanban.task.completed",))
    resync_scope = SubscriptionScope(boards=("default",),
                                     event_types=("kanban.board.resynced",))
    assert not matches(task_scope, notice)
    assert matches(resync_scope, notice)
    req = client.subscribe(2, name="kanban.board.resynced", board="default",
                           url="https://receiver.example/resync", secret=ROTATED)
    assert req["params"]["arguments"] == {"board": "default"}


@pytest.mark.anyio
async def test_long_lived_grant_renewal_outage_restart_expiry_and_replay(tmp_path, monkeypatch):
    """Deterministic elapsed time across real registration, delivery and reopen."""
    clock = [NOW]
    monkeypatch.setattr(store_module.time, "time", lambda: clock[0])
    path = str(tmp_path / "long-lived.json")
    inbox = {}
    calls = []
    available = True
    sid = None

    def accept(event):
        inbox.setdefault(event["eventId"], event)
        return True

    def handle(request):
        payload = json.loads(request.content)
        calls.append((clock[0], payload.get("type"), request.headers["webhook-signature"]))
        if not available:
            return httpx.Response(503)
        status, response = receiver.receive(
            request.headers, request.content, secrets=[SECRET, ROTATED],
            board="default", task_id="t_example",
            event_name="kanban.task.completed", accept=accept,
            subscription_id=sid, now=clock[0])
        return httpx.Response(status, json=response)

    def reopen():
        store = SubscriberStore(path)
        sender = WebhookSender(
            store=store, inner_transport=httpx.MockTransport(handle),
            resolver=lambda host, port: [(2, 1, 6, "", ("93.184.216.34", 0))],
            clock=lambda: clock[0])
        hub = EventHub(store, boards=("default",), base_url="http://fixture.invalid",
                       sender=sender)
        ext = KanbanEventsExtension(hub, credentials={"fixture": "fixture-only"},
                                    sender=sender, refresh_window=300)
        methods = {method.method: method for method in ext.methods()}
        return store, sender, hub, methods

    def request(key, cursor=None):
        return client.subscribe(1, name="kanban.task.completed", board="default",
                                task_id="t_example", url="https://receiver.example/hook",
                                secret=key, cursor=cursor, ttl_ms=4_000_000,
                                credential="fixture-only")

    async def register(key, cursor=None):
        binding = methods["events/subscribe"]
        return await binding.handler(None, binding.params_type.model_validate(request(key, cursor)["params"]))

    def emit(i):
        hub._on_batch("default", [dict(id=i, kind="completed", task_id="t_example",
                                       run_id=3, created_at=clock[0])], i)

    def received():
        return [event["data"]["cursor"] for event in inbox.values()]

    store, sender, hub, methods = reopen()
    try:
        first = await register(SECRET)
        sid = first["id"]
        assert store.get(sid).expires_at == NOW + 4000
        assert store.get(sid).refresh_before == NOW + 3700
        assert first["refreshBefore"] == "2023-11-14T23:15:00Z"
        emit(1)
        await hub.drain()
        assert received() == [1]

        # Verification cache expired; failed renewal must leave the old grant intact.
        clock[0] = NOW + 3650
        available = False
        with pytest.raises(MCPError):
            await register(ROTATED, "default:1")
        assert store.get(sid).expires_at == NOW + 4000
        assert store.get(sid).secret == SECRET
        assert not store.get(sid).revoked
        emit(2)
        await hub.drain()
        assert received() == [1]

        clock[0] = NOW + 3700
        available = True
        renewed = await register(ROTATED, "default:1")
        assert renewed["id"] == sid
        assert store.get(sid).expires_at == NOW + 7700
        assert renewed["refreshBefore"] == "2023-11-15T00:16:40Z"
        assert store.get(sid).active_secrets(clock[0]) == [ROTATED, SECRET]
        await hub.drain()
        assert received() == [1, 2]
        assert len(calls[-1][2].split()) == 2

        await sender.aclose()
        clock[0] = NOW + 4100
        store, sender, hub, methods = reopen()
        assert store.get(sid).expires_at == NOW + 7700
        assert store.get(sid).active_secrets(clock[0]) == [ROTATED]
        emit(3)
        await hub.drain()
        assert received() == [1, 2, 3]
        assert len(calls[-1][2].split()) == 1

        # After expiry, retained rows still exist, but no delivery may occur.
        clock[0] = NOW + 7700 - 1
        emit(4)
        assert store.pending(sid)
        clock[0] = NOW + 7701
        emit(5)
        await hub.drain()
        assert received() == [1, 2, 3]
        assert store.get(sid).revoked
        assert not store.pending(sid)
        await sender.aclose()
        store, sender, hub, methods = reopen()
        recovered = await register(ROTATED, "default:3")
        assert recovered["id"] == sid
        assert recovered["truncated"] is False
        await hub.drain()
        assert received() == [1, 2, 3, 4, 5]
        binding = methods["events/unsubscribe"]
        stop = client.unsubscribe(2, request(ROTATED))
        await binding.handler(None, binding.params_type.model_validate(stop["params"]))
        emit(6)
        await hub.drain()
        assert received() == [1, 2, 3, 4, 5]
    finally:
        await sender.aclose()



def test_create_watch_plan_keeps_original_checkpoint_and_rejects_stale_identity():
    state = {"ok": True, "board": "default", "cursor": 5, "generation": 1}
    plan = client.prepare_create_watch(state, board="default", idempotency_key="fixture-key",
                                       create_arguments={"title": "Fixture"})
    assert plan["create_arguments"] == {"title": "Fixture", "board": "default",
                                         "idempotency_key": "fixture-key"}
    task = {"id": "t_example", "idempotency_key": "fixture-key"}
    retried = {"task_id": "t_example", "task": task, "events_board": "default",
               "events_cursor": 7, "events_generation": 1}
    current = state | {"cursor": 10}
    args = dict(plan=plan, create_result=retried, current_board_state=current,
                name="kanban.task.completed", url="https://receiver.example/hook", secret=SECRET)
    request = client.subscribe_created(1, **args)
    assert request["params"]["cursor"] == "default:5"
    assert request["params"]["arguments"] == {"board": "default", "task_id": "t_example"}
    for overrides in ({"events_generation": 2}, {"events_board": "other"},
                      {"events_cursor": 4}, {"task_id": "t_wrong"},
                      {"task": task | {"idempotency_key": "wrong"}}):
        with pytest.raises(ValueError, match="reconcile"):
            client.subscribe_created(1, **(args | {"create_result": retried | overrides}))
    with pytest.raises(ValueError, match="reconcile"):
        client.subscribe_created(1, **(args | {"current_board_state": current | {"generation": 2}}))
    with pytest.raises(ValueError):
        client.prepare_create_watch(state, board="other", idempotency_key="fixture-key",
                                     create_arguments={"title": "Fixture"})


@pytest.mark.anyio
@pytest.mark.parametrize("truncate", [False, True])
async def test_native_create_watch_fast_completion_lost_response_and_retry(hermes, tmp_path, monkeypatch, truncate):
    """Real create tool, simulated sequential upstream key reuse, then native replay."""
    from mcp import Client
    from hermes_kanban_mcp.client import HermesClient
    from hermes_kanban_mcp.server import build_server
    from tests.conftest import call
    store = SubscriberStore(str(tmp_path / "store.json"))
    inbox = {}
    sid = None

    def accept(event):
        inbox.setdefault(event["eventId"], event)
        return True

    def receiver_handler(request):
        status, body = receiver.receive(request.headers, request.content, secrets=[SECRET],
                                        board="default", task_id=created_id,
                                        event_name="kanban.task.completed", accept=accept,
                                        subscription_id=sid, now=NOW)
        return httpx.Response(status, json=body)

    sender = WebhookSender(store=store, inner_transport=httpx.MockTransport(receiver_handler),
                           resolver=lambda host, port: [(2, 1, 6, "", ("93.184.216.34", 0))],
                           clock=lambda: NOW)
    hub = EventHub(store, boards=("default",), base_url="http://fixture.invalid", sender=sender)
    hub._on_batch("default", [{"id": 5, "kind": "created", "task_id": "t_previous",
                               "created_at": NOW}], 5)
    created_id = None
    saved_response = None
    create_calls = 0

    def create_handler(request):
        nonlocal created_id, saved_response, create_calls
        if request.method == "POST" and request.url.path.endswith("/tasks"):
            create_calls += 1
            assert json.loads(request.content)["idempotency_key"] == "unique-test-key"
            # Current upstream's sequential non-archived-key reuse contract.
            # Do not simulate an unsupported atomic concurrent-create guarantee.
            if saved_response is not None:
                return httpx.Response(200, json=saved_response)
            result = hermes._handle(request)
            saved_response = result.json()
            created_id = saved_response["task"]["id"]
            hermes.tasks[created_id]["status"] = "done"
            saved_response["task"]["status"] = "done"
            hub._on_batch("default", [
                {"id": 6, "kind": "created", "task_id": created_id, "created_at": NOW},
                {"id": 7, "kind": "completed", "task_id": created_id,
                 "created_at": NOW, "run_id": 7},
                {"id": 8, "kind": "completed", "task_id": "t_unrelated", "created_at": NOW},
            ], 8)
            return result
        return hermes._handle(request)

    http = HermesClient("http://hermes.test", token=hermes.token,
                        transport=httpx.MockTransport(create_handler))
    try:
        async with Client(build_server(http, events=hub)) as sdk:
            err, before = await call(sdk, "kanban_events_list", {"board": "default"})
            assert not err
            plan = client.prepare_create_watch(before, board="default", idempotency_key="unique-test-key",
                                               create_arguments={"title": "Fixture", "assignee": "fixture-worker"})
            # Simulate durable caller storage and a response lost after commit.
            plan = json.loads(json.dumps(plan))
            err, original = await call(sdk, "kanban_create_task", plan["create_arguments"])
            assert not err and original["events_cursor"] == 5
            err, reused = await call(sdk, "kanban_create_task", plan["create_arguments"])
            assert not err and reused["task_id"] == created_id
            assert reused["events_cursor"] == 8 and create_calls == 2
            assert len([t for t in hermes.tasks.values() if t.get("idempotency_key") == "unique-test-key"]) == 1
            if truncate:
                monkeypatch.setattr(store_module, "POLL_LOG_MAX", 2)
                hub._on_batch("default", [
                    {"id": 9, "kind": "completed", "task_id": "t_unrelated", "created_at": NOW},
                    {"id": 10, "kind": "completed", "task_id": "t_unrelated", "created_at": NOW},
                ], 10)
            err, current = await call(sdk, "kanban_events_list", {"board": "default"})
            assert not err
            request = client.subscribe_created(1, plan=plan, create_result=reused,
                                               current_board_state=current, name="kanban.task.completed",
                                               url="https://receiver.example/hook", secret=SECRET,
                                               credential="fixture-only")
            assert request["params"]["cursor"] == "default:5"
            ext = KanbanEventsExtension(hub, credentials={"fixture": "fixture-only"}, sender=sender)
            methods = {m.method: m for m in ext.methods()}
            binding = methods["events/subscribe"]
            first = await binding.handler(None, binding.params_type.model_validate(request["params"]))
            sid = first["id"]
            assert first["truncated"] is truncate
            assert first["replay"]["queued"] == (0 if truncate else 1)
            await hub.drain()
            assert [event["data"]["cursor"] for event in inbox.values()] == ([] if truncate else [7])
            if truncate:
                # A successful registration is not evidence of completion receipt.
                # The caller must reconcile canonically instead of claiming replay worked.
                err, canonical = await call(sdk, "kanban_show", {"task_id": created_id, "board": "default"})
                assert not err and canonical["task"]["status"] == "done"
            duplicate = await binding.handler(None, binding.params_type.model_validate(request["params"]))
            assert duplicate["id"] == sid and duplicate["replay"]["queued"] == 0
            stop = client.unsubscribe(2, request)
            binding = methods["events/unsubscribe"]
            await binding.handler(None, binding.params_type.model_validate(stop["params"]))
            assert store.get(sid).revoked
    finally:
        await sender.aclose()
        await http.aclose()



def test_durable_notification_inbox_retries_restart_and_scoped_holds(tmp_path):
    path = str(tmp_path / "client-inbox.sqlite3")
    clock = [NOW]
    def reopen():
        return inbox_module.DurableInbox(path, noise_limit=2, clock=lambda: clock[0])

    inbox = reopen()
    def deliver(row, kind="commented", task="t_example", grant="direct"):
        value = make_envelope("default", {"id": row, "kind": kind, "task_id": task,
                                          "created_at": NOW, "run_id": 1})
        h, b = signed(value)
        code, _ = receive(h, b, event_name=value["name"], task_id=None,
                          accept=lambda payload: inbox.accept(grant, payload))
        return code, value["eventId"]

    code, first = deliver(1)
    assert code == 200
    assert deliver(1)[0] == 200
    assert len(inbox.pending("direct")) == 1
    trace = inbox.pending("direct")[0]["trace_id"]
    assert inbox.acknowledge("direct", first)
    inbox = reopen()
    assert deliver(1)[0] == 200  # signed retry after receiver restart
    assert inbox.pending("direct") == []
    assert not inbox.acknowledge("direct", first)

    assert deliver(2)[0] == 200
    assert deliver(3)[0] == 200
    assert deliver(4, kind="completed", task="t_child")[0] == 200
    assert deliver(5, kind="completed", task="t_example")[0] == 200
    assert deliver(6, task="t_other")[0] == 200
    result = inbox.pending("direct")
    by_cursor = {entry["event"]["data"]["cursor"]: entry for entry in result}
    assert by_cursor[2]["disposition"] == "notification_only"
    assert by_cursor[3]["disposition"] == "held_for_review"
    assert all(by_cursor[i]["disposition"] == "notification_only" for i in (4, 5, 6))
    assert deliver(1, grant="other")[0] == 200
    assert inbox.pending("other")[0]["trace_id"] != trace  # separate grant, not globally deduped
    assert len(result) == 5  # held notifications remain visible
    assert deliver(7, kind="claimed")[0] == 200  # run noise shares the scoped budget
    assert inbox.pending("direct")[-1]["disposition"] == "held_for_review"
    clock[0] += 61
    assert deliver(8, kind="commented")[0] == 200
    assert inbox.pending("direct")[-1]["disposition"] == "notification_only"
    result = inbox.pending("direct")
    inbox = reopen()
    assert inbox.pending("direct") == result
    # Bad signature cannot create a receipt or spend the noise budget.
    h, body = signed(envelope())
    assert receive(h, body + b" ", accept=lambda event: inbox.accept("direct", event))[0] == 401
    assert inbox.pending("direct") == result


def test_durable_inbox_capacity_returns_retry_and_only_prunes_acknowledged(tmp_path):
    now = [NOW]
    inbox = inbox_module.DurableInbox(str(tmp_path / "inbox.sqlite3"), max_records=2,
                                      retention_seconds=10, clock=lambda: now[0])
    def event(row):
        return make_envelope("default", {"id": row, "kind": "completed",
                                          "task_id": "t_example", "created_at": NOW})
    for i in (1, 2):
        h, b = signed(event(i))
        assert receive(h, b, accept=lambda value: inbox.accept("fixture", value))[0] == 200
    h, b = signed(event(3))
    assert receive(h, b, accept=lambda value: inbox.accept("fixture", value))[0] == 503
    assert inbox.acknowledge("fixture", event(1)["eventId"])
    now[0] += 11
    assert inbox.accept("fixture", event(3))
    assert [x["event"]["data"]["cursor"] for x in inbox.pending("fixture")] == [2, 3]
    assert inbox.accept("fixture", event(3))
    assert not inbox.accept("fixture", event(4))  # unacknowledged rows are never evicted



def test_durable_inbox_concurrent_duplicate_receipts(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    path = str(tmp_path / "receipts.sqlite3")
    inbox = inbox_module.DurableInbox(path, noise_limit=1)
    event = envelope(kind="commented")
    # The receiver has validated each retry; concurrent writes must not
    # create multiple receipts or inflate the per-task noise count.
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert all(pool.map(lambda _: inbox.accept("fixture", event), range(12)))
    assert len(inbox.pending("fixture")) == 1
    assert inbox.pending("fixture")[0]["disposition"] == "notification_only"
    second = make_envelope("default", {"id": 13, "kind": "commented",
                                        "task_id": "t_example", "created_at": NOW})
    assert inbox.accept("fixture", second)
    assert inbox.pending("fixture")[-1]["disposition"] == "held_for_review"
