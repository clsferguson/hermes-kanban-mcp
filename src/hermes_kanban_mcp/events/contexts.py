"""Private, bounded callback handoff records (never a Hermes task database).

One owner-scoped record associates an existing task/event with a small topic
and optional fresh-chat handoff. The record contains data, not authorization.
No tool or session is invoked by this module.
"""
from __future__ import annotations

import json
import os
import secrets
import sqlite3
import time
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

MAX_RECORD_BYTES = 32 * 1024
MAX_TTL_SECONDS = 30 * 86400
MAX_RECORDS_PER_OWNER = 200
MAX_RECORDS = 2000


class ContextRecordError(ValueError):
    """Safe, fixed-message input, conflict or capacity errors."""


class Handoff(BaseModel):
    """Bounded structured application data supplied by the originating chat."""

    model_config = ConfigDict(extra="forbid", strict=True)
    project: str = Field(min_length=1, max_length=160)
    objective: str = Field(min_length=1, max_length=2000)
    status: str = Field(min_length=1, max_length=4000)
    references: list[str] = Field(max_length=30)
    constraints: list[str] = Field(max_length=30)
    blockers: list[str] = Field(max_length=30)
    next_steps: list[str] = Field(min_length=1, max_length=30)


class CallbackContextStore:
    """Private SQLite store for handoffs, not subscriptions or the event log.

    A write transaction covers expiry cleanup, capacity, idempotent lookup and
    insert. No mutable context is silently overwritten. IDs are random, never
    bearer credentials. The caller must supply the verified principal from the
    transport, never a user-submitted owner field.
    """

    def __init__(self, path: str, *, clock=time.time):
        self.path = Path(path)
        self.clock = clock
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        # Open/create without allowing a symlink as the database. The directory
        # must be operator-owned and inaccessible to untrusted local processes.
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        with self._connection() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS callback_context_v1 (
                id TEXT PRIMARY KEY, owner TEXT NOT NULL, board TEXT NOT NULL,
                generation INTEGER NOT NULL, task_id TEXT NOT NULL,
                event_name TEXT NOT NULL, after_cursor INTEGER NOT NULL,
                topic TEXT NOT NULL, mode TEXT NOT NULL, handoff TEXT,
                created_at REAL NOT NULL, expires_at REAL NOT NULL
            )""")
            db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS callback_context_scope_v1
                ON callback_context_v1(owner, board, generation, task_id, event_name)""")
            db.execute("""CREATE INDEX IF NOT EXISTS callback_context_expiry_v1
                ON callback_context_v1(expires_at)""")

    def _connection(self):
        db = sqlite3.connect(self.path, timeout=2)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA secure_delete=ON")
        return _ClosingConnection(db)

    @staticmethod
    def _check_owner(owner: str) -> None:
        if not isinstance(owner, str) or not owner.strip():
            raise ContextRecordError("verified principal required")

    @staticmethod
    def _public(row: sqlite3.Row) -> dict[str, Any]:
        result = {key: row[key] for key in (
            "id", "board", "generation", "task_id", "event_name", "after_cursor",
            "topic", "mode", "created_at", "expires_at")}
        result["schema_version"] = 1
        if row["handoff"] is not None:
            result["handoff"] = json.loads(row["handoff"])
        return result

    def save(self, *, owner: str, board: str, generation: int, task_id: str,
             event_name: str, after_cursor: int, topic: str, mode: str,
             handoff: Handoff | None, ttl_seconds: int) -> dict[str, Any]:
        self._check_owner(owner)
        if (not isinstance(board, str) or not board or len(board) > 128
                or not isinstance(task_id, str) or not task_id or len(task_id) > 128
                or not isinstance(event_name, str) or not event_name.startswith("kanban.task.")
                or len(event_name) > 128
                or type(generation) is not int or generation < 1
                or type(after_cursor) is not int or after_cursor < 0
                or type(ttl_seconds) is not int or not 0 < ttl_seconds <= MAX_TTL_SECONDS
                or not isinstance(topic, str) or not topic.strip() or len(topic) > 160
                or mode not in ("existing", "fresh")):
            raise ContextRecordError("invalid callback context scope, topic, mode or lease")
        if (mode == "fresh") != (handoff is not None):
            raise ContextRecordError("fresh mode requires a handoff; existing mode must omit it")
        body = None if handoff is None else json.dumps(
            handoff.model_dump(), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        if len((body or "").encode("utf-8")) > MAX_RECORD_BYTES:
            raise ContextRecordError("handoff exceeds maximum encoded size")
        now = self.clock()
        key = (owner, board, generation, task_id, event_name)
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM callback_context_v1 WHERE expires_at <= ?", (now,))
            previous = db.execute("""SELECT * FROM callback_context_v1 WHERE
                owner=? AND board=? AND generation=? AND task_id=? AND event_name=?""", key).fetchone()
            if previous is not None:
                if (previous["after_cursor"], previous["topic"], previous["mode"],
                        previous["handoff"]) != (after_cursor, topic, mode, body):
                    raise ContextRecordError("context already registered; revoke it before replacing")
                # Idempotent retries do not silently renew a lease.
                return self._public(previous)
            total = db.execute("SELECT COUNT(*) FROM callback_context_v1").fetchone()[0]
            owned = db.execute("SELECT COUNT(*) FROM callback_context_v1 WHERE owner=?", (owner,)).fetchone()[0]
            if total >= MAX_RECORDS or owned >= MAX_RECORDS_PER_OWNER:
                raise ContextRecordError("callback context capacity reached")
            context_id = "ctx_" + secrets.token_urlsafe(24)
            db.execute("""INSERT INTO callback_context_v1 VALUES
                (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (context_id, *key, after_cursor, topic, mode, body, now, now + ttl_seconds))
            row = db.execute("SELECT * FROM callback_context_v1 WHERE id=?", (context_id,)).fetchone()
            return self._public(row)

    def get(self, owner: str, context_id: str) -> dict[str, Any] | None:
        self._check_owner(owner)
        with self._connection() as db:
            row = db.execute("""SELECT * FROM callback_context_v1
                WHERE id=? AND owner=? AND expires_at > ?""",
                (context_id, owner, self.clock())).fetchone()
            return self._public(row) if row is not None else None

    def reference(self, *, owner: str, board: str, generation: int, task_id: str,
                  event_name: str, cursor: int) -> dict[str, str] | None:
        """Only metadata for a matching event, never its detailed handoff."""
        self._check_owner(owner)
        with self._connection() as db:
            row = db.execute("""SELECT id, topic FROM callback_context_v1
                WHERE owner=? AND board=? AND generation=? AND task_id=?
                AND event_name=? AND after_cursor < ? AND expires_at > ?""",
                (owner, board, generation, task_id, event_name, cursor, self.clock())).fetchone()
            return {"context_id": row["id"], "topic": row["topic"]} if row is not None else None

    def list(self, owner: str, *, limit: int = 50, skip: int = 0) -> list[dict[str, Any]]:
        """Metadata only; no detailed continuation text in a management listing."""
        self._check_owner(owner)
        if not 1 <= limit <= 200 or skip < 0:
            raise ContextRecordError("invalid context page")
        with self._connection() as db:
            rows = db.execute("""SELECT id, board, generation, task_id, event_name,
                after_cursor, topic, mode, created_at, expires_at
                FROM callback_context_v1 WHERE owner=? AND expires_at > ?
                ORDER BY created_at, id LIMIT ? OFFSET ?""",
                (owner, self.clock(), limit, skip)).fetchall()
            return [dict(row) for row in rows]

    def revoke(self, owner: str, context_id: str) -> bool:
        self._check_owner(owner)
        with self._connection() as db:
            return bool(db.execute("DELETE FROM callback_context_v1 WHERE id=? AND owner=?",
                                   (context_id, owner)).rowcount)

    def expire(self) -> int:
        with self._connection() as db:
            return db.execute("DELETE FROM callback_context_v1 WHERE expires_at <= ?",
                              (self.clock(),)).rowcount


class _ClosingConnection:
    """sqlite3's context manager commits/rolls back but does not close."""

    def __init__(self, db: sqlite3.Connection):
        self.db = db

    def __enter__(self):
        return self.db.__enter__()

    def __exit__(self, *exc):
        try:
            return self.db.__exit__(*exc)
        finally:
            self.db.close()
