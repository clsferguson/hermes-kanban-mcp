"""EventTail: one WebSocket connection per enabled board (design §4.1, §5.4).

Consumes the Hermes dashboard ``/events`` stream (board-pinned; ``since``
omitted -> tail, explicit -> replay ``id > since``; 200-row/300 ms batches).
Reconnects with exponential backoff + jitter; close code 1008 (archived/deleted
board slug) stops the tail instead of resurrecting it. Board-reset detection:
the board's tail query must positively prove ids restarted below the
persisted cursor — the accepted observation is the single re-baseline evidence
(finding N2; socket silence alone is never authoritative) — then one
``kanban.board.resynced`` notice is emitted and the caller restarts the tail at
the re-baselined persisted cursor.

The ``websockets`` package is an optional extra (``hermes-kanban-mcp[events]``):
it is imported lazily, and the tailer accepts an injected ``ws_factory`` so
tests (and disabled mode) never need it. Disabled mode opens nothing.
"""

from __future__ import annotations

import asyncio
import json
import random
import urllib.parse
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Optional

#: Hermes rejects an unknown/archived board slug with close code 1008.
CLOSE_BOARD_GONE = 1008


@dataclass(frozen=True)
class RetainedTail:
    """MAX of retained rows; never authoritative evidence of board identity."""

    cursor: int


class BoardGone(Exception):
    """The board slug was archived or deleted (WS close 1008)."""


def ws_url_for(http_base_url: str, *, board: str, since: Optional[int], token: Optional[str]) -> str:
    """Derive the dashboard events WS URL from the HTTP base URL."""
    parsed = urllib.parse.urlparse(http_base_url)
    scheme = "wss" if parsed.scheme == "https" else "ws"
    path = parsed.path.rstrip("/") + "/api/plugins/kanban/events"
    query: dict[str, str] = {"board": board}
    if since is not None:
        query["since"] = str(since)
    if token:
        query["token"] = token
    return f"{scheme}://{parsed.netloc}{path}?{urllib.parse.urlencode(query)}"


