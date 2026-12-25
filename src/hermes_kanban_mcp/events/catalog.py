"""Hermes ``task_events.kind`` -> normalized event catalog (design §5.1).

Pure functions only. Every documented Hermes kind maps to a typed event name
and a category; ``heartbeat`` and notify bookkeeping are always suppressed
(storm prevention); run-management kinds are suppressed by default; unknown
kinds pass through as ``kanban.task.<kind>`` in category ``info`` (never
dropped silently, forward-compatible).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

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