"""Portable opt-in delivery adapter contract, version 1 (design §12).

Third-party harness authors (Claude Code channels, Codex app-server, a Grok
or any compatible harness, a local orchestrator) write ONE factory function
that returns a :class:`~hermes_kanban_mcp.events.bridge.Bridge`-shaped object
(``name: str`` + ``async push(envelope) -> bool``). The operator loads it
explicitly::

    HERMES_KANBAN_EVENTS_ADAPTERS=name=mypkg.module:build_adapter[?filters...]

Fail-closed rules:

- Only adapters listed in ``HERMES_KANBAN_EVENTS_ADAPTERS`` load; there is no
  plugin discovery and no automatic activation — an unconfigured adapter is
  simply absent, and an unknown/unresolvable target fails server startup with
  a categorized error.
- No arbitrary remote code: the target is a dotted ``module.path:callable``
  import from the server's own environment (``importlib``), nothing else.
- The factory receives an :class:`AdapterContext` (name + operator scope) and
  must return an object exposing ``name`` and an awaitable ``push``; anything
  else is rejected at load time.

Delivery is best-effort and bounded (design §12.3): a per-target in-memory
pending queue (``max_pending``), a per-push timeout (``timeout``, clamped to
the documented practical cap ``MAX_PUSH_TIMEOUT``) and a per-pass flush cap.
The pending bound counts every GENUINELY outstanding envelope for a target —
queued, deferred by the flush cap, in-flight AND abandoned-at-deadline pushes
whose work is still running — so concurrent ingress arriving during a slow
flush cannot exceed ``max_pending`` and resistant pushes accumulate against
the bound; sheds are audited (``bridge_dropped``) exactly once. Shutdown is
bounded too (``EventHub.stop``): cancelling the lane, every adapter
``aclose`` hook and the sender's close share one budget; every adapter call
runs on the hub's dedicated executor thread and is abandoned at its deadline,
so even a cancellation-resistant ``push``/``aclose`` never holds shutdown or
process exit open; adapter thread I/O (``asyncio.to_thread``) runs on daemon
pool workers kept out of the interpreter-exit join table — the daemon policy
is local to the pool, so unrelated threads keep their own daemon state — and
a blocked operation never holds process exit open either. Cooperative
retirement closes the executor thread and its idle workers inside the same
budget. A v1 adapter awaiting a future owned by the hub loop is delivered
exactly once on that loop: ownership is decided by a depth-bounded scan of
the adapter's reachable state before user code runs, and an abandoned
resistant task is force-finished at its await point so it never holds the
runner's exit gather open. Adapters are pushed by an INDEPENDENT
bounded lane task owned by the hub (``EventHub.start()`` spawns it,
``stop()`` cancels it); ``drain()``
never awaits the lane, so a cooperative slow or hung adapter cannot delay
native webhook delivery across passes. A trusted in-process adapter runs on
the hub's executor-thread loop (one lazily-started daemon thread per hub):
its ``push`` must be genuinely awaitable — blocking synchronous code inside
``push`` stalls the adapter thread, not the server; loop-bound adapter
resources must be created on the executor loop.
Every outcome is audited in the store (``bridge_pushed``,
``bridge_rejected``, ``bridge_timeout``, ``bridge_dropped``) — nothing is
silently pretended to be reliable, and adapters do not participate in the
durable webhook outbox (no duplicate-delivery protocol in this first
extension).
"""

from __future__ import annotations

import importlib
import math
from dataclasses import dataclass, field
from typing import Any, Optional

from hermes_kanban_mcp.events.filters import SubscriptionScope

#: Contract version of this adapter interface. Adapters declare compatibility
#: through it; breaking changes bump the major version.
ADAPTER_CONTRACT_VERSION = 1

