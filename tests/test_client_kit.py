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

from hermes_kanban_mcp.events.envelope import make_envelope, make_resync_envelope
from hermes_kanban_mcp.events.extension import EventsSubscribeParams, EventsUnsubscribeParams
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
