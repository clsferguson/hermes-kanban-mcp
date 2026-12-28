"""Contract tests for the portable opt-in delivery adapter interface (v1, design §12).

Covers: spec parsing fail-closed rules, dotted-module loading (no discovery,
no remote code), the reference fake adapter, operator-scoped filters, bounded
per-target delivery (max_pending drop-oldest + audit), per-push timeout
isolation from the native webhook drain, the per-pass flush cap, raw-bridge
backward compatibility, EventsConfig parsing and main() wiring.
No external services or provider credentials.
"""

from __future__ import annotations

import asyncio

import pytest

from hermes_kanban_mcp.events.adapters import (
    ADAPTER_CONTRACT_VERSION,
    FLUSH_MAX_PER_TARGET,
    AdapterLoadError,
    BridgeTarget,
    load_adapter,
    load_adapters,
    parse_adapter_specs,
)
from hermes_kanban_mcp.events.bridge import Bridge, RecordingBridge, build_recording_adapter
from hermes_kanban_mcp.events.config import EventsConfig
from hermes_kanban_mcp.events.hub import EventHub
from hermes_kanban_mcp.events.store import SubscriberStore, generate_secret

import hermes_kanban_mcp.server as srv


def _row(row_id, kind="completed", task_id="t_0001"):
    return {"id": row_id, "task_id": task_id, "run_id": None, "kind": kind,
            "payload": None, "created_at": 1_700_000_000 + row_id}


def _hub(store, **kw):
    return EventHub(store, boards=("default",), base_url="http://h.test", token="t", **kw)


# --- test-local adapter factories (dotted targets for load tests) ------------

def build_fake(context):
    """Reference-shaped factory: names itself from the context."""
    return RecordingBridge(context.name)


class HangingBridge:
    name = "hanging"

    async def push(self, envelope):
        await asyncio.sleep(30)  # exceeds the configured push timeout
        return True


class BrokenBridge:
    """Exposes neither .name nor .push."""
    pass


def build_broken(context):
    return BrokenBridge()


# --- contract version and reference fake --------------------------------------

def test_contract_version_is_pinned():
    assert ADAPTER_CONTRACT_VERSION == 1


def test_recording_bridge_satisfies_bridge_protocol():
    assert isinstance(RecordingBridge("x"), Bridge)
    adapter = build_recording_adapter(type("C", (), {"name": "demo"})())
    assert adapter.name == "demo"
    assert isinstance(adapter, Bridge)


# --- spec parsing (fail closed) ------------------------------------------------

def test_parse_empty_and_defaults():
    assert parse_adapter_specs(None) == ()
    assert parse_adapter_specs("") == ()
    (spec,) = parse_adapter_specs("mypkg.mod:build")
    assert spec.name == "mypkg.mod"  # unnamed entry defaults to the module path
    assert spec.target == "mypkg.mod:build"
    assert spec.build_scope() is None  # no filters -> hub wake-default scope
    assert spec.max_pending == 64 and spec.push_timeout == 5.0


def test_parse_full_spec_with_filters_and_bounds():
    (spec,) = parse_adapter_specs(
        "demo=tests.test_events_adapters:build_fake"
        "?boards=default|eng&task_id=t_0001&events=kanban.task.*&categories=attention"
        "&max_pending=5&timeout=0.5")
    assert spec.name == "demo"
    assert spec.boards == ("default", "eng")
    assert spec.task_id == "t_0001"
    assert spec.event_types == ("kanban.task.*",)
    assert spec.categories == ("attention",)
    assert spec.max_pending == 5 and spec.push_timeout == 0.5
    scope = spec.build_scope()
    assert scope is not None
    assert scope.boards == ("default", "eng")
    assert scope.task_id == "t_0001"


