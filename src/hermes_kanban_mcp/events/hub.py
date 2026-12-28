"""EventHub: normalizes tail batches, persists envelopes, routes delivery (design §4).

One hub per running server; it owns one :class:`EventTail` per enabled board
and the delivery fan-out to webhook subscribers (via the injected
:class:`WebhookSender`) and poll clients (the bounded board log in the store).
The server never acts on its own emitted events: no auto-claim, no tool
invocation — events are notifications (design §6.4).
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import concurrent.futures.thread
import threading
from typing import Any, Awaitable, Callable, Optional, Sequence

from hermes_kanban_mcp.events.adapters import (
    FLUSH_MAX_PER_TARGET,
    BridgeTarget,
)
from hermes_kanban_mcp.events.envelope import make_envelope, make_resync_envelope
from hermes_kanban_mcp.events.filters import SubscriptionScope, matches
from hermes_kanban_mcp.events.store import SubscriberStore
from hermes_kanban_mcp.events.tailer import EventTail

#: Overall budget for :meth:`EventHub.stop`: cancelling the lane tasks, the
#: optional adapter cleanup hooks and the sender's own close all share this
#: one deadline, so a stubborn adapter can never hold process exit open
#: (design §12.3). Adapter calls run on the hub's executor thread and are
#: abandoned at the deadline, so even a cancellation-resistant hook cannot
#: keep the runner's exit gather waiting.
STOP_TIMEOUT = 5.0


class _ThreadWakingSelectorLoop(asyncio.SelectorEventLoop):
    """Selector loop that wakes its selector for cross-thread ``call_soon``.

    Adapter code may hold loop-bound primitives (``asyncio.Event``, queues)
    created on this loop and set from the server loop's thread; the default
    ``call_soon`` only appends to the ready queue, so a sleeping selector
    would observe such a wake at its next timer (if ever). Routing
    cross-thread ``call_soon`` through ``call_soon_threadsafe`` writes the
    self pipe and makes those wakes deterministic.
    """

    def call_soon(self, callback, *args, context=None):
        if threading.get_ident() != self._thread_id:
            return super().call_soon_threadsafe(callback, *args, context=context)
        return super().call_soon(callback, *args, context=context)


class _DaemonThreadPoolExecutor(concurrent.futures.ThreadPoolExecutor):
    """``ThreadPoolExecutor`` whose workers are daemons outside the
    interpreter-exit join table (Vera P1, t_1b2d9068).

    Adapter ``push``/``aclose`` code may delegate its I/O to threads
    (``asyncio.to_thread`` / ``run_in_executor(None, ...)``), which run on the
    executor loop's default executor. CPython joins every registered
    ``ThreadPoolExecutor`` worker at interpreter exit — ``_python_exit()``
    joins the whole join table even for daemonized workers, and the threading
    module joins the non-daemon ones — so a never-returning blocked operation
    holds process exit open even after the hub abandons the waiting coroutine
    at its deadline. Daemonizing the workers AND removing them from the join
    table closes that last exit boundary: saturated or resistant thread I/O
    is never joined at exit. Every other ``ThreadPoolExecutor`` semantic
    (bounded workers, work queue, cancel-before-start, shutdown) is inherited
    unchanged (design §12.3).
    """

    #: Serializes the global ``threading.Thread`` patch below: two hubs'
    #: executor threads spawning workers at once must never interleave
    #: patch/restore, or one would spawn a non-daemon worker.
    _patch_lock = threading.Lock()

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("thread_name_prefix", "kanban-events-io")
        super().__init__(*args, **kwargs)

    def _adjust_thread_count(self) -> None:
        # Spawn this round's workers daemonized: Thread is looked up on the
        # threading module at call time, so the temporary subclass is the
        # only daemon hook that works across interpreter versions.
        with type(self)._patch_lock:
            real_thread = threading.Thread

            class _DaemonThread(real_thread):
                def __init__(self, *t_args: Any, **t_kwargs: Any) -> None:
                    t_kwargs["daemon"] = True
                    super().__init__(*t_args, **t_kwargs)

            threading.Thread = _DaemonThread
            try:
                super()._adjust_thread_count()
            finally:
                threading.Thread = real_thread
        # Unregister from the interpreter-exit join table: _python_exit()
        # joins every registered worker regardless of its daemon flag.
        join_table = concurrent.futures.thread._threads_queues
        for worker in list(self._threads):
            join_table.pop(worker, None)


class _AdapterExecutor:
    """One lazily-started daemon thread running a dedicated event loop for
    adapter I/O (``push`` calls and ``aclose`` cleanup hooks).

    Adapter calls must not remain tracked tasks of the server loop at
    shutdown: a coroutine that swallows ``CancelledError`` cannot be finished
    by any amount of cancelling, and ``asyncio.run``'s exit gather waits for
    every pending task — so a fully resistant adapter would hold process exit
    open forever. Running adapter calls on this thread's loop keeps them out
    of the server loop's task set: callers race each call against their
    deadline, cancel it best-effort on expiry and abandon the result, so
    neither :meth:`EventHub.stop` nor the runner/process exit is ever held
    open by adapter resistance (design §12.3). Thread-backed adapter I/O
    (``asyncio.to_thread``) runs on this loop's
    :class:`_DaemonThreadPoolExecutor` default executor, so a never-returning
    blocked operation cannot join at interpreter exit either.
    """

    def __init__(self) -> None:
        self._thread: Optional[threading.Thread] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._lock = threading.Lock()

    @property
    def loop(self) -> asyncio.AbstractEventLoop:
        with self._lock:
            if self._loop is None:
                self._loop = _ThreadWakingSelectorLoop()
                self._loop.set_default_executor(_DaemonThreadPoolExecutor())
                self._thread = threading.Thread(
                    target=self._run, name="kanban-events-adapter", daemon=True)
                self._thread.start()
            return self._loop

    def _run(self) -> None:
        loop = self._loop
        try:
            loop.run_forever()
        finally:
            loop.close()

    def submit(self, awaitable: Any) -> Any:
        """Schedule ``awaitable`` on the executor loop; returns the
        ``concurrent.futures.Future`` completed by the call's outcome."""
        return asyncio.run_coroutine_threadsafe(awaitable, self.loop)


