"""ChatGPT-documented ``events/*`` wire contract (OpenAI MCP Events + ext-events beta).

Capability advertisement (both honest, both only when the hub is wired):
- ``capabilities.events`` (empty settings) injected into the ``initialize`` and
  ``server/discover`` results by :class:`EventsCapabilityMiddleware` — the
  documented ChatGPT discovery entry point (the SDK's ``ServerCapabilities``
  model has no ``events`` field, so the injection happens on the serialized
  result inside the middleware chain, after the per-version surface sieve).
- ``capabilities.extensions["io.modelcontextprotocol/events"]`` via the SDK
  Extension registry (SEP-2133/3415 settings manifest).

Wire methods (documented contract):
- ``events/list`` -> ``{"events": [definitions], "resultType": "complete"}``:
  one definition per stable event name with ``delivery``/``inputSchema``/
  ``payloadSchema``; filters applied server-side before delivery.
- ``events/subscribe`` -> params ``{name, arguments, delivery: {mode, url,
  secret}, ttlMs?, cursor?}`` -> ``{id, refreshBefore, cursor, truncated,
  replay?, resultType}``. Deterministic subscription id from (principal, url,
  name, arguments); idempotent creation/refresh. Transactional acceptance
  (finding N1): the intended grant is staged without touching live state while
  the fresh single-use challenge verifies — no store-wide transaction spans
  the network await, so concurrent independent writes commit immediately and
  a rejected/cancelled challenge discards only the staged copy (no active
  record; the previous good grant/secret intact; the prospective credential
  never exposed). Documented revoke ordering: an unsubscribe landing during
  verification marks the staged copy revoked and the committed record stays
  revoked (no unverified delivery). Owner+URL+scope is checked against the
  correct principal (A and B can both hold a record; B stops B's own).
  ``ttlMs`` omitted -> server default, explicit null -> no expiry, positive ->
  the requested grant (zero/negative/oversized -> INVALID_PARAMS). Replacement
  secrets rotate through a bounded dual-signature window. ``cursor`` resumes
  from a ``board:row`` position: the retained window strictly newer than the
  cursor replays into the outbox (deduplicated) within the finite remaining
  capacity; ``replay`` reports ``{queued, remaining, complete, resumeCursor}``
  so an over-capacity replay is explicitly partial (finding N4).
  Retained terminal drops require reconciliation, including when they precede
  the requested continuation. The returned ``cursor`` is the current tail, and ``truncated`` explicitly flags a requested position outside the
  retained window (evicted history, ahead of the tail — board-reset aware — or
  another board); a malformed cursor is INVALID_PARAMS. Nothing is silently
  lost.
- ``events/unsubscribe`` -> params ``{name, arguments, delivery: {mode, url}}``
  -> ``{}``; idempotent and authorized against the connected account.

Fail-closed identity (design §6.1) is unchanged: webhook registration requires
a verified SDK principal or an operator-configured recipient credential
presented at subscribe time. Forwarded headers and caller-id arguments are
data, never identity. Anonymous registration is denied, never fabricated.

The pre-contract generic shapes stay on an explicit legacy route so existing
poll/bridge consumers keep working: subscribe by ``callback_url``
(server-generated secret), unsubscribe by ``subscription_id``, and
``events/list`` with ``view: "state"`` (subscriptions/eventTypes/boards/cursor
aggregate). The universal poll fallback is the ``kanban_events_poll`` tool and
is never advertised as a native mode here.

Error codes: ``-32015`` CallbackEndpointError per the OpenAI docs (categorized
``data.reason``); ``-32023``..-32026 NotFound/Forbidden/ResourceExhausted/
Unsupported per the ext-events beta schema. (The beta schema numbers
CallbackEndpointError ``-32027``; the published OpenAI contract wins for
ChatGPT compatibility — recorded in ``docs/events-subsystem-design.md``.)
"""

from __future__ import annotations

import secrets as _secrets
from datetime import datetime, timezone
from typing import Any, Optional

from mcp.server.extension import Extension, MethodBinding
from mcp.server.mcpserver import authenticated_principal
from mcp.shared.exceptions import MCPError
from mcp_types import RequestParams
from pydantic import BaseModel, Field

