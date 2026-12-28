"""Bundled workflow guides: MCP resources, the callable fallback tools, and policy behaviour."""

from __future__ import annotations

import re
from importlib import resources

import pytest
from mcp import Client

from hermes_kanban_mcp.client import HermesClient
from hermes_kanban_mcp.guides import GUIDES_VERSION, TOPICS, build_index, guide_topics, read_guide
from hermes_kanban_mcp.server import build_server
from tests.conftest import call

pytestmark = pytest.mark.anyio

INDEX_URI = "kanban://guides/index"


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
    assert uris == {INDEX_URI} | {f"kanban://guides/{t.topic}" for t in TOPICS}
    for r in result.resources:
        assert r.mime_type == "text/markdown" and r.description and r.name


async def test_index_resource_is_versioned_and_complete(mcp_client):
    result = await mcp_client.read_resource(INDEX_URI)
    text = result.contents[0].text
    assert GUIDES_VERSION in text
    for topic in TOPICS:
        assert topic.topic in text


async def test_every_guide_reads_and_covers_its_tools(mcp_client):
    for topic in TOPICS:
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
    assert out["topics"] == guide_topics()
    assert {row["topic"] for row in out["topics"]} == {t.topic for t in TOPICS}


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

async def test_guide_tools_obey_the_allowlist_and_resources_survive(hermes):
    """HERMES_KANBAN_TOOLS=@core drops the fallback tools; resources are policy-independent."""
    http = HermesClient("http://hermes.test:9119", token="secret", transport=hermes.transport)
    server = build_server(http, enabled=["@core"])
    async with Client(server) as client:
        names = {t.name for t in (await client.list_tools()).tools}
        assert "kanban_guide_list" not in names and "kanban_list" in names
        uris = {r.uri for r in (await client.list_resources()).resources}
        assert INDEX_URI in uris and len(uris) == len(TOPICS) + 1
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
# Optional event-subsystem tools: registered only when an EventHub is wired in, so the
# default (events-off) test surface never exports them.
_EVENTS_OPTIONAL_TOOLS = frozenset({"kanban_events_list", "kanban_events_poll"})


def _example_arg_names(args: str) -> list[str]:
    """Identifier names used in a ``kanban_tool(...)`` example (positional or keyword)."""
    names = []
    for part in args.split(","):
        name = part.strip().strip("`").split("=", 1)[0].strip().strip("`").strip()
        if not name or name == "..." or name.endswith("..."):
            continue
        names.append(name)
    return names


async def test_referenced_tool_identifiers_are_exported(mcp_client):
    """Every kanban_* identifier in the guides and index is a real exported tool."""
    exported = {t.name for t in (await mcp_client.list_tools()).tools}
    # The migrated notification guide covers the optional event subsystem, whose two
    # tools are absent from the default (events-off) fixture surface; they are covered
    # by tests/test_events_tools.py when the hub is wired in.
    allowed = exported | _EVENTS_OPTIONAL_TOOLS
    texts = {t.topic: read_guide(t.topic) for t in TOPICS}
    texts["index"] = build_index()
    for source, text in texts.items():
        for name in sorted(set(_TOOL_REF.findall(text))):
            assert name in allowed, (source, name)


async def test_manifest_tools_are_exported(mcp_client):
    """The TOPICS manifest only lists tools the server actually exports."""
    exported = {t.name for t in (await mcp_client.list_tools()).tools}
    allowed = exported | _EVENTS_OPTIONAL_TOOLS  # optional event-subsystem tools (see above)
    for topic in TOPICS:
        for tool in topic.tools:
            assert tool in allowed, (topic.topic, tool)


async def test_example_call_parameters_match_tool_schemas(mcp_client):
    """``kanban_tool(...)`` examples in the guides use real parameter names."""
    schemas = {t.name: set((t.input_schema or {}).get("properties", {}))
               for t in (await mcp_client.list_tools()).tools}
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