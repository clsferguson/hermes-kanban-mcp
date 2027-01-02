"""Private context DB, never a live Hermes database."""
import os
from concurrent.futures import ThreadPoolExecutor

import pytest

from hermes_kanban_mcp.events import contexts
from hermes_kanban_mcp.events.contexts import CallbackContextStore, ContextRecordError, Handoff


def handoff():
    return Handoff(project="Example", objective="Review the report",
                   status="Review pending", references=["t_example"],
                   constraints=["Await user approval"], blockers=[],
                   next_steps=["Read canonical card"])


def register(store, **overrides):
    args = dict(owner="example-owner", board="default", generation=2,
                task_id="t_example", event_name="kanban.task.completed",
                after_cursor=10, topic="Example review", mode="fresh",
                handoff=handoff(), ttl_seconds=60)
    return store.save(**(args | overrides))


def test_context_restart_scope_and_privacy(tmp_path):
    path = tmp_path / "contexts.sqlite3"
    now = [100.0]
    store = CallbackContextStore(str(path), clock=lambda: now[0])
    record = register(store)
    ident = record["id"]
    assert record["schema_version"] == 1
    assert "owner" not in record
    assert os.stat(path).st_mode & 0o777 == 0o600
    store = CallbackContextStore(str(path), clock=lambda: now[0])
    assert store.get("example-owner", ident) == record
    assert store.get("unrelated-owner", ident) is None
    assert not store.revoke("unrelated-owner", ident)
    assert store.list("unrelated-owner") == []
    assert "handoff" not in store.list("example-owner")[0]
    scope = dict(owner="example-owner", board="default", generation=2,
                 task_id="t_example", event_name="kanban.task.completed", cursor=11)
    assert store.reference(**scope) == {"context_id": ident, "topic": "Example review"}
    for override in ({"owner": "unrelated-owner"}, {"board": "other"},
                     {"generation": 1}, {"task_id": "t_other"},
                     {"event_name": "kanban.task.blocked"}, {"cursor": 10}):
        assert store.reference(**(scope | override)) is None
    now[0] = 160
    assert store.get("example-owner", ident) is None
    assert store.reference(**scope) is None
    assert store.expire() == 1
    assert register(store)["id"] != ident


def test_idempotence_no_silent_renewal_or_overwrite(tmp_path):
    now = [100.0]
    store = CallbackContextStore(str(tmp_path / "contexts.sqlite3"), clock=lambda: now[0])
    first = register(store)
    now[0] += 10
    assert register(store, ttl_seconds=1000) == first
    with pytest.raises(ContextRecordError, match="already registered"):
        register(store, topic="different")
    assert store.revoke("example-owner", first["id"])
    assert not store.revoke("example-owner", first["id"])
    assert register(store, topic="different")["id"] != first["id"]


def test_same_session_requires_no_handoff_and_bounds(tmp_path, monkeypatch):
    store = CallbackContextStore(str(tmp_path / "contexts.sqlite3"))
    record = register(store, mode="existing", handoff=None)
    assert "handoff" not in record
    for overrides in ({"mode": "fresh", "handoff": None}, {"mode": "existing"},
                      {"owner": ""}, {"ttl_seconds": 0}, {"generation": 0},
                      {"topic": "x" * 161}):
        with pytest.raises(ContextRecordError):
            register(store, **overrides)
    monkeypatch.setattr(contexts, "MAX_RECORDS_PER_OWNER", 1)
    with pytest.raises(ContextRecordError, match="capacity"):
        register(store, task_id="t_another")
    with pytest.raises(ContextRecordError, match="size"):
        register(store, task_id="t_large", handoff=handoff().model_copy(
            update={"references": ["x" * contexts.MAX_RECORD_BYTES]}))
    assert register(store, owner="unrelated-owner")["id"] != record["id"]


def test_duplicate_concurrent_writes_use_one_immutable_record(tmp_path):
    path = str(tmp_path / "contexts.sqlite3")
    store = CallbackContextStore(path)
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: register(store), range(8)))
    assert len({r["id"] for r in results}) == 1
    assert len(store.list("example-owner")) == 1


