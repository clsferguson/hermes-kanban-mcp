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
