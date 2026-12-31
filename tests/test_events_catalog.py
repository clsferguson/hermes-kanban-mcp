"""Unit tests for the pure event pieces: catalog, envelope, filters (design §9 items 2, 3, 4, 5)."""

from __future__ import annotations

import json

import pytest

from hermes_kanban_mcp.events.catalog import KIND_CATALOG, normalize_kind
from hermes_kanban_mcp.events.envelope import ENVELOPE_MAX_BYTES, make_envelope, make_resync_envelope, redact_summary
from hermes_kanban_mcp.events.filters import SubscriptionScope, matches, scope_boards

# (kind, expected event type, expected category, wake default) — design §5.1.
EXPECTED = [
    ("created", "kanban.task.created", "lifecycle", True),
    ("completed", "kanban.task.completed", "lifecycle", True),
    ("failed", "kanban.task.run_failed", "lifecycle", True),
    ("gave_up", "kanban.task.run_failed", "lifecycle", True),
    ("timed_out", "kanban.task.run_failed", "lifecycle", True),
    ("reclaimed", "kanban.task.reclaimed", "state", True),
    ("reclaim_deferred", "kanban.task.reclaimed", "state", True),
    ("blocked", "kanban.task.blocked", "attention", True),
    ("unblocked", "kanban.task.unblocked", "attention", True),
    ("review_requested", "kanban.task.review_requested", "attention", True),
    ("changes_requested", "kanban.task.changes_requested", "attention", True),
    ("promoted", "kanban.task.ready", "state", True),
    ("promoted_manual", "kanban.task.ready", "state", True),
    ("scheduled", "kanban.task.scheduled", "state", False),
    ("archived", "kanban.task.archived", "state", False),
    ("archive_worker_termination", "kanban.task.archived", "state", False),
    ("terminated", "kanban.task.terminated", "state", False),
    ("commented", "kanban.task.comment_added", "info", False),
    ("attached", "kanban.task.updated", "info", False),
    ("attachment_removed", "kanban.task.updated", "info", False),
    ("edited", "kanban.task.updated", "info", False),
    ("reprioritized", "kanban.task.updated", "info", False),
    ("linked", "kanban.task.updated", "info", False),
    ("unlinked", "kanban.task.updated", "info", False),
    ("model_override_set", "kanban.task.updated", "info", False),
    ("pr_acceptance", "kanban.task.updated", "info", False),
    ("claimed", "kanban.task.claimed", "run", False),
    ("spawned", "kanban.task.spawned", "run", False),
    ("worker_registered", "kanban.task.worker_registered", "run", False),
    ("worker_bound", "kanban.task.worker_bound", "run", False),
    ("worker_lost", "kanban.task.worker_lost", "run", False),
    ("owner_admitted", "kanban.task.owner_admitted", "run", False),
    ("stale", "kanban.task.stale", "run", False),
    ("reconciled", "kanban.task.reconciled", "run", False),
    ("skipped_nonspawnable", "kanban.task.skipped_nonspawnable", "run", False),
    ("respawn_guarded", "kanban.task.respawn_guarded", "run", False),
    ("dependency_wait", "kanban.task.dependency_wait", "run", False),
    ("claim_rejected", "kanban.task.claim_rejected", "run", False),
]


@pytest.mark.parametrize("kind,event_type,category,wake", EXPECTED)
def test_kind_mapping(kind, event_type, category, wake):
    rule = normalize_kind(kind)
    assert rule is not None
    assert (rule.event_type, rule.category, rule.wake_default) == (event_type, category, wake)
    assert KIND_CATALOG[kind] is rule


@pytest.mark.parametrize("kind", ["heartbeat", "notify_sent", "notify_wake", "notify_something_else"])
def test_noise_kinds_suppressed(kind):
    assert normalize_kind(kind) is None


def test_unknown_kind_passes_through_as_info():
    rule = normalize_kind("brand_new_kind_xyz")
    assert rule is not None
    assert rule.event_type == "kanban.task.brand_new_kind_xyz"
    assert rule.category == "info"
    assert rule.wake_default is False


def _row(kind="completed", row_id=42, task_id="t_0001", created_at=1_700_000_100, payload=None):
    return {"id": row_id, "task_id": task_id, "run_id": 7, "kind": kind,
            "payload": payload if payload is not None else {"summary": "done"}, "created_at": created_at}