from hermes_kanban_mcp.events.catalog import (
    EVENT_INPUT_SCHEMA,
    event_definitions,
    known_event_names,
)
from hermes_kanban_mcp.events.filters import SubscriptionScope
from hermes_kanban_mcp.events.store import (
    POLL_LOG_MAX,
    SubscriptionBusy,
    generate_secret,
    validate_secret,
)
from hermes_kanban_mcp.events.webhook import WebhookDestinationError, validate_callback_url

#: OpenAI docs: JSON-RPC error class for callback endpoint failures.
CALLBACK_ENDPOINT_ERROR = -32015
#: ext-events beta error classes.
NOT_FOUND_ERROR = -32023
FORBIDDEN_ERROR = -32024
RESOURCE_EXHAUSTED_ERROR = -32025
UNSUPPORTED_ERROR = -32026
INVALID_PARAMS = -32602


def _iso(epoch: Optional[float]) -> Optional[str]:
    if epoch is None:
        return None
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class WebhookDelivery(BaseModel):
    """Documented ``delivery`` object: mode + HTTPS callback + signing secret."""

    mode: str = Field(description='Delivery mode; only "webhook" is supported.')
    url: str = Field(description="HTTPS callback URL the events are delivered to.")
    secret: Optional[str] = Field(default=None,
                                  description="Standard Webhooks signing secret: whsec_ + base64 of "
                                              "24-64 random bytes.")


class EventsListParams(RequestParams):
    cursor: Optional[str] = Field(default=None, description="Pagination cursor (single page).")
    view: Optional[str] = Field(default=None,
                                description='"state" returns the legacy aggregate view; '
                                            '"diagnostics" returns redacted subscription '
                                            'diagnostic categories.')
    limit: int = Field(default=100, ge=1, le=200, description="Diagnostics view page size.")
    skip: int = Field(default=0, ge=0, description="Diagnostics view offset.")


class EventsSubscribeParams(RequestParams):
    # --- documented route ---
    name: Optional[str] = Field(default=None, description="Event type name from events/list.")
    arguments: Optional[dict[str, Any]] = Field(default=None,
                                                description="Subscription filters (board, task_id).")
    delivery: Optional[WebhookDelivery] = Field(default=None, description="Webhook delivery.")
    ttl_ms: Optional[int] = Field(default=None,
                                  description="Requested lifetime ms; absent = server default, "
                                              "null = no expiry.")
    cursor: Optional[str] = Field(default=None, description="Resume position (refresh).")
    max_age_ms: Optional[int] = Field(default=None, description="Unsupported age bound; use a cursor instead.")
    credential: Optional[str] = Field(
        default=None,
        description="Operator-owned recipient credential (fail-closed registration; "
                    "additive field, never identity on its own when a verified principal exists).")
    # --- explicit legacy compatibility route ---
    callback_url: Optional[str] = Field(default=None, description="Legacy: HTTPS callback URL.")
    board: Optional[str] = Field(default=None, description="Legacy: configured board.")
    task_id: Optional[str] = Field(default=None, description="Legacy: narrow to one task.")
    event_types: Optional[list[str]] = Field(default=None, description="Legacy: glob patterns.")
    categories: Optional[list[str]] = Field(default=None, description="Legacy: category filters.")
    ttl_seconds: Optional[float] = Field(default=None, gt=0, le=2592000, allow_inf_nan=False, description="Legacy: requested grant TTL (seconds, maximum 30 days).")


class EventsUnsubscribeParams(RequestParams):
    # --- documented route ---
    name: Optional[str] = Field(default=None, description="Event type name.")
    arguments: Optional[dict[str, Any]] = Field(default=None, description="Original filters.")
    delivery: Optional[dict[str, Any]] = Field(default=None,
                                               description="Original delivery {mode, url}.")
    credential: Optional[str] = Field(default=None, description="Credential check for credential records.")
    # --- explicit legacy compatibility route ---
    subscription_id: Optional[str] = Field(default=None, description="Legacy: id from subscribe.")