class EventTail:
    """Runs one board's tail loop until ``stop`` is set.

    ``on_batch(events, cursor)`` receives each parsed batch; ``on_reset`` is
    called as ``on_reset(previous_cursor, observed_tail)`` when the tail query
    positively proves a board reset (the observed tail is the single
    re-baseline evidence); ``ws_factory(url)`` returns an async context
    manager whose object has ``async recv()`` and ``close(code)``.
    """

    def __init__(
        self,
        *,
        base_url: str,
        board: str,
        since: Optional[int] = None,
        token: Optional[str] = None,
        on_batch: Callable[[list[dict[str, Any]], Optional[int]], Awaitable[None] | None],
        on_reset: Optional[Callable[[int, Optional[int]], Awaitable[None] | None]] = None,
        on_baseline: Optional[Callable[[int], Awaitable[None] | None]] = None,
        latest_event_fetcher: Optional[Callable[[], Awaitable[int | RetainedTail | None] | int | RetainedTail | None]] = None,
        ws_factory: Optional[Callable[[str], Any]] = None,
        reset_probe_interval: float = 30.0,
        backoff_base: float = 1.0,
        backoff_max: float = 30.0,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        rng: Callable[[], float] = random.random,
    ):
        self.base_url = base_url
        self.board = board
        self.since = since
        self.token = token
        self.on_batch = on_batch
        self.on_reset = on_reset
        self.on_baseline = on_baseline
        self.latest_event_fetcher = latest_event_fetcher
        self._ws_factory = ws_factory
        self.reset_probe_interval = reset_probe_interval
        self.last_probe = 'not_checked'
        self.backoff_base = backoff_base
        self.backoff_max = backoff_max
        self._sleep = sleep
        self._rng = rng
        self.attempts = 0

    def _default_ws_factory(self, url: str) -> Any:
        try:
            import websockets  # optional extra: pip install "hermes-kanban-mcp[events]"
        except ImportError as exc:  # pragma: no cover - depends on install
            raise BoardGone(
                "websockets is not installed; install the optional extra: "
                'pip install "hermes-kanban-mcp[events]"') from exc
        return websockets.connect(url, close_timeout=5)

    def _backoff_delay(self) -> float:
        delay = min(self.backoff_max, self.backoff_base * (2 ** min(self.attempts, 60)))
        return delay * (0.75 + 0.5 * self._rng())

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            if self.since is None and self.on_baseline is not None and self.latest_event_fetcher is not None:
                try:
                    observed = self.latest_event_fetcher()
                    if asyncio.iscoroutine(observed):
                        observed = await observed
                    baseline = observed.cursor if isinstance(observed, RetainedTail) else observed
                    if type(baseline) is not int or baseline < 0:
                        raise ValueError("unknown initial source position")
                    result = self.on_baseline(baseline)
                    if asyncio.iscoroutine(result):
                        await result
                    self.since = baseline
                    self.last_probe = "baseline_initialized"
                except asyncio.CancelledError:
                    raise
                except Exception:
                    self.last_probe = "initialization_unknown"
                    self.attempts += 1
                    await self._sleep(self._backoff_delay())
                    continue
            # Bounded source probe. A retained maximum is an advisory hint
            # only (ordinary GC can decrease it); an injected authoritative
            # allocation high-water may prove a reset. Unknown or ambiguous
            # evidence preserves the existing cursor and generation.
            if self.since and self.latest_event_fetcher is not None:
                latest = await self._fetch_latest()
                if latest is not None and latest >= 0 and self.since > latest:
                    result = self.on_reset(self.since, latest) if self.on_reset else None
                    if asyncio.iscoroutine(result):
                        await result
                    return  # re-baselined; the caller restarts the tail at the tail
            factory = self._ws_factory or self._default_ws_factory
            url = ws_url_for(self.base_url, board=self.board, since=self.since, token=self.token)
            try:
                async with factory(url) as ws:
                    self.attempts = 0
                    while not stop.is_set():
                        try:
                            if self.since and self.latest_event_fetcher is not None:
                                # The real router sends no empty batches. A bounded
                                # idle receive is an opportunity to check source evidence.
                                raw = await asyncio.wait_for(
                                    ws.recv(), timeout=self.reset_probe_interval)
                            else:
                                raw = await ws.recv()
                        except asyncio.TimeoutError:
                            if not self.since or self.latest_event_fetcher is None:
                                raise
                            observed = await self._reset_evidence()
                            if observed is not None and self.on_reset is not None:
                                result = self.on_reset(self.since or 0, observed)
                                if asyncio.iscoroutine(result):
                                    await result
                                return
                            continue
                        except Exception as exc:
                            code = getattr(getattr(exc, "rcvd", None), "code", None)
                            if code is None and not hasattr(exc, "rcvd"):
                                code = getattr(exc, "code", None)
                            if code == CLOSE_BOARD_GONE:
                                raise BoardGone(f"board {self.board!r} is gone (close 1008)") from exc
                            raise
                        if raw is None:
                            continue
                        batch = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
                        events = batch.get("events") or []
                        cursor = batch.get("cursor")
                        result = self.on_batch(events, cursor)
                        if asyncio.iscoroutine(result):
                            await result
                        # Resume cursor advances only on a successfully
                        # acknowledged batch: a reconnect then replays exactly
                        # the unacknowledged remainder — never the stale range,
                        # never the events that arrived while disconnected.
                        if isinstance(cursor, int) and (self.since is None or cursor > self.since):
                            self.since = cursor
                        # Secondary detection on an empty batch (finding N2):
                        # only the tail query can prove a reset — the empty
                        # batch itself is not evidence, and an unproven query
                        # never changes the generation.
                        if not events and self.on_reset is not None:
                            observed = await self._reset_evidence()
                            if observed is not None:
                                result = self.on_reset(self.since or 0, observed)
                                if asyncio.iscoroutine(result):
                                    await result
                                return  # re-baselined; the caller restarts the tail
            except BoardGone:
                raise
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
            if stop.is_set():
                break
            self.attempts += 1
            await self._sleep(self._backoff_delay())

    async def _fetch_latest(self) -> Optional[int]:
        """The board's current tail via the injected fetcher; ``None`` when no
        fetcher is wired or the query fails (never a false reset)."""
        if self.latest_event_fetcher is None:
            return None
        try:
            latest = self.latest_event_fetcher()
            if asyncio.iscoroutine(latest):
                latest = await latest
            if isinstance(latest, RetainedTail):
                if self.since is not None and latest.cursor < self.since:
                    self.last_probe = "reconciliation_required"
                elif self.last_probe != "reconciliation_required":
                    self.last_probe = "retained_only"
                return None
            # An injected integer provider must supply an allocation high-water,
            # not MAX(retained rows). Zero is a valid authoritative observation.
            if type(latest) is int and latest >= 0:
                self.last_probe = "known"
                return latest
        except Exception:
            pass
        if self.last_probe != "reconciliation_required":
            self.last_probe = "unknown"
        return None

    async def _reset_evidence(self) -> Optional[int]:
        """Zero-row replay evidence (finding N2): the tail observed by the
        single fetch when it proves ``since`` exceeds it, else ``None``
        (unproven — the generation does not change)."""
        latest = await self._fetch_latest()
        if latest is None or latest < 0:
            return None
        return latest if (self.since or 0) > latest else None