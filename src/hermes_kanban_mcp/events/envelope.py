"""Normalized immutable event envelope (design §5.2).

One envelope shape for every delivery mode. ``eventId`` is derived from the
append-only ``task_events`` row id and stable across retries, so consumers
dedup on it. Uniqueness is scoped to a board generation: a board reset bumps
a durable per-board generation (design §5.4) and later-generation ids carry a
``g<generation>`` segment, so recreated-board row ids can never collide with
retained old-generation events. ``data`` carries no secrets, no full comment/
log bodies and no prompt directives — event text is data, never instructions.
The ``summary`` is a metadata-only one-line pointer (the event kind) by
default; operators may opt in to a small allowlisted preview
(``HERMES_KANBAN_EVENTS_PAYLOAD_PREVIEW``). Full task data: ``kanban_show``.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Optional

from hermes_kanban_mcp.events.catalog import KindRule, normalize_kind

#: Hard cap per the ChatGPT webhook contract (design §5.2 / §6.2).
ENVELOPE_MAX_BYTES = 256 * 1024
SUMMARY_MAX_CHARS = 200
_SCALAR_MAX_CHARS = 60
#: Opt-in preview allowlist (design §5.2): only these payload keys (matched
#: case-insensitively) may appear in a previewed summary; everything else
#: stays behind ``kanban_show``. Deliberately small and non-body: titles,
#: statuses, authors, reasons — never instruction-like or secret material.
PREVIEW_SAFE_KEYS = frozenset({"title", "status", "author", "reason"})
#: Payload keys never copied into a previewed summary (secret-ish names,
#: matched case-insensitively — the old exact-lowercase set missed
#: capitalized headers like "Authorization").
_REDACT_KEYS = frozenset({
    "token", "secret", "password", "api_key", "apikey", "authorization",
    "private_key", "certificate_key", "credential",
})


def _iso_utc(epoch_seconds: Any) -> str:
    try:
        ts = float(epoch_seconds)
    except (TypeError, ValueError):
        ts = datetime.now(timezone.utc).timestamp()
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def redact_summary(payload: Any, kind: str, *, preview: bool = False,
                   max_chars: int = SUMMARY_MAX_CHARS) -> str:
    """One-line event pointer, metadata-only by default.

    Default (``preview`` off): the event ``kind`` only — the stable
    identifiers (board, task_id, run_id, category, cursor, timestamp) already
    live in the envelope ``data``, so no arbitrary payload value crosses the
    wire. Opt-in (``preview`` on, operator ``HERMES_KANBAN_EVENTS_PAYLOAD_PREVIEW``):
    a small preview of allowlisted safe scalar fields (:data:`PREVIEW_SAFE_KEYS`),
    each clipped with an explicit ``…`` marker and the aggregate capped at
    ``max_chars`` with its own marker. Secret-ish keys are skipped
    case-insensitively; nested structures, full comment/log bodies and prompt
    directives never appear — event text is data, never instructions. Fetch
    full task data with ``kanban_show``.
    """
    parts: list[str] = [kind]
    if preview and isinstance(payload, dict):
        for key, value in payload.items():
            if not isinstance(value, (str, int, float, bool)) or value is None:
                continue
            low = str(key).lower()
            if low in _REDACT_KEYS or low not in PREVIEW_SAFE_KEYS:
                continue
            text = str(value)
            if len(text) > _SCALAR_MAX_CHARS:
                text = text[:_SCALAR_MAX_CHARS - 1] + "…"
            parts.append(f"{key}={text}")
            if sum(len(p) for p in parts) >= max_chars:
                parts.append("…")  # explicit aggregate truncation marker
                break
    summary = " ".join(parts)
    if len(summary) > max_chars:
        summary = summary[:max_chars - 1] + "…"
    return summary


def make_envelope(board: str, row: dict[str, Any], generation: int = 1,
                  *, preview: bool = False) -> Optional[dict[str, Any]]:
    """Build the envelope for one Hermes ``task_events`` row.

    Returns ``None`` for suppressed kinds (heartbeat / notify bookkeeping).

    ``generation`` is the board's durable reset generation (design §5.4):
    generation 1 keeps the legacy ``hbkmcp:<board>:<row>`` identity; later
    generations insert a ``g<generation>:`` segment so recreated-board row ids
    can never collide with retained old-generation event ids (existing events
    are never relabeled — the archived generation keeps its own ids).
    """
    kind = str(row.get("kind") or "")
    rule: KindRule | None = normalize_kind(kind)
    if rule is None:
        return None
    row_id = row.get("id")
    data: dict[str, Any] = {
        "board": board,
        "task_id": row.get("task_id"),
        "run_id": row.get("run_id"),
        "kind": kind,
        "category": rule.category,
        "cursor": row_id,
        "wake_default": rule.wake_default,
        "summary": redact_summary(row.get("payload"), kind, preview=preview),
    }
    gen_segment = f"g{int(generation)}:" if generation and int(generation) > 1 else ""
    envelope: dict[str, Any] = {
        "eventId": f"hbkmcp:{board}:{gen_segment}{row_id}",
        "name": rule.event_type,
        "timestamp": _iso_utc(row.get("created_at")),
        "data": data,
        "cursor": f"{board}:{row_id}",
    }
    return _cap(envelope)


def make_resync_envelope(board: str, previous_cursor: Any, reason: str,
                         generation: Optional[int] = None,
                         resume_cursor: Optional[int] = None) -> dict[str, Any]:
    """Synthetic ``kanban.board.resynced`` notice emitted after board-reset
    detection (design §5.4). There is no upstream gap/reset control event;
    this is the only reconciliation available through supported APIs.

    ``generation`` identifies the reset generation the notice belongs to
    (finding N3): successive genuine resets from the same row id get distinct
    stable eventIds, so a deduplicating consumer never discards the second
    notice. ``None`` keeps the legacy generation-1 identity shape."""
    gen_segment = f"g{int(generation)}:" if generation and int(generation) > 1 else ""
    data: dict[str, Any] = {
        "board": board,
        "task_id": None,
        "run_id": None,
        "kind": "board_resync",
        "category": "state",
        "cursor": resume_cursor,
        "previous_cursor": previous_cursor,
        "generation": int(generation or 1),
        "wake_default": True,
        "summary": f"board {board} reset detected; re-baselined ({reason})",
    }
    return _cap({
        "eventId": f"hbkmcp:{board}:{gen_segment}resync:{previous_cursor}",
        "name": "kanban.board.resynced",
        "timestamp": _iso_utc(None),
        "data": data,
        "cursor": f"{board}:{gen_segment}resync:{previous_cursor}",
    })


def _cap(envelope: dict[str, Any]) -> dict[str, Any]:
    """Enforce the 256 KiB hard cap: shrink the summary first, then mark
    truncation. The envelope itself is always far below the cap in practice."""
    encoded = json.dumps(envelope, separators=(",", ":")).encode("utf-8")
    if len(encoded) <= ENVELOPE_MAX_BYTES:
        return envelope
    data = dict(envelope["data"])
    data["summary"] = data.get("summary", "")[:SUMMARY_MAX_CHARS]
    data["truncated"] = True
    envelope = {**envelope, "data": data}
    encoded = json.dumps(envelope, separators=(",", ":")).encode("utf-8")
    while len(encoded) > ENVELOPE_MAX_BYTES and len(data["summary"]) > 0:
        data["summary"] = data["summary"][: max(0, len(data["summary"]) - 32)]
        encoded = json.dumps({**envelope, "data": data}, separators=(",", ":")).encode("utf-8")
    return {**envelope, "data": data}