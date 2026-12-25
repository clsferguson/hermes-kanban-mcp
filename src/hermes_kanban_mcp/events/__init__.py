"""Optional Kanban event subsystem (disabled by default).

See ``docs/events-subsystem-design.md`` for the full design. The package is
split into pure, unit-testable pieces (catalog, envelope, filters) plus the
durable state (store), the Hermes ``/events`` tail client (tailer), webhook
delivery (webhook), the MCP ``events/*`` extension (extension) and the
orchestrating hub (hub). Nothing here is imported by the default server
surface: ``server.build_server`` only wires it in when an :class:`EventHub`
is passed, so a disabled server opens no sockets, makes no outbound requests
and registers no new tools.
"""

from hermes_kanban_mcp.events.catalog import (
    CATEGORY_ATTENTION,
    CATEGORY_INFO,
    CATEGORY_LIFECYCLE,
    CATEGORY_NOISE,
    CATEGORY_RUN,
    CATEGORY_STATE,
    KIND_CATALOG,
    UNKNOWN_CATEGORY,
    is_wake_default,
    normalize_kind,
)
from hermes_kanban_mcp.events.envelope import (
    ENVELOPE_MAX_BYTES,
    make_envelope,
    make_resync_envelope,
    redact_summary,
)
from hermes_kanban_mcp.events.filters import SubscriptionScope, matches

__all__ = [
    "CATEGORY_ATTENTION",
    "CATEGORY_INFO",
    "CATEGORY_LIFECYCLE",
    "CATEGORY_NOISE",
    "CATEGORY_RUN",
    "CATEGORY_STATE",
    "ENVELOPE_MAX_BYTES",
    "KIND_CATALOG",
    "SubscriptionScope",
    "UNKNOWN_CATEGORY",
    "is_wake_default",
    "make_envelope",
    "make_resync_envelope",
    "matches",
    "normalize_kind",
    "redact_summary",
]