#: Per-target defaults: in-memory pending bound and per-push timeout (seconds).
DEFAULT_MAX_PENDING = 64
DEFAULT_PUSH_TIMEOUT = 5.0
#: Practical upper cap for the per-push timeout. A finite but extreme value
#: (e.g. 1e308) passes the isfinite/> 0 gate yet would leave
#: ``asyncio.wait_for`` waiting effectively forever, so both spec parsing and
#: raw ``BridgeTarget`` injection clamp to this bound. Documented in the
#: README and design §12.3.
MAX_PUSH_TIMEOUT = 30.0
#: Per drain pass, at most this many envelopes are pushed per target; the
#: remainder stays queued for the next pass (bounded webhook-drain coupling).
FLUSH_MAX_PER_TARGET = 8

#: Query keys accepted in an adapter spec (fail closed on anything else).
_SPEC_KEYS = frozenset({"boards", "task_id", "events", "categories",
                        "max_pending", "timeout"})


class AdapterLoadError(Exception):
    """A configured adapter failed to load, with a stable ``reason``."""

    def __init__(self, message: str, reason: str = "load"):
        self.reason = reason
        super().__init__(message)


@dataclass(frozen=True)
class AdapterContext:
    """What a factory receives: its configured name, scope and version.

    ``scope`` is ``None`` when the operator configured no filters (the hub
    then applies its wake-default scope across the configured boards); it is
    a :class:`SubscriptionScope` when any of boards/task_id/events/categories
    were given (narrow-filter contract, design §5.3).
    """

    name: str
    scope: Optional[SubscriptionScope]
    contract_version: int = ADAPTER_CONTRACT_VERSION
    options: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class AdapterSpec:
    """One parsed ``HERMES_KANBAN_EVENTS_ADAPTERS`` entry."""

    name: str
    target: str  # "module.path:callable"
    boards: tuple[str, ...] = ()
    task_id: Optional[str] = None
    event_types: tuple[str, ...] = ()
    categories: tuple[str, ...] = ()
    max_pending: int = DEFAULT_MAX_PENDING
    push_timeout: float = DEFAULT_PUSH_TIMEOUT

    def build_scope(self) -> Optional[SubscriptionScope]:
        """The operator scope, or None when no filters were configured."""
        if not (self.boards or self.task_id or self.event_types or self.categories):
            return None
        return SubscriptionScope(boards=self.boards, task_id=self.task_id,
                                 event_types=self.event_types, categories=self.categories)


class BridgeTarget:
    """One configured delivery target: a bridge plus its scope and bounds.

    Raw :class:`Bridge` injections (``EventHub(bridges=[...])``) are wrapped
    with this same target at construction, so injected and configured
    adapters share one bounded delivery path.
    """

    def __init__(self, bridge: Any, *, scope: Optional[SubscriptionScope] = None,
                 max_pending: int = DEFAULT_MAX_PENDING,
                 push_timeout: float = DEFAULT_PUSH_TIMEOUT):
        self.bridge = bridge
        self.name = str(getattr(bridge, "name", "?"))
        self.scope = scope
        self.max_pending = max(1, int(max_pending))
        # Defence in depth for raw injection: the timeout is bounded even if
        # the spec gate was bypassed (non-finite or extreme finite values
        # would otherwise starve asyncio.wait_for at push time).
        value = float(push_timeout)
        self.push_timeout = value if math.isfinite(value) and value <= MAX_PUSH_TIMEOUT \
            else MAX_PUSH_TIMEOUT


