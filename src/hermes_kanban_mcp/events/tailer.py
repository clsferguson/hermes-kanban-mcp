"""EventTail: one WebSocket connection per enabled board (design §4.1, §5.4).

Consumes the Hermes dashboard ``/events`` stream (board-pinned; ``since``
omitted -> tail, explicit -> replay ``id > since``; 200-row/300 ms batches).
Reconnects with exponential backoff + jitter; close code 1008 (archived/deleted
board slug) stops the tail instead of resurrecting it. Board-reset detection:
a zero-row replay while the persisted cursor exceeds the board's current tail
means ids restarted -> re-baseline at the tail and emit one
``kanban.board.resynced`` notice (there is no upstream gap/reset control event).

The ``websockets`` package is an optional extra (``hermes-kanban-mcp[events]``):
it is imported lazily, and the tailer accepts an injected ``ws_factory`` so
tests (and disabled mode) never need it. Disabled mode opens nothing.
"""

from __future__ import annotations

import asyncio
import json
import random
import urllib.parse
from typing import Any, Awaitable, Callable, Optional

#: Hermes rejects an unknown/archived board slug with close code 1008.
CLOSE_BOARD_GONE = 1008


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
    called when a board reset is detected; ``ws_factory(url)`` returns an async
    context manager whose object has ``async recv()`` and ``close(code)``.
    """

    def __init__(
        self,
        *,
        base_url: str,
        board: str,
        since: Optional[int] = None,
        token: Optional[str] = None,
        on_batch: Callable[[list[dict[str, Any]], Optional[int]], Awaitable[None] | None],
        on_reset: Optional[Callable[[int], Awaitable[None] | None]] = None,
        latest_event_fetcher: Optional[Callable[[], Awaitable[int] | int]] = None,
        ws_factory: Optional[Callable[[str], Any]] = None,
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
        self.latest_event_fetcher = latest_event_fetcher
        self._ws_factory = ws_factory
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
        delay = min(self.backoff_max, self.backoff_base * (2 ** self.attempts))
        return delay * (0.75 + 0.5 * self._rng())

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            # Live board-reset detection against the real dashboard API
            # (design §5.4): the board's tail query (latest_event_fetcher)
            # reports ids restarted below the persisted cursor. Bounded — one
            # query per connection attempt, no polling loop; an unavailable or
            # incomplete query is "unknown" and the tail resumes normally.
            if self.since and self.latest_event_fetcher is not None:
                latest = await self._fetch_latest()
                if latest is not None and latest >= 0 and self.since > latest:
                    result = self.on_reset(self.since) if self.on_reset else None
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
                            raw = await ws.recv()
                        except Exception as exc:
                            code = getattr(exc, "code", None) or getattr(
                                getattr(exc, "rcvd", None), "code", None)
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
                        if not events and self.on_reset is not None and await self._reset_detected(cursor):
                            result = self.on_reset(self.since or 0)
                            if asyncio.iscoroutine(result):
                                await result
                            return  # re-baselined; the caller restarts the tail at the tail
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
            return int(latest)
        except Exception:
            return None

    async def _reset_detected(self, cursor: Optional[int]) -> bool:
        """Zero-row replay while the persisted cursor exceeds the board's tail."""
        latest = await self._fetch_latest()
        return latest is not None and latest >= 0 and (self.since or 0) > latest