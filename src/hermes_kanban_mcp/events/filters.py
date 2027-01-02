"""Per-subscriber scope filters (design §5.3).

Narrow filters only — no blanket board broadcasts. A subscriber with no
``task_id`` and no explicit ``event_types``/``categories`` receives only
wake-default types; run-management events are delivered only when explicitly
requested; ``commented`` is off by default (self-trigger loop risk, §6.4).
"""

from __future__ import annotations

import fnmatch
from dataclasses import dataclass
from typing import Any, Sequence

CATEGORY_RUN = "run"


@dataclass(frozen=True)
class SubscriptionScope:
    """Narrowing filters attached to one subscription record."""

    boards: tuple[str, ...] = ()
    task_id: str | None = None
    event_types: tuple[str, ...] = ()
    categories: tuple[str, ...] = ()
    registered_contexts_only: bool = False

    @classmethod
    def from_args(cls, args: dict[str, Any]) -> "SubscriptionScope":
        return cls(
            boards=tuple(args.get("boards") or ()),
            task_id=(str(args["task_id"]) if args.get("task_id") else None),
            event_types=tuple(str(t) for t in (args.get("event_types") or ())),
            categories=tuple(str(c) for c in (args.get("categories") or ())),
        )

    def canonical(self) -> dict[str, Any]:
        """Deterministic identity input (design §5.3): (scope, callback URL,
        name) canonicalized so re-subscribe with equal filters is idempotent."""
        return {
            "boards": sorted(self.boards),
            "task_id": self.task_id,
            "event_types": sorted(self.event_types),
            "categories": sorted(self.categories),
            **({"registered_contexts_only": True} if self.registered_contexts_only else {}),
        }


def _explicitly_requested(scope: SubscriptionScope, category: str) -> bool:
    return category in scope.categories or bool(scope.event_types)


def matches(scope: SubscriptionScope, envelope: dict[str, Any]) -> bool:
    """True when ``envelope`` should be delivered to this subscriber."""
    data = envelope.get("data") or {}
    board = data.get("board")
    if scope.boards and board not in scope.boards:
        return False
    if scope.task_id is not None and data.get("task_id") != scope.task_id:
        return False
    category = data.get("category")
    name = envelope.get("name") or ""
    if scope.event_types:
        if not any(fnmatch.fnmatchcase(name, pattern) for pattern in scope.event_types):
            return False
    elif scope.categories:
        if category not in scope.categories:
            return False
    else:
        # Wake-default-only subscription: run machinery and info noise stay out
        # unless explicitly requested.
        if category == CATEGORY_RUN and not _explicitly_requested(scope, CATEGORY_RUN):
            return False
        if not data.get("wake_default"):
            return False
    return True


def scope_boards(scope: SubscriptionScope, configured: Sequence[str]) -> tuple[str, ...]:
    """Board allowlist for a subscription: explicit boards intersected with the
    server's configured boards; an empty scope means all configured boards."""
    if not scope.boards:
        return tuple(configured)
    allowed = tuple(configured)
    return tuple(b for b in scope.boards if b in allowed)