"""Adapter interface: one portable bridge contract (design §4.5, §7).

A bridge is any delivery target the hub can push normalized envelopes into:
a webhook sender (ChatGPT-compatible), a poll queue (tool-only clients), or
an opt-in session bridge (Claude Code channels, Codex app-server, OpenCode,
DeepSeek harness). Bridges are additive and fail independently: a raising
bridge never breaks ingestion, and the hub records the failure in the store
audit. The reference fake below is the contract proof used by tests.
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable


@runtime_checkable
class Bridge(Protocol):
    """Portable bridge contract: push one envelope, report acceptance.

    Optional cleanup hook (NOT part of the required contract): an adapter may
    expose ``async def aclose()``; :meth:`hermes_kanban_mcp.events.hub.EventHub.stop`
    calls it under a bounded shutdown budget, so async cleanup can never hold
    process exit open. Adapters that need no cleanup simply omit it.
    """

    name: str

    async def push(self, envelope: dict) -> bool:
        """Deliver ``envelope``; return True on acceptance. Must not raise for
        expected failures (return False instead)."""
        ...


class RecordingBridge:
    """Fake/portable bridge for tests and local development (e.g. a Claude
    Channels or Codex app-server stub): records accepted envelopes."""

    def __init__(self, name: str = "recording", accept: bool = True):
        self.name = name
        self.accept = accept
        self.received: list[dict] = []

    async def push(self, envelope: dict) -> bool:
        self.received.append(envelope)
        return self.accept


def build_recording_adapter(context) -> RecordingBridge:
    """Reference adapter factory (contract v1): the shipped fake wired through
    ``HERMES_KANBAN_EVENTS_ADAPTERS=demo=hermes_kanban_mcp.events.bridge:
    build_recording_adapter``. Third-party harnesses copy this signature:
    take an :class:`~hermes_kanban_mcp.events.adapters.AdapterContext`,
    return a ``name`` + ``async push(envelope) -> bool`` object."""
    return RecordingBridge(context.name)