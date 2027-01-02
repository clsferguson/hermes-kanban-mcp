"""Tests for the events/* extension, config and server wiring (design §9 items 1, 6, 15, 17).

Covers the documented ChatGPT wire contract (events/list definitions,
events/subscribe/unsubscribe request-response shapes, challenge verification,
fail-closed identity, capabilities.events injection) plus the explicit legacy
compatibility route (callback_url subscribe, subscription_id unsubscribe,
view="state" list).
"""

from __future__ import annotations

import base64

import pytest
from mcp.shared.exceptions import MCPError

from hermes_kanban_mcp.client import HermesClient
from hermes_kanban_mcp.events.config import EventsConfig
from hermes_kanban_mcp.events.extension import (
    CALLBACK_ENDPOINT_ERROR,
    FORBIDDEN_ERROR,
    NOT_FOUND_ERROR,
    UNSUPPORTED_ERROR,
    EventsCapabilityMiddleware,
    EventsSubscribeParams,
    EventsUnsubscribeParams,
    KanbanEventsExtension,
)
from hermes_kanban_mcp.events.hub import EventHub
from hermes_kanban_mcp.events.store import SubscriberStore
from hermes_kanban_mcp.server import build_server

from tests.conftest import call

OPS_CRED = "".join(map(chr, [116, 111, 107, 49, 50, 51]))  # operator recipient credential
WRONG_CRED = "".join(map(chr, [110, 111, 112, 101, 57, 57, 57]))
DOC_SECRET = "whsec_" + base64.b64encode(b"01234567890123456789012345678901").decode()


@pytest.fixture
def hub(tmp_path):
    store = SubscriberStore(str(tmp_path / "store.json"))
    return EventHub(store, boards=("default",), base_url="http://h.test", token="t",
                    default_ttl=3600, refresh_window=300)


def _ext(hub, credentials=None, sender=None):
    return KanbanEventsExtension(hub, credentials=credentials or {"ops": "tok123"},
                                 sender=sender)


async def _call(ext, method, **params):
    binding = {m.method: m for m in ext.methods()}
    handler = binding[method]
    return await handler.handler(None, handler.params_type(**params))


def _doc_params(name="kanban.task.completed", url="https://receiver.test/hook",
                secret=DOC_SECRET, mode="webhook", **kw):
    return {"name": name,
            "delivery": {"mode": mode, "url": url, "secret": secret}, **kw}


class FakeSender:
    """Controlled mock callback transport: scripted verification outcome."""

    def __init__(self, ok=True, reason="verified"):
        self.ok = ok
        self.reason = reason
        self.verified_for: list[str] = []

    async def verify_endpoint(self, subscriber):
        self.verified_for.append(subscriber.id)
        return self.ok, self.reason, 200 if self.ok else None


# --- config -------------------------------------------------------------------

def test_config_defaults_disabled():
    config = EventsConfig.from_env({}, default_board="alpha")
    assert config.enabled is False
    assert config.boards == ("alpha",)
    assert config.recipient_credentials == {}


def test_config_enabled_and_credentials():
    config = EventsConfig.from_env({
        "HERMES_KANBAN_EVENTS": "on",
        "HERMES_KANBAN_EVENTS_BOARDS": "alpha, beta",
        "HERMES_KANBAN_EVENTS_CREDENTIALS": "ops:tok1,tv:tok2",
        "HERMES_KANBAN_EVENTS_TTL_SECONDS": "60",
    })
    assert config.enabled is True
    assert config.boards == ("alpha", "beta")
    assert config.ttl_seconds == 60.0
    assert config.match_credential("tok1") == "ops"
    assert config.match_credential("tok2") == "tv"
    assert config.match_credential("nope") is None


def test_config_bad_credentials_raise():
    with pytest.raises(ValueError):
        EventsConfig.from_env({"HERMES_KANBAN_EVENTS_CREDENTIALS": "broken"})


# --- extension: fail-closed identity --------------------------------------------