async def _await_bounded(fut: Any, timeout: float):
    """Await one executor future bounded by ``timeout`` seconds.

    Returns ``(completed, value, error)``. ``completed=False`` means the
    deadline expired first: the underlying call gets one best-effort cancel
    and is abandoned — resistant work keeps running on the executor thread,
    untracked by this loop, so exit is never held open by it. A caller
    cancelled while waiting propagates ``CancelledError`` after the same
    best-effort cancel.
    """
    bridge = asyncio.wrap_future(fut, loop=asyncio.get_running_loop())
    try:
        done, _pending = await asyncio.wait({bridge}, timeout=max(0.0, timeout))
    except asyncio.CancelledError:
        fut.cancel()
        raise
    if not done:
        fut.cancel()
        return False, None, None
    try:
        return True, bridge.result(), None
    except BaseException as exc:  # the call's own exception or cancellation
        return True, None, exc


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
        latest_event_fetcher: Optional[Callable[[str], Awaitable[int] | int]] = None,
        default_ttl: float = 3600.0,
        refresh_window: float = 300.0,
        drain_interval: float = 1.0,
        preview_payload: bool = False,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ):
        self.store = store
        self.boards = tuple(boards)
        self.base_url = base_url
        self.token = token
        self.sender = sender
        # Raw bridges keep working (design §12 migration note): every entry is
        # normalized to a BridgeTarget with default bounds and the hub's
        # wake-default scope; configured adapters arrive pre-scoped.
        self.bridges = [b if isinstance(b, BridgeTarget) else BridgeTarget(b)
                        for b in bridges]
        self.ws_factory = ws_factory
        self.latest_event_fetcher = latest_event_fetcher
        self.default_ttl = default_ttl
        self.refresh_window = refresh_window
        self.drain_interval = drain_interval
        self.preview_payload = preview_payload
        self._sleep = sleep
        self._tails: dict[str, EventTail] = {}
        self._tasks: list[asyncio.Task] = []
        self._adapter_task: Optional[asyncio.Task] = None
        self._stop = asyncio.Event()
        self._executor = _AdapterExecutor()
        self._pending_bridges: list[tuple[Any, dict[str, Any]]] = []
        #: ``id(envelope)`` of pushes currently in flight; they stay counted in
        #: ``_pending_bridges`` until settled, so the per-target ``max_pending``
        #: bound is exact under concurrent ingress.
        self._bridge_inflight: set[int] = set()
        self.counters: dict[str, int] = {}

    # --- configuration ------------------------------------------------------

    @property
    def default_scope(self) -> SubscriptionScope:
        return SubscriptionScope(boards=self.boards)

    def _bump(self, name: str, amount: int = 1) -> None:
        self.counters[name] = self.counters.get(name, 0) + amount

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
        re-baseline (design §5.4): archive the dead generation into bounded
        history, bump the board generation (collision-free ids for the
        recreated board), record the durable reset marker and OVERWRITE the
        cursor at the new generation's tail — all in one batched commit, so a
        crash mid-reset replays idempotently. ``rebase_to=None`` (tail query
        unavailable) emits the notice without re-baselining; the tail then
        resumes at the persisted cursor."""
        envelope = make_resync_envelope(board, previous_cursor, "ids restarted")
        self.store.begin_batch()
        committed = False
        try:
            if rebase_to is not None and rebase_to >= 0:
                self.store.reset_board(board, rebase_to)
            self.store.record_board_event(board, envelope)
            self._route(envelope)
            if rebase_to is not None and rebase_to >= 0:
                # The resync notice carries the dead generation's cursor; keep
                # the re-baselined tail as the resume position (max() would
                # strand the new generation above it).
                self.store.rebase_board_cursor(board, rebase_to)
            self._bump("resynced")
            committed = True
        finally:
            self.store.end_batch(commit=committed)
        return envelope

    def _route(self, envelope: dict[str, Any]) -> None:
        for subscriber in self.store.list(delivery="webhook"):
            if subscriber.revoked or subscriber.expired():
                continue
            if matches(subscriber.scope, envelope):
                self.store.enqueue(subscriber.id, envelope)
                self._bump("enqueued")
        # Bridges are pushed asynchronously by drain(); queueing keeps _route sync.
        for target in self.bridges:
            scope = target.scope or SubscriptionScope(boards=self.boards)
            if matches(scope, envelope):
                self._queue_bridge(target, envelope)

    def _queue_bridge(self, target: BridgeTarget, envelope: dict[str, Any]) -> None:
        """Enqueue one envelope for a target, enforcing its pending bound.

        Best-effort adapters carry no durable outbox: when the target's queue
        is full the OLDEST queued envelope is dropped and audited, so a slow
        adapter cannot grow the queue without limit and nothing is silently
        lost without an audit trail (design §12.3).

        The bound counts EVERY outstanding envelope for the target — queued,
        deferred by the per-pass flush cap and in-flight pushes all remain in
        ``_pending_bridges`` until settled (``_flush_bridges`` retires an item
        only after its push completes) — so concurrent ingress arriving during
        a slow flush cannot push the backlog past ``max_pending``. An in-flight
        envelope is never re-dropped: the shed target is the oldest QUEUED one,
        and when everything outstanding is already in flight the incoming
        envelope is the one shed (audited exactly once either way).
        """
        queued = [i for i, (t, _e) in enumerate(self._pending_bridges) if t is target]
        if len(queued) >= target.max_pending:
            drop_at = next((i for i in queued
                            if id(self._pending_bridges[i][1]) not in self._bridge_inflight),
                           None)
            if drop_at is None:
                # Every slot is an in-flight push: shed the incoming envelope.
                self.store.audit("-", envelope["eventId"], "bridge_dropped", None, 0,
                                 target.name)
                self._bump("bridge_dropped")
                return
            _t, dropped = self._pending_bridges.pop(drop_at)
            self.store.audit("-", dropped["eventId"], "bridge_dropped", None, 0,
                             target.name)
            self._bump("bridge_dropped")
        self._pending_bridges.append((target, envelope))

    def _queued_index(self, target: BridgeTarget,
                      envelope: dict[str, Any]) -> Optional[int]:
        """Index of one outstanding envelope in the pending queue, or None."""
        for i, (t, e) in enumerate(self._pending_bridges):
            if t is target and e is envelope:
                return i
        return None

    def _settle_bridge(self, target: BridgeTarget, envelope: dict[str, Any]) -> None:
        """Retire one settled envelope from the pending queue. Idempotent: a
        concurrent shed may already have removed it."""
        i = self._queued_index(target, envelope)
        if i is not None:
            self._pending_bridges.pop(i)

    async def _flush_bridges(self) -> None:
        """Push queued envelopes with bounded cost per lane pass.

        Driven by the independent adapter lane (``_adapter_loop``), never
        awaited from ``drain()``. Each push honours the target's timeout (a
        hung adapter is audited as ``bridge_timeout``, never awaited forever)
        and each target flushes at most ``FLUSH_MAX_PER_TARGET`` envelopes per
        pass, so a transient adapter outage cannot block the native webhook
        drain (design §12.3). Pushes run on the hub's executor thread and are
        abandoned at their deadline, so a cancellation-resistant adapter
        cannot hold shutdown or process exit open either. Deferred and
        in-flight envelopes stay counted in
        the pending queue until settled, which is what keeps the per-target
        ``max_pending`` bound exact under concurrent ingress. Outcome/ack
        contract: ``push`` returns True on acceptance (``bridge_pushed``) or
        False on refusal (``bridge_rejected``); raising adapters are treated as
        refusals. There is no adapter retry — adapters are documented
        best-effort; the webhook outbox keeps the durable at-least-once
        semantics.
        """
        flushed: dict[int, int] = {}
        for target, envelope in list(self._pending_bridges):
            if self._queued_index(target, envelope) is None:
                continue  # shed concurrently while this pass was running
            if flushed.get(id(target), 0) >= FLUSH_MAX_PER_TARGET:
                continue  # stays queued (and counted) for the next pass
            flushed[id(target)] = flushed.get(id(target), 0) + 1
            self._bridge_inflight.add(id(envelope))
            try:
                completed, accepted, error = await _await_bounded(
                    self._executor.submit(target.bridge.push(envelope)),
                    target.push_timeout)
                if not completed:
                    outcome = "bridge_timeout"
                elif error is not None:
                    if isinstance(error, asyncio.CancelledError):
                        raise error  # cancelled mid-push: settles without an audit
                    outcome = "bridge_rejected"
                else:
                    outcome = "bridge_pushed" if accepted else "bridge_rejected"
            finally:
                self._bridge_inflight.discard(id(envelope))
                self._settle_bridge(target, envelope)
            self.store.audit("-", envelope["eventId"], outcome, None, 0,
                             target.name)
            self._bump(outcome)

    # --- webhook draining ---------------------------------------------------

    async def drain(self) -> None:
        """One drain pass: deliver every pending outbox item whose subscriber
        still passes the delivery-time checks (scope, credential, TTL).

        Optional delivery adapters are NOT awaited here: they are pushed by
        the independent bounded lane task (``_adapter_loop``, design §12.3),
        so a cooperative slow or hung adapter cannot delay native webhook
        delivery across passes.

        Eligibility is rechecked against current store state immediately
        before EVERY send (design §6.2): a subscriber revoked or TTL-expired
        during an earlier awaited delivery stops receiving at the next item —
        the in-flight guarantee is that a send already started completes, and
        nothing after it is transmitted. Revoked outboxes are never
        resurrected (``revoke`` pops them; the recheck stops the loop)."""
        import time as _time

        if self.sender is None:
            return
        self.store.expire_sweep(_time.time())
        bound = getattr(self.sender, "max_attempts", None)  # documented finite retry bound
        for subscriber in self.store.list(delivery="webhook"):
            for item in self.store.pending(subscriber.id, _time.time()):
                event_id = item["event_id"]
                current = self.store.get(subscriber.id)
                now = _time.time()
                if current is None or current.revoked or current.expired(now):
                    break  # revoked/expired mid-drain: deliver nothing further
                outcome, status = await self.sender.deliver(current, item["envelope"])
                self.store.note_delivery(current.id, outcome, status)
                if outcome == "delivered":
                    self.store.mark_delivered(current.id, event_id, status)
                    self.store.audit(current.id, event_id, "delivered", status,
                                     item["attempts"] + 1)
                    current.last_cursor = (item["envelope"].get("data") or {}).get("cursor")
                    self._bump("delivered")
                elif outcome == "quota":
                    # Quota-blocked: defer without consuming the retry budget.
                    delay = self.sender.retry_delay(item["attempts"] + 1)
                    self.store.defer_retry(current.id, event_id, delay, status)
                    self.store.audit(current.id, event_id, "quota_deferred", status,
                                     item["attempts"])
                    self._bump("quota_deferred")
                elif outcome == "retry":
                    next_attempts = item["attempts"] + 1
                    if bound is not None and next_attempts >= bound:
                        # Finite bound reached: drop-and-audit, never runaway.
                        self.store.drop(current.id, event_id, status)
                        self._bump("dropped")
                    else:
                        delay = self.sender.retry_delay(next_attempts)
                        self.store.schedule_retry(current.id, event_id, delay, status)
                        self.store.audit(current.id, event_id, "retry", status, next_attempts)
                        self._bump("retried")
                else:
                    self.store.drop(current.id, event_id, status)
                    self._bump("dropped")

    async def _drain_loop(self) -> None:
        while not self._stop.is_set():
            try:
                await self.drain()
            except Exception:
                pass
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self.drain_interval)
            except asyncio.TimeoutError:
                pass

    async def _adapter_loop(self) -> None:
        """The independent bounded adapter lane (design §12.3).

        Flushes the pending bridge queues on the drain cadence, but is never
        awaited from ``drain()``: native webhook delivery does not wait on
        optional adapters, so a cooperative slow or hung adapter cannot delay
        the native pass across events. Each push stays bounded by the
        target's (capped) timeout and the per-pass flush cap; ``stop()``
        cancels this task."""
        while not self._stop.is_set():
            try:
                await self._flush_bridges()
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self.drain_interval)
            except asyncio.TimeoutError:
                pass
            except asyncio.CancelledError:
                raise

    # --- tails ---------------------------------------------------------------

    def _tail_for(self, board: str) -> EventTail:
        tail = EventTail(
            base_url=self.base_url,
            board=board,
            since=self.store.board_cursor(board) or None,
            token=self.token,
            on_batch=lambda events, cursor: self._on_batch(board, events, cursor),
            on_reset=lambda prev: self._on_reset(board, prev),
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
            self.feed_rows(board, events)
            if isinstance(cursor, int):
                self.store.record_batch_cursor(board, cursor)
            committed = True
        finally:
            self.store.end_batch(commit=committed)
        self._bump("batches")

    async def _on_reset(self, board: str, previous_cursor: Any) -> None:
        """Board reset detected: emit the resync notice and re-baseline the
        persisted cursor at the new generation's tail in ONE atomic commit
        (design §5.4) — the tail restarts from ``board_cursor``, so keeping
        the stale max() cursor would skip every new low-id event until ids
        exceed the dead generation's high-water."""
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
            latest = int(latest)
        except Exception:
            return None
        return latest if latest >= 0 else None

    async def start(self) -> None:
        self._stop.clear()
        self._bridge_inflight.clear()  # stale ids from an abandoned push
        for board in self.boards:
            tail = self._tail_for(board)
            self._tasks.append(asyncio.create_task(self._run_tail(tail, board)))
        self._tasks.append(asyncio.create_task(self._drain_loop()))
        self._adapter_task = asyncio.create_task(self._adapter_loop())
        self._tasks.append(self._adapter_task)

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
            # Restart at the (possibly re-baselined) persisted tail.
            tail.since = self.store.board_cursor(board) or None
            if self._stop.is_set():
                return
            await self._sleep(min(30.0, tail.backoff_base * (2 ** tail.attempts)))

    async def stop(self, timeout: float = STOP_TIMEOUT) -> None:
        """Stop the tails, lanes and senders — bounded, never holding exit open.

        Cancels every task and waits at most ``timeout`` seconds for them to
        finish; a task that swallows its cancellation is abandoned rather than
        awaited forever. Optional async cleanup then runs inside the SAME
        budget on the executor thread: every adapter's ``aclose`` (when it
        exposes one), then the sender's own close. Each hook gets one
        best-effort cancel at the deadline and is abandoned if it ignores it,
        so every cleanup error or timeout is swallowed, shutdown always
        completes, and process exit is never blocked by a slow, hung or
        cancellation-resistant adapter (design §12.3).
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.0, timeout)
        self._stop.set()
        tasks = [t for t in self._tasks if not t.done()]
        self._tasks.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.wait(tasks, timeout=max(0.0, deadline - loop.time()))
        for hook in self._cleanup_hooks():
            remaining = deadline - loop.time()
            if remaining <= 0:
                break  # budget spent: cleanup never holds exit open
            try:
                await _await_bounded(self._executor.submit(hook()), remaining)
            except Exception:
                pass  # a raising hook is best-effort, like a slow one

    def _cleanup_hooks(self) -> list[Callable[[], Awaitable[Any]]]:
        """The optional async cleanup hooks: each adapter's ``aclose`` (only
        when it exposes a callable one), then the sender's own."""
        hooks: list[Callable[[], Awaitable[Any]]] = []
        for target in self.bridges:
            aclose = getattr(target.bridge, "aclose", None)
            if callable(aclose):
                hooks.append(aclose)
        sender = self.sender
        aclose = getattr(sender, "aclose", None) if sender is not None else None
        if callable(aclose):
            hooks.append(aclose)
        return hooks