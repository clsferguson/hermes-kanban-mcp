"""Environment configuration for the optional event subsystem (design §7 MVP).

Everything is disabled by default: ``HERMES_KANBAN_EVENTS`` must be truthy
before the server opens any socket, writes any state or registers any event
tool. Operator-owned recipient credentials implement the fail-closed
registration rule (§6.1 option b): a preconfigured ``name:token`` pair
presented at subscribe time, matched in constant time.
"""

from __future__ import annotations

import os
import secrets
from dataclasses import dataclass, field
from typing import Optional, Sequence

TRUTHY = frozenset({"1", "true", "yes", "on"})
DEFAULT_TTL_SECONDS = 3600.0
DEFAULT_REFRESH_WINDOW = 300.0
DEFAULT_DRAIN_INTERVAL = 1.0


def _default_state_dir() -> str:
    base = os.environ.get("XDG_DATA_HOME") or os.path.join(os.path.expanduser("~"), ".local", "share")
    return os.path.join(base, "hermes-kanban-mcp")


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
        try:
            ttl = float(env.get("HERMES_KANBAN_EVENTS_TTL_SECONDS", DEFAULT_TTL_SECONDS))
            refresh = float(env.get("HERMES_KANBAN_EVENTS_REFRESH_WINDOW", DEFAULT_REFRESH_WINDOW))
            drain = float(env.get("HERMES_KANBAN_EVENTS_DRAIN_INTERVAL", DEFAULT_DRAIN_INTERVAL))
        except ValueError as exc:
            raise ValueError(f"HERMES_KANBAN_EVENTS_TTL_SECONDS/REFRESH_WINDOW/DRAIN_INTERVAL: {exc}")
        credentials = _parse_credentials(env.get("HERMES_KANBAN_EVENTS_CREDENTIALS"))
        from hermes_kanban_mcp.events.adapters import parse_adapter_specs

        adapter_specs = parse_adapter_specs(env.get("HERMES_KANBAN_EVENTS_ADAPTERS"))
        return cls(enabled=enabled,
                   state_dir=env.get("HERMES_KANBAN_EVENTS_STATE_DIR") or _default_state_dir(),
                   boards=tuple(boards_raw), ttl_seconds=ttl, refresh_window=refresh,
                   drain_interval=drain, recipient_credentials=credentials,
                   adapter_specs=adapter_specs)

    def match_credential(self, presented: str) -> Optional[str]:
        """Constant-time lookup of an operator-owned recipient credential."""
        for name, token in self.recipient_credentials.items():
            if secrets.compare_digest(presented, token):
                return name
        return None


def _parse_credentials(raw: Optional[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for pair in [p.strip() for p in (raw or "").split(",") if p.strip()]:
        name, _, token = pair.partition(":")
        if not name or not token:
            raise ValueError(f"HERMES_KANBAN_EVENTS_CREDENTIALS entry {pair!r} must be name:token")
        out[name] = token
    return out