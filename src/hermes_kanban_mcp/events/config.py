"""Environment configuration for the optional event subsystem (design §7 MVP).

Everything is disabled by default: ``HERMES_KANBAN_EVENTS`` must be truthy
before the server opens any socket, writes any state or registers any event
tool. Operator-owned recipient credentials implement the fail-closed
registration rule (§6.1 option b): a preconfigured ``name:token`` pair
presented at subscribe time, matched in constant time.

Two distinct credential routes (do not conflate them):
- ``HERMES_KANBAN_MCP_ACCESS_TOKEN`` — the NPM-style plain dedicated bearer
  (``auth.py``): SDK-verified, one stable service principal, no
  ``name:token`` parsing, no additive ``credential`` parameter.
- ``HERMES_KANBAN_EVENTS_CREDENTIALS`` — the legacy operator route:
  comma-separated ``name:token`` pairs matched against the subscribe-time
  ``credential`` field, binding ``credential:<name>`` principals. Kept for
  compatibility; migrate by moving recipients to the bearer route (both may
  coexist during migration).

Numeric settings are validated fail-fast: finite, positive (drain interval,
TTL) or non-negative (refresh window), and bounded; parse errors name the key
and never echo a credential token.
"""

from __future__ import annotations

import math
import os
import secrets
from dataclasses import dataclass, field
from typing import Optional, Sequence

TRUTHY = frozenset({"1", "true", "yes", "on"})
DEFAULT_TTL_SECONDS = 3600.0
DEFAULT_REFRESH_WINDOW = 300.0
DEFAULT_DRAIN_INTERVAL = 1.0
#: Bounds for the numeric settings (design §6.2): no nan/inf/negative/zero
#: grants or drain intervals; 30 days caps a single grant.
MAX_TTL_SECONDS = 30 * 24 * 3600.0
MAX_DRAIN_INTERVAL = 3600.0


def _default_state_dir() -> str:
    base = os.environ.get("XDG_DATA_HOME") or os.path.join(os.path.expanduser("~"), ".local", "share")
    return os.path.join(base, "hermes-kanban-mcp")


def _bounded_float(env: dict, key: str, default: float, *, minimum: float,
                   maximum: float, strict_positive: bool) -> float:
    """Parse one numeric setting fail-fast: finite, within bounds, and — for
    ``strict_positive`` — strictly above ``minimum``. The raw value is not a
    secret (only credential tokens are redacted), so it may appear in errors."""
    raw = env.get(key)
    if raw is None or not str(raw).strip():
        return default
    try:
        value = float(raw)
    except ValueError:
        raise ValueError(f"{key}: {raw!r} is not a number")
    if not math.isfinite(value):
        raise ValueError(f"{key}: must be finite, got {raw!r}")
    low_ok = value > minimum if strict_positive else value >= minimum
    if not (low_ok and value <= maximum):
        raise ValueError(f"{key}: must be in ({minimum}, {maximum}] "
                         f"for strict_positive={strict_positive}, got {raw!r}")
    return value


@dataclass(frozen=True)
class EventsConfig:
    enabled: bool = False
    state_dir: str = field(default_factory=_default_state_dir)
    boards: tuple[str, ...] = ()
    ttl_seconds: float = DEFAULT_TTL_SECONDS
    refresh_window: float = DEFAULT_REFRESH_WINDOW
    drain_interval: float = DEFAULT_DRAIN_INTERVAL
    recipient_credentials: dict[str, str] = field(default_factory=dict)
    adapter_specs: tuple = ()  # events.adapters.AdapterSpec tuple (design §12)
    #: Opt-in envelope payload preview (design §5.2): default summaries are
    #: metadata-only (the event kind); ``true`` adds an allowlisted small
    #: preview of safe scalar payload fields with explicit truncation markers.
    payload_preview: bool = False

    @classmethod
    def from_env(cls, env: Optional[dict[str, str]] = None,
                 default_board: Optional[str] = None) -> "EventsConfig":
        env = os.environ if env is None else env
        enabled = (env.get("HERMES_KANBAN_EVENTS") or "").strip().lower() in TRUTHY
        boards_raw = [b.strip() for b in (env.get("HERMES_KANBAN_EVENTS_BOARDS") or "").split(",")
                      if b.strip()]
        if not boards_raw and default_board:
            boards_raw = [default_board]
        if not boards_raw:
            boards_raw = ["default"]
        ttl = _bounded_float(env, "HERMES_KANBAN_EVENTS_TTL_SECONDS", DEFAULT_TTL_SECONDS,
                             minimum=0.0, maximum=MAX_TTL_SECONDS, strict_positive=True)
        refresh = _bounded_float(env, "HERMES_KANBAN_EVENTS_REFRESH_WINDOW", DEFAULT_REFRESH_WINDOW,
                                 minimum=0.0, maximum=MAX_TTL_SECONDS, strict_positive=False)
        drain = _bounded_float(env, "HERMES_KANBAN_EVENTS_DRAIN_INTERVAL", DEFAULT_DRAIN_INTERVAL,
                               minimum=0.0, maximum=MAX_DRAIN_INTERVAL, strict_positive=True)
        credentials = _parse_credentials(env.get("HERMES_KANBAN_EVENTS_CREDENTIALS"))
        from hermes_kanban_mcp.events.adapters import parse_adapter_specs

        adapter_specs = parse_adapter_specs(env.get("HERMES_KANBAN_EVENTS_ADAPTERS"))
        payload_preview = ((env.get("HERMES_KANBAN_EVENTS_PAYLOAD_PREVIEW") or "")
                           .strip().lower() in TRUTHY)
        return cls(enabled=enabled,
                   state_dir=env.get("HERMES_KANBAN_EVENTS_STATE_DIR") or _default_state_dir(),
                   boards=tuple(boards_raw), ttl_seconds=ttl, refresh_window=refresh,
                   drain_interval=drain, recipient_credentials=credentials,
                   adapter_specs=adapter_specs,
                   payload_preview=payload_preview)

    def match_credential(self, presented: str) -> Optional[str]:
        """Constant-time lookup of an operator-owned recipient credential.
        UTF-8 bytes compare: a non-ASCII presentation is a mismatch, never a
        ``TypeError`` (fail closed)."""
        presented_bytes = presented.encode("utf-8")
        for name, token in self.recipient_credentials.items():
            if secrets.compare_digest(presented_bytes, token.encode("utf-8")):
                return name
        return None


def _parse_credentials(raw: Optional[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for pair in [p.strip() for p in (raw or "").split(",") if p.strip()]:
        name, sep, token = pair.partition(":")
        if not sep or not name or not token:
            # Report the (safe) name only — never the token: an entry like
            # ":s3cr3t" used to echo the whole pair, leaking the token.
            raise ValueError(f"HERMES_KANBAN_EVENTS_CREDENTIALS entry {name!r} "
                             "must be name:token with a non-empty token")
        out[name] = token
    return out