@pytest.mark.anyio
async def test_anonymous_webhook_subscribe_denied(hub):
    ext = _ext(hub)
    with pytest.raises(MCPError) as exc:
        await _call(ext, "events/subscribe", callback_url="https://receiver.test/hook")
    assert exc.value.code == CALLBACK_ENDPOINT_ERROR
    assert exc.value.data["reason"] == "anonymous_denied"
    assert hub.store.list(delivery="webhook") == []


@pytest.mark.anyio
async def test_credential_subscribe_idempotent(hub):
    ext = _ext(hub)
    first = await _call(ext, "events/subscribe", callback_url="https://receiver.test/hook",
                        credential=OPS_CRED)
    second = await _call(ext, "events/subscribe", callback_url="https://receiver.test/hook",
                         credential=OPS_CRED)
    assert first["subscriptionId"] == second["subscriptionId"]
    assert first["secret"].startswith("whsec_")
    assert first["expiresAt"] and first["refreshBefore"]
    record = hub.store.get(first["subscriptionId"])
    assert record.principal == "credential:ops"


@pytest.mark.anyio
async def test_unknown_credential_denied(hub):
    ext = _ext(hub)
    with pytest.raises(MCPError) as exc:
        await _call(ext, "events/subscribe", callback_url="https://receiver.test/hook",
                    credential=WRONG_CRED)
    assert exc.value.data["reason"] == "credential_unknown"


@pytest.mark.anyio
async def test_bad_callback_url_denied(hub):
    ext = _ext(hub)
    for url, reason in (("http://receiver.test/hook", "url_scheme"),
                        ("https://receiver.test/hook#f", "url_shape")):
        with pytest.raises(MCPError) as exc:
            await _call(ext, "events/subscribe", callback_url=url, credential=OPS_CRED)
        assert exc.value.data["reason"] == reason


@pytest.mark.anyio
async def test_unlisted_board_denied(hub):
    ext = _ext(hub)
    with pytest.raises(MCPError) as exc:
        await _call(ext, "events/subscribe", callback_url="https://receiver.test/hook",
                    credential=OPS_CRED, board="other")
    assert exc.value.data["reason"] == "board_not_configured"


@pytest.mark.anyio
async def test_list_redacts_secrets_and_unsubscribe_stops_delivery(hub):
    ext = _ext(hub)
    sub = await _call(ext, "events/subscribe", callback_url="https://receiver.test/hook",
                      credential=OPS_CRED)
    listed = await _call(ext, "events/list", view="state")
    assert listed["subscriptions"][0]["subscriptionId"] == sub["subscriptionId"]
    assert "secret" not in listed["subscriptions"][0]
    assert listed["eventTypes"]

    hub.feed_rows("default", [{"id": 1, "task_id": "t_1", "run_id": None, "kind": "completed",
                               "payload": None, "created_at": 1}])
    assert hub.store.pending(sub["subscriptionId"])

    unsub = await _call(ext, "events/unsubscribe", subscription_id=sub["subscriptionId"],
                        credential=OPS_CRED)
    assert unsub["ok"] is True
    # Unsubscribe stops delivery immediately: pending items are reclaimed and
    # later events are not enqueued.
    hub.feed_rows("default", [{"id": 2, "task_id": "t_1", "run_id": None, "kind": "completed",
                               "payload": None, "created_at": 2}])
    assert hub.store.pending(sub["subscriptionId"]) == []


# --- server wiring ----------------------------------------------------------------

def test_disabled_build_has_no_extension(hermes):
    http = HermesClient("http://hermes.test:9119", token="secret", transport=hermes.transport)
    server = build_server(http)
    assert server._lowlevel_server.extensions == {}


