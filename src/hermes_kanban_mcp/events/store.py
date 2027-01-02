"""Durable subscriber store: identities, scopes, cursors, outbox, audit (design §4.3, §6.2).

Single JSON state file under a configurable state dir, mode 0600, written
atomically (tmp + rename) so a crash never leaves a half-written store.
Container-friendly: mount one volume at the state dir; minimal permissions.
Secrets (``whsec_`` signing keys) live only here and are redacted in every
log/error/audit path via :func:`redact_text`.
"""

from __future__ import annotations

import base64
import copy
import hashlib
import functools
import math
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
#: Bounded archive of superseded board generations (reset history, design
#: §5.4): the most recent HISTORY_MAX envelopes per board; older archived
#: envelopes are dropped. Resets never drop or relabel the live generation.
HISTORY_MAX = POLL_LOG_MAX
#: Bounded per-subscriber record of acknowledged event ids: a replay of an
#: already-delivered event is deduped, while unacknowledged (ambiguous) sends
#: stay in the queue until acknowledged — at-least-once is preserved.
DELIVERED_MAX = 1000
MAX_SUBSCRIBERS = 256
GLOBAL_OUTBOX_MAX = 4096
MAX_VERIFICATION_CACHE = 512
STORE_VERSION = 2
# Nonnegative Unix seconds representable by the wire ISO formatter, avoiding
# floating point rounding into year 10000 at the upper bound.
MAX_WIRE_EPOCH = 253402300799


def valid_wire_epoch(value: Any) -> bool:
    return type(value) in (int, float) and 0 <= value <= MAX_WIRE_EPOCH

RETIRED_SUBSCRIBER_SECONDS = 7 * 24 * 3600
_UNSPECIFIED_CURSOR = object()
SECRET_PREFIX = "whsec_"
MIN_SECRET_BYTES = 24
MAX_SECRET_BYTES = 64
#: Secret rotation window: while a replacement signing secret is presented at
#: re-subscribe, deliveries sign with both keys (Standard Webhooks space-
#: separated signatures) so in-flight verifications do not break.
SECRET_ROTATION_SECONDS = 120.0


def generate_secret() -> str:
    """Standard Webhooks style ``whsec_`` secret: base64 of 32 random bytes
    (32 decoded bytes, within the 24-64 byte contract)."""
    return SECRET_PREFIX + base64.b64encode(secrets.token_bytes(32)).decode("ascii")


def decode_secret(secret: str) -> bytes:
    if not secret.startswith(SECRET_PREFIX):
        raise ValueError("invalid signing secret")
    body = secret[len(SECRET_PREFIX):]
    raw = base64.b64decode(body + "=" * (-len(body) % 4), validate=True)
    if not MIN_SECRET_BYTES <= len(raw) <= MAX_SECRET_BYTES:
        raise ValueError("invalid signing secret length")
    return raw


def validate_secret(secret: str) -> bool:
    try:
        decode_secret(secret)
    except (ValueError, TypeError):
        return False
    return True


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
    last_cursor: Optional[int | str] = None   # last acknowledged envelope cursor (observability)
    revoked: bool = False
    revoked_at: Optional[float] = None
    grant_revision: int = 0
    verified: bool = False                     # challenge verification outcome
    verified_until: Optional[float] = None     # bounded cache of a successful verification
    secret_prev: Optional[str] = None          # rotation window: previous signing secret
    secret_prev_until: Optional[float] = None  # rotation window end (epoch seconds)
    last_delivery_at: Optional[float] = None   # DeliveryStatus: last 2xx delivery
    last_error: Optional[str] = None           # DeliveryStatus: last failure category
    failed_since: Optional[float] = None       # DeliveryStatus: failures since
    throttled_until: Optional[float] = None    # DeliveryStatus: rate-limit window end

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id, "principal": self.principal, "delivery": self.delivery,
            "callback_url": self.callback_url, "secret": self.secret,
            "scope": self.scope.canonical(), "created_at": self.created_at,
            "expires_at": self.expires_at, "refresh_before": self.refresh_before,
            "last_cursor": self.last_cursor, "revoked": self.revoked, "revoked_at": self.revoked_at, "grant_revision": self.grant_revision,
            "verified": self.verified, "verified_until": self.verified_until,
            "secret_prev": self.secret_prev, "secret_prev_until": self.secret_prev_until,
            "last_delivery_at": self.last_delivery_at, "last_error": self.last_error,
            "failed_since": self.failed_since, "throttled_until": self.throttled_until,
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
                registered_contexts_only=d.get("scope", {}).get("registered_contexts_only") is True,
            ),
            created_at=d.get("created_at", time.time()), expires_at=d.get("expires_at"),
            refresh_before=d.get("refresh_before"), last_cursor=d.get("last_cursor"),
            revoked=bool(d.get("revoked")), revoked_at=d.get("revoked_at"), grant_revision=d.get("grant_revision", 0), verified=bool(d.get("verified")),
            verified_until=d.get("verified_until"),
            secret_prev=d.get("secret_prev"), secret_prev_until=d.get("secret_prev_until"),
            last_delivery_at=d.get("last_delivery_at"), last_error=d.get("last_error"),
            failed_since=d.get("failed_since"), throttled_until=d.get("throttled_until"),
        )

    def expired(self, now: Optional[float] = None) -> bool:
        return self.expires_at is not None and (now if now is not None else time.time()) >= self.expires_at

    def needs_refresh(self, now: Optional[float] = None) -> bool:
        return (self.refresh_before is not None
                and (now if now is not None else time.time()) >= self.refresh_before)

    def verification_key(self) -> str:
        """Internal endpoint-proof cache key; never expose it in diagnostics."""
        return f"{self.principal or 'cred'}|{self.callback_url}"

    def active_secrets(self, now: Optional[float] = None) -> list[str]:
        """Signing secrets valid right now: current first, previous during the
        rotation window (Standard Webhooks space-separated dual signature)."""
        secrets = [s for s in (self.secret, self.secret_prev) if s]
        if self.secret_prev and self.secret_prev_until is not None:
            if (now if now is not None else time.time()) >= self.secret_prev_until:
                secrets = [self.secret]
        return secrets


class SubscriptionBusy(Exception):
    """Another grant attempt owns this subscription's pending reservation."""