@pytest.mark.anyio
@pytest.mark.parametrize("meta", [False, True])
async def test_context_tools_require_principal_and_respect_owner(hermes, tmp_path, monkeypatch, meta):
    from mcp import Client
    from hermes_kanban_mcp.client import HermesClient
    from hermes_kanban_mcp.events.hub import EventHub
    from hermes_kanban_mcp.events.store import SubscriberStore
    from hermes_kanban_mcp.events import tools as event_tools
    from hermes_kanban_mcp.server import build_server
    from tests.conftest import call

    contexts_db = CallbackContextStore(str(tmp_path / "contexts.sqlite3"))
    hub = EventHub(SubscriberStore(str(tmp_path / "events.json")), boards=("default",),
                   base_url="http://fixture.invalid", contexts=contexts_db)
    http = HermesClient("http://hermes.test", token=hermes.token, transport=hermes.transport)
    # Use the actual MCP Context argument and tool policy / meta dispatch. The verified
    # transport identity is substituted at the SDK boundary, never via tool arguments.
    principal = [None]
    def verified(ctx):
        assert ctx is not None
        return principal[0]
    monkeypatch.setattr(event_tools, "authenticated_principal", verified)

    async with Client(build_server(http, events=hub, meta_tools=meta)) as sdk:
        async def invoke(name, args):
            if not meta:
                return await call(sdk, name, args)
            err, result = await call(sdk, "kanban_call", {"tool": name, "args": args})
            return err or result.get("ok") is False, result

        err, created = await invoke("kanban_create", {"title": "fixture", "board": "default"})
        assert not err, created
        args = dict(task_id=created["task_id"], event_name="kanban.task.completed",
                    generation=created["events_generation"], after_cursor=created["events_cursor"],
                    topic="Test review", mode="fresh", handoff=handoff().model_dump(),
                    board="default")
        assert (await invoke("kanban_callback_context_save", args))[0]
        principal[0] = "owner-a"
        err, result = await invoke("kanban_callback_context_save", args)
        assert not err, result
        ident = result["id"]
        assert "handoff" not in result
        assert (await invoke("kanban_callback_context_save", args | {"generation": 99}))[0]
        assert (await invoke("kanban_callback_context_save", args | {"task_id": "t_missing"}))[0]
        err, retrieved = await invoke("kanban_callback_context_get", {"context_id": ident})
        assert not err and retrieved["handoff"] == handoff().model_dump()
        principal[0] = "owner-b"
        assert (await invoke("kanban_callback_context_get", {"context_id": ident}))[0]
        err, result = await invoke("kanban_callback_context_list", {})
        assert not err and not result["contexts"]
        err, result = await invoke("kanban_callback_context_revoke", {"context_id": ident})
        assert not err and not result["removed"]
        principal[0] = "owner-a"
        err, result = await invoke("kanban_callback_context_revoke", {"context_id": ident})
        assert not err and result["removed"]
        assert (await invoke("kanban_callback_context_get", {"context_id": ident}))[0]


@pytest.mark.anyio
async def test_shared_inbox_and_direct_grants_coexist_replay_and_revoke(tmp_path, monkeypatch):
    import json
    import httpx
    from mcp.shared.exceptions import MCPError
    from hermes_kanban_mcp.events import extension as ext_module
    from hermes_kanban_mcp.events.catalog import event_definitions
    from hermes_kanban_mcp.events.hub import EventHub
    from hermes_kanban_mcp.events.store import SubscriberStore, generate_secret
    from hermes_kanban_mcp.events.webhook import WebhookSender
    from tests.test_events_extension import _call, _doc_params, _ext
    import jsonschema

    contexts_db = CallbackContextStore(str(tmp_path / "contexts.sqlite3"))
    store = SubscriberStore(str(tmp_path / "events.json"))
    received = []
    def handle(request):
        payload = json.loads(request.content)
        if payload.get("type") == "verification":
            return httpx.Response(200, json={"challenge": payload["challenge"]})
        received.append((str(request.url), payload))
        return httpx.Response(200)
    sender = WebhookSender(store=store, inner_transport=httpx.MockTransport(handle),
                           resolver=lambda host, port: [(2, 1, 6, "", ("93.184.216.34", 0))])
    hub = EventHub(store, boards=("default",), base_url="http://fixture.invalid",
                   contexts=contexts_db, sender=sender)
    ext = _ext(hub, sender=sender)
    key = generate_secret()
    principal = [None]
    monkeypatch.setattr(ext_module, "authenticated_principal", lambda ctx: principal[0])
    options = {"board": "default", "registered_contexts_only": True}
    shared = _doc_params(url="https://receiver.test/shared", secret=key, arguments=options)
    direct = _doc_params(url="https://receiver.test/direct", secret=key,
                         arguments={"board": "default", "task_id": "t_one"})
    def emit(i, task, kind="completed"):
        hub._on_batch("default", [{"id": i, "task_id": task, "kind": kind,
                                  "created_at": 100, "run_id": 1}], i)
    try:
        with pytest.raises(MCPError):
            await _call(ext, "events/subscribe", credential="tok123", **shared)
        principal[0] = "owner-a"
        shared_grant = await _call(ext, "events/subscribe", **shared)
        direct_grant = await _call(ext, "events/subscribe", **direct)
        assert shared_grant["id"] != direct_grant["id"]
        principal[0] = "owner-b"
        b_grant = await _call(ext, "events/subscribe",
                              **_doc_params(url="https://receiver.test/other", secret=key, arguments=options))
        assert b_grant["id"] != shared_grant["id"]
        first = register(contexts_db, owner="owner-a", generation=1, task_id="t_one",
                         after_cursor=0, topic="Project one")
        second = register(contexts_db, owner="owner-a", generation=1, task_id="t_two",
                          after_cursor=0, topic="Project two", mode="existing", handoff=None)
        emit(1, "t_one")
        emit(2, "t_unregistered")
        emit(3, "t_two")
        emit(4, "t_one", "commented")
        assert store.outbox_pending_count(shared_grant["id"]) == 2
        assert store.outbox_pending_count(direct_grant["id"]) == 1
        assert store.outbox_pending_count(b_grant["id"]) == 0
        await hub.drain()
        shared_events = [event for url, event in received if url.endswith("/shared")]
        assert [event["data"]["context_id"] for event in shared_events] == [first["id"], second["id"]]
        assert [event["data"]["topic"] for event in shared_events] == ["Project one", "Project two"]
        assert "Review the report" not in json.dumps(received)
        normal = [event for url, event in received if url.endswith("/direct")][0]
        assert "context_id" not in normal["data"] and "topic" not in normal["data"]
        schema = next(d["payloadSchema"] for d in event_definitions(contexts_enabled=True)
                      if d["name"] == "kanban.task.completed")
        for event in shared_events:
            jsonschema.validate(event["data"], schema)
        poll = store.poll("default", since=0, scope=hub.default_scope, limit=20)
        assert all("context_id" not in ev["data"] for ev in poll["events"])
        # A completion before context registration can be recovered with the
        # pre-create cursor. Refresh must preserve the same subscription id.
        emit(5, "t_fast")
        third = register(contexts_db, owner="owner-a", generation=1, task_id="t_fast",
                         after_cursor=4, topic="Fast task")
        principal[0] = "owner-a"
        renewed = await _call(ext, "events/subscribe", **shared, cursor="default:4")
        assert renewed["id"] == shared_grant["id"]
        await hub.drain()
        assert received[-1][1]["data"]["context_id"] == third["id"]
        # Revocation cancels pending as well as future notifications on the shared grant.
        emit(6, "t_two")
        assert contexts_db.revoke("owner-a", second["id"])
        before = len(received)
        await hub.drain()
        emit(7, "t_two")
        await hub.drain()
        assert len(received) == before
        assert store.subscription_diagnostics(shared_grant["id"])["retained_audit"]["context_inactive"] == 1
        assert store.replay_inventory(shared_grant["id"])[2] == set()
        assert SubscriberStore(store.path).get(shared_grant["id"]).scope.registered_contexts_only
    finally:
        await sender.aclose()