def test_parse_rejects_defects():
    for entry in ("no-colon-here", ":missing-module", "mod:", "=mod:build",
                  "a=mod:build?bogus=1", "a=mod:build?max_pending=0",
                  "a=mod:build?timeout=-1", "a=mod:build?task_id=",
                  "dup=mod:build,dup=other:build"):
        with pytest.raises(AdapterLoadError):
            parse_adapter_specs(entry)


def test_parse_rejects_nonfinite_timeout():
    # nan/inf/1e999 slip past a bare `<= 0` check (nan <= 0 and inf <= 0 are
    # both False); a non-finite timeout starves asyncio.wait_for at push time,
    # so parse must require a finite positive number.
    for entry in ("a=mod:build?timeout=nan", "a=mod:build?timeout=inf",
                  "a=mod:build?timeout=-inf", "a=mod:build?timeout=Infinity",
                  "a=mod:build?timeout=1e999"):
        with pytest.raises(AdapterLoadError):
            parse_adapter_specs(entry)


# --- dotted loading (no discovery, no remote code) -----------------------------

def test_load_reference_adapter_by_dotted_path():
    (spec,) = parse_adapter_specs("demo=tests.test_events_adapters:build_fake")
    target = load_adapter(spec)
    assert isinstance(target, BridgeTarget)
    assert target.name == "demo"
    assert target.scope is None
    assert isinstance(target.bridge, RecordingBridge)


def test_load_fails_closed():
    with pytest.raises(AdapterLoadError) as exc:
        load_adapter(parse_adapter_specs("x=no.such.module:build")[0])
    assert exc.value.reason == "import"
    with pytest.raises(AdapterLoadError) as exc:
        load_adapter(parse_adapter_specs("x=tests.test_events_adapters:nope")[0])
    assert exc.value.reason == "factory"
    with pytest.raises(AdapterLoadError) as exc:
        load_adapter(parse_adapter_specs("x=tests.test_events_adapters:build_broken")[0])
    assert exc.value.reason == "contract"


def test_no_automatic_discovery():
    # Only explicitly configured specs load; nothing is scanned or auto-activated.
    assert load_adapters(()) == []


# --- hub delivery: scoped filters, bounds, timeout isolation -------------------

@pytest.mark.anyio
async def test_adapter_scope_filters_delivery(tmp_path):
    store = SubscriberStore(str(tmp_path / "s.json"))
    (spec,) = parse_adapter_specs("demo=tests.test_events_adapters:build_fake?task_id=t_keep")
    hub = _hub(store, bridges=[load_adapter(spec)])
    hub.feed_rows("default", [_row(1, task_id="t_keep"), _row(2, task_id="t_other")])
    await hub.drain()
    assert [e["data"]["task_id"] for e in hub.bridges[0].bridge.received] == ["t_keep"]


@pytest.mark.anyio
async def test_pending_bound_drops_oldest_and_audits(tmp_path):
    store = SubscriberStore(str(tmp_path / "s.json"))
    (spec,) = parse_adapter_specs("demo=tests.test_events_adapters:build_fake?max_pending=3")
    hub = _hub(store, bridges=[load_adapter(spec)])
    hub.feed_rows("default", [_row(i) for i in range(1, 11)])
    assert len(hub._pending_bridges) == 3
    drops = [a for a in store._audit if a["outcome"] == "bridge_dropped"]
    assert len(drops) == 7  # 10 queued, 3 retained, oldest 7 dropped + audited
    assert {a["detail"] for a in drops} == {"demo"}


@pytest.mark.anyio
async def test_timeout_does_not_block_webhook_drain(tmp_path):
    """A hung adapter is audited bridge_timeout; the native webhook drain in
    the same pass still delivers (independent bounded failure)."""
    store = SubscriberStore(str(tmp_path / "s.json"))
    store.upsert(principal=None, delivery="webhook", callback_url="https://a.test/h",
                 secret=generate_secret())

    class FakeSender:
        max_attempts = 5

        def __init__(self):
            self.delivered = []

        async def deliver(self, subscriber, envelope):
            self.delivered.append(envelope["eventId"])
            return "delivered", 200

        def retry_delay(self, attempts):
            return 0.0

    sender = FakeSender()
    hanging = HangingBridge()
    target = BridgeTarget(hanging, push_timeout=0.05)
    hub = _hub(store, sender=sender, bridges=[target])
    envs = hub.feed_rows("default", [_row(1)])
    await hub.drain()
    assert sender.delivered == [envs[0]["eventId"]]
    timeouts = [a for a in store._audit if a["outcome"] == "bridge_timeout"]
    assert len(timeouts) == 1 and timeouts[0]["detail"] == "hanging"


