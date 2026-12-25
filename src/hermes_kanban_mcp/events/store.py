"""Durable subscriber store: identities, scopes, cursors, outbox, audit (design §4.3, §6.2).

Single JSON state file under a configurable state dir, mode 0600, written
atomically (tmp + rename) so a crash never leaves a half-written store.
Container-friendly: mount one volume at the state dir; minimal permissions.
Secrets (``whsec_`` signing keys) live only here and are redacted in every
log/error/audit path via :func:`redact_text`.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import tempfile
import time
from dataclasses import dataclass, field
from typing import Any, Optional

from hermes_kanban_mcp.events.filters import SubscriptionScope

#: Bounded per-board event log kept for poll replay (design §5.4, §6.3).
POLL_LOG_MAX = 500
#: Outbox retention per subscriber: entries beyond this are dropped-and-audited.
OUTBOX_MAX = 200
SECRET_PREFIX = "whsec_"
MIN_SECRET_BYTES = 24
MAX_SECRET_BYTES = 64


def generate_secret() -> str:
    """Standard Webhooks style ``whsec_`` secret: base64 of 32 random bytes
    (32 decoded bytes, within the 24-64 byte contract)."""
    return SECRET_PREFIX + secrets.token_urlsafe(32).replace("+", "").replace("/", "")[:43]


def validate_secret(secret: str) -> bool:
    if not secret.startswith(SECRET_PREFIX):
        return False
    try:
        import base64

        raw = base64.b64decode(secret[len(SECRET_PREFIX):] + "==", validate=False)
    except Exception:
        return False
    return MIN_SECRET_BYTES <= len(raw) <= MAX_SECRET_BYTES


def redact_text(text: str, *secrets_: str) -> str:
    """Mask known secret values in any string bound for logs/errors/audit."""
    for value in secrets_:
        if value and value in text:
            text = text.replace(value, "***")
    return text


@dataclass
class Subscriber:
    id: str
    principal: Optional[str]          # verified SDK/OAuth principal, or None for credential subscribers
    delivery: str                     # "webhook" | "poll"
    callback_url: Optional[str] = None
    secret: Optional[str] = None      # whsec_ signing secret (webhook only)
    scope: SubscriptionScope = field(default_factory=SubscriptionScope)
    created_at: float = field(default_factory=time.time)
    expires_at: Optional[float] = None        # granted TTL (webhook contract)
    refresh_before: Optional[float] = None
    last_cursor: Optional[str] = None         # last delivered envelope cursor (observability)
    revoked: bool = False
    verified: bool = False                     # challenge verification outcome
    verified_until: Optional[float] = None     # bounded cache of a successful verification

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id, "principal": self.principal, "delivery": self.delivery,
            "callback_url": self.callback_url, "secret": self.secret,
            "scope": self.scope.canonical(), "created_at": self.created_at,
            "expires_at": self.expires_at, "refresh_before": self.refresh_before,
            "last_cursor": self.last_cursor, "revoked": self.revoked,
            "verified": self.verified, "verified_until": self.verified_until,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Subscriber":
        return cls(
            id=d["id"], principal=d.get("principal"), delivery=d.get("delivery", "poll"),
            callback_url=d.get("callback_url"), secret=d.get("secret"),
            scope=SubscriptionScope(
                boards=tuple(d.get("scope", {}).get("boards") or ()),
                task_id=d.get("scope", {}).get("task_id"),
                event_types=tuple(d.get("scope", {}).get("event_types") or ()),
                categories=tuple(d.get("scope", {}).get("categories") or ()),
            ),
            created_at=d.get("created_at", time.time()), expires_at=d.get("expires_at"),
            refresh_before=d.get("refresh_before"), last_cursor=d.get("last_cursor"),
            revoked=bool(d.get("revoked")), verified=bool(d.get("verified")),
            verified_until=d.get("verified_until"),
        )

    def expired(self, now: Optional[float] = None) -> bool:
        return self.expires_at is not None and (now if now is not None else time.time()) >= self.expires_at

    def needs_refresh(self, now: Optional[float] = None) -> bool:
        return (self.refresh_before is not None
                and (now if now is not None else time.time()) >= self.refresh_before)


class SubscriberStore:
    """Durable JSON state. All methods are synchronous; the file is small and
    writes are atomic, which is sufficient for one MCP server process."""

    def __init__(self, path: str):
        self.path = path
        self._subscribers: dict[str, Subscriber] = {}
        self._boards: dict[str, dict[str, Any]] = {}   # board -> {"events": [...], "cursor": int}
        self._outbox: dict[str, list[dict[str, Any]]] = {}
        self._audit: list[dict[str, Any]] = []
        self._verification_cache: dict[str, float] = {}
        self.counters: dict[str, int] = {}
        self._load()

    # --- persistence ------------------------------------------------------

    def _load(self) -> None:
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except FileNotFoundError:
            return
        except (ValueError, OSError):
            return  # corrupt store: start fresh rather than crash the server
        for sub in data.get("subscribers", []):
            record = Subscriber.from_dict(sub)
            self._subscribers[record.id] = record
        self._boards = data.get("boards", {})
        self._outbox = data.get("outbox", {})
        self._audit = data.get("audit", [])[-1000:]
        self._verification_cache = data.get("verification_cache", {})

    def save(self) -> None:
        data = {
            "version": 1,
            "subscribers": [s.to_dict() for s in self._subscribers.values()],
            "boards": self._boards,
            "outbox": self._outbox,
            "audit": self._audit[-1000:],
            "verification_cache": self._verification_cache,
        }
        directory = os.path.dirname(self.path) or "."
        os.makedirs(directory, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".events-store-", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh, separators=(",", ":"), sort_keys=True)
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    # --- subscriptions ----------------------------------------------------

    @staticmethod
    def subscriber_id(principal: Optional[str], delivery: str, callback_url: Optional[str],
                      scope: SubscriptionScope) -> str:
        """Deterministic identity from (principal, delivery, callback URL,
        scope) per design §5.3 — re-subscribing with equal filters is
        idempotent, never a duplicate."""
        canonical = json.dumps({
            "p": principal or "", "d": delivery, "u": callback_url or "", "s": scope.canonical(),
        }, sort_keys=True, separators=(",", ":"))
        return "sub_" + hashlib.sha256(canonical.encode()).hexdigest()[:20]

    def upsert(self, *, principal: Optional[str], delivery: str, callback_url: Optional[str] = None,
               secret: Optional[str] = None, scope: Optional[SubscriptionScope] = None,
               ttl_seconds: Optional[float] = None, refresh_window: Optional[float] = None,
               verified: bool = False) -> Subscriber:
        scope = scope or SubscriptionScope()
        now = time.time()
        sid = self.subscriber_id(principal, delivery, callback_url, scope)
        existing = self._subscribers.get(sid)
        if existing is not None:
            # Idempotent re-subscribe: refresh the grant, keep the record.
            existing.revoked = False
            existing.verified = existing.verified or verified
            if ttl_seconds is not None:
                existing.expires_at = now + ttl_seconds
                existing.refresh_before = (now + ttl_seconds - refresh_window
                                           if refresh_window is not None else None)
            if secret:
                existing.secret = secret
            existing.callback_url = callback_url or existing.callback_url
            self.save()
            return existing
        record = Subscriber(
            id=sid, principal=principal, delivery=delivery, callback_url=callback_url,
            secret=secret, scope=scope, created_at=now,
            expires_at=(now + ttl_seconds) if ttl_seconds is not None else None,
            refresh_before=((now + ttl_seconds - refresh_window)
                            if ttl_seconds is not None and refresh_window is not None else None),
            verified=verified,
        )
        self._subscribers[sid] = record
        self.save()
        return record

    def get(self, sid: str) -> Optional[Subscriber]:
        return self._subscribers.get(sid)

    def list(self, *, delivery: Optional[str] = None, include_revoked: bool = True) -> list[Subscriber]:
        out = [s for s in self._subscribers.values() if include_revoked or not s.revoked]
        if delivery:
            out = [s for s in out if s.delivery == delivery]
        return sorted(out, key=lambda s: s.created_at)

    def revoke(self, sid: str) -> bool:
        record = self._subscribers.get(sid)
        if record is None:
            return False
        record.revoked = True
        self._outbox.pop(sid, None)
        self.save()
        return True

    def rotate_secret(self, sid: str) -> Optional[str]:
        record = self._subscribers.get(sid)
        if record is None or record.delivery != "webhook":
            return None
        record.secret = generate_secret()
        self.save()
        return record.secret

    def expire_sweep(self, now: Optional[float] = None) -> list[str]:
        """Reclaim server resources for TTL-expired webhook subscriptions."""
        expired = [s.id for s in self._subscribers.values()
                   if s.delivery == "webhook" and s.expired(now) and not s.revoked]
        for sid in expired:
            self._outbox.pop(sid, None)
            self._subscribers[sid].revoked = True
        if expired:
            self.save()
        return expired

    # --- board event log (poll replay) -------------------------------------

    def record_board_event(self, board: str, envelope: dict[str, Any]) -> int:
        entry = self._boards.setdefault(board, {"events": [], "cursor": 0})
        entry["events"].append(envelope)
        row_cursor = (envelope.get("data") or {}).get("cursor")
        if isinstance(row_cursor, int):
            entry["cursor"] = max(entry["cursor"], row_cursor)
        if len(entry["events"]) > POLL_LOG_MAX:
            del entry["events"][: len(entry["events"]) - POLL_LOG_MAX]
        self.save()
        return entry["cursor"]

    def poll(self, board: str, since: Optional[int], scope: SubscriptionScope,
             limit: int = 50) -> dict[str, Any]:
        """Cursor-based read for poll clients. Returns matching envelopes with
        ``next_cursor`` and ``truncated`` when the cursor fell outside the
        retained window (SEP-3415-style semantics, design §5.4)."""
        from hermes_kanban_mcp.events.filters import matches

        entry = self._boards.get(board, {"events": [], "cursor": 0})
        events = entry["events"]
        oldest = (events[0].get("data") or {}).get("cursor") if events else None
        truncated = bool(since is not None and oldest is not None and since < oldest)
        candidates = events if since is None else [
            e for e in events if isinstance((e.get("data") or {}).get("cursor"), int)
            and e["data"]["cursor"] > since
        ]
        matched = [e for e in candidates if matches(scope, e)]
        matched = matched[-limit:]
        next_cursor = entry["cursor"]
        return {"events": matched, "next_cursor": next_cursor, "truncated": truncated,
                "retained": len(events), "nextPollMs": 1000}

    def board_cursor(self, board: str) -> int:
        return self._boards.get(board, {}).get("cursor", 0)

    # --- outbox (webhook delivery) -----------------------------------------

    def enqueue(self, sid: str, envelope: dict[str, Any]) -> None:
        queue = self._outbox.setdefault(sid, [])
        # At-least-once dedup: a stable eventId never enters twice.
        if any(item["event_id"] == envelope["eventId"] for item in queue):
            return
        queue.append({"event_id": envelope["eventId"], "envelope": envelope,
                      "attempts": 0, "next_try": 0.0, "last_status": None, "dropped": False})
        if len(queue) > OUTBOX_MAX:
            dropped = queue.pop(0)
            dropped["dropped"] = True
            self.audit(sid, dropped["event_id"], "dropped_overflow", None, dropped["attempts"])
        self.save()

    def pending(self, sid: str, now: Optional[float] = None) -> list[dict[str, Any]]:
        now = now if now is not None else time.time()
        return [item for item in self._outbox.get(sid, [])
                if not item["dropped"] and item["next_try"] <= now]

    def mark_delivered(self, sid: str, event_id: str, status: Optional[int]) -> None:
        for item in self._outbox.get(sid, []):
            if item["event_id"] == event_id:
                item["next_try"] = 0.0
                item["last_status"] = status
        self.save()

    def schedule_retry(self, sid: str, event_id: str, delay: float, status: Optional[int]) -> None:
        for item in self._outbox.get(sid, []):
            if item["event_id"] == event_id:
                item["attempts"] += 1
                item["next_try"] = time.time() + delay
                item["last_status"] = status
        self.save()

    def drop(self, sid: str, event_id: str, status: Optional[int]) -> None:
        for item in self._outbox.get(sid, []):
            if item["event_id"] == event_id:
                item["dropped"] = True
                item["last_status"] = status
        self.audit(sid, event_id, "dropped_retry_bound", status, 0)
        self.save()

    # --- audit + verification cache ----------------------------------------

    def audit(self, sid: str, event_id: str, outcome: str, status: Optional[int],
              attempts: int, detail: str = "") -> None:
        self._audit.append({"ts": time.time(), "subscriber_id": sid, "event_id": event_id,
                            "outcome": outcome, "status": status, "attempts": attempts,
                            "detail": redact_text(detail)})
        self._audit = self._audit[-1000:]
        self.save()

    def get_verification(self, key: str, now: Optional[float] = None) -> bool:
        until = self._verification_cache.get(key)
        return until is not None and (now if now is not None else time.time()) < until

    def set_verification(self, key: str, until: float) -> None:
        self._verification_cache[key] = until
        self.save()

    # --- observability -------------------------------------------------------

    def bump(self, name: str, amount: int = 1) -> None:
        self.counters[name] = self.counters.get(name, 0) + amount

    def stats(self) -> dict[str, Any]:
        return {
            "subscribers": len(self._subscribers),
            "webhook_subscribers": sum(1 for s in self._subscribers.values() if s.delivery == "webhook"),
            "outbox_pending": sum(1 for q in self._outbox.values() for i in q if not i["dropped"]),
            "audit_entries": len(self._audit),
            "counters": dict(self.counters),
        }