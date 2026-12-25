"""Tests for the events/* extension, config and server wiring (design §9 items 1, 6, 15, 17)."""

from __future__ import annotations

import pytest
from mcp.shared.exceptions import MCPError

from hermes_kanban_mcp.client import HermesClient
from hermes_kanban_mcp.events.config import EventsConfig
from hermes_kanban_mcp.events.extension import (
    CALLBACK_ENDPOINT_ERROR,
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


@pytest.fixture
def hub(tmp_path):
    store = SubscriberStore(str(tmp_path / "store.json"))
    return EventHub(store, boards=("default",), base_url="http://h.test", token="t",
                    default_ttl=3600, refresh_window=300)


def _ext(hub, credentials=None):
    return KanbanEventsExtension(hub, credentials=credentials or {"ops": "tok123"})


async def _call(ext, method, **params):
    binding = {m.method: m for m in ext.methods()}
    handler = binding[method]
    return await handler.handler(None, handler.params_type(**params))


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
    listed = await _call(ext, "events/list")
    assert listed["subscriptions"][0]["subscriptionId"] == sub["subscriptionId"]
    assert "secret" not in listed["subscriptions"][0]
    assert listed["eventTypes"]

    hub.feed_rows("default", [{"id": 1, "task_id": "t_1", "run_id": None, "kind": "completed",
                               "payload": None, "created_at": 1}])
    assert hub.store.pending(sub["subscriptionId"])

    unsub = await _call(ext, "events/unsubscribe", subscription_id=sub["subscriptionId"])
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
    """Both capability shapes carry the extension; the wire methods answer."""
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
        assert result["boards"] == ["default"]
        with pytest.raises(MCPError):
            await client.session.send_request(
                mcp_types.Request(method="events/subscribe",
                                  params={"callback_url": "https://receiver.test/h"}), adapter)