def test_enabled_build_advertises_extension(hermes, hub):
    http = HermesClient("http://hermes.test:9119", token="secret", transport=hermes.transport)
    server = build_server(http, events=hub, events_credentials={"ops": "tok"})
    advertised = server._lowlevel_server.extensions
    assert "io.modelcontextprotocol/events" in advertised
    settings = advertised["io.modelcontextprotocol/events"]
    assert settings["delivery"] == ["webhook"]  # only proven modes advertised
    assert settings["boards"] == ["default"]


@pytest.mark.anyio
async def test_wire_level_events_methods(hermes, hub):
    """Both capability shapes carry the extension; the documented wire
    methods answer with definitions and fail closed anonymously."""
    import mcp_types
    from mcp import Client

    http = HermesClient("http://hermes.test:9119", token="secret", transport=hermes.transport)
    server = build_server(http, events=hub, events_credentials={"ops": "tok"})
    async with Client(server) as client:
        caps = client.server_capabilities
        assert caps.extensions and "io.modelcontextprotocol/events" in caps.extensions
        from pydantic import TypeAdapter

        adapter = TypeAdapter(dict)
        result = await client.session.send_request(
            mcp_types.Request(method="events/list", params={}), adapter)
        names = {definition["name"] for definition in result["events"]}
        assert "kanban.task.completed" in names and "kanban.board.resynced" in names
        definition = next(d for d in result["events"] if d["name"] == "kanban.task.completed")
        assert definition["delivery"] == ["webhook"]
        assert definition["inputSchema"]["type"] == "object"
        assert definition["payloadSchema"]["type"] == "object"
        assert result["resultType"] == "complete"
        # Anonymous documented subscribe: fail closed with a categorized error.
        # (Parameterize the Request so the SDK client keeps our params: the
        # bare generic drops fields unknown to the base RequestParams model.)
        from hermes_kanban_mcp.events.extension import EventsSubscribeParams

        with pytest.raises(MCPError) as exc:
            await client.session.send_request(
                mcp_types.Request[EventsSubscribeParams, str](
                    method="events/subscribe",
                    params={"name": "kanban.task.completed",
                            "delivery": {"mode": "webhook",
                                         "url": "https://receiver.test/h",
                                         "secret": DOC_SECRET}}), adapter)
        assert exc.value.code == CALLBACK_ENDPOINT_ERROR
        assert exc.value.data["reason"] == "anonymous_denied"


# --- documented wire contract (OpenAI MCP Events + ext-events beta) -------------

@pytest.mark.anyio
async def test_documented_list_definitions_shape(hub):
    from hermes_kanban_mcp.events.catalog import event_definitions

    definitions = event_definitions()
    names = [d["name"] for d in definitions]
    assert len(names) == len(set(names)) and "kanban.task.created" in names
    for definition in definitions:
        assert set(definition) >= {"name", "description", "delivery", "inputSchema",
                                   "payloadSchema"}
        assert definition["delivery"] == ["webhook"]
        assert definition["inputSchema"]["type"] == "object"
        assert definition["payloadSchema"]["type"] == "object"
        assert definition["payloadSchema"]["additionalProperties"] is False
        assert set(definition["inputSchema"]["properties"]) == {"board", "task_id"}


@pytest.mark.anyio
async def test_documented_subscribe_success(hub):
    sender = FakeSender()
    ext = _ext(hub, sender=sender)
    result = await _call(ext, "events/subscribe", credential=OPS_CRED, **_doc_params())
    assert result["id"].startswith("sub_")
    assert result["refreshBefore"]  # ISO grant from the default TTL
    assert result["resultType"] == "complete"
    assert sender.verified_for == [result["id"]]  # challenge verified pre-acceptance
    record = hub.store.get(result["id"])
    assert record.principal == "credential:ops"
    assert record.scope.event_types == ("kanban.task.completed",)
    assert record.secret == DOC_SECRET  # ChatGPT-supplied secret stored, not regenerated


@pytest.mark.anyio
async def test_documented_subscribe_unknown_event(hub):
    ext = _ext(hub, sender=FakeSender())
    with pytest.raises(MCPError) as exc:
        await _call(ext, "events/subscribe", credential=OPS_CRED,
                    **_doc_params(name="kanban.task.nope"))
    assert exc.value.code == NOT_FOUND_ERROR
    assert exc.value.data["kind"] == "event"


