"""EventHub: normalizes tail batches, persists envelopes, routes delivery (design §4).

One hub per running server; it owns one :class:`EventTail` per enabled board
and the delivery fan-out to webhook subscribers (via the injected
:class:`WebhookSender`) and poll clients (the bounded board log in the store).
The server never acts on its own emitted events: no auto-claim, no tool
invocation — events are notifications (design §6.4).
"""

from __future__ import annotations

import asyncio
import sqlite3
from typing import Any, Awaitable, Callable, Optional, Sequence

from hermes_kanban_mcp.events.contexts import CallbackContextStore
from hermes_kanban_mcp.events.envelope import make_envelope, make_resync_envelope
from hermes_kanban_mcp.events.filters import SubscriptionScope, matches
from hermes_kanban_mcp.events.store import Subscriber, SubscriberStore
from hermes_kanban_mcp.events.tailer import EventTail, RetainedTail
from hermes_kanban_mcp.events.webhook import WebhookSender


class EventHub:
    def __init__(
        self,
        store: SubscriberStore,
        *,
        boards: Sequence[str],
        base_url: str,
        token: Optional[str] = None,
        sender: Optional[Any] = None,
        bridges: Sequence[Any] = (),
        ws_factory: Optional[Callable[[str], Any]] = None,
        latest_event_fetcher: Optional[Callable[[str], Awaitable[int | RetainedTail | None] | int | RetainedTail | None]] = None,
        default_ttl: float = 3600.0,
        refresh_window: float = 300.0,
        drain_interval: float = 1.0,
        preview_payload: bool = False,
        contexts: Optional[CallbackContextStore] = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ):
        self.store = store
        self.boards = tuple(boards)
        self.base_url = base_url
        self.token = token
        self.sender = sender
        self.bridges = list(bridges)
        self.ws_factory = ws_factory
        self.latest_event_fetcher = latest_event_fetcher
        self.default_ttl = default_ttl
        self.refresh_window = refresh_window
        self.drain_interval = drain_interval
        self.preview_payload = preview_payload
        self.contexts = contexts
        self._last_context_gc = 0.0
        self._sleep = sleep
        self._tails: dict[str, EventTail] = {}
        self._tasks: list[asyncio.Task] = []
        self._stop = asyncio.Event()
        self._pending_bridges: list[tuple[Any, dict[str, Any]]] = []
        self.counters: dict[str, int] = {}

    # --- configuration ------------------------------------------------------

    @property
    def default_scope(self) -> SubscriptionScope:
        return SubscriptionScope(boards=self.boards)

    def _bump(self, name: str, amount: int = 1) -> None:
        self.counters[name] = self.counters.get(name, 0) + amount

    def reset_probe_status(self, board: str) -> str:
        """Operational status of the last cursor evidence check."""
        if self.latest_event_fetcher is None:
            return "not_configured"
        tail = self._tails.get(board)
        return tail.last_probe if tail is not None else "not_checked"

    # --- ingestion ----------------------------------------------------------

    def feed_rows(self, board: str, rows: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
        """Normalize raw ``task_events`` rows into envelopes, persist them to
        the board poll log and fan out to matching webhook subscribers.

        The whole batch commits atomically (one deferred save): a crash
        between the board-log write and the outbox fan-out leaves the store
        at its pre-batch state, so the tailer's replay is idempotent and no
        webhook event is silently lost (finding F6). Envelope identities carry
        the board's durable reset generation, so a recreated board's restarted
        row ids can never collide with retained old-generation events."""
        generation = self.store.board_generation(board)
        envelopes: list[dict[str, Any]] = []
        self.store.begin_batch()
        committed = False
        try:
            for row in rows:
                envelope = make_envelope(board, row, generation=generation,
                                         preview=self.preview_payload)
                if envelope is None:
                    self._bump("suppressed")
                    continue
                self.store.record_board_event(board, envelope)
                self._bump("normalized")
                self._route(envelope)
                envelopes.append(envelope)
            committed = True
        finally:
            self.store.end_batch(commit=committed)
        return envelopes

    def emit_resync(self, board: str, previous_cursor: Any,
                    *, rebase_to: Optional[int] = None) -> dict[str, Any]:
        """One ``kanban.board.resynced`` notice plus the atomic reset
        re-baseline (design §5.4, findings N2/N3): archive the dead generation
        into bounded history, bump the board generation (collision-free ids for
        the recreated board), record the durable reset marker with a
        generation-specific identity (successive resets from the same row id
        are distinct events), and OVERWRITE the cursor at the new generation's
        tail — all in one batched commit, so a crash mid-reset replays
        idempotently. ``rebase_to=None`` (tail query unavailable/unproven)
        emits the notice without re-baselining; the tail then resumes at the
        persisted cursor."""
        committed = rebase_to is not None and rebase_to >= 0
        marker_generation = self.store.board_generation(board) + (1 if committed else 0)
        envelope = make_resync_envelope(board, previous_cursor, "ids restarted",
                                        generation=marker_generation, resume_cursor=rebase_to)
        self.store.begin_batch()
        committed_batch = False
        try:
            if committed:
                self.store.reset_board(board, rebase_to)
            self.store.record_board_event(board, envelope)
            self._route(envelope)
            self._bump("resynced")
            committed_batch = True
        finally:
            self.store.end_batch(commit=committed_batch)
        return envelope

    def callback_envelope(self, subscriber: Subscriber, envelope: dict[str, Any],
                          *, source_generation: Optional[int] = None) -> Optional[dict[str, Any]]:
        """Per-grant metadata only. Never enrich the shared board event log."""
        if not subscriber.scope.registered_contexts_only:
            return envelope
        data = envelope.get("data") or {}
        board, task, cursor = data.get("board"), data.get("task_id"), data.get("cursor")
        if self.contexts is None or not subscriber.principal or not board or not task or type(cursor) is not int:
            return None
        generation = self.store.board_generation(board)
        if source_generation is not None and source_generation != generation:
            return None
        try:
            ref = self.contexts.reference(owner=subscriber.principal, board=board,
                                          generation=generation,
                                          task_id=task, event_name=envelope["name"], cursor=cursor)
        except (sqlite3.Error, OSError):
            # The caller must preserve unresolved work or fail the replay,
            # never treat an unavailable context store as "not registered".
            self.store.bump("context_lookup_error")
            raise
        if ref is None:
            return None
        return {**envelope, "data": {**data, **ref}}

    def _route(self, envelope: dict[str, Any]) -> None:
        for subscriber in self.store.list(delivery="webhook"):
            if subscriber.revoked or subscriber.expired():
                continue
            if matches(subscriber.scope, envelope):
                try:
                    delivery = self.callback_envelope(subscriber, envelope)
                except (sqlite3.Error, OSError):
                    # Preserve raw work with its source generation in the bounded
                    # per-grant queue, without blocking ordinary fan-out/cursors.
                    # Only drain can resolve the pending entry; it cannot send raw.
                    if self.store.enqueue(subscriber.id, envelope,
                                          context_pending_generation=self.store.board_generation(
                                              envelope["data"]["board"])):
                        self.store.audit(subscriber.id, envelope["eventId"],
                                         "context_lookup_pending", None, 0)
                    continue
                if delivery is not None:
                    if self.store.enqueue(subscriber.id, delivery):
                        self._bump("enqueued")
        # Bridges are pushed asynchronously by drain(); queueing keeps _route sync.
        scope = SubscriptionScope(boards=self.boards)
        for bridge in self.bridges:
            if matches(scope, envelope):
                if len(self._pending_bridges) < 512:
                    self._pending_bridges.append((bridge, envelope))
                else:
                    self._bump("bridge_capacity_dropped")

    async def _flush_bridges(self) -> None:
        queued, self._pending_bridges = self._pending_bridges, []
        for bridge, envelope in queued:
            try:
                accepted = await asyncio.wait_for(bridge.push(envelope), timeout=10)  # type: ignore[attr-defined]
            except Exception:
                accepted = False
            self.store.audit("-", envelope["eventId"],
                             "bridge_pushed" if accepted else "bridge_rejected",
                             None, 0, getattr(bridge, "name", "?"))
            self._bump("bridge_pushed" if accepted else "bridge_rejected")

    # --- webhook draining ---------------------------------------------------

    def _delivery_housekeeping(self) -> None:
        import time as _time
        self.store.expire_sweep(_time.time())
        if self.contexts is not None and _time.monotonic() - self._last_context_gc >= 60:
            self._last_context_gc = _time.monotonic()
            try:
                self.contexts.expire()
            except (sqlite3.Error, OSError):
                self.store.bump("context_cleanup_error")

    async def drain(self) -> None:
        """Finite explicit drain pass; the live scheduler below has no batch barrier."""
        self._delivery_housekeeping()
        semaphore = asyncio.Semaphore(8)
        jobs = [self._flush_bridges()]
        if self.sender is not None:
            jobs.extend(self._drain_subscriber(sub, semaphore)
                        for sub in self.store.list(delivery="webhook", include_revoked=False))
        results = await asyncio.gather(*jobs, return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException):
                self._bump("drain_errors")
                raise result

    async def _drain_subscriber(self, subscriber: Subscriber, semaphore: asyncio.Semaphore) -> None:
        import time as _time
        bound = getattr(self.sender, "max_attempts", None)
        for item in self.store.pending(subscriber.id, _time.time()):
            async with semaphore:
                event_id = item["event_id"]
                current = self.store.get(subscriber.id)
                now = _time.time()
                if current is None or current.revoked or current.expired(now):
                    break  # revoked/expired mid-drain: deliver nothing further
                if not any(pending is item for pending in self.store.pending(current.id, now)):
                    continue  # queue changed while waiting for another recipient
                delivery = item["envelope"]
                if "context_pending_generation" in item:
                    try:
                        delivery = self.callback_envelope(
                            current, delivery, source_generation=item["context_pending_generation"])
                    except (sqlite3.Error, OSError):
                        self.store.defer_retry(current.id, event_id, 60, None)
                        continue
                    if delivery is None:
                        self.store.discard_inactive_context(current.id, event_id, item["attempts"])
                        continue
                    if not self.store.resolve_pending_context(current.id, event_id, delivery):
                        continue
                data = delivery.get("data") or {}
                if current.scope.registered_contexts_only:
                    try:
                        active = (self.contexts.get(current.principal, data.get("context_id", ""))
                                  if self.contexts is not None and current.principal else None)
                    except (sqlite3.Error, OSError):
                        self.store.bump("context_lookup_error")
                        self.store.defer_retry(current.id, event_id, 60, None)
                        continue
                    if active is None or active["generation"] != self.store.board_generation(data["board"]):
                        # Context cancellation/expiry deliberately stops future sends.
                        self.store.discard_inactive_context(current.id, event_id, item["attempts"])
                        continue
                acknowledged_cursor = data.get("cursor")
                board = data.get("board")
                generation = self.store.board_generation(board)
                grant_revision = current.grant_revision

                def eligible() -> bool:
                    live = self.store.get(current.id)
                    if (live is not current or live.grant_revision != grant_revision or live.revoked or live.expired()
                            or self.store.board_generation(board) != generation
                            or not any(pending is item for pending in self.store.pending(current.id))):
                        return False
                    if live.scope.registered_contexts_only:
                        try:
                            active = (self.contexts.get(live.principal, data.get("context_id", ""))
                                      if self.contexts is not None and live.principal else None)
                        except (sqlite3.Error, OSError):
                            self.store.bump("context_lookup_error")
                            return False
                        return active is not None and active["generation"] == generation
                    return True

                if isinstance(self.sender, WebhookSender):
                    outcome, status = await self.sender.deliver(current, delivery, send_guard=eligible)
                else:
                    outcome, status = await self.sender.deliver(current, delivery)
                live = self.store.get(current.id)
                if (outcome == "cancelled" or live is not current
                        or live.grant_revision != grant_revision
                        or self.store.board_generation(board) != generation):
                    continue
                if outcome != "delivered" and not eligible():
                    continue
                self._record_delivery(current.id, event_id, item["attempts"],
                                      acknowledged_cursor, outcome, status, bound)

    def _record_delivery(self, sid: str, event_id: str, attempts: int,
                         acknowledged_cursor: Optional[int | str],
                         outcome: str, status: Optional[int], bound: Optional[int]) -> None:
        """One durable transaction per send outcome, not three full JSON writes.

        No network await occurs inside the batch. If persistence fails, the
        sender may already have delivered; roll back local receipt/audit state
        and retry with the same event ID (the documented at-least-once contract).
        """
        self.store.begin_batch()
        committed = False
        try:
            self.store.note_delivery(sid, outcome, status)
            if outcome == "delivered":
                self.store.mark_delivered(sid, event_id, status,
                                          acknowledged_cursor=acknowledged_cursor)
                self.store.audit(sid, event_id, "delivered", status, attempts + 1)
                metric = "delivered"
            elif outcome == "quota":
                # Quota-blocked: defer without consuming the retry budget.
                delay = self.sender.retry_delay(attempts + 1)
                self.store.defer_retry(sid, event_id, delay, status)
                self.store.audit(sid, event_id, "quota_deferred", status, attempts)
                metric = "quota_deferred"
            elif outcome == "retry" and (bound is None or attempts + 1 < bound):
                delay = self.sender.retry_delay(attempts + 1)
                self.store.schedule_retry(sid, event_id, delay, status)
                self.store.audit(sid, event_id, "retry", status, attempts + 1)
                metric = "retried"
            else:
                # Finite retry bound/permanent failure: drop and audit.
                self.store.drop(sid, event_id, status)
                metric = "dropped"
            committed = True
        finally:
            self.store.end_batch(commit=committed)
        self._bump(metric)

    async def _drain_loop(self) -> None:
        """Schedule independent recipients on each tick, retaining one task per
        grant and a shared per-item concurrency bound across ticks. Bridge work
        has its own task and cannot stall webhook scheduling."""
        semaphore = asyncio.Semaphore(8)
        active: dict[str, asyncio.Task] = {}
        bridge_task: Optional[asyncio.Task] = None

        def observe(task: asyncio.Task) -> None:
            if not task.cancelled() and task.exception() is not None:
                self._bump("drain_failed")

        try:
            while not self._stop.is_set():
                try:
                    for sid, task in list(active.items()):
                        if task.done():
                            observe(task)
                            del active[sid]
                    if bridge_task is not None and bridge_task.done():
                        observe(bridge_task)
                        bridge_task = None
                    self._delivery_housekeeping()
                    if bridge_task is None and self._pending_bridges:
                        bridge_task = asyncio.create_task(self._flush_bridges())
                    if self.sender is not None:
                        for sub in self.store.list(delivery="webhook", include_revoked=False):
                            if sub.id not in active and self.store.pending(sub.id):
                                active[sub.id] = asyncio.create_task(self._drain_subscriber(sub, semaphore))
                except Exception:
                    self._bump("drain_failed")
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=self.drain_interval)
                except asyncio.TimeoutError:
                    pass
        finally:
            tasks = list(active.values()) + ([bridge_task] if bridge_task is not None else [])
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    # --- tails ---------------------------------------------------------------

    def _tail_for(self, board: str) -> EventTail:
        tail = EventTail(
            base_url=self.base_url,
            board=board,
            # Known-zero aware resume (finding N2): None (tail-only) only for
            # an unseen board; a committed reset to zero replays id > 0.
            since=self.store.resume_cursor(board),
            token=self.token,
            on_batch=lambda events, cursor: self._on_batch(board, events, cursor),
            on_baseline=lambda cursor: self.store.initialize_board_cursor(board, cursor),
            on_reset=lambda prev, observed: self._on_reset(board, prev, observed),
            # Board-specific tail query (design §5.4): the fetcher is bound to
            # this board's slug so reset detection never reads another board.
            latest_event_fetcher=(
                (lambda bound=board: self.latest_event_fetcher(bound))
                if self.latest_event_fetcher is not None else None),
            ws_factory=self.ws_factory,
            sleep=self._sleep,
        )
        self._tails[board] = tail
        return tail

    def _on_batch(self, board: str, events: list[dict[str, Any]],
                  cursor: Optional[int]) -> None:
        """Acknowledge one upstream batch: rows are normalized, fanned out and
        the batch cursor is persisted in the SAME atomic commit, so a crash
        anywhere in the batch replays idempotently from the last committed
        position — never half-landed (findings F1, F6)."""
        self.store.begin_batch()
        committed = False
        try:
            if self.store.resume_cursor(board) is None and events:
                first = [row.get("id") for row in events if type(row.get("id")) is int]
                if first:
                    self.store.initialize_board_cursor(board, max(0, min(first) - 1))
            self.feed_rows(board, events)
            if isinstance(cursor, int):
                self.store.record_batch_cursor(board, cursor)
            committed = True
        finally:
            self.store.end_batch(commit=committed)
        self._bump("batches")

    async def _on_reset(self, board: str, previous_cursor: Any,
                        observed_tail: Optional[int] = None) -> None:
        """Board reset detected: emit the resync notice and re-baseline the
        persisted cursor at the observed tail in ONE atomic commit (design
        §5.4, findings N2/N3). The tail passes its single accepted observation
        (finding N2) — the hub never discards it and re-fetches;
        ``observed_tail=None`` (direct legacy call) falls back to the injected
        board-specific fetcher."""
        latest = observed_tail
        if latest is None:
            latest = await self._fetch_latest(board)
        self.emit_resync(board, previous_cursor, rebase_to=latest)

    async def _fetch_latest(self, board: str) -> Optional[int]:
        """The board's current tail via the injected board-specific fetcher;
        ``None`` when no fetcher is wired or the query fails (an unknown tail
        never forces a false reset)."""
        fetch = self.latest_event_fetcher
        if fetch is None:
            return None
        try:
            latest = fetch(board)
            if asyncio.iscoroutine(latest):
                latest = await latest
        except Exception:
            return None
        return latest if type(latest) is int and latest >= 0 else None

    async def start(self) -> None:
        self._stop.clear()
        for board in self.boards:
            tail = self._tail_for(board)
            self._tasks.append(asyncio.create_task(self._run_tail(tail, board)))
        self._tasks.append(asyncio.create_task(self._drain_loop()))

    async def _run_tail(self, tail: EventTail, board: str) -> None:
        from hermes_kanban_mcp.events.tailer import BoardGone

        while not self._stop.is_set():
            try:
                await tail.run(self._stop)
            except BoardGone:
                return  # archived slug: stop, do not resurrect
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
            # Restart at the (possibly re-baselined) persisted tail; a known
            # zero resumes at 0, never tail-only (finding N2).
            tail.since = self.store.resume_cursor(board)
            if self._stop.is_set():
                return
            await self._sleep(min(30.0, tail.backoff_base * (2 ** min(tail.attempts, 60))))

    async def stop(self) -> None:
        self._stop.set()
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        self._tasks.clear()
        sender = self.sender
        if sender is not None:
            aclose = getattr(sender, "aclose", None)
            if aclose is not None:
                try:
                    await aclose()
                except Exception:
                    pass