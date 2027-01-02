"""Read-only event feed tools exposed when an EventHub is configured."""
from __future__ import annotations

from typing import Annotated, Any, Callable, Optional

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from hermes_kanban_mcp.client import HermesClient
from hermes_kanban_mcp.events.catalog import KIND_CATALOG, KindRule
from hermes_kanban_mcp.events.filters import SubscriptionScope, matches
from hermes_kanban_mcp.events.hub import EventHub
from hermes_kanban_mcp.tool_types import BoardArg


def _subscription_covers(scope: SubscriptionScope, board: str, query: SubscriptionScope) -> bool:
    """Does a registered scope overlap the requested task/known event types?

    A board-wide/task-wide grant is relevant when it could deliver the requested
    event. Event/category matching uses the delivery predicate, including
    wake-default behavior and the resync control event's null task id.
    """
    if scope.boards and board not in scope.boards:
        return False
    if query.task_id is not None and scope.task_id not in (None, query.task_id):
        return False
    if not query.event_types and not query.categories:
        return True
    for rule in set(KIND_CATALOG.values()) | {KindRule("kanban.board.resynced", "state", True)}:
        task_id = None if rule.event_type == "kanban.board.resynced" else query.task_id or scope.task_id
        envelope = {"name": rule.event_type, "data": {
            "board": board, "task_id": task_id, "category": rule.category,
            "wake_default": rule.wake_default,
        }}
        if matches(query, envelope) and matches(scope, envelope):
            return True
    return False


def register_event_tools(tool: Callable, client: HermesClient, events: Optional[EventHub]) -> None:
    # ===================================================================================
    # Event subsystem (optional: only registered when an EventHub is wired in)
    # ===================================================================================

    def _events_board(board: Optional[str]) -> str:
        configured = tuple(events.boards)
        chosen = board or (configured[0] if len(configured) == 1 else client.default_board)
        if not chosen or chosen not in configured:
            raise ToolError(f"board {chosen!r} is not among this server's configured event boards "
                            f"({', '.join(configured) or 'none'})")
        return chosen

    if events is not None:
        @tool(("WEBSOCKET", "/events"), read_only=True, idempotent=True)
        async def kanban_events_list(
            board: BoardArg = None,
            task_id: Annotated[Optional[str], Field(description="Only report events for this task.")] = None,
            event_types: Annotated[Optional[list[str]], Field(
                description="Glob patterns of event names to scope the report (e.g. kanban.task.review_*).")] = None,
            categories: Annotated[Optional[list[str]], Field(
                description="Scope to these categories: lifecycle, attention, state, info, run.")] = None,
            diagnostics: Annotated[bool, Field(
                description="Include redacted grant health, pending/retry/terminal counts and retained audit totals.")] = False,
            include_revoked: Annotated[bool, Field(description="Include revoked subscriptions.")] = True,
            limit: Annotated[int, Field(ge=1, le=200, description="Maximum matching subscriptions to return.")] = 100,
            skip: Annotated[int, Field(ge=0, description="Skip this many matching subscriptions.")] = 0,
        ) -> dict[str, Any]:
            """Catalog of normalized Kanban event types plus board feed state and paginated,
            redacted subscriptions that cover the selected board/task/known event scope.
            Stats are server-wide; per-grant diagnostics and last_cursor cover the
            entire matching grant, not the requested filter. last_cursor is the last
            chronological acknowledgement, not a contiguous or high-water checkpoint.
            Set diagnostics=true for delivery evidence. Read-only; acknowledgement
            is not proof a receiving client displayed a response."""
            import time

            resolved = _events_board(board)
            scope = SubscriptionScope.from_args({"task_id": task_id, "event_types": event_types,
                                                 "categories": categories})
            selected = [s for s in events.store.list(include_revoked=include_revoked)
                        if _subscription_covers(s.scope, resolved, scope)]
            page = selected[skip:skip + limit]
            now = time.time()
            subscriptions = [{
                "id": s.id, "delivery": s.delivery, "boards": sorted(s.scope.boards),
                "task_id": s.scope.task_id, "event_types": sorted(s.scope.event_types),
                "categories": sorted(s.scope.categories), "expires_at": s.expires_at,
                "revoked": s.revoked, "last_cursor": s.last_cursor,
                **({"diagnostics": events.store.subscription_diagnostics(s.id, now)} if diagnostics else {}),
            } for s in page]
            return {"ok": True, "board": resolved, "boards": [resolved],
                    "cursor": events.store.board_cursor(resolved),
                    "generation": events.store.board_generation(resolved),
                    "reset_probe_status": events.reset_probe_status(resolved),
                    "event_types": sorted({r.event_type for r in KIND_CATALOG.values()}),
                    "categories": sorted({r.category for r in KIND_CATALOG.values()}),
                    "subscriptions": subscriptions, "subscriptions_total": len(selected),
                    "subscriptions_truncated": skip + len(page) < len(selected),
                    "limit": limit, "skip": skip,
                    "stats": events.store.stats()}

        @tool(("WEBSOCKET", "/events"), read_only=True, idempotent=True)
        async def kanban_events_poll(
            board: BoardArg = None,
            since: Annotated[Optional[int], Field(
                description="Return only events with a row id greater than this cursor "
                            "(from a previous poll's next_cursor, or a create response's events_cursor).")] = None,
            limit: Annotated[int, Field(ge=1, le=200, description="Maximum ordinary rows, plus at most one resync notice.")] = 50,
            task_id: Annotated[Optional[str], Field(description="Only events for this task.")] = None,
            event_types: Annotated[Optional[list[str]], Field(
                description="Glob patterns of event names (e.g. kanban.task.completed).")] = None,
            categories: Annotated[Optional[list[str]], Field(
                description="Scope to these categories: lifecycle, attention, state, info, run.")] = None,
            generation: Annotated[Optional[int], Field(ge=1,
                description="Board generation from the previous poll; detects stale cursors even if row ids overlap.")] = None,
        ) -> dict[str, Any]:
            """Poll normalized Kanban lifecycle events (cursor-based, at-least-once). The
            universal fallback for clients without native MCP events: same envelopes as
            webhook delivery, dedup on ``eventId``, advance with ``next_cursor``; space
            polls >= 1s (``nextPollMs``). ``truncated: true`` means your cursor fell
            outside the retained window — including a stale cursor above the current
            tail after a board reset. Save and pass the returned ``generation``
            with ``next_cursor``. A resync control notice never advances the row
            cursor; legacy callers may see the notice repeatedly."""
            resolved = _events_board(board)
            scope = SubscriptionScope.from_args({"task_id": task_id, "event_types": event_types,
                                                 "categories": categories})
            result = events.store.poll(resolved, since, scope, limit, generation)
            return {"ok": True, "board": resolved, "reset_probe_status": events.reset_probe_status(resolved), **result}