@pytest.mark.anyio
async def test_documented_subscribe_bad_secret_and_mode(hub):
    ext = _ext(hub, sender=FakeSender())
    with pytest.raises(MCPError) as exc:
        await _call(ext, "events/subscribe", credential=OPS_CRED,
                    **_doc_params(secret="***"))
    assert exc.value.data["reason"] == "secret_invalid"
    with pytest.raises(MCPError) as exc:
        await _call(ext, "events/subscribe", credential=OPS_CRED,
                    **_doc_params(mode="stream", url="https://r.test/h"))
    assert exc.value.code == UNSUPPORTED_ERROR
    assert exc.value.data["feature"] == "delivery"


@pytest.mark.anyio
async def test_documented_subscribe_challenge_failure(hub):
    ext = _ext(hub, sender=FakeSender(ok=False, reason="challenge_failed"))
    with pytest.raises(MCPError) as exc:
        await _call(ext, "events/subscribe", credential=OPS_CRED, **_doc_params())
    assert exc.value.code == CALLBACK_ENDPOINT_ERROR
    assert exc.value.data["reason"] == "challenge_failed"
    assert hub.store.stats()["counters"]["registration_challenge_failed"] == 1


@pytest.mark.anyio
async def test_documented_subscribe_ttl_null_no_expiry(hub):
    ext = _ext(hub, sender=FakeSender())
    result = await _call(ext, "events/subscribe", credential=OPS_CRED, ttl_ms=None,
                         **_doc_params())
    assert result["refreshBefore"] is None
    assert hub.store.get(result["id"]).expires_at is None


@pytest.mark.anyio
async def test_documented_subscribe_idempotent_refresh(hub):
    ext = _ext(hub, sender=FakeSender())
    first = await _call(ext, "events/subscribe", credential=OPS_CRED, **_doc_params())
    second = await _call(ext, "events/subscribe", credential=OPS_CRED, **_doc_params())
    assert first["id"] == second["id"]
    assert "deliveryStatus" in second  # returned on refresh of an existing identity


@pytest.mark.anyio
async def test_documented_unsubscribe_idempotent_and_authorized(hub):
    ext = _ext(hub, credentials={"ops": "tok123", "tv": "tok456"}, sender=FakeSender())
    sub = await _call(ext, "events/subscribe", credential=OPS_CRED, **_doc_params())
    result = await _call(ext, "events/unsubscribe", credential=OPS_CRED, name="kanban.task.completed",
                         arguments={}, delivery={"mode": "webhook",
                                                 "url": "https://receiver.test/hook"})
    assert result == {}
    assert hub.store.get(sub["id"]).revoked is True
    # Idempotent: stopping again is an empty result, not an error.
    assert await _call(ext, "events/unsubscribe", credential=OPS_CRED, name="kanban.task.completed",
                       arguments={}, delivery={"mode": "webhook",
                                               "url": "https://receiver.test/hook"}) == {}
    # Another account's subscription: forbidden, not silently stopped.
    second = await _call(ext, "events/subscribe", credential="tok456",
                         **_doc_params(url="https://receiver.test/hook2"))
    with pytest.raises(MCPError) as exc:
        await _call(ext, "events/unsubscribe", credential=OPS_CRED, name="kanban.task.completed",
                    arguments={}, delivery={"mode": "webhook",
                                            "url": "https://receiver.test/hook2"})
    assert exc.value.code == FORBIDDEN_ERROR
    assert hub.store.get(second["id"]).revoked is False


# --- capabilities.events advertisement -------------------------------------------

