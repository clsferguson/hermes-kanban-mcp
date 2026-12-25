"""ChatGPT-compatible ``events/*`` MCP extension (design §4.5, §6.1).

Implements the beta SEP-3415 extension surface this server actually supports:
``events/list``, ``events/subscribe`` and ``events/unsubscribe`` over the
Streamable HTTP wire, advertised under ``ServerCapabilities.extensions`` in
both the legacy ``initialize`` and the 2026-07-28 ``server/discover``
capability shapes (the SDK populates both from the same registry). Delivery
subset advertised: ``["webhook"]`` — the ChatGPT-compatible catalog. Poll is
the universal fallback via the ``kanban_events_poll`` tool, never advertised
as a native mode here.

Fail-closed identity (§6.1): webhook registration requires either a verified
SDK principal (``authenticated_principal``) or an operator-configured
recipient credential presented at subscribe time. Forwarded headers and
caller-id arguments are data, never identity.
"""

from __future__ import annotations

from typing import Any, Optional

from mcp.server.extension import Extension, MethodBinding
from mcp.server.mcpserver import authenticated_principal
from mcp.shared.exceptions import MCPError
from mcp_types import RequestParams
from pydantic import Field

from hermes_kanban_mcp.events.filters import SubscriptionScope
from hermes_kanban_mcp.events.store import generate_secret, validate_secret
from hermes_kanban_mcp.events.webhook import validate_callback_url, WebhookDestinationError

#: ChatGPT's documented error class for callback endpoint failures.
CALLBACK_ENDPOINT_ERROR = -32015


class EventsListParams(RequestParams):
    pass


class EventsSubscribeParams(RequestParams):
    callback_url: str = Field(description="HTTPS callback URL the events are delivered to.")
    board: Optional[str] = Field(default=None, description="Configured board to subscribe to.")
    task_id: Optional[str] = Field(default=None, description="Narrow to one task.")
    event_types: Optional[list[str]] = Field(default=None, description="Glob patterns of event names.")
    categories: Optional[list[str]] = Field(default=None, description="Category filters.")
    credential: Optional[str] = Field(default=None,
                                      description="Operator-owned recipient credential (fail-closed "
                                                  "registration; never identity on its own when a "
                                                  "verified principal exists).")
    ttl_seconds: Optional[float] = Field(default=None, description="Requested grant TTL.")


class EventsUnsubscribeParams(RequestParams):
    subscription_id: str = Field(description="Subscription id from events/subscribe.")
    credential: Optional[str] = Field(default=None, description="Credential check for credential-based records.")


class KanbanEventsExtension(Extension):
    identifier = "io.modelcontextprotocol/events"

    def __init__(self, hub: Any, *, credentials: Optional[dict[str, str]] = None,
                 default_ttl: Optional[float] = None, refresh_window: Optional[float] = None):
        self.hub = hub
        self.credentials = credentials or {}
        self.default_ttl = default_ttl if default_ttl is not None else hub.default_ttl
        self.refresh_window = refresh_window if refresh_window is not None else hub.refresh_window

    # --- advertisement ---------------------------------------------------------

    def settings(self) -> dict[str, Any]:
        """Honest capability manifest: only modes with a test or vendor guarantee."""
        return {
            "delivery": ["webhook"],
            "subscribe": True,
            "unsubscribe": True,
            "boards": list(self.hub.boards),
            "pollTool": "kanban_events_poll",
            "listTool": "kanban_events_list",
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
        for webhook delivery)."""
        principal = None
        try:
            principal = authenticated_principal(ctx)
        except Exception:
            principal = None
        if principal:
            return principal, "principal"
        if credential:
            for name, token in self.credentials.items():
                import secrets as _secrets

                if _secrets.compare_digest(credential, token):
                    return f"credential:{name}", "credential"
            return None, "credential_unknown"
        return None, "anonymous_denied"

    @staticmethod
    def _fail(reason: str, message: str) -> MCPError:
        return MCPError(CALLBACK_ENDPOINT_ERROR, message, data={"reason": reason})

    # --- handlers ------------------------------------------------------------------

    async def _list(self, ctx: Any, params: EventsListParams) -> dict[str, Any]:
        from hermes_kanban_mcp.events.catalog import KIND_CATALOG

        subscriptions = [{
            "subscriptionId": s.id,
            "delivery": s.delivery,
            "boards": sorted(s.scope.boards) or list(self.hub.boards),
            "task_id": s.scope.task_id,
            "event_types": sorted(s.scope.event_types),
            "categories": sorted(s.scope.categories),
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

    async def _subscribe(self, ctx: Any, params: EventsSubscribeParams) -> dict[str, Any]:
        try:
            validate_callback_url(params.callback_url)
        except WebhookDestinationError as exc:
            raise self._fail(exc.reason, f"callback_url: {exc}") from exc
        boards = tuple(self.hub.boards)
        if params.board:
            if params.board not in boards:
                raise self._fail("board_not_configured",
                                 f"board {params.board!r} not configured ({', '.join(boards)})")
            scope_boards = (params.board,)
        else:
            scope_boards = boards
        principal, reason = self._resolve_principal(ctx, params.credential)
        if principal is None:
            raise self._fail(reason,
                             "webhook subscription needs a verified principal or an "
                             "operator-configured recipient credential (HERMES_KANBAN_EVENTS_CREDENTIALS)")
        scope = SubscriptionScope(boards=scope_boards, task_id=params.task_id,
                                  event_types=tuple(params.event_types or ()),
                                  categories=tuple(params.categories or ()))
        ttl = params.ttl_seconds if params.ttl_seconds is not None else self.default_ttl
        signing_secret = generate_secret()
        record = self.hub.store.upsert(**{
            "principal": principal, "delivery": "webhook",
            "callback_url": params.callback_url, "secret": signing_secret,
            "scope": scope, "ttl_seconds": ttl, "refresh_window": self.refresh_window})
        return {
            "subscriptionId": record.id,
            "secret": record.secret,
            "expiresAt": record.expires_at,
            "refreshBefore": record.refresh_before,
            "boards": sorted(scope_boards),
        }

    async def _unsubscribe(self, ctx: Any, params: EventsUnsubscribeParams) -> dict[str, Any]:
        record = self.hub.store.get(params.subscription_id)
        if record is None:
            raise self._fail("subscription_not_found", f"no subscription {params.subscription_id!r}")
        if params.credential is not None and (record.principal or "").startswith("credential:"):
            matched = False
            import secrets as _secrets

            for token in self.credentials.values():
                if _secrets.compare_digest(params.credential, token):
                    matched = True
                    break
            if not matched:
                raise self._fail("credential_mismatch", "credential does not match this subscription")
        self.hub.store.revoke(record.id)
        return {"ok": True, "subscriptionId": record.id}