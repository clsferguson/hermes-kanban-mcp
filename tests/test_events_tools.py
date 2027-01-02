"""Tests for the event tool pair + policy/annotation parity (design §9 items 1, 16)."""

from __future__ import annotations

import pytest

from hermes_kanban_mcp.client import HermesClient
from hermes_kanban_mcp.events.hub import EventHub
from hermes_kanban_mcp.events.store import SubscriberStore, generate_secret
from hermes_kanban_mcp.server import TOOL_CATEGORIES, build_server

from tests.conftest import call


@pytest.fixture
def hub(tmp_path):
    store = SubscriberStore(str(tmp_path / "store.json"))
    return EventHub(store, boards=("default",), base_url="http://h.test", token="t")


def test_default_surface_unchanged(hermes):
    """Disabled (default): exactly the full catalogue (base tools + guides), no event tools."""
    http = HermesClient("http://hermes.test:9119", token="secret", transport=hermes.transport)
    server = build_server(http)
    names = set(server.kanban_all_tool_specs)
    assert len(names) == len(TOOL_CATEGORIES)
    assert "kanban_events_list" not in names and "kanban_events_poll" not in names


def test_events_tools_additive_and_policed(hermes, hub):
    http = HermesClient("http://hermes.test:9119", token="secret", transport=hermes.transport)
    server = build_server(http, events=hub)
    names = set(server.kanban_all_tool_specs)
    assert names == set(build_server(HermesClient("http://x")).kanban_all_tool_specs) | {
        "kanban_events_list", "kanban_events_poll"}
    assert len(server.kanban_tool_specs) == len(TOOL_CATEGORIES) + 2
    for name in ("kanban_events_list", "kanban_events_poll"):
        spec = server.kanban_all_tool_specs[name]
        assert spec.read_only and spec.idempotent


def test_events_tools_honour_exclude_policy(hermes, hub):
    http = HermesClient("http://hermes.test:9119", token="secret", transport=hermes.transport)
    server = build_server(http, events=hub, disabled=["kanban_events_*"])
    assert "kanban_events_list" not in server.kanban_tool_specs
    assert len(server.kanban_tool_specs) == len(TOOL_CATEGORIES)


@pytest.mark.anyio
async def test_poll_and_list_tools_end_to_end(hermes, hub):
    http = HermesClient("http://hermes.test:9119", token="secret", transport=hermes.transport)
    server = build_server(http, default_author="test-agent", events=hub)
    from mcp import Client

    async with Client(server) as client:
        # Feed the hub directly (mock stream): one heartbeat (suppressed) + one completed.
        hub.feed_rows("default", [
            {"id": 1, "task_id": "t_0001", "run_id": None, "kind": "heartbeat",
             "payload": None, "created_at": 1},
            {"id": 2, "task_id": "t_0001", "run_id": None, "kind": "completed",
             "payload": {"summary": "ok"}, "created_at": 2},
        ])
        is_err, listing = await call(client, "kanban_events_list")
        assert not is_err
        assert listing["ok"] is True
        assert listing["cursor"] == 2
        assert "kanban.task.completed" in listing["event_types"]
        assert listing["boards"] == ["default"]

        is_err, polled = await call(client, "kanban_events_poll", {"since": None})
        assert not is_err
        assert [e["name"] for e in polled["events"]] == ["kanban.task.completed"]
        assert polled["next_cursor"] == 2
        assert polled["truncated"] is False
        assert polled["nextPollMs"] >= 1000

        # Cursor outside the retained window -> truncated (heartbeat id=1 was
        # suppressed, so the log starts at id=2).
        is_err, stale = await call(client, "kanban_events_poll", {"since": 0})
        assert not is_err and stale["truncated"] is True

        # Scoped poll: task filter excludes the event.
        is_err, scoped = await call(client, "kanban_events_poll", {"since": 0, "task_id": "t_other"})
        assert not is_err and scoped["events"] == []

        # Unlisted board rejected.
        is_err, bad = await call(client, "kanban_events_poll", {"board": "nope"})
        assert is_err and "configured event boards" in bad


@pytest.mark.anyio
async def test_create_response_carries_events_cursor(hermes, hub):
    http = HermesClient("http://hermes.test:9119", token="secret", transport=hermes.transport)
    server = build_server(http, default_author="test-agent", events=hub)
    from mcp import Client

    async with Client(server) as client:
        is_err, created = await call(client, "kanban_create", {"title": "race-safe", "board": "default"})
        assert not is_err
        assert created["events_cursor"] == 0  # empty board log
        # Default build: no events_cursor key at all.
        plain = build_server(HermesClient("http://hermes.test:9119", token="secret",
                                          transport=hermes.transport))
        async with Client(plain) as client2:
            is_err, created2 = await call(client2, "kanban_create", {"title": "plain"})
            assert not is_err and "events_cursor" not in created2

