"""Bundled workflow guides: MCP resources, the callable fallback tools, and policy behaviour."""

from __future__ import annotations

import re
from importlib import resources

import pytest
from mcp import Client

from hermes_kanban_mcp.client import HermesClient
from hermes_kanban_mcp.events.hub import EventHub
from hermes_kanban_mcp.events.contexts import CallbackContextStore
from hermes_kanban_mcp.events.store import SubscriberStore
from hermes_kanban_mcp.guides import GUIDES_VERSION, TOPICS, build_index, guide_topics, read_guide
from hermes_kanban_mcp.server import build_server
from tests.conftest import call

pytestmark = pytest.mark.anyio

INDEX_URI = "kanban://guides/index"
BASE_TOPICS = {t.topic for t in TOPICS} - {"event-callbacks", "callback-contexts"}


# --- manifest / shipped files -------------------------------------------------

def test_manifest_matches_shipped_files():
    skills = resources.files("hermes_kanban_mcp").joinpath("skills")
    names = sorted(p.name for p in skills.iterdir() if p.name.endswith(".md"))
    assert names == sorted(f"{t.topic}.md" for t in TOPICS)


def test_read_guide_unknown_lists_valid_topics():
    with pytest.raises(ValueError) as exc:
        read_guide("nope")
    assert "delegation" in str(exc.value)


def test_index_manifest_covers_every_tool():
    text = build_index()
    assert GUIDES_VERSION in text
    for topic in TOPICS:
        assert topic.topic in text and topic.title in text


# --- resources -----------------------------------------------------------------

async def test_guide_resources_are_listed(mcp_client):
    result = await mcp_client.list_resources()
    uris = {r.uri for r in result.resources}
    assert uris == {INDEX_URI} | {f"kanban://guides/{topic}" for topic in BASE_TOPICS}
    for r in result.resources:
        assert r.mime_type == "text/markdown" and r.description and r.name


async def test_index_resource_is_versioned_and_complete(mcp_client):
    result = await mcp_client.read_resource(INDEX_URI)
    text = result.contents[0].text
    assert GUIDES_VERSION in text
    for topic in BASE_TOPICS:
        assert topic in text
    assert 'event-callbacks' not in text and 'callback-contexts' not in text


async def test_every_guide_reads_and_covers_its_tools(mcp_client):
    for topic in (t for t in TOPICS if t.topic in BASE_TOPICS):
        result = await mcp_client.read_resource(f"kanban://guides/{topic.topic}")
        text = result.contents[0].text
        assert text.startswith("#")
        for tool in topic.tools:
            assert tool in text, (topic.topic, tool)


# --- callable fallback tools ----------------------------------------------------

async def test_guide_list_tool(mcp_client):
    err, out = await call(mcp_client, "kanban_guide_list")
    assert not err
    assert out["guides_version"] == GUIDES_VERSION
    names = {tool.name for tool in (await mcp_client.list_tools()).tools}
    assert out["topics"] == guide_topics(names)
    assert {row["topic"] for row in out["topics"]} == BASE_TOPICS


async def test_guide_get_tool_matches_resource(mcp_client):
    err, out = await call(mcp_client, "kanban_guide_get", {"topic": "delegation"})
    assert not err
    resource = (await mcp_client.read_resource("kanban://guides/delegation")).contents[0].text
    assert out["content"] == resource
    assert out["guides_version"] == GUIDES_VERSION


async def test_guide_get_unknown_topic_is_an_error(mcp_client):
    err, out = await call(mcp_client, "kanban_guide_get", {"topic": "nope"})
    assert err
    assert "delegation" in out


async def test_guide_tools_are_read_only_and_idempotent(mcp_client):
    by_name = {t.name: t for t in (await mcp_client.list_tools()).tools}
    for name in ("kanban_guide_list", "kanban_guide_get"):
        ann = by_name[name].annotations
        assert ann.read_only_hint is True and ann.idempotent_hint is True
        assert ann.destructive_hint is False and ann.open_world_hint is False


# --- operator policy -------------------------------------------------------------