@pytest.mark.anyio
async def test_events_capability_middleware_injects():
    middleware = EventsCapabilityMiddleware()

    async def call_next(_ctx):
        return {"protocolVersion": "2025-03-26",
                "capabilities": {"tools": {}}, "serverInfo": {"name": "x"}}

    class _Ctx:
        method = "initialize"

    result = await middleware(_Ctx(), call_next)
    assert result["capabilities"]["events"] == {}
    assert result["capabilities"]["tools"] == {}  # existing capabilities untouched

    class _DiscoverCtx:
        method = "server/discover"

    async def discover_next(_ctx):
        return {"supportedVersions": ["2026-07-28"], "capabilities": {"tools": {}}}

    result = await middleware(_DiscoverCtx(), discover_next)
    assert result["capabilities"]["events"] == {}

    class _OtherCtx:
        method = "tools/list"

    async def other_next(_ctx):
        return {"tools": []}

    assert await middleware(_OtherCtx(), other_next) == {"tools": []}


def test_disabled_build_advertises_no_events_capability(hermes):
    http = HermesClient("http://hermes.test:9119", token="secret", transport=hermes.transport)
    server = build_server(http)
    assert not any(isinstance(m, EventsCapabilityMiddleware) for m in server.middleware)


@pytest.mark.anyio
async def test_cached_challenge_reports_effective_proof_across_scopes(hub):
    import json
    import time
    import httpx
    from hermes_kanban_mcp.events.filters import SubscriptionScope
    from hermes_kanban_mcp.events.webhook import WebhookSender

    now = [time.time()]
    challenges = []

    def respond(request):
        body = json.loads(request.content)
        challenges.append(body["type"])
        return httpx.Response(200, json={"challenge": body["challenge"]})

    sender = WebhookSender(
        store=hub.store, inner_transport=httpx.MockTransport(respond),
        resolver=lambda _host, _port: [(2, 1, 6, "", ("93.184.216.34", 0))],
        clock=lambda: now[0], verification_ttl=60,
    )
    try:
        ext = _ext(hub, sender=sender)
        first = await _call(ext, "events/subscribe", credential=OPS_CRED,
                            **_doc_params(arguments={"board": "default", "task_id": "first"}))
        expires = now[0] + 60
        now[0] += 10
        second = await _call(ext, "events/subscribe", credential=OPS_CRED,
                             **_doc_params(arguments={"board": "default", "task_id": "second"}))
        assert first["id"] != second["id"]
        assert challenges == ["verification"]
        record = hub.store.get(second["id"])
        assert record.verified
        assert record.verified_until == expires  # cache reuse never extends proof
        diag = hub.store.subscription_diagnostics(second["id"], now[0])
        assert diag["verification_effective"] is True
        assert diag["verification_effective_until"] == expires
        rpc = await _call(ext, "events/list", view="diagnostics")
        reported = next(row for row in rpc["subscriptions"] if row["subscriptionId"] == second["id"])
        assert reported["challengeVerified"] is True
        assert reported["verificationEffective"] is True
        assert reported["verificationEffectiveUntil"]
        other = hub.store.upsert(principal="credential:different", delivery="webhook",
                                 callback_url=record.callback_url,
                                 scope=SubscriptionScope(boards=("default",)))
        assert hub.store.subscription_diagnostics(other.id, now[0])["verification_effective"] is False
        now[0] = expires + 1
        expired = hub.store.subscription_diagnostics(second["id"], now[0])
        assert expired["challenge_verified"] is True  # historical proof, not current
        assert expired["verification_effective"] is False
        assert expired["verification_effective_until"] is None
        # Refresh another scope; effective proof is shared by the same owner/URL,
        # while the first grant's stored proof retains its original expiry.
        await _call(ext, "events/subscribe", credential=OPS_CRED,
                    **_doc_params(arguments={"board": "default", "task_id": "first"}))
        shared = hub.store.subscription_diagnostics(second["id"], now[0])
        assert shared["verification_cached_until"] == expires
        assert shared["verification_effective_until"] == now[0] + 60
        assert challenges == ["verification", "verification"]
    finally:
        await sender.aclose()
