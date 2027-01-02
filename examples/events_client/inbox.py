"""Optional SDK-free durable notification inbox (no server or task actions).

Call accept only AFTER the independent receiver has authenticated the request.
The configured local grant key, not an incoming header, scopes receipts.
"""
from __future__ import annotations

from contextlib import closing, contextmanager
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import time


class DurableInbox:
    def __init__(self, path: str, *, max_records: int = 2000,
                 max_bytes: int = 32 * 1024 * 1024,
                 retention_seconds: int = 7 * 86400,
                 noise_limit: int = 3, noise_window_seconds: int = 60,
                 clock=time.time):
        if (not 1 <= max_records <= 100_000 or not 1 <= max_bytes <= 256 * 1024 * 1024
                or not 1 <= retention_seconds <= 30 * 86400
                or not 1 <= noise_limit <= 100 or not 1 <= noise_window_seconds <= 3600):
            raise ValueError("invalid inbox bounds")
        self.path = Path(path)
        self.max_records = max_records
        self.max_bytes = max_bytes
        self.retention_seconds = retention_seconds
        self.noise_limit = noise_limit
        self.noise_window_seconds = noise_window_seconds
        self.clock = clock
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.path.is_symlink():
            raise ValueError("inbox database cannot be a symlink")
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            if hasattr(os, "fchmod"):
                os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        with self._db() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS inbox_v1 (
                grant_key TEXT NOT NULL, event_id TEXT NOT NULL, board TEXT NOT NULL,
                task_key TEXT NOT NULL, noisy INTEGER NOT NULL, held INTEGER NOT NULL,
                received_at REAL NOT NULL, acknowledged_at REAL, body BLOB NOT NULL,
                PRIMARY KEY(grant_key, event_id))""")
            db.execute("""CREATE INDEX IF NOT EXISTS inbox_noise_v1 ON inbox_v1
                (grant_key, board, task_key, noisy, received_at)""")

    @contextmanager
    def _db(self):
        with closing(sqlite3.connect(self.path, timeout=2)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA secure_delete=ON")
            with db:
                yield db

    @staticmethod
    def _check_grant(grant: str) -> None:
        if not isinstance(grant, str) or not grant.strip() or len(grant) > 256:
            raise ValueError("configured local grant key required")

    @staticmethod
    def _trace(grant: str, event_id: str) -> str:
        # This is correlation, not authenticated causal provenance or authority.
        return "trace_" + hashlib.sha256(json.dumps([grant, event_id],
                                                   separators=(",", ":")).encode()).hexdigest()[:32]

    def accept(self, grant: str, event: dict) -> bool:
        """Durable receipt after verified scope. Duplicate is success; full is retry."""
        self._check_grant(grant)
        event_id = event.get("eventId")
        data = event.get("data")
        if not isinstance(event_id, str) or not event_id or len(event_id) > 1024 or not isinstance(data, dict):
            raise ValueError("invalid event pointer")
        board, task, category = data.get("board"), data.get("task_id"), data.get("category")
        if (not isinstance(board, str) or not board or len(board) > 256
                or (task is not None and (not isinstance(task, str) or len(task) > 256))
                or not isinstance(category, str)):
            raise ValueError("invalid event scope")
        body = json.dumps(event, separators=(",", ":"), ensure_ascii=False,
                          allow_nan=False).encode("utf-8")
        if len(body) > 256 * 1024:
            return False
        now = self.clock()
        noisy = category in ("info", "run") and event.get("name") != "kanban.task.completed"
        # task_key includes a namespace marker to distinguish null from "".
        task_key = json.dumps(task, ensure_ascii=False)
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""DELETE FROM inbox_v1 WHERE acknowledged_at IS NOT NULL
                          AND acknowledged_at <= ?""", (now - self.retention_seconds,))
            if db.execute("SELECT 1 FROM inbox_v1 WHERE grant_key=? AND event_id=?",
                          (grant, event_id)).fetchone():
                return True  # immutable first accepted event; never another action
            count, used = db.execute("SELECT COUNT(*), COALESCE(SUM(length(body)),0) FROM inbox_v1").fetchone()
            if count >= self.max_records or used + len(body) > self.max_bytes:
                return False
            recent = db.execute("""SELECT COUNT(*) FROM inbox_v1
                WHERE grant_key=? AND board=? AND task_key=? AND noisy=1 AND received_at>=?""",
                (grant, board, task_key, now - self.noise_window_seconds)).fetchone()[0] if noisy else 0
            held = noisy and recent >= self.noise_limit
            db.execute("INSERT INTO inbox_v1 VALUES(?,?,?,?,?,?,?,NULL,?)",
                       (grant, event_id, board, task_key, noisy, held, now, body))
            return True

    def pending(self, grant: str, *, limit: int = 50) -> list[dict]:
        """Read pending notifications. A held record is visible, not dropped."""
        self._check_grant(grant)
        if not 1 <= limit <= 100:
            raise ValueError("invalid notification page")
        with self._db() as db:
            rows = db.execute("""SELECT event_id, held, body, received_at FROM inbox_v1
                WHERE grant_key=? AND acknowledged_at IS NULL
                ORDER BY received_at, rowid LIMIT ?""", (grant, limit)).fetchall()
            return [{"trace_id": self._trace(grant, row["event_id"]),
                     "disposition": "held_for_review" if row["held"] else "notification_only",
                     "received_at": row["received_at"], "event": json.loads(row["body"])}
                    for row in rows]

    def acknowledge(self, grant: str, event_id: str) -> bool:
        """Mark a notification read; does NOT acknowledge or mutate a Kanban task."""
        self._check_grant(grant)
        with self._db() as db:
            return bool(db.execute("""UPDATE inbox_v1 SET acknowledged_at=?
                WHERE grant_key=? AND event_id=? AND acknowledged_at IS NULL""",
                (self.clock(), grant, event_id)).rowcount)