@pytest.mark.anyio
async def test_flush_cap_defers_remainder(tmp_path):
    store = SubscriberStore(str(tmp_path / "s.json"))
    hub = _hub(store, bridges=[RecordingBridge("demo")])
    hub.feed_rows("default", [_row(i) for i in range(1, FLUSH_MAX_PER_TARGET + 5)])
    await hub.drain()
    assert len(hub.bridges[0].bridge.received) == FLUSH_MAX_PER_TARGET
    assert len(hub._pending_bridges) == 4  # remainder waits for the next pass


@pytest.mark.anyio
async def test_raw_bridge_injection_backward_compatible(tmp_path):
    """EventHub(bridges=[raw]) keeps working: normalized to a default-bounded
    target with the wake-default scope (design §12 migration note)."""
    store = SubscriberStore(str(tmp_path / "s.json"))
    good = RecordingBridge("good")
    hub = _hub(store, bridges=[good])
    assert hub.bridges[0].max_pending == 64 and hub.bridges[0].scope is None
    envs = hub.feed_rows("default", [_row(1)])
    await hub.drain()
    assert good.received == envs


# --- config and main() wiring ---------------------------------------------------

def test_config_parses_adapter_env():
    config = EventsConfig.from_env(
        {"HERMES_KANBAN_EVENTS": "1",
         "HERMES_KANBAN_EVENTS_ADAPTERS": "demo=tests.test_events_adapters:build_fake"},
        default_board=None)
    assert [s.name for s in config.adapter_specs] == ["demo"]
    with pytest.raises(AdapterLoadError):
        EventsConfig.from_env({"HERMES_KANBAN_EVENTS": "1",
                               "HERMES_KANBAN_EVENTS_ADAPTERS": "broken-entry"},
                              default_board=None)


def test_main_wires_configured_adapter(monkeypatch, capsys, tmp_path):
    monkeypatch.setenv("HERMES_URL", "http://hermes.test:9119")
    monkeypatch.setenv("HERMES_TOKEN", "secret")
    monkeypatch.setenv("HERMES_KANBAN_EVENTS", "1")
    monkeypatch.setenv("HERMES_KANBAN_EVENTS_BOARDS", "default")
    monkeypatch.setenv("HERMES_KANBAN_EVENTS_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("HERMES_KANBAN_EVENTS_ADAPTERS",
                       "demo=tests.test_events_adapters:build_fake")
    monkeypatch.setattr(srv.MCPServer, "run", lambda self, *a, **k: None)
    srv.main([])
    err = capsys.readouterr().err
    assert "events: on for boards default" in err
    assert "events adapters: demo" in err


def test_main_fails_closed_on_unknown_adapter(monkeypatch, capsys, tmp_path):
    monkeypatch.setenv("HERMES_URL", "http://hermes.test:9119")
    monkeypatch.setenv("HERMES_TOKEN", "secret")
    monkeypatch.setenv("HERMES_KANBAN_EVENTS", "1")
    monkeypatch.setenv("HERMES_KANBAN_EVENTS_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("HERMES_KANBAN_EVENTS_ADAPTERS", "demo=no.such.module:build")
    monkeypatch.setattr(srv.MCPServer, "run", lambda self, *a, **k: None)
    with pytest.raises(SystemExit):
        srv.main([])
    assert "events adapters" in capsys.readouterr().err