@pytest.mark.anyio
async def test_context_database_outage_does_not_stall_direct_callbacks(tmp_path, monkeypatch):
    import sqlite3
    from hermes_kanban_mcp.events import store as store_module
    from hermes_kanban_mcp.events.filters import SubscriptionScope
    from hermes_kanban_mcp.events.hub import EventHub
    from hermes_kanban_mcp.events.store import SubscriberStore

    now = [1000.0]
    monkeypatch.setattr(store_module.time, "time", lambda: now[0])
    path = str(tmp_path / "events.json")
    context_path = str(tmp_path / "contexts.sqlite3")
    contexts_db = CallbackContextStore(context_path, clock=lambda: now[0])
    record = register(contexts_db, generation=1, after_cursor=0, ttl_seconds=300)
    store = SubscriberStore(path)
    scope = dict(boards=("default",), event_types=("kanban.task.completed",))
    direct = store.upsert(principal="example-owner", delivery="webhook",
                          callback_url="https://receiver.test/direct",
                          scope=SubscriptionScope(**scope))
    shared = store.upsert(principal="example-owner", delivery="webhook",
                          callback_url="https://receiver.test/shared",
                          scope=SubscriptionScope(**scope, registered_contexts_only=True))
    received = []
    class Sender:
        async def deliver(self, sub, envelope):
            received.append((sub.id, envelope))
            return "delivered", 200
    hub = EventHub(store, boards=("default",), base_url="http://fixture.invalid",
                   sender=Sender(), contexts=contexts_db)
    def failing(**kwargs):
        raise sqlite3.OperationalError("fixture DB unavailable")
    monkeypatch.setattr(contexts_db, "reference", failing)
    hub._on_batch("default", [{"id": 1, "task_id": "t_example", "kind": "completed",
                              "created_at": now[0], "run_id": 1}], 1)
    hub._on_batch("default", [{"id": 2, "task_id": "t_unregistered", "kind": "completed",
                              "created_at": now[0], "run_id": 1}], 2)
    assert store.board_cursor("default") == 2
    assert store.outbox_pending_count(direct.id) == 2
    assert store.outbox_pending_count(shared.id) == 2
    assert store.pending(shared.id)[0]["context_pending_generation"] == 1
    await hub.drain()
    assert [sid for sid, _ in received] == [direct.id, direct.id]
    assert all("context_id" not in event["data"] for _, event in received)

    # Recover after a process restart; raw unresolved entries are durable but
    # can't be sent until the exact owner's current registration resolves.
    now[0] += 61
    contexts_db = CallbackContextStore(context_path, clock=lambda: now[0])
    store = SubscriberStore(path)
    hub = EventHub(store, boards=("default",), base_url="http://fixture.invalid",
                   sender=Sender(), contexts=contexts_db)
    await hub.drain()
    assert [sid for sid, _ in received] == [direct.id, direct.id, shared.id]
    assert received[-1][1]["data"]["context_id"] == record["id"]
    assert store.outbox_pending_count(shared.id) == 0
    assert not store.replay_inventory(shared.id)[2]