def test_envelope_shape_and_stable_event_id():
    env = make_envelope("default", _row())
    assert env["eventId"] == "hbkmcp:default:42"
    # Stable across retries: rebuilding from the same row yields the same id.
    assert make_envelope("default", _row())["eventId"] == env["eventId"]
    assert env["name"] == "kanban.task.completed"
    assert env["timestamp"] == "2023-11-14T22:15:00Z"
    assert env["cursor"] == "default:42"
    data = env["data"]
    assert data["board"] == "default"
    assert data["task_id"] == "t_0001"
    assert data["run_id"] == 7
    assert data["kind"] == "completed"
    assert data["category"] == "lifecycle"
    assert data["wake_default"] is True


def test_envelope_suppresses_noise():
    assert make_envelope("default", _row(kind="heartbeat")) is None
    assert make_envelope("default", _row(kind="notify_sent")) is None


def test_summary_metadata_only_default_and_opt_in_preview():
    payload = {"token": "super-secret-value", "password": "hunter2", "note": "x" * 500,
               "author": "quinn", "len": 42, "nested": {"deep": "value"}}
    # Default: the event kind only — no arbitrary payload value crosses the
    # wire; stable identifiers live in the other envelope data keys.
    assert redact_summary(payload, "commented") == "commented"
    env = make_envelope("default", _row(kind="commented", payload=payload))
    assert env["data"]["summary"] == "commented"
    assert len(env["data"]["summary"]) <= 200
    assert "super-secret" not in json.dumps(env)
    # Opt-in preview: allowlisted safe fields only; secret-ish, body-like and
    # nested values excluded; capped with explicit truncation markers.
    preview = redact_summary(payload, "commented", preview=True)
    assert "author=quinn" in preview
    assert "super-secret-value" not in preview and "hunter2" not in preview
    assert "note=" not in preview and "len=" not in preview and "nested" not in preview
    assert len(preview) <= 200


def test_envelope_within_256kib_cap():
    payload = {"big": "y" * 5000}
    env = make_envelope("default", _row(payload=payload))
    assert len(json.dumps(env).encode()) <= ENVELOPE_MAX_BYTES


def test_resync_envelope():
    env = make_resync_envelope("default", 900, "ids restarted")
    assert env["name"] == "kanban.board.resynced"
    assert env["eventId"] == "hbkmcp:default:resync:900"
    assert env["data"]["wake_default"] is True


# --- filters (design §9 items 4, 5) -------------------------------------------------

def _env(name="kanban.task.completed", board="default", task_id="t_0001",
         category="lifecycle", wake=True):
    return {"eventId": f"hbkmcp:{board}:1", "name": name, "timestamp": "t",
            "data": {"board": board, "task_id": task_id, "category": category,
                     "wake_default": wake, "summary": "s"}, "cursor": f"{board}:1"}


def test_two_clients_filtered_independently():
    a = SubscriptionScope(boards=("alpha",), task_id="t_0001")
    b = SubscriptionScope(boards=("alpha",), task_id="t_0002")
    assert matches(a, _env(board="alpha", task_id="t_0001"))
    assert not matches(a, _env(board="alpha", task_id="t_0002"))
    assert matches(b, _env(board="alpha", task_id="t_0002"))
    assert not matches(b, _env(board="alpha", task_id="t_0001"))


def test_cross_board_denial():
    sub = SubscriptionScope(boards=("alpha",))
    assert not matches(sub, _env(board="beta"))
    assert matches(sub, _env(board="alpha"))


def test_wake_default_only_when_unscoped():
    sub = SubscriptionScope()
    assert matches(sub, _env())  # lifecycle wake default on
    assert not matches(sub, _env(category="info", wake=False))  # commented off by default
    assert not matches(sub, _env(category="run", wake=False))
    explicit_run = SubscriptionScope(categories=("run",))
    assert matches(explicit_run, _env(category="run", wake=False, name="kanban.task.claimed"))


def test_event_types_filter_with_globs():
    sub = SubscriptionScope(event_types=("kanban.task.review_*",))
    assert matches(sub, _env(name="kanban.task.review_requested"))
    assert not matches(sub, _env(name="kanban.task.completed"))


def test_scope_boards_intersects_and_rejects():
    assert scope_boards(SubscriptionScope(boards=("alpha", "gamma")), ("alpha", "beta")) == ("alpha",)
    assert scope_boards(SubscriptionScope(), ("alpha",)) == ("alpha",)

def test_preview_is_single_line_but_not_semantic_redaction():
    from hermes_kanban_mcp.events.envelope import redact_summary

    payload = {"title": "Line one\nLine two\tprivate example", "password": "omit"}
    assert redact_summary(payload, "created") == "created"
    assert redact_summary(payload, "created", preview=True) == (
        "created title=Line one Line two private example"
    )