def parse_adapter_specs(raw: Optional[str]) -> tuple[AdapterSpec, ...]:
    """Parse ``HERMES_KANBAN_EVENTS_ADAPTERS`` (fail closed on any defect).

    Syntax — entries are comma-separated, each::

        [name=]module.path:callable[?key=value&...]

    ``name`` is optional (defaults to the module path). Query keys: ``boards``
    (pipe-separated list), ``task_id``, ``events`` (pipe-separated name globs),
    ``categories`` (pipe-separated list), ``max_pending`` (positive int),
    ``timeout`` (positive seconds, clamped to ``MAX_PUSH_TIMEOUT``). Unknown
    keys, empty targets, duplicate names and bad numbers all raise
    ``AdapterLoadError``.
    """
    entries = [e.strip() for e in (raw or "").split(",") if e.strip()]
    specs: list[AdapterSpec] = []
    seen: set[str] = set()
    for entry in entries:
        base, _, query = entry.partition("?")
        sep = base.find("=")
        if sep == -1:
            name, target = "", base
        elif sep == 0:
            raise AdapterLoadError(f"adapter entry {entry!r} has an empty name",
                                   reason="spec")
        else:
            name, target = base[:sep].strip(), base[sep + 1:]
        parts = target.split(":")
        if len(parts) != 2 or not all(parts):
            raise AdapterLoadError(
                f"adapter entry {entry!r} must be [name=]module.path:callable",
                reason="spec")
        module_path, factory_name = parts
        if not name:
            name = module_path
        if name in seen:
            raise AdapterLoadError(f"duplicate adapter name {name!r}", reason="spec")
        seen.add(name)
        filters: dict[str, str] = {}
        for pair in [p.strip() for p in query.split("&") if p.strip()]:
            key, _, value = pair.partition("=")
            if key not in _SPEC_KEYS:
                raise AdapterLoadError(
                    f"adapter {name!r}: unknown option {key!r} "
                    f"(allowed: {', '.join(sorted(_SPEC_KEYS))})",
                    reason="spec")
            if not value:
                raise AdapterLoadError(f"adapter {name!r}: empty value for {key!r}",
                                       reason="spec")
            filters[key] = value
        try:
            max_pending = int(filters.get("max_pending", DEFAULT_MAX_PENDING))
            push_timeout = float(filters.get("timeout", DEFAULT_PUSH_TIMEOUT))
        except ValueError:
            raise AdapterLoadError(
                f"adapter {name!r}: max_pending/timeout must be numbers",
                reason="spec")
        if max_pending < 1:
            raise AdapterLoadError(f"adapter {name!r}: max_pending must be >= 1",
                                   reason="spec")
        if not math.isfinite(push_timeout) or push_timeout <= 0:
            raise AdapterLoadError(
                f"adapter {name!r}: timeout must be a finite number > 0",
                reason="spec")
        # Truly bounded: a finite but extreme value (1e308) would leave
        # asyncio.wait_for waiting effectively forever; clamp to the cap.
        push_timeout = min(push_timeout, MAX_PUSH_TIMEOUT)
        specs.append(AdapterSpec(
            name=name, target=target,
            boards=tuple(b for b in filters.get("boards", "").split("|") if b),
            task_id=filters.get("task_id"),
            event_types=tuple(e for e in filters.get("events", "").split("|") if e),
            categories=tuple(c for c in filters.get("categories", "").split("|") if c),
            max_pending=max_pending, push_timeout=push_timeout))
    return tuple(specs)


def load_adapter(spec: AdapterSpec) -> BridgeTarget:
    """Import ``spec.target`` and build its adapter; fail closed on any defect."""
    module_path, _, factory_name = spec.target.partition(":")
    try:
        module = importlib.import_module(module_path)
    except ImportError as exc:
        raise AdapterLoadError(f"adapter {spec.name!r}: cannot import "
                               f"{module_path!r}: {exc}", reason="import")
    factory = getattr(module, factory_name, None)
    if factory is None or not callable(factory):
        raise AdapterLoadError(f"adapter {spec.name!r}: {module_path!r} exposes no "
                               f"callable {factory_name!r}", reason="factory")
    context = AdapterContext(name=spec.name, scope=spec.build_scope())
    try:
        adapter = factory(context)
    except Exception as exc:  # a raising factory is a load failure, not a crash
        raise AdapterLoadError(f"adapter {spec.name!r}: factory raised {exc!r}",
                               reason="build")
    name = getattr(adapter, "name", None)
    push = getattr(adapter, "push", None)
    if not isinstance(name, str) or not name or not callable(push):
        raise AdapterLoadError(
            f"adapter {spec.name!r}: must expose .name (str) and an awaitable "
            f".push(envelope) -> bool", reason="contract")
    return BridgeTarget(adapter, scope=context.scope,
                        max_pending=spec.max_pending, push_timeout=spec.push_timeout)


def load_adapters(specs: tuple[AdapterSpec, ...]) -> list[BridgeTarget]:
    """Load every spec; the first failure aborts (fail closed at startup)."""
    return [load_adapter(spec) for spec in specs]