async def test_guide_tools_obey_the_allowlist_and_resources_are_filtered(hermes):
    """@core retains the index and only guides with relevant permitted tools."""
    http = HermesClient("http://hermes.test:9119", token="secret", transport=hermes.transport)
    server = build_server(http, enabled=["@core"])
    async with Client(server) as client:
        names = {t.name for t in (await client.list_tools()).tools}
        assert "kanban_guide_list" not in names and "kanban_list" in names
        uris = {r.uri for r in (await client.list_resources()).resources}
        assert uris == {INDEX_URI, 'kanban://guides/task-creation', 'kanban://guides/state-changes'}
        content = (await client.read_resource('kanban://guides/task-creation')).contents[0].text
        assert '**Tool availability:**' in content and 'kanban_create_task' in content
        assert 'do not' in content
    await http.aclose()


async def test_guide_tools_obey_the_denylist(hermes):
    http = HermesClient("http://hermes.test:9119", token="secret", transport=hermes.transport)
    server = build_server(http, disabled=["kanban_guide*"])
    async with Client(server) as client:
        names = {t.name for t in (await client.list_tools()).tools}
        assert "kanban_guide_list" not in names and "kanban_guide_get" not in names
        assert "kanban_list" in names
    await http.aclose()


# --- contract tests: guides reference real tools, real parameters ----------------

_TOOL_REF = re.compile(r"\bkanban_[a-z0-9_]+\b")
_CALL_EXAMPLE = re.compile(r"\b(kanban_[a-z0-9_]+)`?\(([^)]*)\)")
@pytest.fixture
async def guide_tool_schemas(hermes, tmp_path):
    """Inspect the actual event-enabled tool surface using isolated state."""
    hub = EventHub(
        SubscriberStore(str(tmp_path / "events.json")),
        boards=("default",),
        base_url="http://hermes.test",
        token=None,
        contexts=CallbackContextStore(str(tmp_path / "contexts.sqlite3")),
    )
    http = HermesClient("http://hermes.test", transport=hermes.transport)
    try:
        async with Client(build_server(http, events=hub)) as client:
            return {
                tool.name: set((tool.input_schema or {}).get("properties", {}))
                for tool in (await client.list_tools()).tools
            }
    finally:
        await http.aclose()

def _example_arg_names(args: str) -> list[str]:
    """Identifier names used in a ``kanban_tool(...)`` example (positional or keyword)."""
    names = []
    for part in args.split(","):
        name = part.strip().strip("`").split("=", 1)[0].strip().strip("`").strip()
        if not name or name == "..." or name.endswith("..."):
            continue
        names.append(name)
    return names


async def test_referenced_tool_identifiers_are_exported(guide_tool_schemas):
    """Every kanban_* identifier in the guides and index is a real exported tool."""
    texts = {t.topic: read_guide(t.topic) for t in TOPICS}
    texts["index"] = build_index()
    for source, text in texts.items():
        for name in sorted(set(_TOOL_REF.findall(text))):
            assert name in guide_tool_schemas, (source, name)


async def test_manifest_tools_are_exported(guide_tool_schemas):
    """The TOPICS manifest only lists tools the server actually exports."""
    for topic in TOPICS:
        for tool in topic.tools:
            assert tool in guide_tool_schemas, (topic.topic, tool)


async def test_example_call_parameters_match_tool_schemas(guide_tool_schemas):
    """``kanban_tool(...)`` examples in the guides use real parameter names."""
    schemas = guide_tool_schemas
    checked = 0
    for topic in TOPICS:
        for tool, args in _CALL_EXAMPLE.findall(read_guide(topic.topic)):
            assert tool in schemas, (topic.topic, tool)
            for name in _example_arg_names(args):
                assert name in schemas[tool], (topic.topic, tool, name)
            checked += 1
    assert checked, "no call examples found — the contract test is vacuous"


def test_index_table_lists_manifest_tools():
    """The generated index stays consistent with the manifest (docs/index/resources)."""
    text = build_index()
    for topic in TOPICS:
        row = next(line for line in text.splitlines()
                   if line.startswith(f"| `{topic.topic}` "))
        for tool in topic.tools:
            assert f"`{tool}`" in row, (topic.topic, tool)


def test_guides_are_platform_neutral():
    """No local paths, hosts or personal names leak into the bundled guides."""
    for topic in TOPICS:
        text = read_guide(topic.topic)
        for needle in ("/home/", "/Users/", "Cory", "cory"):
            assert needle not in text, (topic.topic, needle)