@pytest.mark.anyio
@pytest.mark.parametrize("tool_name", ["kanban_create", "kanban_create_task"])
async def test_create_checkpoint_precedes_immediate_completion(hermes, hub, tool_name):
    import httpx
    from mcp import Client

    hub.feed_rows("default", [{"id": 5, "task_id": "previous", "kind": "created",
                               "created_at": 1, "payload": None, "run_id": None}])

    def handle(request):
        response = hermes._handle(request)
        if request.method == "POST" and request.url.path.endswith("/tasks"):
            tid = response.json()["task"]["id"]
            hub.feed_rows("default", [
                {"id": 6, "task_id": tid, "kind": "created", "created_at": 2,
                 "payload": None, "run_id": None},
                {"id": 7, "task_id": tid, "kind": "completed", "created_at": 3,
                 "payload": None, "run_id": None},
            ])
        return response

    http = HermesClient("http://hermes.test", token="secret",
                        transport=httpx.MockTransport(handle))
    async with Client(build_server(http, events=hub)) as client:
        err, created = await call(client, tool_name, {"title": "fast", "board": "default"})
        assert not err, created
        assert created["events_cursor"] == 5
        assert created["events_generation"] == 1
        assert created["events_board"] == "default"
        err, polled = await call(client, "kanban_events_poll", {
            "board": created["events_board"], "since": created["events_cursor"],
            "generation": created["events_generation"], "task_id": created["task_id"],
        })
        assert not err, polled
        assert [e["name"] for e in polled["events"]] == [
            "kanban.task.created", "kanban.task.completed"]


@pytest.mark.anyio
async def test_meta_discovery_covers_optional_event_tools(hermes, hub):
    from mcp import Client

    http = HermesClient("http://hermes.test", token="secret", transport=hermes.transport)
    async with Client(build_server(http, events=hub, meta_tools=True)) as client:
        err, index = await call(client, "kanban_discover", {})
        assert not err and index["ok"], index
        assert index["categories"]["events"]["tools"] == [
            "kanban_events_list", "kanban_events_poll"]
        err, matches = await call(client, "kanban_discover", {"category": "events"})
        assert not err and matches["ok"], matches
        assert {t["name"] for t in matches["tools"]} == {
            "kanban_events_list", "kanban_events_poll"}
        err, result = await call(client, "kanban_call", {"tool": "kanban_events_poll"})
        assert not err and result["ok"], result

    restricted = build_server(HermesClient("http://hermes.test"),
                              events=hub, meta_tools=True, disabled=["kanban_events_*"])
    async with Client(restricted) as client:
        err, index = await call(client, "kanban_discover", {})
        assert not err and "events" not in index["categories"]


@pytest.mark.anyio
@pytest.mark.parametrize("tool_name", ["kanban_create", "kanban_create_task"])
async def test_implicit_create_never_guesses_monitored_board(hermes, hub, tool_name):
    import httpx
    from mcp import Client

    posts = []
    def handle(request):
        if request.method == "POST" and request.url.path.endswith("/tasks"):
            posts.append(request.url.params.get("board"))
        return hermes._handle(request)

    http = HermesClient("http://hermes.test", token=hermes.token, transport=httpx.MockTransport(handle))
    async with Client(build_server(http, events=hub)) as client:
        err, result = await call(client, tool_name, {"title": "implicit"})
        assert not err, result
        assert posts == [None]
        assert not {"events_cursor", "events_board", "events_generation"} & result.keys()

    http = HermesClient("http://hermes.test", token=hermes.token, default_board="default",
                        transport=httpx.MockTransport(handle))
    async with Client(build_server(http, events=hub)) as client:
        err, result = await call(client, tool_name, {"title": "configured"})
        assert not err, result
        assert posts == [None, "default"]
        assert result["events_board"] == "default"


@pytest.mark.anyio
async def test_native_event_schema_and_client_trigger(hermes, hub):
    from mcp import Client
    http = HermesClient("http://hermes.test:9119", token="secret", transport=hermes.transport)
    async with Client(build_server(http, events=hub)) as client:
        err, out = await call(client, "kanban_events_list", {"board": "default", "task_id": "t_example",
                              "native_event": "kanban.task.completed"})
        assert not err, out
        assert out["chatgpt_trigger"] == {
            "event": "kanban.task.completed",
            "params": {"board": "default", "task_id": "t_example"}}
        schema = out["native_event_definition"]["inputSchema"]
        assert schema["additionalProperties"] is False
        assert schema["properties"]["board"]["type"] == "string"
        assert schema["properties"]["task_id"]["type"] == "string"
        err, out = await call(client, "kanban_events_list", {"native_event": "bogus"})
        assert err, out
