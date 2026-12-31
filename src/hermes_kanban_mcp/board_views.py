"""Bounded task and board projections; no network or MCP dependencies."""
from __future__ import annotations

from typing import Any, Optional

LIST_DEFAULT_LIMIT = 50
LIST_MAX_LIMIT = 200
SHOW_MAX_EVENTS = 50
# Compact-by-default caps for the show payload's bulky sections (comments, runs, child
# results, linked tasks). Opt-in `expand` returns a section uncapped. Mirrors SHOW_MAX_EVENTS.
SHOW_MAX_SECTION = 50
SHOW_EXPANDABLE = ("comments", "runs", "child_results", "link_tasks")

def _compact(task: dict[str, Any]) -> dict[str, Any]:
    """Row shape for list results: enough to route on, nothing bulky."""
    row = {k: task.get(k) for k in (
        "id", "title", "status", "assignee", "priority", "tenant", "created_by",
        "created_at", "started_at", "completed_at", "block_kind", "scheduled_until")}
    if "link_counts" in task:
        row["link_counts"] = task["link_counts"]
    if "comment_count" in task:
        row["comment_count"] = task["comment_count"]
    if task.get("progress"):
        row["progress"] = task["progress"]
    if task.get("warnings"):
        row["warnings"] = task["warnings"]
    return row


def project_board(data: dict[str, Any], *, status: Optional[str], assignee: Optional[str],
                  search: Optional[str], skip: int, limit: int) -> dict[str, Any]:
    """Filter and page a dashboard snapshot in column/dispatch order."""
    needle = (search or "").strip().lower()
    rows: list[dict[str, Any]] = []
    for column in data.get("columns", []):
        col = column.get("name")
        if status and col != status:
            continue
        for task in column.get("tasks", []):
            if assignee and task.get("assignee") != assignee:
                continue
            if needle and needle not in (task.get("title") or "").lower():
                continue
            row = _compact(task)
            row["status"] = task.get("status") or col
            rows.append(row)
    total = len(rows)
    page = rows[skip:skip + limit]
    return {"tasks": page, "returned": len(page), "total_matching": total,
            "truncated": total > skip + len(page), "limit": limit, "skip": skip}


def project_task(data: dict[str, Any], *, include_heartbeats: bool,
                 expand: Optional[list[str]]) -> dict[str, Any]:
    """Bound bulky sections in the fresh task response, retaining newest entries."""
    events = data.get("events") or []
    if not include_heartbeats:
        events = [e for e in events if e.get("kind") != "heartbeat"]
    dropped = max(0, len(events) - SHOW_MAX_EVENTS)
    data["events"] = events[-SHOW_MAX_EVENTS:]
    if dropped:
        data["events_truncated"] = dropped
    for section in SHOW_EXPANDABLE:
        items = data.get(section)
        if not isinstance(items, list) or section in (expand or ()):
            continue
        if len(items) > SHOW_MAX_SECTION:
            data[section] = items[-SHOW_MAX_SECTION:]  # keep the most recent entries
            data[f"{section}_truncated"] = len(items) - SHOW_MAX_SECTION
    return data