class KanbanEventsExtension(Extension):
    identifier = "io.modelcontextprotocol/events"

    #: Largest single ``ttlMs`` grant accepted (30 days); oversized, zero and
    #: negative values are explicit INVALID_PARAMS, never a silent default.
    MAX_TTL_MS = 30 * 24 * 3600 * 1000

    def __init__(self, hub: Any, *, credentials: Optional[dict[str, str]] = None,
                 default_ttl: Optional[float] = None, refresh_window: Optional[float] = None,
                 sender: Optional[Any] = None):
        self.hub = hub
        self.credentials = credentials or {}
        self.default_ttl = default_ttl if default_ttl is not None else hub.default_ttl
        self.refresh_window = refresh_window if refresh_window is not None else hub.refresh_window
        self._sender = sender
        self.typed_tools: set[str] = set()

    # --- advertisement ---------------------------------------------------------

    def settings(self) -> dict[str, Any]:
        """Honest capability manifest: only modes with a test or vendor guarantee."""
        return {
            "delivery": ["webhook"],
            "subscribe": True,
            "unsubscribe": True,
            "boards": list(self.hub.boards),
            **({"pollTool": "kanban_events_poll"} if "kanban_events_poll" in self.typed_tools else {}),
            **({"listTool": "kanban_events_list"} if "kanban_events_list" in self.typed_tools else {}),
        }

    def methods(self) -> Any:
        return [
            MethodBinding("events/list", EventsListParams, self._list),
            MethodBinding("events/subscribe", EventsSubscribeParams, self._subscribe),
            MethodBinding("events/unsubscribe", EventsUnsubscribeParams, self._unsubscribe),
        ]

    # --- identity ----------------------------------------------------------------

    def _resolve_principal(self, ctx: Any, credential: Optional[str]) -> tuple[Optional[str], str]:
        """Returns (principal, reason). None principal = anonymous (fail closed
        for webhook delivery). Constant-time credential match over UTF-8 bytes:
        a non-ASCII presentation is an unknown credential, never a
        ``TypeError``."""
        principal = None
        try:
            principal = authenticated_principal(ctx)
        except Exception:
            principal = None
        if principal:
            return principal, "principal"
        if credential:
            presented = credential.encode("utf-8")
            for name, token in self.credentials.items():
                if _secrets.compare_digest(presented, token.encode("utf-8")):
                    return f"credential:{name}", "credential"
            return None, "credential_unknown"
        return None, "anonymous_denied"

    @staticmethod
    def _fail(reason: str, message: str) -> MCPError:
        return MCPError(CALLBACK_ENDPOINT_ERROR, message, data={"reason": reason})

    def _sender_impl(self) -> Any:
        sender = self._sender or getattr(self.hub, "sender", None)
        if sender is None:
            from hermes_kanban_mcp.events.webhook import WebhookSender

            sender = WebhookSender(store=self.hub.store)
            self._sender = sender
        return sender

    # --- handlers ------------------------------------------------------------------

    async def _list(self, ctx: Any, params: EventsListParams) -> dict[str, Any]:
        if params.view == "state":
            return self._legacy_state()
        if params.view == "diagnostics":
            return self._diagnostics(params.limit, params.skip)
        return {"events": event_definitions(contexts_enabled=self.hub.contexts is not None), "resultType": "complete"}

    def _legacy_state(self) -> dict[str, Any]:
        """Legacy aggregate view (explicit compatibility route: ``view: "state"``)."""
        from hermes_kanban_mcp.events.catalog import KIND_CATALOG

        subscriptions = [{
            "subscriptionId": s.id,
            "delivery": s.delivery,
            "boards": sorted(s.scope.boards) or list(self.hub.boards),
            "task_id": s.scope.task_id,
            "event_types": sorted(s.scope.event_types),
            "categories": sorted(s.scope.categories),
            **({"registered_contexts_only": True} if s.scope.registered_contexts_only else {}),
            "expires_at": s.expires_at,
            "refresh_before": s.refresh_before,
            "revoked": s.revoked,
            "last_cursor": s.last_cursor,
            # secret intentionally redacted from listings
        } for s in self.hub.store.list()]
        return {
            "subscriptions": subscriptions,
            "eventTypes": sorted({r.event_type for r in KIND_CATALOG.values()}),
            "boards": list(self.hub.boards),
            "cursor": self.hub.store.board_cursor(self.hub.boards[0]) if self.hub.boards else 0,
        }

    def _diagnostics(self, limit: int = 100, skip: int = 0) -> dict[str, Any]:
        """Redacted RPC-level subscription diagnostic categories: per-subscription
        owner kind, lifecycle state, delivery-health and challenge-verification
        categories plus store counters. Callback URLs, signing secrets and auth
        values are intentionally absent (secret redaction matches the state view)."""
        subscriptions = []
        records = self.hub.store.list()
        for s in records[skip:skip + limit]:
            principal = s.principal or ""
            if principal.startswith("credential:"):
                kind = "credential"
            elif principal:
                kind = "bearer"
            else:
                kind = "anonymous"
            diagnostic = self.hub.store.subscription_diagnostics(s.id)
            subscriptions.append({
                "subscriptionId": s.id,
                "principalKind": kind,
                "delivery": s.delivery,
                "state": diagnostic["state"],
                "boards": sorted(s.scope.boards),
                "taskId": s.scope.task_id,
                "eventTypes": sorted(s.scope.event_types),
                "categories": sorted(s.scope.categories),
                **({"registeredContextsOnly": True} if s.scope.registered_contexts_only else {}),
                "challengeVerified": s.verified,
                "verificationCachedUntil": _iso(s.verified_until),
                "verificationEffective": diagnostic["verification_effective"],
                "verificationEffectiveUntil": _iso(diagnostic["verification_effective_until"]),
                "deliveryStatus": diagnostic["deliveryStatus"],
                "queue": diagnostic["queue"],
                "retainedAudit": diagnostic["retained_audit"],
                "lossEvidence": diagnostic["loss_evidence"],
            })
        return {"subscriptions": subscriptions,
                "subscriptionsTotal": len(records),
                "subscriptionsTruncated": skip + len(subscriptions) < len(records),
                "limit": limit, "skip": skip,
                "counters": self.hub.store.stats(),
                "resultType": "complete"}

    async def _subscribe(self, ctx: Any, params: EventsSubscribeParams) -> dict[str, Any]:
        if params.delivery is not None:
            return await self._subscribe_documented(ctx, params)
        if params.callback_url is not None:
            return await self._subscribe_legacy(ctx, params)
        raise MCPError(INVALID_PARAMS,
                       "events/subscribe requires delivery (documented) or callback_url (legacy)",
                       data={"reason": "missing_delivery"})

    async def _subscribe_documented(self, ctx: Any, params: EventsSubscribeParams) -> dict[str, Any]:
        name = params.name
        if not name:
            raise MCPError(INVALID_PARAMS, "events/subscribe requires name",
                           data={"reason": "missing_name"})
        if name not in known_event_names():
            raise MCPError(NOT_FOUND_ERROR, f"unknown event {name!r}", data={"kind": "event"})
        arguments = params.arguments or {}
        allowed = set(EVENT_INPUT_SCHEMA["properties"])
        if self.hub.contexts is not None and name != "kanban.board.resynced":
            allowed.add("registered_contexts_only")
        unknown = sorted(set(arguments) - allowed)
        if unknown:
            raise MCPError(INVALID_PARAMS, f"unknown arguments {unknown}",
                           data={"reason": "unknown_argument"})
        scope_boards, task_id = self._scope_boards(arguments)
        delivery = params.delivery
        assert delivery is not None
        if delivery.mode != "webhook":
            raise MCPError(UNSUPPORTED_ERROR, f"delivery mode {delivery.mode!r}",
                           data={"feature": "delivery", "value": delivery.mode})
        try:
            validate_callback_url(delivery.url)
        except WebhookDestinationError as exc:
            raise self._fail(exc.reason, f"callback url: {exc}") from exc
        if not delivery.secret or not validate_secret(delivery.secret):
            raise MCPError(INVALID_PARAMS,
                           "delivery.secret must be a whsec_ secret decoding to 24-64 bytes",
                           data={"reason": "secret_invalid"})
        principal, reason = self._resolve_principal(ctx, params.credential)
        if principal is None:
            raise self._fail(reason,
                             "webhook subscription needs a verified principal or an "
                             "operator-configured recipient credential "
                             "(HERMES_KANBAN_EVENTS_CREDENTIALS)")
        registered = arguments.get("registered_contexts_only", False)
        if type(registered) is not bool:
            raise MCPError(INVALID_PARAMS, "registered_contexts_only must be boolean")
        if registered and reason != "principal":
            raise MCPError(FORBIDDEN_ERROR, "context subscriptions require a verified transport principal")
        scope = SubscriptionScope(boards=scope_boards, task_id=task_id, event_types=(name,),
                                  registered_contexts_only=registered)
        if params.max_age_ms is not None:
            raise MCPError(UNSUPPORTED_ERROR, "max_age_ms is not supported; replay is cursor-based",
                           data={"feature": "max_age_ms"})
        ttl_seconds, no_expiry = self._ttl_grant(params)
        # Validate the resume cursor before any state change: an explicit
        # INVALID_PARAMS, never a silent fallback to the tail.
        resume = self._parse_cursor(params.cursor, scope_boards)
        store = self.hub.store
        # Correct principal: this principal's own deterministic record — not
        # the first record matching URL+scope (A and B can both hold one).
        sid = store.subscriber_id(principal, "webhook", delivery.url, scope)
        was_existing = store.get(sid) is not None
        # Transactional acceptance (finding N1): the intended grant is STAGED
        # without touching live state — no store-wide transaction is held
        # across the awaited network challenge, so concurrent independent
        # writes (other grants, revokes, ingest batches, drains) commit
        # immediately and are never rolled back by this operation. A rejected
        # or cancelled verification discards the staged copy: no active
        # record, the previous good grant/secret intact, and the prospective
        # credential is never exposed. Documented revoke ordering: an
        # unsubscribe landing during the verification marks the staged copy
        # revoked and the committed record stays revoked (no unverified
        # delivery).
        try:
            candidate = store.stage_upsert(principal=principal, delivery="webhook",
                                           callback_url=delivery.url, secret=delivery.secret,
                                           scope=scope, ttl_seconds=ttl_seconds,
                                           refresh_window=self.refresh_window,
                                           no_expiry=no_expiry)
        except SubscriptionBusy as exc:
            raise MCPError(RESOURCE_EXHAUSTED_ERROR, "subscription refresh already in progress",
                           data={"reason": "subscription_in_progress"}) from exc
        try:
            ok, verify_reason, _status = await self._sender_impl().verify_endpoint(candidate)
        except BaseException:
            store.discard_staged(candidate)
            raise
        if not ok:
            store.discard_staged(candidate)
            # No failed grant is persisted; only a server-lifetime aggregate.
            store.bump("registration_challenge_failed")
            raise self._fail(verify_reason, f"callback verification: {verify_reason}")
        # Commit boundary (finding N1, coordinated with N4): the verified
        # grant and its bounded replay land in ONE atomic batch — a commit
        # failure propagates before the RPC can report success, and nothing
        # lands half-way.
        store.begin_batch()
        committed = False
        try:
            record = store.commit_staged(candidate)
            replay = self._replay_retained(record, resume) if resume is not None and not record.revoked else None
            committed = True
        except SubscriptionBusy as exc:
            raise MCPError(RESOURCE_EXHAUSTED_ERROR, "subscription grant reservation changed",
                           data={"reason": "subscription_in_progress"}) from exc
        finally:
            store.discard_staged(candidate)
            store.end_batch(commit=committed)
        cursor, truncated = self._resume_position(scope_boards, resume)
        result: dict[str, Any] = {
            "id": record.id,
            "refreshBefore": _iso(record.refresh_before),
            "cursor": cursor,
            "truncated": truncated,
            "resultType": "complete",
        }
        if replay is not None:
            result["replay"] = replay
        if was_existing:
            result["deliveryStatus"] = store.delivery_status(record.id)
        return result

    async def _subscribe_legacy(self, ctx: Any, params: EventsSubscribeParams) -> dict[str, Any]:
        """Explicit legacy route: ``callback_url`` (+ optional board/task_id/
        event_types/categories/credential/ttl_seconds); server-generated secret."""
        try:
            validate_callback_url(params.callback_url or "")
        except WebhookDestinationError as exc:
            raise self._fail(exc.reason, f"callback_url: {exc}") from exc
        scope_boards, task_id = self._scope_boards({"board": params.board,
                                                   "task_id": params.task_id})
        if params.board and params.board not in tuple(self.hub.boards):
            raise self._fail("board_not_configured",
                             f"board {params.board!r} not configured "
                             f"({', '.join(self.hub.boards)})")
        principal, reason = self._resolve_principal(ctx, params.credential)
        if principal is None:
            raise self._fail(reason,
                             "webhook subscription needs a verified principal or an "
                             "operator-configured recipient credential (HERMES_KANBAN_EVENTS_CREDENTIALS)")
        scope = SubscriptionScope(boards=scope_boards, task_id=task_id,
                                  event_types=tuple(params.event_types or ()),
                                  categories=tuple(params.categories or ()))
        ttl = params.ttl_seconds if params.ttl_seconds is not None else self.default_ttl
        signing_secret = generate_secret()
        try:
            record = self.hub.store.upsert(**{
                "principal": principal, "delivery": "webhook",
                "callback_url": params.callback_url, "secret": signing_secret,
                "scope": scope, "ttl_seconds": ttl, "refresh_window": self.refresh_window})
        except SubscriptionBusy as exc:
            raise MCPError(RESOURCE_EXHAUSTED_ERROR, "subscription refresh already in progress",
                           data={"reason": "subscription_in_progress"}) from exc
        return {
            "subscriptionId": record.id,
            "secret": record.secret,
            "expiresAt": record.expires_at,
            "refreshBefore": record.refresh_before,
            "boards": sorted(scope_boards),
            "verificationStatus": "verified" if self.hub.store.effective_verification_until(record) is not None else "pending",
        }

    async def _unsubscribe(self, ctx: Any, params: EventsUnsubscribeParams) -> dict[str, Any]:
        if params.name is None and params.subscription_id is not None:
            return await self._unsubscribe_legacy(ctx, params)
        name = params.name
        if not name:
            raise MCPError(INVALID_PARAMS, "events/unsubscribe requires name or subscription_id",
                           data={"reason": "missing_name"})
        if name not in known_event_names():
            raise MCPError(NOT_FOUND_ERROR, f"unknown event {name!r}", data={"kind": "event"})
        delivery = params.delivery or {}
        url = delivery.get("url")
        if not url:
            raise MCPError(INVALID_PARAMS, "events/unsubscribe requires delivery.url",
                           data={"reason": "missing_url"})
        arguments = params.arguments or {}
        scope_boards, task_id = self._scope_boards(arguments)
        registered = arguments.get("registered_contexts_only", False)
        if type(registered) is not bool:
            raise MCPError(INVALID_PARAMS, "registered_contexts_only must be boolean")
        scope = SubscriptionScope(boards=scope_boards, task_id=task_id, event_types=(name,),
                                  registered_contexts_only=registered)
        principal, reason = self._resolve_principal(ctx, params.credential)
        if registered and reason != "principal":
            raise MCPError(FORBIDDEN_ERROR, "context subscriptions require a verified transport principal")
        if principal is None:
            raise self._fail(reason, "unsubscribe needs a verified principal or credential")
        store = self.hub.store
        # Correct principal first: A and B can both hold a record for the same
        # URL+scope; B must be able to stop B's own record even when A's was
        # created first (the old first-match-by-URL+scope lookup shadowed it).
        sid = store.subscriber_id(principal, "webhook", url, scope)
        record = store.get(sid)
        if record is None:
            # F1 fix: consult staged state — an unsubscribe during a NEW
            # record's verification must mark the staged copy revoked so the
            # committed record stays revoked (design §12 revoke ordering).
            if store.revoke(sid):
                return {}  # staged copy found and marked revoked
            # Foreign-principal check: a live or staged record belonging to
            # another principal for the same URL+scope → FORBIDDEN.
            if store.find(delivery="webhook", callback_url=url, scope=scope) is not None:
                raise MCPError(FORBIDDEN_ERROR, "subscription belongs to another principal",
                               data={"reason": "unauthorized"})
            # Q-A1/P1c: check _provisional for a staged record with a different
            # principal (the foreign-principal FORBIDDEN window).
            target_scope = scope.canonical()
            for staged in store._provisional.values():
                if (staged.delivery == "webhook" and staged.callback_url == url
                        and staged.scope.canonical() == target_scope
                        and staged.principal != principal):
                    raise MCPError(FORBIDDEN_ERROR, "subscription belongs to another principal",
                                   data={"reason": "unauthorized"})
            return {}  # idempotent: nothing of ours to stop
        store.revoke(record.id)
        return {}

    async def _unsubscribe_legacy(self, ctx: Any, params: EventsUnsubscribeParams) -> dict[str, Any]:
        record = self.hub.store.get(params.subscription_id or "")
        if record is None:
            raise self._fail("subscription_not_found",
                             f"no subscription {params.subscription_id!r}")
        # Ownership fail-closed: a bare subscription_id is not an identity. The
        # record's owner (verified principal or credential:<name>) must be
        # re-proved here; another principal's credential cannot stop it.
        principal, reason = self._resolve_principal(ctx, params.credential)
        if principal is None:
            raise self._fail(reason,
                             "legacy unsubscribe needs the owning credential or verified principal")
        if record.principal != principal:
            raise MCPError(FORBIDDEN_ERROR, "subscription belongs to another principal",
                           data={"reason": "unauthorized"})
        self.hub.store.revoke(record.id)
        return {"ok": True, "subscriptionId": record.id}

    # --- helpers -------------------------------------------------------------------

    def _scope_boards(self, arguments: dict[str, Any]) -> tuple[tuple[str, ...], Optional[str]]:
        boards = tuple(self.hub.boards)
        board = arguments.get("board")
        if board:
            if board not in boards:
                raise self._fail("board_not_configured",
                                 f"board {board!r} not configured ({', '.join(boards)})")
            scope_boards = (board,)
        else:
            scope_boards = boards
        task_id = arguments.get("task_id")
        return scope_boards, (str(task_id) if task_id else None)

    def _ttl_grant(self, params: EventsSubscribeParams) -> tuple[Optional[float], bool]:
        """(ttl_seconds, no_expiry): absent ttlMs -> server default; explicit
        null -> no expiry; positive -> the requested grant (never more). Zero,
        negative and oversized grants are an explicit INVALID_PARAMS — never a
        silent default fallback."""
        if "ttl_ms" in params.model_fields_set:
            if params.ttl_ms is None:
                return None, True
            if not 0 < params.ttl_ms <= self.MAX_TTL_MS:
                raise MCPError(INVALID_PARAMS,
                               f"ttl_ms must be positive and at most {self.MAX_TTL_MS} (30 days)",
                               data={"reason": "ttl_out_of_range"})
            return params.ttl_ms / 1000.0, False
        return self.default_ttl, False

    def _parse_cursor(self, requested: Optional[str],
                      scope_boards: tuple[str, ...]) -> Optional[tuple[str, int]]:
        """Parse a ``board:row`` resume cursor before any state change; a
        malformed cursor is an explicit INVALID_PARAMS (no silent tail
        fallback, no silent loss)."""
        if not requested:
            return None
        board, sep, row = requested.partition(":")
        try:
            if not sep or not board:
                raise ValueError
            return board, int(row)
        except ValueError:
            raise MCPError(INVALID_PARAMS,
                           f"invalid resume cursor {requested!r} (expected board:row)",
                           data={"reason": "cursor_invalid"})

    def _resume_position(self, scope_boards: tuple[str, ...],
                         resume: Optional[tuple[str, int]]) -> tuple[Optional[str], bool]:
        """(cursor, truncated): the returned cursor is the current tail
        position — the resume point for future events. ``truncated`` is an
        explicit signal that a requested resume position fell outside the
        retained window: older than evicted history, ahead of the board tail
        (board-reset aware: a dead-generation cursor above the re-baselined
        tail flags here, design §5.4), or on a board outside this scope.
        Nothing retained is silently skipped; the retained window replays."""
        store = self.hub.store
        board = scope_boards[0] if len(scope_boards) == 1 else None
        row_cursor = store.resume_cursor(board) if board is not None else None
        cursor = f"{board}:{row_cursor}" if board is not None and row_cursor is not None else None
        truncated = False
        if resume is None and self.hub.latest_event_fetcher is not None:
            truncated = any(store.resume_cursor(scoped) is None for scoped in scope_boards)
        if resume is not None:
            req_board, req_row = resume
            if req_board not in scope_boards:
                return cursor, True
            truncated = store.replay_coverage(req_board, req_row) != "contiguous"
        return cursor, truncated

    def _replay_retained(self, record: Any, resume: tuple[str, int]) -> dict[str, Any]:
        """Replay the retained window after a requested resume cursor (design
        §5.4, finding N4): matching events strictly newer than the cursor enter
        the subscriber outbox within the finite remaining capacity — existing
        pending rows, retry state and acknowledged deliveries accounted for,
        deduplicated. A replay exceeding capacity is explicitly PARTIAL: the
        ``complete`` flag is never claimed true while matches remain, and
        ``resumeCursor`` is the continuation for drainable backlog, not an
        acknowledgement. Retained terminal loss anywhere in the outbox is
        reported separately; a terminal-only full queue cannot be drained.
        Out-of-window positions are flagged
        ``truncated`` by :meth:`_resume_position`."""
        board, row = resume
        page = self.hub.store.poll(board, since=row, scope=record.scope,
                                   limit=POLL_LOG_MAX)
        capacity, known, dropped = self.hub.store.replay_inventory(record.id)
        # Terminal entries intentionally retain their finite slots until
        # eviction or an authorized subscription reset. Their loss is relevant
        # even when the caller's continuation already advanced past them.
        terminal_slots = len(dropped)
        local_free, shared_free = self.hub.store.replay_capacity(record.id)
        terminal_only_full = local_free == 0 and self.hub.store.outbox_pending_count(record.id) == 0
        queued = 0
        remaining = 0
        unrecoverable = 0
        shared_deferred = False
        # An ahead-of-tail cursor belongs to a dead generation. Begin its
        # bounded replay at the current generation rather than returning it.
        resume_cursor = row if row <= self.hub.store.board_cursor(board) else 0
        blocked = False
        for envelope in page["events"]:
            event_id = envelope["eventId"]
            # Preserve the original queued metadata on refresh/duplicate delivery;
            # only new queue entries need the current registration lookup.
            delivery = self.hub.callback_envelope(record, envelope) if event_id not in known else envelope
            if delivery is None:
                continue
            if event_id in dropped:
                remaining += 1
                unrecoverable += 1
                blocked = True
                continue
            if event_id not in known:
                if queued >= capacity:
                    remaining += 1
                    # Only an otherwise enqueueable match can be delayed by
                    # shared capacity, not a terminal replay match. If local
                    # slots are also exhausted, both constraints apply.
                    if shared_free <= queued:
                        shared_deferred = True
                    blocked = True
                    continue
                if self.hub.store.enqueue(record.id, delivery):
                    queued += 1
                    known.add(event_id)
            # A known row is already represented, but cannot advance past an
            # earlier deferred match. Control notices never advance a row.
            if not blocked and envelope.get("name") != "kanban.board.resynced":
                cursor = (envelope.get("data") or {}).get("cursor")
                if type(cursor) is int:
                    resume_cursor = cursor
        if remaining == 0:
            resume_cursor = page["next_cursor"]
        return {
            "queued": queued,
            "remaining": remaining,
            "complete": remaining == 0,
            "resumeCursor": f"{board}:{resume_cursor}",
            **({"unrecoverable": unrecoverable} if unrecoverable else {}),
            **({"terminalSlots": terminal_slots,
                "reconciliationRequired": True} if terminal_slots else {}),
            **({"terminalCapacityBlocked": True}
               if remaining and terminal_only_full else {}),
            **({"sharedCapacityBlocked": True} if shared_deferred and not terminal_only_full else {}),
        }



class EventsCapabilityMiddleware:
    """Advertise ``capabilities.events`` on the documented handshake shapes.

    Injects an empty ``events`` settings object into the serialized
    ``initialize`` (legacy) and ``server/discover`` (2026-07-28) results —
    the ChatGPT-documented capability advertisement. Registered only when the
    event subsystem is wired, so a disabled server claims nothing new.
    """

    async def __call__(self, ctx: Any, call_next: Any) -> Any:
        result = await call_next(ctx)
        method = getattr(ctx, "method", None)
        if method in ("initialize", "server/discover") and isinstance(result, dict):
            capabilities = result.get("capabilities")
            if isinstance(capabilities, dict):
                capabilities.setdefault("events", {})
        return result