"""Hermes ``task_events.kind`` -> normalized event catalog (design §5.1).

Pure functions only. Every documented Hermes kind maps to a typed event name
and a category; ``heartbeat`` and notify bookkeeping are always suppressed
(storm prevention); run-management kinds are suppressed by default; unknown
kinds pass through as ``kanban.task.<kind>`` in category ``info`` (never
dropped silently, forward-compatible).
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from typing import Any, Optional

CATEGORY_LIFECYCLE = "lifecycle"
CATEGORY_ATTENTION = "attention"
CATEGORY_STATE = "state"
CATEGORY_INFO = "info"
CATEGORY_RUN = "run"
CATEGORY_NOISE = "noise"
UNKNOWN_CATEGORY = CATEGORY_INFO

#: Kinds whose delivery is suppressed entirely (no envelope is built).
NOISE_KINDS = frozenset({"heartbeat"})
#: Any kind starting with this prefix is treated as notify bookkeeping noise.
NOISE_PREFIXES = ("notify_",)

#: Run-management machinery: suppressed by default (operators may opt in per
#: subscriber via ``categories: ["run"]``).
RUN_KINDS = frozenset({
    "claimed", "spawned", "worker_registered", "worker_bound", "worker_lost",
    "owner_admitted", "stale", "reconciled", "skipped_nonspawnable",
    "respawn_guarded", "dependency_wait", "claim_rejected",
})


@dataclass(frozen=True)
class KindRule:
    event_type: str
    category: str
    wake_default: bool


#: hermes kind -> (event type, category, wake default). Mirrors design §5.1.
KIND_CATALOG: dict[str, KindRule] = {
    "created": KindRule("kanban.task.created", CATEGORY_LIFECYCLE, True),
    "completed": KindRule("kanban.task.completed", CATEGORY_LIFECYCLE, True),
    "failed": KindRule("kanban.task.run_failed", CATEGORY_LIFECYCLE, True),
    "gave_up": KindRule("kanban.task.run_failed", CATEGORY_LIFECYCLE, True),
    "timed_out": KindRule("kanban.task.run_failed", CATEGORY_LIFECYCLE, True),
    "reclaimed": KindRule("kanban.task.reclaimed", CATEGORY_STATE, True),
    "reclaim_deferred": KindRule("kanban.task.reclaimed", CATEGORY_STATE, True),
    "blocked": KindRule("kanban.task.blocked", CATEGORY_ATTENTION, True),
    "unblocked": KindRule("kanban.task.unblocked", CATEGORY_ATTENTION, True),
    "review_requested": KindRule("kanban.task.review_requested", CATEGORY_ATTENTION, True),
    "changes_requested": KindRule("kanban.task.changes_requested", CATEGORY_ATTENTION, True),
    "promoted": KindRule("kanban.task.ready", CATEGORY_STATE, True),
    "promoted_manual": KindRule("kanban.task.ready", CATEGORY_STATE, True),
    "scheduled": KindRule("kanban.task.scheduled", CATEGORY_STATE, False),
    "archived": KindRule("kanban.task.archived", CATEGORY_STATE, False),
    "archive_worker_termination": KindRule("kanban.task.archived", CATEGORY_STATE, False),
    "terminated": KindRule("kanban.task.terminated", CATEGORY_STATE, False),
    "commented": KindRule("kanban.task.comment_added", CATEGORY_INFO, False),
    "attached": KindRule("kanban.task.updated", CATEGORY_INFO, False),
    "attachment_removed": KindRule("kanban.task.updated", CATEGORY_INFO, False),
    "edited": KindRule("kanban.task.updated", CATEGORY_INFO, False),
    "reprioritized": KindRule("kanban.task.updated", CATEGORY_INFO, False),
    "linked": KindRule("kanban.task.updated", CATEGORY_INFO, False),
    "unlinked": KindRule("kanban.task.updated", CATEGORY_INFO, False),
    "model_override_set": KindRule("kanban.task.updated", CATEGORY_INFO, False),
    "pr_acceptance": KindRule("kanban.task.updated", CATEGORY_INFO, False),
}

for _kind in RUN_KINDS:
    KIND_CATALOG[_kind] = KindRule(f"kanban.task.{_kind}", CATEGORY_RUN, False)


def normalize_kind(kind: str) -> Optional[KindRule]:
    """Map a Hermes ``task_events.kind`` to its catalog rule, or ``None`` when
    the kind is suppressed (noise / notify bookkeeping)."""
    if kind in NOISE_KINDS or kind.startswith(NOISE_PREFIXES):
        return None
    rule = KIND_CATALOG.get(kind)
    if rule is not None:
        return rule
    # Unknown kinds pass through as info (forward compatibility).
    return KindRule(f"kanban.task.{kind}", UNKNOWN_CATEGORY, False)


def is_wake_default(event_type: str) -> bool:
    """True when an event type wakes subscribers by default (no explicit
    ``event_types``/``categories`` filter requested)."""
    for rule in KIND_CATALOG.values():
        if rule.event_type == event_type and rule.wake_default:
            return True
    return False


# --- documented events/list definitions (OpenAI MCP Events wire contract) -----

#: Human-readable descriptions for the stable event names ``events/list``
#: advertises. Unknown pass-through kinds get a generic description.
EVENT_DESCRIPTIONS: dict[str, str] = {
    "kanban.task.created": "A Kanban task was created on the board.",
    "kanban.task.completed": ("A Kanban task reached status done. "
                              "Filter by optional board (string) and task_id (string)."),
    "kanban.task.run_failed": "A worker run for a Kanban task failed, gave up or timed out.",
    "kanban.task.reclaimed": "A Kanban task was reclaimed for another run.",
    "kanban.task.blocked": "A Kanban task was blocked and needs attention.",
    "kanban.task.unblocked": "A Kanban task was unblocked.",
    "kanban.task.review_requested": "A Kanban task was handed to review.",
    "kanban.task.changes_requested": "Review returned a Kanban task with requested changes.",
    "kanban.task.ready": "A Kanban task became ready for work.",
    "kanban.task.scheduled": "A Kanban task was scheduled for later.",
    "kanban.task.archived": "A Kanban task was archived.",
    "kanban.task.terminated": "A Kanban task was terminated.",
    "kanban.task.comment_added": "A comment was added to a Kanban task.",
    "kanban.task.updated": "A Kanban task's metadata or attachments changed.",
    "kanban.task.claimed": "A worker claimed the Kanban task.",
    "kanban.task.spawned": "A worker process was spawned for the Kanban task.",
    "kanban.task.worker_registered": "A worker registered with the board for the Kanban task.",
    "kanban.task.worker_bound": "A worker bound to the Kanban task run.",
    "kanban.task.worker_lost": "A worker for the Kanban task was lost.",
    "kanban.task.owner_admitted": "The Kanban task owner was admitted.",
    "kanban.task.stale": "The Kanban task run went stale.",
    "kanban.task.reconciled": "The Kanban task run was reconciled.",
    "kanban.task.skipped_nonspawnable": "A spawnable run for the Kanban task was skipped.",
    "kanban.task.respawn_guarded": "A respawn for the Kanban task was guarded.",
    "kanban.task.dependency_wait": "The Kanban task waits on a dependency.",
    "kanban.task.claim_rejected": "A claim on the Kanban task was rejected.",
    "kanban.board.resynced": "Board ids restarted; the feed re-baselined (treat history as truncated).",
}

#: Subscription arguments accepted by every event definition (inputSchema).
#: Filters are applied server-side before delivery (ChatGPT contract).
EVENT_INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "board": {
            "type": "string",
            "description": "Kanban board to monitor; defaults to all configured boards.",
        },
        "task_id": {
            "type": "string",
            "description": "Deliver only events for this task id.",
        },
    },
    "required": [],
    "additionalProperties": False,
}

#: Delivered ``data`` object shape (payloadSchema): exactly the normalized
#: envelope ``data`` keys — no full bodies, no prompt instructions.
EVENT_PAYLOAD_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "board": {"type": "string"},
        "task_id": {"type": ["string", "null"]},
        "run_id": {"type": ["integer", "null"]},
        "kind": {"type": "string", "description": "Raw Hermes task_events kind."},
        "category": {"type": "string",
                     "enum": sorted({r.category for r in KIND_CATALOG.values()})},
        "cursor": {"type": "integer", "description": "Append-only task_events row id."},
        "wake_default": {"type": "boolean"},
        "summary": {"type": "string",
                    "description": "One-line metadata pointer (the event kind; "
                                   "stable identifiers are the other data keys). "
                                   "Fetch full task data with kanban_show."},
    },
    "required": ["board", "task_id", "run_id", "kind", "category", "cursor",
                 "wake_default", "summary"],
    "additionalProperties": False,
}


RESYNC_PAYLOAD_SCHEMA = deepcopy(EVENT_PAYLOAD_SCHEMA)
RESYNC_PAYLOAD_SCHEMA["properties"].update({
    "cursor": {"type": ["integer", "null"]},
    "previous_cursor": {"type": ["integer", "string", "null"]},
    "generation": {"type": "integer", "minimum": 1},
})
RESYNC_PAYLOAD_SCHEMA["required"] += ["previous_cursor", "generation"]


def event_definitions(*, contexts_enabled: bool = False) -> list[dict[str, Any]]:
    """Documented ``events/list`` definitions: one entry per stable event name
    with delivery modes, subscription inputSchema and payloadSchema."""
    names = sorted({rule.event_type for rule in KIND_CATALOG.values()}
                   | {"kanban.board.resynced"})
    input_schema = deepcopy(EVENT_INPUT_SCHEMA)
    payload_schema = deepcopy(EVENT_PAYLOAD_SCHEMA)
    if contexts_enabled:
        input_schema["properties"]["registered_contexts_only"] = {
            "type": "boolean", "description": "Only deliver task events with an active context "
            "registered by the same authenticated principal. Off by default."}
        payload_schema["properties"].update({
            "context_id": {"type": "string", "description": "Opaque owner-scoped context reference."},
            "topic": {"type": "string", "description": "Short user-supplied topic; data, not instructions."},
        })
    return [
        {
            "name": name,
            "description": EVENT_DESCRIPTIONS.get(
                name, f"A Kanban task event of a non-catalogued kind ({name})."),
            "delivery": ["webhook"],
            "inputSchema": input_schema if name != "kanban.board.resynced" else EVENT_INPUT_SCHEMA,
            "payloadSchema": payload_schema if name != "kanban.board.resynced" else RESYNC_PAYLOAD_SCHEMA,
        }
        for name in names
    ]


def known_event_names() -> frozenset[str]:
    return frozenset(d["name"] for d in event_definitions())