# --- capability-aware guide behavior -------------------------------------------

@pytest.mark.parametrize("meta", [False, True])
async def test_readonly_policy_hides_mutating_workflow_topics(hermes, meta):
    http = HermesClient("http://hermes.test", transport=hermes.transport)
    try:
        async with Client(build_server(http, enabled=["@readonly"], meta_tools=meta)) as client:
            async def invoke(name, args=None):
                if meta:
                    return await call(client, "kanban_call", {"tool": name, "args": args or {}})
                return await call(client, name, args or {})
            err, out = await invoke("kanban_guide_list")
            assert not err
            assert {row["topic"] for row in out["topics"]} == {"diagnostics", "notifications", "attachments"}
            assert {r.uri for r in (await client.list_resources()).resources} == {
                INDEX_URI, "kanban://guides/diagnostics", "kanban://guides/notifications",
                "kanban://guides/attachments"}
            err, hidden = await invoke("kanban_guide_get", {"topic": "review-handoffs"})
            if meta:
                assert hidden["ok"] is False
            else:
                assert err
            err, visible = await invoke("kanban_guide_get", {"topic": "attachments"})
            assert not err and "**Tool availability:**" in visible["content"]
            assert "kanban_upload_attachment" in visible["content"]
            resource = (await client.read_resource("kanban://guides/attachments")).contents[0].text
            assert visible["content"] == resource
            row = next(r for r in out["topics"] if r["topic"] == "attachments")
            assert "kanban_upload_attachment" not in row["tools"]
            assert "kanban_upload_attachment" in row["unavailable_tools"]
    finally:
        await http.aclose()


@pytest.mark.parametrize("contexts", [False, True])
async def test_optional_guides_follow_registered_feature_tools(hermes, tmp_path, contexts):
    http = HermesClient("http://hermes.test", transport=hermes.transport)
    hub = EventHub(SubscriberStore(str(tmp_path / "events.json")), boards=("default",),
                   base_url="http://hermes.test", token=None,
                   contexts=CallbackContextStore(str(tmp_path / "contexts.sqlite3")) if contexts else None)
    try:
        async with Client(build_server(http, events=hub)) as client:
            err, out = await call(client, "kanban_guide_list")
            assert not err
            expected = BASE_TOPICS | {"event-callbacks"} | ({"callback-contexts"} if contexts else set())
            assert {r["topic"] for r in out["topics"]} == expected
            assert {r.uri for r in (await client.list_resources()).resources} == {
                INDEX_URI} | {f"kanban://guides/{topic}" for topic in expected}
    finally:
        await http.aclose()


async def test_discover_only_surface_has_index_without_actionable_guides(hermes):
    http = HermesClient("http://hermes.test", transport=hermes.transport)
    try:
        async with Client(build_server(http, meta_tools=True, disabled=iter(["kanban_call"]))) as client:
            assert {r.uri for r in (await client.list_resources()).resources} == {INDEX_URI}
    finally:
        await http.aclose()


def test_guide_manifest_exactly_tracks_all_tool_references():
    for topic in TOPICS:
        assert set(topic.primary) <= set(topic.tools)
        assert set(topic.tools) == set(_TOOL_REF.findall(read_guide(topic.topic))), topic.topic


@pytest.mark.parametrize("meta", [False, True])
async def test_native_event_guide_stays_when_poll_tools_are_disabled(hermes, tmp_path, meta):
    http = HermesClient("http://hermes.test", transport=hermes.transport)
    hub = EventHub(SubscriberStore(str(tmp_path / "events.json")), boards=("default",),
                   base_url="http://hermes.test", token=None)
    try:
        async with Client(build_server(http, events=hub, enabled=["@core"], meta_tools=meta)) as client:
            assert "kanban://guides/event-callbacks" in {
                r.uri for r in (await client.list_resources()).resources}
            index = (await client.read_resource(INDEX_URI)).contents[0].text
            assert "native event protocol" in index
            content = (await client.read_resource("kanban://guides/event-callbacks")).contents[0].text
            assert "**Tool availability:**" in content
            assert "kanban_events_poll" in content
    finally:
        await http.aclose()