def _unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Decode without silently choosing between repeated JSON members."""
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            # Do not include member names or data in the error.
            raise ValueError("duplicate JSON object member")
        result[key] = value
    return result


def _finite_json_float(raw: str) -> float:
    value = float(raw)
    if not math.isfinite(value):
        raise ValueError("non-finite JSON number")
    return value


def _reject_json_constant(_raw: str) -> Any:
    raise ValueError("non-standard JSON constant")


class StoreLoadError(RuntimeError):
    """Existing state cannot safely be loaded; preserve it for operator recovery."""


def _transactional(method):
    """All standalone mutations use the same atomic commit/rollback as batches."""
    @functools.wraps(method)
    def wrapped(self, *args, **kwargs):
        if self._batch_depth:
            return method(self, *args, **kwargs)
        self.begin_batch()
        committed = False
        try:
            result = method(self, *args, **kwargs)
            committed = True
            return result
        finally:
            if committed and not self._batch_dirty:
                self._batch_depth -= 1
                self._batch_snapshot = None
            else:
                self.end_batch(commit=committed)
    return wrapped


class SubscriberStore:
    """Durable JSON state. All methods are synchronous; the file is small and
    writes are atomic, which is sufficient for one MCP server process."""

    def __init__(self, path: str):
        self.path = path
        self._subscribers: dict[str, Subscriber] = {}
        self._boards: dict[str, dict[str, Any]] = {}   # board -> {"events", "cursor", "generation", ...}
        self._outbox: dict[str, list[dict[str, Any]]] = {}
        self._delivered: dict[str, list[str]] = {}     # subscriber id -> acknowledged event ids (bounded)
        self._audit: list[dict[str, Any]] = []
        self._verification_cache: dict[str, float] = {}
        # Staged (uncommitted) subscription grants, finding N1: memory-only,
        # never saved, listed or routed until commit_staged promotes them.
        self._provisional: dict[str, Subscriber] = {}
        self._batch_depth = 0
        self._batch_dirty = False
        self._batch_snapshot: Optional[dict[str, Any]] = None
        self.counters: dict[str, int] = {}
        self._load()

    # --- batched persistence (atomic multi-phase writes) ----------------------

    def begin_batch(self) -> None:
        """Defer every ``save()`` until the matching ``end_batch`` commits, so
        board-log rows, outbox fan-out and cursors persist all-or-nothing
        (crash between phases replays idempotently instead of half-landing).
        A ``commit=False`` end restores the pre-batch snapshot, so a failed
        batch never leaks an advanced cursor or partial fan-out into a later
        unrelated save."""
        if self._batch_depth == 0:
            self._batch_dirty = False
            self._batch_snapshot = copy.deepcopy({
                "subscribers": self._subscribers,
                "boards": self._boards,
                "outbox": self._outbox,
                "delivered": self._delivered,
                "audit": self._audit,
                "verification_cache": self._verification_cache,
            })
            self._staged_revocations = [(record, record.revoked, record.revoked_at) for record in self._provisional.values()]
        self._batch_depth += 1

    def end_batch(self, commit: bool = True) -> None:
        self._batch_depth = max(0, self._batch_depth - 1)
        if self._batch_depth == 0:
            if commit:
                try:
                    self.save()
                except BaseException:
                    # Fail closed: the commit did not land, so the in-memory
                    # state must not diverge from the file the disk already
                    # describes. Restore the pre-batch snapshot and re-raise —
                    # the caller sees the failure and the batch replays
                    # idempotently from the last committed position.
                    self._restore_batch_snapshot()
                    raise
            else:
                self._restore_batch_snapshot()
            self._batch_snapshot = None

    def _restore_batch_snapshot(self) -> None:
        """Roll the store back to the pre-batch snapshot the disk describes."""
        snapshot = self._batch_snapshot
        if snapshot is None:
            return
        self._subscribers = snapshot["subscribers"]
        self._boards = snapshot["boards"]
        self._outbox = snapshot["outbox"]
        self._delivered = snapshot["delivered"]
        self._audit = snapshot["audit"]
        self._verification_cache = snapshot["verification_cache"]
        for record, revoked, revoked_at in self._staged_revocations:
            if self._provisional.get(record.id) is record:
                record.revoked = revoked
                record.revoked_at = revoked_at

    # --- persistence ------------------------------------------------------

    def _load(self) -> None:
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                data = json.load(fh, object_pairs_hook=_unique_json_object,
                                 parse_float=_finite_json_float,
                                 parse_constant=_reject_json_constant)
        except FileNotFoundError:
            return
        except (ValueError, OSError, RecursionError) as exc:
            raise StoreLoadError("Cannot read existing event store; preserve and restore from a known-good backup") from exc
        try:
            self._validate_loaded(data)
            if data["version"] == 1:
                self._migrate_v1(data)
                self._validate_loaded(data)
        except (ValueError, TypeError, KeyError, OverflowError) as exc:
            raise StoreLoadError("Invalid or unsupported event store; preserve and restore from a known-good backup") from exc
        for sub in data.get("subscribers", []):
            record = Subscriber.from_dict(sub)
            self._subscribers[record.id] = record
        self._boards = data.get("boards", {})
        self._outbox = data.get("outbox", {})
        self._delivered = data.get("delivered", {})
        self._audit = data.get("audit", [])[-1000:]
        self._verification_cache = data.get("verification_cache", {})

    @classmethod
    def _migrate_v1(cls, data: dict[str, Any]) -> None:
        """Translate the previous writer's state in memory.

        Version 1 has no generation marker for coverage metadata. In a reset
        board, even numerically plausible floor/eviction values may belong to
        the archived generation. Keep the committed tail and every retained
        event/grant/queue item; only attest coverage from that tail onward.
        No reset: keep typed, bounded coverage supplied by newer v1 writers;
        pre-coverage writers get a conservative tail floor. A successful later
        mutation atomically writes v2, so a restart cannot repeat migration.
        """
        for entry in data["boards"].values():
            entry.setdefault("generation", 1)
            entry.setdefault("history", [])
            entry.setdefault("reset_at", None)
            entry.setdefault("initialized", bool(entry["cursor"] or entry["events"]
                                                 or entry["reset_at"] is not None))
            if entry["generation"] > 1 and entry["reset_at"] is not None:
                entry["initialized"] = True
                entry["coverage_floor"] = entry["cursor"]
                entry["evicted_through"] = None
            else:
                entry.setdefault("coverage_floor", entry["cursor"] if entry["initialized"] else None)
                entry.setdefault("evicted_through", None)
        data.setdefault("delivered", {})
        data["version"] = STORE_VERSION

    @staticmethod
    def _validate_loaded(data: Any) -> None:
        if not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] not in (1, STORE_VERSION):
            raise ValueError("unsupported event store version")
        required = {"subscribers", "boards", "outbox", "audit", "verification_cache"}
        if data["version"] == STORE_VERSION:
            required.add("delivered")
        if not required <= data.keys():
            raise ValueError("missing event store section")
        for key, kind in (("subscribers", list), ("boards", dict), ("outbox", dict),
                          ("delivered", dict), ("audit", list), ("verification_cache", dict)):
            if not isinstance(data.get(key, kind()), kind):
                raise ValueError("invalid event store section")
        def nat(v):
            return type(v) is int and v >= 0

        def finite(v):
            return type(v) in (int, float) and math.isfinite(v)

        def optional(v, test):
            return v is None or test(v)

        def string(v):
            return isinstance(v, str)

        def envelope(event, board=None):
            if not isinstance(event, dict) or not all(isinstance(event.get(k), str)
                    for k in ("eventId", "name", "timestamp", "cursor")):
                raise ValueError("invalid event envelope")
            payload = event.get("data")
            if not isinstance(payload, dict) or not isinstance(payload.get("board"), str):
                raise ValueError("invalid event payload")
            if board is not None and payload["board"] != board:
                raise ValueError("invalid event board reference")
            if not all(isinstance(payload.get(k), str) for k in ("kind", "category", "summary")):
                raise ValueError("invalid event payload fields")
            if not optional(payload.get("task_id"), string) or not optional(payload.get("run_id"), nat):
                raise ValueError("invalid event task/run reference")
            if any(not optional(payload.get(k), string) for k in ("context_id", "topic")):
                raise ValueError("invalid context reference")
            if type(payload.get("wake_default")) is not bool:
                raise ValueError("invalid event wake marker")
            if event["name"] == "kanban.board.resynced":
                if not optional(payload.get("cursor"), nat):
                    raise ValueError("invalid resync cursor")
            elif not nat(payload.get("cursor")):
                raise ValueError("invalid row cursor")

        ids = set()
        for sub in data.get("subscribers", []):
            if not isinstance(sub, dict) or not isinstance(sub.get("id"), str) or sub["id"] in ids:
                raise ValueError("invalid subscription record")
            if sub.get("delivery") not in ("webhook", "poll") or not isinstance(sub.get("scope", {}), dict):
                raise ValueError("invalid subscription delivery or scope")
            scope = sub.get("scope", {})
            if any(not isinstance(scope.get(k, []), list) or not all(string(v) for v in scope.get(k, []))
                   for k in ("boards", "event_types", "categories")):
                raise ValueError("invalid scope list")
            if not optional(scope.get("task_id"), string) or type(scope.get("registered_contexts_only", False)) is not bool:
                raise ValueError("invalid scope fields")
            if any(not optional(sub.get(k), string) for k in
                   ("principal", "callback_url", "secret", "secret_prev", "last_error")):
                raise ValueError("invalid subscriber fields")
            if any(type(sub.get(k, False)) is not bool for k in ("revoked", "verified")):
                raise ValueError("invalid grant state")
            if not nat(sub.get("grant_revision", 0)) or not optional(sub.get("last_cursor"), lambda v: nat(v) or string(v)):
                raise ValueError("invalid grant cursor or revision")
            for field in ("expires_at", "refresh_before", "verified_until", "created_at", "revoked_at",
                          "secret_prev_until", "last_delivery_at", "failed_since", "throttled_until"):
                value = sub.get(field)
                if value is not None and not valid_wire_epoch(value):
                    raise ValueError("invalid subscription timestamp")
            if "created_at" in sub and sub["created_at"] is None:
                raise ValueError("invalid grant creation time")
            ids.add(sub["id"])
            Subscriber.from_dict(sub)
        for board, entry in data.get("boards", {}).items():
            if (not isinstance(entry, dict) or type(entry.get("cursor")) is not int
                    or entry["cursor"] < 0 or type(entry.get("generation", 1)) is not int
                    or entry.get("generation", 1) < 1):
                raise ValueError("invalid board state")
            if not string(board) or not optional(entry.get("reset_at"), valid_wire_epoch):
                raise ValueError("invalid board identity")
            if "initialized" in entry and type(entry["initialized"]) is not bool:
                raise ValueError("invalid board initialization")
            # Only the known v1 reset writer could leave stale values from a
            # former generation. Validate their type/range sign before repair.
            legacy_reset = (data["version"] == 1 and entry.get("generation", 1) > 1
                            and entry.get("reset_at") is not None)
            if data["version"] == STORE_VERSION and not {
                "generation", "history", "reset_at", "initialized", "coverage_floor", "evicted_through"
            } <= entry.keys():
                raise ValueError("missing version-2 board fields")
            for key in ("coverage_floor", "evicted_through"):
                if not optional(entry.get(key), lambda v: nat(v) and (legacy_reset or v <= entry["cursor"])):
                    raise ValueError("invalid board replay coverage")
            if "events" not in entry:
                raise ValueError("missing retained events")
            for key in ("events", "history"):
                if not isinstance(entry.get(key, []), list) or any(
                        not isinstance(event, dict) or not isinstance(event.get("eventId"), str)
                        for event in entry.get(key, [])):
                    raise ValueError("invalid retained events")
                for event in entry.get(key, []):
                    envelope(event, board)
        for sid, queue in data.get("outbox", {}).items():
            if sid not in ids:
                raise ValueError("unknown queued subscription")
            if not isinstance(queue, list) or any(
                not isinstance(item, dict) or not isinstance(item.get("event_id"), str)
                or not isinstance(item.get("envelope"), dict) or type(item.get("attempts")) is not int
                or type(item.get("next_try")) not in (int, float) or type(item.get("dropped")) is not bool
                for item in queue
            ):
                raise ValueError("invalid delivery queue")
            seen = set()
            for item in queue:
                envelope(item["envelope"])
                if (item["event_id"] != item["envelope"]["eventId"] or item["event_id"] in seen
                        or not nat(item["attempts"]) or not finite(item["next_try"])
                        or not optional(item.get("last_status"), nat)
                        or not optional(item.get("context_pending_generation"), lambda v: nat(v) and v >= 1)):
                    raise ValueError("invalid queue item")
                seen.add(item["event_id"])
        if not set(data.get("delivered", {})) <= ids:
            raise ValueError("unknown delivery receipt subscription")
        if any(not isinstance(rows, list) or any(not isinstance(row, str) for row in rows)
               for rows in data.get("delivered", {}).values()):
            raise ValueError("invalid delivery receipts")
        if any(not isinstance(row, dict) or not all(string(row.get(k)) for k in
                   ("subscriber_id", "event_id", "outcome")) or not finite(row.get("ts"))
                   or not nat(row.get("attempts")) or not optional(row.get("status"), nat)
                   for row in data.get("audit", [])):
            raise ValueError("invalid audit records")
        if any(not valid_wire_epoch(value) for value in data.get("verification_cache", {}).values()):
            raise ValueError("invalid endpoint verification cache")

    def save(self) -> None:
        if self._batch_depth > 0:
            self._batch_dirty = True
            return  # deferred: the batch commits atomically at end_batch
        data = {
            "version": STORE_VERSION,
            "subscribers": [s.to_dict() for s in self._subscribers.values()],
            "boards": self._boards,
            "outbox": self._outbox,
            "delivered": self._delivered,
            "audit": self._audit[-1000:],
            "verification_cache": self._verification_cache,
        }
        directory = os.path.dirname(self.path) or "."
        os.makedirs(directory, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".events-store-", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh, separators=(",", ":"), sort_keys=True, allow_nan=False)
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

    @_transactional
    def upsert(self, *, principal: Optional[str], delivery: str, callback_url: Optional[str] = None,
               secret: Optional[str] = None, scope: Optional[SubscriptionScope] = None,
               ttl_seconds: Optional[float] = None, refresh_window: Optional[float] = None,
               verified: bool = False, no_expiry: bool = False) -> Subscriber:
        """Idempotent subscription upsert. ``no_expiry`` grants a subscription
        without expiration (``ttlMs: null``); a replacement ``secret`` rotates
        through a bounded dual-signature window instead of dropping the old key."""
        scope = scope or SubscriptionScope()
        now = time.time()
        sid = self.subscriber_id(principal, delivery, callback_url, scope)
        if sid in self._provisional:
            raise SubscriptionBusy("subscription refresh already in progress")
        existing = self._subscribers.get(sid)
        if existing is None and len(self._subscribers.keys() | self._provisional.keys()) >= MAX_SUBSCRIBERS:
            raise SubscriptionBusy("subscription capacity reached")
        if existing is not None:
            # Idempotent re-subscribe: refresh the grant, keep the record.
            existing.grant_revision += 1
            existing.revoked = False
            existing.revoked_at = None
            existing.verified = existing.verified or verified
            if no_expiry:
                existing.expires_at = None
                existing.refresh_before = None
            elif ttl_seconds is not None:
                existing.expires_at = now + ttl_seconds
                existing.refresh_before = (now + ttl_seconds - refresh_window
                                           if refresh_window is not None else None)
            if secret and secret != existing.secret:
                existing.secret_prev = existing.secret
                existing.secret_prev_until = now + SECRET_ROTATION_SECONDS
                existing.secret = secret
            existing.callback_url = callback_url or existing.callback_url
            self.save()
            return existing
        record = Subscriber(
            id=sid, principal=principal, delivery=delivery, callback_url=callback_url,
            secret=secret, scope=scope, created_at=now,
            expires_at=None if no_expiry else ((now + ttl_seconds) if ttl_seconds is not None else None),
            refresh_before=((now + ttl_seconds - refresh_window)
                            if not no_expiry and ttl_seconds is not None and refresh_window is not None
                            else None),
            verified=verified,
        )
        self._subscribers[sid] = record
        self.save()
        return record

    # --- staged grants (transactional acceptance, finding N1) -----------------

    def stage_upsert(self, *, principal: Optional[str], delivery: str,
                     callback_url: Optional[str], secret: Optional[str],
                     scope: Optional[SubscriptionScope], ttl_seconds: Optional[float],
                     refresh_window: Optional[float], no_expiry: bool) -> Subscriber:
        """Build the record an :meth:`upsert` would produce WITHOUT touching
        live state: the staged copy carries the intended grant while the live
        record, outbox and cursors stay exactly as they are, so a failed or
        cancelled challenge cannot roll back concurrent independent writes and
        the prospective credential is never exposed. Staged records are
        memory-only — not saved, listed or routed until :meth:`commit_staged`
        promotes them after verification succeeds."""
        scope = scope or SubscriptionScope()
        now = time.time()
        sid = self.subscriber_id(principal, delivery, callback_url, scope)
        if sid in self._provisional:
            raise SubscriptionBusy("subscription refresh already in progress")
        existing = self._subscribers.get(sid)
        if existing is None and len(self._subscribers.keys() | self._provisional.keys()) >= MAX_SUBSCRIBERS:
            raise SubscriptionBusy("subscription capacity reached")
        if existing is not None:
            candidate = copy.deepcopy(existing)
            candidate.revoked = False
            candidate.revoked_at = None
            if no_expiry:
                candidate.expires_at = None
                candidate.refresh_before = None
            elif ttl_seconds is not None:
                candidate.expires_at = now + ttl_seconds
                candidate.refresh_before = (now + ttl_seconds - refresh_window
                                           if refresh_window is not None else None)
            if secret and secret != existing.secret:
                candidate.secret_prev = existing.secret
                candidate.secret_prev_until = now + SECRET_ROTATION_SECONDS
                candidate.secret = secret
            candidate.callback_url = callback_url or existing.callback_url
        else:
            candidate = Subscriber(
                id=sid, principal=principal, delivery=delivery, callback_url=callback_url,
                secret=secret, scope=scope, created_at=now,
                expires_at=None if no_expiry else ((now + ttl_seconds) if ttl_seconds is not None else None),
                refresh_before=((now + ttl_seconds - refresh_window)
                                if not no_expiry and ttl_seconds is not None and refresh_window is not None
                                else None),
            )
        self._provisional[sid] = candidate
        return candidate

    def commit_staged(self, candidate: Subscriber) -> Subscriber:
        """Commit precisely the reserved attempt that passed its challenge."""
        sid = candidate.id
        if self._provisional.get(sid) is not candidate:
            raise SubscriptionBusy("subscription grant reservation no longer matches")
        del self._provisional[sid]
        live = self._subscribers.get(sid)
        if live is None:
            self._subscribers[sid] = candidate
            return candidate
        live.grant_revision += 1
        live.revoked = candidate.revoked
        live.revoked_at = candidate.revoked_at
        live.verified = live.verified or candidate.verified
        live.verified_until = candidate.verified_until or live.verified_until
        live.expires_at = candidate.expires_at
        live.refresh_before = candidate.refresh_before
        if candidate.secret and candidate.secret != live.secret:
            live.secret_prev = live.secret
            live.secret_prev_until = time.time() + SECRET_ROTATION_SECONDS
            live.secret = candidate.secret
        live.callback_url = candidate.callback_url or live.callback_url
        return live

    def discard_staged(self, candidate: Subscriber) -> None:
        """Release only the reservation owned by this exact attempt."""
        if self._provisional.get(candidate.id) is candidate:
            del self._provisional[candidate.id]

    def find(self, *, delivery: str, callback_url: Optional[str],
             scope: Optional[SubscriptionScope] = None) -> Optional[Subscriber]:
        """Lookup by (delivery, callback URL, scope) regardless of principal —
        used to authorize ``events/unsubscribe`` for credential-bound records."""
        target = (scope or SubscriptionScope()).canonical()
        for record in self._subscribers.values():
            if record.delivery != delivery or record.callback_url != callback_url:
                continue
            if record.scope.canonical() == target:
                return record
        return None

    def get(self, sid: str) -> Optional[Subscriber]:
        return self._subscribers.get(sid)

    def list(self, *, delivery: Optional[str] = None, include_revoked: bool = True) -> list[Subscriber]:
        out = [s for s in self._subscribers.values() if include_revoked or not s.revoked]
        if delivery:
            out = [s for s in out if s.delivery == delivery]
        return sorted(out, key=lambda s: s.created_at)

    @_transactional
    def revoke(self, sid: str) -> bool:
        record = self._subscribers.get(sid)
        staged = self._provisional.get(sid)
        if record is None and staged is None:
            return False
        if record is not None:
            record.revoked = True
            record.revoked_at = time.time()
            self._outbox.pop(sid, None)
        if staged is not None:
            # Documented ordering (finding N1): an unsubscribe landing during a
            # pending verification wins — the staged grant commits revoked and
            # receives nothing unverified.
            staged.revoked = True
            staged.revoked_at = time.time()
        self.save()
        return True

    @_transactional
    def rotate_secret(self, sid: str) -> Optional[str]:
        if sid in self._provisional:
            raise SubscriptionBusy("subscription refresh already in progress")
        record = self._subscribers.get(sid)
        if record is None or record.delivery != "webhook":
            return None
        record.grant_revision += 1
        record.secret_prev = record.secret
        record.secret_prev_until = time.time() + SECRET_ROTATION_SECONDS
        record.secret = generate_secret()
        self.save()
        return record.secret

    @_transactional
    def expire_sweep(self, now: Optional[float] = None) -> list[str]:
        """Reclaim server resources for TTL-expired webhook subscriptions."""
        now = time.time() if now is None else now
        expired = [s.id for s in self._subscribers.values()
                   if s.delivery == "webhook" and s.expired(now) and not s.revoked]
        for sid in expired:
            self._outbox.pop(sid, None)
            self._subscribers[sid].revoked = True
            self._subscribers[sid].revoked_at = now
        changed = bool(expired)
        for sid, record in list(self._subscribers.items()):
            if not record.revoked or sid in self._provisional:
                continue
            if record.revoked_at is None:
                record.revoked_at = now  # migration: retain for the full retirement window
                changed = True
            elif now - record.revoked_at >= RETIRED_SUBSCRIBER_SECONDS:
                self._subscribers.pop(sid)
                self._outbox.pop(sid, None)
                self._delivered.pop(sid, None)
                changed = True
        stale = [key for key, until in self._verification_cache.items() if until <= now]
        for key in stale:
            self._verification_cache.pop(key)
        if changed or stale:
            self.save()
        return expired

    # --- board event log (poll replay) -------------------------------------

    def _board_entry(self, board: str) -> dict[str, Any]:
        """The board's durable log entry, normalized (migration-safe): every
        entry carries ``generation``/``history``/``reset_at`` (design §5.4)."""
        entry = self._boards.get(board)
        if entry is None:
            entry = {"events": [], "cursor": 0, "generation": 1,
                     "history": [], "reset_at": None, "initialized": False,
                     "coverage_floor": None, "evicted_through": None}
            self._boards[board] = entry
        entry.setdefault("generation", 1)
        entry.setdefault("history", [])
        entry.setdefault("reset_at", None)
        return entry

    def board_generation(self, board: str) -> int:
        """Durable per-board reset generation: bumped on every reset so
        recreated-board row ids produce collision-free event ids."""
        return int(self._boards.get(board, {}).get("generation", 1))

    @staticmethod
    def _row_cursor(envelope: dict[str, Any]) -> Optional[int]:
        """A resync is control metadata, never an ordinary upstream row."""
        if envelope.get("name") == "kanban.board.resynced":
            return None
        cursor = (envelope.get("data") or {}).get("cursor")
        return cursor if type(cursor) is int else None

    @_transactional
    def initialize_board_cursor(self, board: str, cursor: int) -> None:
        """Pin a first resume position, including a known zero."""
        entry = self._board_entry(board)
        if not entry.get("initialized"):
            entry["cursor"] = cursor
            entry["coverage_floor"] = cursor
            entry["initialized"] = True
            self.save()

    def replay_coverage(self, board: str, since: Optional[int]) -> str:
        """Contiguous within observed coverage, confirmed eviction, or unknown."""
        entry = self._boards.get(board)
        if since is None:
            return "contiguous" if entry and entry.get("initialized") else "unknown"
        if not entry or not entry.get("initialized"):
            return "unknown"
        if since > entry["cursor"]:
            return "gap"
        evicted = entry.get("evicted_through")
        if evicted is not None and since < evicted:
            return "gap"
        floor = entry.get("coverage_floor")
        return "unknown" if floor is None or since < floor else "contiguous"

    @_transactional
    def record_board_event(self, board: str, envelope: dict[str, Any]) -> int:
        entry = self._board_entry(board)
        row_cursor = self._row_cursor(envelope)
        if row_cursor is not None and not entry.get("initialized"):
            entry["coverage_floor"] = max(0, row_cursor - 1)
            entry["initialized"] = True
        if any(item.get("eventId") == envelope["eventId"] for item in entry["events"]):
            # Replay idempotence (at-least-once): an identical row is already
            # retained; only the high-water cursor may still move forward.
            if isinstance(row_cursor, int):
                entry["cursor"] = max(entry["cursor"], row_cursor)
            self.save()
            return entry["cursor"]
        entry["events"].append(envelope)
        if isinstance(row_cursor, int):
            entry["cursor"] = max(entry["cursor"], row_cursor)
        if len(entry["events"]) > POLL_LOG_MAX:
            evicted = entry["events"][: len(entry["events"]) - POLL_LOG_MAX]
            cursors = [cursor for event in evicted if (cursor := self._row_cursor(event)) is not None]
            if cursors:
                entry["evicted_through"] = max(entry.get("evicted_through") or 0, *cursors)
            del entry["events"][: len(entry["events"]) - POLL_LOG_MAX]
        self.save()
        return entry["cursor"]

    @_transactional
    def record_batch_cursor(self, board: str, cursor: int) -> int:
        """Persist the upstream batch cursor (acknowledged tail position), so
        reconnects and restarts resume past every processed row — including
        batches whose rows were all suppressed/filtered (no silent loss)."""
        entry = self._board_entry(board)
        if isinstance(cursor, int):
            if not entry.get("initialized"):
                entry["coverage_floor"] = cursor
                entry["initialized"] = True
            entry["cursor"] = max(entry["cursor"], cursor)
        self.save()
        return entry["cursor"]

    @_transactional
    def rebase_board_cursor(self, board: str, cursor: int) -> int:
        """Board-reset re-baseline (design §5.4): ids restarted, so OVERWRITE
        the persisted cursor with the new tail. ``max()`` semantics would
        strand the tail above the dead generation and skip every new low-id
        event until ids exceed the stale cursor."""
        entry = self._board_entry(board)
        entry["cursor"] = max(0, cursor)
        entry["initialized"] = True
        entry["coverage_floor"] = entry["cursor"]
        entry["evicted_through"] = None
        self.save()
        return entry["cursor"]

    @_transactional
    def reset_board(self, board: str, cursor: int) -> int:
        """Atomic board-reset re-baseline with generation bump (design §5.4):
        the current generation's retained events are ARCHIVED into a bounded
        history (never silently dropped or relabeled), the generation advances
        so the recreated board's row ids yield collision-free event ids, a
        durable reset marker is recorded, and the cursor is OVERWRITTEN at the
        new generation's tail. Callers batch this with the resync notice so a
        crash mid-reset replays idempotently."""
        entry = self._board_entry(board)
        if entry["events"]:
            entry["history"] = (entry["history"] + entry["events"])[-HISTORY_MAX:]
        entry["generation"] = int(entry.get("generation", 1)) + 1
        entry["events"] = []
        entry["cursor"] = max(0, cursor)
        entry["reset_at"] = time.time()
        entry["initialized"] = True
        entry["coverage_floor"] = entry["cursor"]
        entry["evicted_through"] = None
        self.save()
        return entry["cursor"]

    def poll(self, board: str, since: Optional[int], scope: SubscriptionScope,
             limit: int = 50, generation: Optional[int] = None) -> dict[str, Any]:
        """Page ordinary upstream rows, plus at most one resync control notice.

        A control notice is retained and delivered, but never advances a row
        cursor or consumes a row slot. On a generation mismatch or a cursor
        ahead of the tail, restart from the retained current generation and
        explicitly flag the gap. Legacy callers can omit generation; they
        may receive the same control notice on successive pages and should
        deduplicate by eventId. Pass the returned generation on later polls.
        """
        from hermes_kanban_mcp.events.filters import matches

        entry = self._boards.get(board, {"events": [], "cursor": 0})
        events = entry["events"]
        current_generation = int(entry.get("generation", 1))
        tail = entry["cursor"]
        rows = [(cursor, event) for event in events
                if (cursor := self._row_cursor(event)) is not None]
        generation_changed = generation is not None and generation != current_generation
        ahead = bool(entry.get("initialized")) and since is not None and since > tail
        reset_gap = generation_changed or (ahead and generation is None and current_generation > 1)
        effective_since = None if reset_gap else since
        coverage = "gap" if ahead or reset_gap else self.replay_coverage(board, since)
        truncated = ahead or reset_gap or (since is not None and coverage != "contiguous")
        candidates = sorted(
            ((cursor, event) for cursor, event in rows
             if effective_since is None or cursor > effective_since),
            key=lambda pair: pair[0],
        )
        matched = [(cursor, event) for cursor, event in candidates if matches(scope, event)]
        page = matched[:limit]
        if page:
            next_cursor = page[-1][0]
        elif candidates:
            next_cursor = candidates[-1][0]
        else:
            next_cursor = tail
        controls = []
        if generation is None or reset_gap or since is None:
            controls = [event for event in events
                        if event.get("name") == "kanban.board.resynced" and matches(scope, event)][-1:]
        return {"events": controls + [event for _, event in page],
                "next_cursor": next_cursor, "truncated": truncated,
                "generation": current_generation, "coverage": coverage,
                "matched_total": len(matched) + len(controls),
                "retained": len(events), "nextPollMs": 1000}

    def board_cursor(self, board: str) -> int:
        return self._boards.get(board, {}).get("cursor", 0)

    def resume_cursor(self, board: str) -> Optional[int]:
        """Persisted resume position, distinguishing a KNOWN zero from an
        unseen board (finding N2): ``None`` (tail-only) only for a board with
        no entry, no retained rows, no history and no committed reset. A
        committed reset to zero resumes at ``0`` so the recreated board's
        restarted ids replay instead of being skipped."""
        entry = self._boards.get(board)
        if entry is None:
            return None
        cursor = int(entry.get("cursor", 0) or 0)
        if (entry.get("initialized") or cursor or entry.get("events") or entry.get("history")
                or entry.get("reset_at") is not None
                or int(entry.get("generation", 1)) > 1):
            return cursor
        return None

    def oldest_cursor(self, board: str) -> Optional[int]:
        """Oldest retained row id for ``board`` (None when the log is empty)."""
        cursors = [self._row_cursor(entry)
                   for entry in (self._boards.get(board, {}).get("events") or [])]
        ints = [c for c in cursors if c is not None]
        return min(ints) if ints else None

    # --- outbox (webhook delivery) -----------------------------------------

    @_transactional
    def enqueue(self, sid: str, envelope: dict[str, Any], *, context_pending_generation: Optional[int] = None) -> bool:
        """Queue one envelope for delivery. Returns whether it was NEWLY
        queued (deduplicated against the queue and acknowledged deliveries),
        so a bounded replay can account for capacity exactly (finding N4)."""
        queue = self._outbox.setdefault(sid, [])
        event_id = envelope["eventId"]
        # At-least-once dedup: a stable eventId never enters twice — neither
        # while queued nor after acknowledgement (delivered ids are recorded
        # in a bounded per-subscriber set, so an acknowledged replay is not
        # redelivered; unacknowledged/ambiguous sends stay queued).
        if any(item["event_id"] == event_id for item in queue):
            return False
        if event_id in set(self._delivered.get(sid, ())):
            return False
        if sum(1 for items in self._outbox.values() for row in items if not row["dropped"]) >= GLOBAL_OUTBOX_MAX:
            self.audit(sid, event_id, "dropped_global_capacity", None, 0)
            self.bump("outbox_global_capacity")
            return False
        queue.append({"event_id": event_id, "envelope": envelope,
                      "attempts": 0, "next_try": 0.0, "last_status": None, "dropped": False,
                      **({"context_pending_generation": context_pending_generation}
                         if context_pending_generation is not None else {})})
        if len(queue) > OUTBOX_MAX:
            dropped = queue.pop(0)
            dropped["dropped"] = True
            self.audit(sid, dropped["event_id"], "dropped_overflow", None, dropped["attempts"])
        self.save()
        return True

    def replay_capacity(self, sid: str) -> tuple[int, int]:
        """Available physical local slots and independently shared active slots."""
        return (max(0, OUTBOX_MAX - len(self._outbox.get(sid, []))),
                max(0, GLOBAL_OUTBOX_MAX - sum(1 for items in self._outbox.values()
                                               for row in items if not row["dropped"])))

    def replay_inventory(self, sid: str) -> tuple[int, set[str], set[str]]:
        """Physical slots, active/acknowledged ids, and terminal undelivered ids.

        A dropped entry occupies a slot until normal eviction, but it does not
        represent delivery. Never evict an active item to make space for replay.
        """
        queue = self._outbox.get(sid, [])
        known = {item["event_id"] for item in queue if not item["dropped"]}
        known.update(self._delivered.get(sid, ()))
        dropped = {item["event_id"] for item in queue if item["dropped"]} - known
        return min(self.replay_capacity(sid)), known, dropped

    def outbox_pending_count(self, sid: str) -> int:
        """Undelivered queue size (including retry-scheduled items): the
        capacity a bounded replay may still use (finding N4)."""
        return sum(1 for item in self._outbox.get(sid, []) if not item["dropped"])

    def pending(self, sid: str, now: Optional[float] = None) -> list[dict[str, Any]]:
        now = now if now is not None else time.time()
        return [item for item in self._outbox.get(sid, [])
                if not item["dropped"] and item["next_try"] <= now]

    @_transactional
    def mark_delivered(self, sid: str, event_id: str, status: Optional[int],
                       *, acknowledged_cursor: Any = _UNSPECIFIED_CURSOR) -> None:
        queue = self._outbox.get(sid, [])
        record = self._subscribers.get(sid)
        if record is not None:
            # The sender captures the real envelope before awaiting the receiver.
            # The queue may have changed meanwhile; None is a legitimate control
            # cursor and is not the same as a caller omitting the argument.
            if acknowledged_cursor is _UNSPECIFIED_CURSOR:
                for item in queue:
                    if item["event_id"] == event_id:
                        acknowledged_cursor = (item["envelope"].get("data") or {}).get("cursor")
                        break
            if acknowledged_cursor is not _UNSPECIFIED_CURSOR:
                record.last_cursor = acknowledged_cursor
        self._outbox[sid] = [item for item in queue if item["event_id"] != event_id]
        delivered = self._delivered.setdefault(sid, [])
        delivered.append(event_id)
        if len(delivered) > DELIVERED_MAX:
            del delivered[: len(delivered) - DELIVERED_MAX]
        self.save()

    @_transactional
    def schedule_retry(self, sid: str, event_id: str, delay: float, status: Optional[int]) -> None:
        for item in self._outbox.get(sid, []):
            if item["event_id"] == event_id:
                item["attempts"] += 1
                item["next_try"] = time.time() + delay
                item["last_status"] = status
        self.save()

    @_transactional
    def defer_retry(self, sid: str, event_id: str, delay: float,
                    status: Optional[int] = None) -> None:
        """Reschedule without consuming the finite retry budget (quota-blocked
        deliveries: the event is deferred, not attempted-and-failed)."""
        for item in self._outbox.get(sid, []):
            if item["event_id"] == event_id:
                item["next_try"] = time.time() + delay
                if status is not None:
                    item["last_status"] = status
        self.save()

    @_transactional
    def drop(self, sid: str, event_id: str, status: Optional[int]) -> None:
        for item in self._outbox.get(sid, []):
            if item["event_id"] == event_id:
                item["dropped"] = True
                item["last_status"] = status
        self.audit(sid, event_id, "dropped_retry_bound", status, 0)
        self.save()

    def resolve_pending_context(self, sid: str, event_id: str, envelope: dict[str, Any]) -> bool:
        """Persist the resolved, per-grant envelope before its first send."""
        self.begin_batch()
        committed = False
        try:
            for item in self._outbox.get(sid, []):
                if (item["event_id"] == event_id and not item["dropped"]
                        and "context_pending_generation" in item):
                    item["envelope"] = envelope
                    del item["context_pending_generation"]
                    committed = True
                    return True
            return False
        finally:
            self.end_batch(commit=committed)

    @_transactional
    def discard_inactive_context(self, sid: str, event_id: str, attempts: int) -> None:
        """Remove an intentionally cancelled context notification, not a failed send.
        Do not consume terminal-loss slots or advance the acknowledgement cursor."""
        queue = self._outbox.get(sid, [])
        self._outbox[sid] = [item for item in queue if item["event_id"] != event_id]
        self.audit(sid, event_id, "context_inactive", None, attempts)
        self.save()

    # --- audit + verification cache ----------------------------------------

    @_transactional
    def note_delivery(self, sid: str, outcome: str, status: Optional[int],
                      now: Optional[float] = None) -> None:
        """Track delivery health surfaced as ``deliveryStatus`` on refresh."""
        record = self._subscribers.get(sid)
        if record is None:
            return
        now = now if now is not None else time.time()
        if outcome == "delivered":
            record.last_delivery_at = now
            record.last_error = None
            record.failed_since = None
        else:
            category = _error_category(outcome, status)
            if category:
                record.last_error = category
                if record.failed_since is None:
                    record.failed_since = now
            if status == 429:
                record.throttled_until = now + 60.0
        self.save()

    def delivery_status(self, sid: str, now: Optional[float] = None) -> dict[str, Any]:
        """DeliveryStatus wire object (ext-events beta schema)."""
        record = self._subscribers.get(sid)
        now = now if now is not None else time.time()
        if record is None:
            return {"active": False, "lastDeliveryAt": None, "lastError": None,
                    "failedSince": None, "throttled": False, "retryAfterMs": 0}
        throttled = record.throttled_until is not None and now < record.throttled_until
        return {
            "active": not record.revoked and not record.expired(now),
            "lastDeliveryAt": _iso(record.last_delivery_at),
            "lastError": record.last_error,
            "failedSince": _iso(record.failed_since),
            "throttled": throttled,
            "retryAfterMs": max(0, int((record.throttled_until - now) * 1000)) if throttled else 0,
        }

    @_transactional
    def audit(self, sid: str, event_id: str, outcome: str, status: Optional[int],
              attempts: int, detail: str = "") -> None:
        self._audit.append({"ts": time.time(), "subscriber_id": sid, "event_id": event_id,
                            "outcome": outcome, "status": status, "attempts": attempts,
                            "detail": redact_text(detail)})
        self._audit = self._audit[-1000:]
        self.save()

    def verification_valid_until(self, key: str, now: Optional[float] = None) -> Optional[float]:
        until = self._verification_cache.get(key)
        return until if until is not None and (now if now is not None else time.time()) < until else None

    def get_verification(self, key: str, now: Optional[float] = None) -> bool:
        return self.verification_valid_until(key, now) is not None

    @_transactional
    def set_verification(self, key: str, until: float) -> None:
        if not valid_wire_epoch(until):
            raise ValueError("invalid endpoint verification expiry")
        now = time.time()
        self._verification_cache = {k: v for k, v in self._verification_cache.items() if v > now}
        self._verification_cache[key] = until
        while len(self._verification_cache) > MAX_VERIFICATION_CACHE:
            self._verification_cache.pop(min(self._verification_cache, key=self._verification_cache.get))
        self.save()

    def effective_verification_until(self, record: Subscriber, now: Optional[float] = None) -> Optional[float]:
        now = time.time() if now is None else now
        if record.delivery != "webhook" or not record.callback_url:
            return None
        cached = self.verification_valid_until(record.verification_key(), now)
        persisted = (record.verified_until if record.verified and record.verified_until is not None
                     and now < record.verified_until else None)
        return max((v for v in (cached, persisted) if v is not None), default=None)

    # --- observability -------------------------------------------------------

    def subscription_diagnostics(self, sid: str, now: Optional[float] = None) -> dict[str, Any]:
        """Bounded, read-only delivery evidence, without envelope or audit detail."""
        record = self._subscribers[sid]
        now = time.time() if now is None else now
        queue = self._outbox.get(sid, [])
        pending = [item for item in queue if not item["dropped"]]
        deferred = [item["next_try"] for item in pending if item["next_try"] > now]
        terminal = len(queue) - len(pending)
        retained = dict.fromkeys(
            ("delivered", "retry", "quota_deferred", "dropped_overflow", "dropped_retry_bound", "dropped_global_capacity"), 0,
        )
        if record.scope.registered_contexts_only:
            retained["context_inactive"] = 0
            retained["context_lookup_pending"] = 0
        for entry in self._audit:
            outcome = entry.get("outcome")
            if entry.get("subscriber_id") == sid and outcome in retained:
                retained[outcome] += 1
        # Match the existing delivery predicate: a live endpoint cache entry
        # or a still-valid recorded proof. This is verification evidence, not
        # grant activation, and does not change routing or extend the proof.
        effective_until = self.effective_verification_until(record, now)
        local_free, shared_free = self.replay_capacity(sid)
        return {
            "state": ("revoked" if record.revoked else
                      "expired" if record.expired(now) else
                      "refresh_due" if record.needs_refresh(now) else "active"),
            "refresh_before": record.refresh_before,
            "challenge_verified": record.verified,
            "verification_cached_until": record.verified_until,
            "verification_effective": effective_until is not None,
            "verification_effective_until": effective_until,
            "deliveryStatus": self.delivery_status(sid, now),
            "queue": {
                "pending": len(pending),
                "ready": len(pending) - len(deferred),
                "deferred": len(deferred),
                "terminal_slots": terminal,
                "free_slots": min(local_free, shared_free),
                "local_free_slots": local_free,
                "shared_free_slots": shared_free,
                "next_deferred_at": min(deferred) if deferred else None,
            },
            "retained_audit": retained,
            # Historical drop evidence is not proof a loss remains unresolved.
            "loss_evidence": bool(terminal or retained["dropped_overflow"]
                                  or retained["dropped_retry_bound"] or retained["dropped_global_capacity"]),
        }

    def bump(self, name: str, amount: int = 1) -> None:
        self.counters[name] = self.counters.get(name, 0) + amount

    def stats(self) -> dict[str, Any]:
        return {
            "subscribers": len(self._subscribers),
            "webhook_subscribers": sum(1 for s in self._subscribers.values() if s.delivery == "webhook"),
            "subscriber_capacity": MAX_SUBSCRIBERS, "outbox_capacity": GLOBAL_OUTBOX_MAX,
            "outbox_pending": sum(1 for q in self._outbox.values() for i in q if not i["dropped"]),
            "audit_entries": len(self._audit),
            "counters": dict(self.counters),
        }


def _iso(epoch: Optional[float]) -> Optional[str]:
    from datetime import datetime, timezone

    if epoch is None:
        return None
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _error_category(outcome: str, status: Optional[int]) -> Optional[str]:
    """Map a delivery outcome to the ext-events ``WebhookErrorCategory`` enum."""
    if outcome in ("delivered", "quota"):
        # quota: deferred without an attempt — not a delivery failure.
        return None
    if status is None:
        return "connection_refused"
    if status == 429:
        return "http_4xx"
    if 400 <= status < 500:
        return "http_4xx"
    if status >= 500:
        return "http_5xx"
    return "challenge_failed"