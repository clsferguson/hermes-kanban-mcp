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
import inspect
import threading
import weakref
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
#: (design §12.3). Executor-loop adapter calls are abandoned at the deadline;
#: owner-loop adapter calls (affinity-delivered pushes and the sender close)
#: are force-finished at their await point inside the same budget, so neither
#: shape can keep the runner's exit gather waiting.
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
    at its deadline. Daemonizing the workers AND keeping them out of the join
    table closes that last exit boundary: saturated or resistant thread I/O
    is never joined at exit. The daemon policy stays LOCAL to this pool:
    workers are constructed directly here (no process-wide
    ``threading.Thread`` patch), so an unrelated thread constructed during
    the start window keeps its exact original type and daemon state, explicit
    ``daemon=False`` included (Vera P2, t_6d6e0583 finding 4). Every
    other ``ThreadPoolExecutor`` semantic (bounded workers, work queue,
    cancel-before-start, shutdown) is inherited unchanged (design §12.3).
    """

    #: Serializes the interpreter-exit join-table edits below: two hubs'
    #: executor threads registering/unregistering workers at once must never
    #: interleave into a lost entry.
    _join_lock = threading.Lock()

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("thread_name_prefix", "kanban-events-io")
        super().__init__(*args, **kwargs)

    def _adjust_thread_count(self) -> None:
        # Pool-local worker creation: mirrors CPython's
        # ``ThreadPoolExecutor._adjust_thread_count`` (idle semaphore, weakref
        # wakeup, thread name and worker arguments) with ``daemon=True`` and
        # WITHOUT registering in the interpreter-exit join table. No
        # process-wide ``threading.Thread`` patch: an unrelated thread
        # constructed during this window keeps its exact original type and
        # daemon state, explicit ``daemon=False`` included (Vera P2,
        # t_6d6e0583 finding 4).
        if self._idle_semaphore.acquire(timeout=0):
            return

        def weakref_cb(_, q=self._work_queue):
            q.put(None)

        num_threads = len(self._threads)
        if num_threads < self._max_workers:
            thread_name = "%s_%d" % (self._thread_name_prefix or self, num_threads)
            # The stdlib worker-context factory exists only on 3.14+; the
            # mirror below takes it as OPTIONAL because 3.11-3.13 have no
            # ``_create_worker_context`` attribute and a different
            # ``_worker`` signature (Vera F1, t_8e57adf7).
            create_context = getattr(self, "_create_worker_context", None)
            context = create_context() if create_context is not None else None
            t = threading.Thread(
                name=thread_name,
                target=self._daemon_worker,
                args=(weakref.ref(self, weakref_cb),
                      self._work_queue,
                      context),
                daemon=True,
            )
            t.start()
            with type(self)._join_lock:
                self._threads.add(t)
                # Deliberately NOT added to ``_threads_queues``: _python_exit()
                # joins every registered worker regardless of its daemon flag,
                # so a never-returning blocked adapter operation would hold
                # interpreter exit open (Vera P1, t_1b2d9068).

    @staticmethod
    def _daemon_worker(executor_ref, work_queue, context) -> None:
        """Pool-local worker loop faithful to CPython's ``ThreadPoolExecutor``
        worker across the declared supported runtime (Vera F1, t_8e57adf7).

        The stdlib ``concurrent.futures.thread._worker`` signature differs
        between versions — 3.11-3.13 take ``(executor_reference, work_queue,
        initializer, initargs)`` and 3.14 takes ``(executor_reference, ctx,
        work_queue)`` with ``_WorkItem.run(ctx)`` — so the mirror takes only
        what every version provides (the weak executor reference, the work
        queue and an OPTIONAL 3.14+ worker context) and reproduces the
        stdlib semantics: blocking get, run, idle-semaphore release,
        shutdown-sentinel propagation and the interpreter-exit ``_shutdown``
        flag. Workers stay daemon and out of the ``_threads_queues`` join
        table (see :meth:`_adjust_thread_count`)."""
        if context is not None:
            try:
                context.initialize()
            except BaseException:
                executor = executor_ref()
                if executor is not None:
                    executor._initializer_failed()
                return
        try:
            while True:
                work_item = work_queue.get(block=True)
                if work_item is not None:
                    if context is None:
                        work_item.run()
                    else:
                        work_item.run(context)
                    # Delete references to object. See GH-60488.
                    del work_item
                    executor = executor_ref()
                    if executor is not None:
                        executor._idle_semaphore.release()
                        del executor
                    continue
                executor = executor_ref()
                # Exit if: the interpreter is shutting down OR the executor
                # was collected OR the executor has been shut down.
                if (concurrent.futures.thread._shutdown
                        or executor is None or executor._shutdown):
                    if executor is not None:
                        executor._shutdown = True
                    # Notice other workers.
                    work_queue.put(None)
                    return
                del executor
        except BaseException:
            executor = executor_ref()
            if executor is not None:
                executor._idle_semaphore.release()
                del executor
            try:
                concurrent.futures.thread._base.LOGGER.critical(
                    'Exception in worker', exc_info=True)
            except Exception:
                pass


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
        self._pool: Optional[_DaemonThreadPoolExecutor] = None
        self._lock = threading.Lock()

    @property
    def pool(self) -> "_DaemonThreadPoolExecutor":
        """The hub's daemon thread pool, created on demand.

        Owner-affine pushes run on the HOST loop (their futures are owned
        there), but the thread I/O they delegate to ``asyncio.to_thread`` /
        ``run_in_executor(None, ...)`` must land HERE and never on the host
        default executor: ``asyncio.run`` shuts the default executor down
        with ``wait=True`` at interpreter exit, so a blocked worker there
        would hold process exit open even after the hub force-finished the
        waiting task (Vera F3, t_8e57adf7). This pool is daemon and stays out
        of the interpreter-exit join table, so it never holds exit open."""
        with self._lock:
            if self._pool is None:
                self._pool = _DaemonThreadPoolExecutor()
            return self._pool

    @property
    def loop(self) -> asyncio.AbstractEventLoop:
        with self._lock:
            if self._loop is None:
                self._loop = _ThreadWakingSelectorLoop()
                pool = self._pool if self._pool is not None \
                    else _DaemonThreadPoolExecutor()
                self._pool = pool
                self._loop.set_default_executor(pool)
                self._thread = threading.Thread(
                    target=self._run, name="kanban-events-adapter", daemon=True)
                self._thread.start()
            return self._loop

    def retire(self, timeout: float) -> bool:
        """Retire the executor loop and its thread pool (cooperative path,
        Vera P2, t_1b2d9068).

        Shuts the pool down without waiting — idle workers exit on the
        shutdown sentinel, while a worker blocked in adapter I/O is
        daemonized and out of the join table, so exit is never held —
        stops the loop and joins its thread within ``timeout``. A resistant
        remainder is abandoned (daemon thread) and never holds shutdown
        open. Safe when never started; a later :attr:`loop` access
        recreates the executor lazily.
        """
        with self._lock:
            loop, pool, thread = self._loop, self._pool, self._thread
            if loop is None:
                return True
            self._loop = None
            self._pool = None
            self._thread = None
        if pool is not None:
            pool.shutdown(wait=False)
        try:
            # One extra loop round: the best-effort cancel in _await_bounded
            # queues its cancellation wakeup during this round, and a task's
            # post-cancel cleanup must run before the loop exits — stop is
            # therefore re-scheduled from inside the round, never queued
            # ahead of it (Vera P2: cleanup survives cancellation).
            loop.call_soon_threadsafe(lambda: loop.call_soon_threadsafe(loop.stop))
        except RuntimeError:
            pass  # the loop was already closed
        if thread is not None:
            thread.join(max(0.0, timeout))
        return thread is None or not thread.is_alive()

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


async def _await_bounded_task(coro: Any, timeout: float):
    """Await one host-loop coroutine bounded by ``timeout`` seconds.

    Returns ``(completed, value, error, task)``. ``completed=False`` means the
    deadline expired: the task is force-finished (see
    :func:`_force_finish_owner_task`) and abandoned, so the caller is never
    held past its budget AND the abandoned task never holds the runner's exit
    gather open (Vera P1, t_6d6e0583 finding 1). A caller cancelled while
    waiting force-finishes the task the same way before propagating
    ``CancelledError``.
    """
    task = asyncio.ensure_future(coro)
    try:
        done, _pending = await asyncio.wait({task}, timeout=max(0.0, timeout))
    except asyncio.CancelledError:
        await _force_finish_owner_task(task)
        raise
    if not done:
        await _force_finish_owner_task(task)
        return False, None, None, task
    try:
        return True, task.result(), None, task
    except BaseException as exc:
        return True, None, exc, task


class _ExitAbandonment(BaseException):
    """Terminal exception injected into a resistant owner-loop task.

    An adapter that swallows ``CancelledError`` and re-awaits can never be
    finished by cancelling alone, and the runner's exit cleanup gathers EVERY
    pending task of the loop, so the abandoned task would hold process exit
    open (Vera P1, t_6d6e0583 finding 1). Delivered at the task's current
    await point it propagates through a cancellation-only ``except`` clause
    and lets the task COMPLETE, which removes it from the exit gather. It is
    deliberately a ``BaseException``: ordinary ``except Exception`` clauses
    in adapter code must not swallow it either."""


def _detach_await_chain(task: asyncio.Task, touched: list,
                        seen: Optional[set] = None) -> None:
    """Complete ``task`` at its CURRENT await point WITHOUT mutating anything
    it awaits (Vera F3/F4, t_8e57adf7).

    ``Task.set_exception`` is unsupported on CPython Tasks, and completing a
    borrowed future would hand the abandonment exception to ANOTHER consumer
    of that same future (F4). Instead the task's OWN done-callbacks are moved
    onto a fresh terminal future: the borrowed awaitable stays untouched and
    pending for everyone else, while the task wakes with
    :class:`_ExitAbandonment` exactly as if its await had failed. A Task
    waiter (an adapter's resistant child task) is detached recursively; its
    completion wakes the parent through the callback the parent had registered
    on it. Detached children are appended to ``touched`` so the caller can
    retrieve their exceptions."""
    if seen is None:
        seen = set()
    while True:
        fut = getattr(task, "_fut_waiter", None)
        if fut is None or fut.done() or fut is task or id(fut) in seen:
            return
        seen.add(id(fut))
        if isinstance(fut, asyncio.Task):
            if fut not in touched:
                touched.append(fut)
            task = fut
            continue
        # Plain borrowed future: move THIS task's own done-callbacks onto a
        # fresh terminal future. CPython C futures rebuild their callback
        # tuples per access and remove only by the bare callback (raising
        # TypeError once the list empties), so match on ``__self__`` and
        # remove by function, tolerating that TypeError.
        entries = []
        for entry in getattr(fut, "_callbacks", None) or ():
            callback, context = entry if isinstance(entry, tuple) else (entry, None)
            if getattr(callback, "__self__", None) is task:
                entries.append((callback, context))
        if not entries:
            return  # nothing of ours registered: last resort, abandon as-is
        fresh = asyncio.get_running_loop().create_future()
        for callback, context in entries:
            try:
                fut.remove_done_callback(callback)
            except TypeError:
                pass  # CPython raises only after emptying the callback list
            if context is None:
                fresh.add_done_callback(callback)
            else:
                fresh.add_done_callback(callback, context=context)
        fresh.set_exception(_ExitAbandonment())
        return


async def _force_finish_owner_task(task: asyncio.Task,
                                   rounds: int = 32) -> bool:
    """Complete one abandoned owner-loop task so exit never waits on it.

    Best-effort cancel first (cooperative cleanup runs), then detach the
    task's await chain on each bounded round (see :func:`_detach_await_chain`),
    yielding between rounds so a swallowing adapter re-awaits and receives
    the next detachment. Completed tasks have their exceptions retrieved, so
    abandonment never logs ``Task exception was never retrieved``. Returns
    whether the task completed; a task that catches the terminal exception
    too is abandoned as-is (last resort, documented in
    :meth:`EventHub.stop`)."""
    if task.done():
        return True
    task.cancel()
    touched: list = []
    for _ in range(rounds):
        if task.done() and all(child.done() for child in touched):
            break
        _detach_await_chain(task, touched)
        await asyncio.sleep(0)
    for candidate in [task, *touched]:
        if candidate.done() and not candidate.cancelled():
            try:
                candidate.exception()  # mark retrieved: no GC warning
            except Exception:
                pass
    return task.done()


def _bridge_state_values(bridge: Any) -> list:
    """Every value the bridge's reachable state can hold: instance
    ``__dict__`` values, ``__slots__`` values across the whole MRO (Vera F2,
    t_8e57adf7: a slotted adapter's future is invisible to a dict-only scan)
    and ``push``'s closure nonlocals."""
    values: list = []
    try:
        values.extend(getattr(bridge, "__dict__", {}).values())
    except Exception:
        pass
    for klass in type(bridge).__mro__:
        for slot in getattr(klass, "__slots__", ()) or ():
            try:
                values.append(getattr(bridge, slot))
            except AttributeError:
                pass
    push = getattr(bridge, "push", None)
    if callable(push):
        try:
            values.extend(inspect.getclosurevars(push).nonlocals.values())
        except Exception:
            pass
    return values


def _scan_for_owner_future(values: Any, loop: asyncio.AbstractEventLoop,
                           depth: int) -> bool:
    """Depth-bounded scan of ``values`` for a PENDING future owned by ``loop``."""
    for value in values:
        if isinstance(value, asyncio.Future):
            if not value.done() and value.get_loop() is loop:
                return True
        elif depth > 0:
            if isinstance(value, dict):
                items: Any = list(value.values())
            elif isinstance(value, (list, tuple, set, frozenset)):
                items = list(value)
            else:
                items = ()
            if _scan_for_owner_future(items, loop, depth - 1):
                return True
    return False


def _holds_pending_owner_future(bridge: Any,
                                loop: asyncio.AbstractEventLoop) -> bool:
    """True when the bridge's reachable state holds a PENDING future owned by
    ``loop``: instance attributes (``__dict__`` AND ``__slots__``) plus
    closure-captured containers, one level deep (Vera P1, t_6d6e0583 finding
    2; Vera F2, t_8e57adf7).

    This IS the supported v1 ownership contract: an adapter that awaits
    host-loop-owned futures must keep them reachable through instance state
    or ``push``'s closure. Ownership is decided BEFORE invoking user code, so
    an owner-affine push is delivered exactly once on its owning loop and no
    pre-await side effect is ever repeated."""
    return _scan_for_owner_future(_bridge_state_values(bridge), loop, 1)


def _reset_host_future_state(bridge: Any, host_loop: asyncio.AbstractEventLoop) -> None:
    """Clear the stale await registration an abandoned executor attempt leaves
    on host-loop futures the bridge holds (Vera P1, t_1b2d9068).

    CPython's cross-loop Future await raises ``"... attached to a different
    loop"`` and leaves ``_asyncio_future_blocking`` set on the future, so the
    bridge's NEXT await of that same future raises ``"await wasn't used with
    future"`` instead of suspending. Resetting the flag lets the bridge's
    next owner-loop push register cleanly. Pure await-registration hygiene:
    it never mutates a result another consumer can observe."""
    for value in _bridge_state_values(bridge):
        if (isinstance(value, asyncio.Future) and not value.done()
                and value.get_loop() is host_loop):
            value._asyncio_future_blocking = False


class _PushTracker:
    """One push's REAL-completion marker for the ``max_pending`` bound.

    ``done()`` flips only when the push coroutine actually finished: the
    ``run_coroutine_threadsafe`` future completes as soon as the hub cancels
    its wait, even while a cancellation-resistant adapter keeps running, so
    the bound must not read completion from that future (Vera P1,
    t_1b2d9068). An unsettled push stays counted against ``max_pending``.
    """
    __slots__ = ("settled",)

    def __init__(self) -> None:
        self.settled = False

    def done(self) -> bool:
        return self.settled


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
        #: ``(id(target), id(envelope))`` of pushes currently in flight; they
        #: stay counted in ``_pending_bridges`` until settled, so the
        #: per-target ``max_pending`` bound is exact under concurrent ingress.
        #: The key is per-target because one envelope object fans out to every
        #: matching target: a slow target's in-flight push must not mask the
        #: healthy target's copy of the same envelope.
        self._bridge_inflight: set[tuple[int, int]] = set()
        #: ``(target, envelope, handle)`` of pushes abandoned at their
        #: deadline whose work is STILL genuinely running: they stay counted
        #: in ``_pending_bridges`` until the handle completes, so the
        #: per-target ``max_pending`` bound is exact for resistant adapters
        #: too (Vera P1, t_1b2d9068).
        self._outstanding_pushes: list[tuple[Any, dict[str, Any], Any]] = []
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

        The bound counts EVERY genuinely outstanding envelope for the target —
        queued, deferred by the per-pass flush cap, in-flight AND abandoned-at-
        deadline pushes whose work is still running all remain in
        ``_pending_bridges`` until their push actually completes, so concurrent
        ingress arriving during a slow flush cannot push the backlog past
        ``max_pending`` and resistant pushes accumulate against the bound
        instead of behind an empty queue (Vera P1, t_1b2d9068). An in-flight
        envelope is never re-dropped: the shed target is the oldest QUEUED one,
        and when everything outstanding is already in flight the incoming
        envelope is the one shed (audited exactly once either way).
        """
        self._settle_outstanding_pushes()  # completed pushes free their slot now
        queued = [i for i, (t, _e) in enumerate(self._pending_bridges) if t is target]
        if len(queued) >= target.max_pending:
            drop_at = next((i for i in queued
                            if (id(target), id(self._pending_bridges[i][1]))
                            not in self._bridge_inflight),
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

    def _retire_push(self, target: BridgeTarget, envelope: dict[str, Any]) -> None:
        """Settle one push: drop its in-flight mark and retire the envelope
        from the pending queue. Idempotent."""
        self._bridge_inflight.discard((id(target), id(envelope)))
        self._settle_bridge(target, envelope)

    def _settle_outstanding_pushes(self) -> None:
        """Retire every outstanding push whose work actually completed."""
        if not self._outstanding_pushes:
            return
        still_outstanding: list[tuple[Any, dict[str, Any], Any]] = []
        for target, envelope, handle in self._outstanding_pushes:
            if handle.done():
                self._retire_push(target, envelope)
            else:
                still_outstanding.append((target, envelope, handle))
        self._outstanding_pushes = still_outstanding

    async def _tracked_push(self, bridge: Any, envelope: dict[str, Any],
                            tracker: _PushTracker) -> Any:
        """Run one adapter push, marking ``tracker`` only on REAL completion
        (including a propagated cancellation): a swallowed cancellation leaves
        the work outstanding against the target's ``max_pending`` bound."""
        try:
            return await bridge.push(envelope)
        finally:
            tracker.settled = True

    async def _flush_bridges(self) -> None:
        """Push queued envelopes with bounded cost per lane pass.

        Driven by the independent adapter lane (``_adapter_loop``), never
        awaited from ``drain()``. Each push honours the target's timeout (a
        hung adapter is audited as ``bridge_timeout``, never awaited forever)
        and each target flushes at most ``FLUSH_MAX_PER_TARGET`` envelopes per
        pass, so a transient adapter outage cannot block the native webhook
        drain (design §12.3). Pushes run on the hub's executor thread and are
        abandoned at their deadline, so a cancellation-resistant adapter
        cannot hold shutdown or process exit open either.

        The per-target ``max_pending`` bound counts GENUINELY outstanding
        work: an envelope abandoned at its deadline stays counted until its
        push actually completes, so a resistant adapter's abandoned pushes
        accumulate against the bound instead of behind an empty queue (Vera
        P1, t_1b2d9068). A v1 adapter awaiting a future owned by this loop is
        delivered exactly once on this loop: ownership is decided by a
        depth-bounded scan of the bridge's reachable state (instance
        ``__dict__``/``__slots__`` and closure nonlocals, one level deep)
        BEFORE user code runs — the supported v1 ownership contract (Vera F2,
        t_8e57adf7). An invocation that already ran is never retried: ANY
        error is a refusal, so no pre-await side effect is ever repeated.
        Abandoned resistant owner tasks are detached at their await points
        without mutating borrowed awaitables, so they never hold the runner's
        exit gather open (Vera F3/F4, t_8e57adf7); owner-first thread I/O
        lands on the hub's daemon pool, never on the host default executor.
        Outcome/ack
        contract: ``push`` returns True on acceptance (``bridge_pushed``) or
        False on refusal (``bridge_rejected``); raising adapters are treated as
        refusals. There is no delivery retry at all — a refusal is settled
        once; the webhook outbox keeps the durable at-least-once
        semantics.
        """
        self._settle_outstanding_pushes()
        flushed: dict[int, int] = {}
        for target, envelope in list(self._pending_bridges):
            if self._queued_index(target, envelope) is None:
                continue  # shed concurrently while this pass was running
            if (id(target), id(envelope)) in self._bridge_inflight:
                continue  # genuinely outstanding: settled on real completion
            if flushed.get(id(target), 0) >= FLUSH_MAX_PER_TARGET:
                continue  # stays queued (and counted) for the next pass
            flushed[id(target)] = flushed.get(id(target), 0) + 1
            self._bridge_inflight.add((id(target), id(envelope)))
            loop = asyncio.get_running_loop()
            tracker = _PushTracker()
            outstanding: Optional[Any] = None
            outcome: Optional[str] = None
            if _holds_pending_owner_future(target.bridge, loop):
                # Owner-affinity decided BEFORE user code: the push runs once
                # on this loop inside its bounded budget, so the cross-loop
                # rejection never happens and no pre-await side effect is
                # repeated (Vera P1, t_6d6e0583 finding 2; Vera F2,
                # t_8e57adf7). Thread I/O the push delegates runs on the hub's
                # daemon pool, never the host default executor: asyncio.run
                # shuts the default executor down with wait=True at exit, so
                # a blocked worker there would hold process exit open even
                # after the force-finish (Vera F3, t_8e57adf7). An abandoned
                # resistant task is detached at its await point, so it never
                # holds the runner's exit gather open either.
                saved_executor = getattr(loop, "_default_executor", None)
                loop.set_default_executor(self._executor.pool)
                try:
                    completed, accepted, error, _handle = await _await_bounded_task(
                        self._tracked_push(target.bridge, envelope, tracker),
                        target.push_timeout)
                except asyncio.CancelledError:
                    # cancelled mid-push: settle NOW — the abandoned work
                    # belongs to this lifecycle and must not be replayed by a
                    # restart (Vera P2, t_6d6e0583 finding 3).
                    self._retire_push(target, envelope)
                    raise
                finally:
                    loop.set_default_executor(
                        saved_executor if saved_executor is not None
                        else concurrent.futures.ThreadPoolExecutor(
                            thread_name_prefix="asyncio"))
                if not completed:
                    outcome = "bridge_timeout"
                    outstanding = tracker
                elif error is None:
                    outcome = "bridge_pushed" if accepted else "bridge_rejected"
                    self._retire_push(target, envelope)
                elif isinstance(error, asyncio.CancelledError):
                    self._retire_push(target, envelope)
                    raise error
                else:
                    outcome = "bridge_rejected"
                    self._retire_push(target, envelope)
            else:
                future = self._executor.submit(
                    self._tracked_push(target.bridge, envelope, tracker))
                try:
                    completed, accepted, error = await _await_bounded(
                        future, target.push_timeout)
                except asyncio.CancelledError:
                    # cancelled mid-push: settle NOW — the abandoned work
                    # belongs to this lifecycle and must not be replayed by a
                    # restart (Vera P2, t_6d6e0583 finding 3).
                    self._retire_push(target, envelope)
                    raise
                if completed and error is None:
                    outcome = "bridge_pushed" if accepted else "bridge_rejected"
                    self._retire_push(target, envelope)
                elif completed and isinstance(error, asyncio.CancelledError):
                    self._retire_push(target, envelope)
                    raise error
                elif completed:
                    # ANY error after invocation is a refusal (Vera F2,
                    # t_8e57adf7): error text is not permission to retry — a
                    # retry would repeat every pre-await side effect of the
                    # attempt that already ran. Clear stale cross-loop await
                    # registrations on the bridge's pending owner futures so
                    # its NEXT push can await them cleanly on this loop.
                    _reset_host_future_state(target.bridge, loop)
                    outcome = "bridge_rejected"
                    self._retire_push(target, envelope)
                else:
                    outcome = "bridge_timeout"  # deadline expired: work outstanding
                    outstanding = tracker
            if outstanding is not None:
                self._outstanding_pushes.append((target, envelope, outstanding))
            if outcome is not None:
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
        # Settle, never wipe: an abandoned push whose work actually completed
        # retires its envelope here; a genuinely resistant one stays counted
        # and in flight, so a restart cannot replay it as fresh delivery while
        # the old work still runs (Vera P2, t_6d6e0583 finding 3).
        self._settle_outstanding_pushes()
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
        awaited forever. Optional adapter cleanup then runs inside the SAME
        budget on the executor thread: every adapter's ``aclose`` (when it
        exposes one). Each hook gets one best-effort cancel at the deadline
        and is abandoned if it ignores it. The native sender's own close runs
        on its OWNING loop (v1 loop affinity, Vera P2, t_1b2d9068) inside the
        same shared budget — an injected sender bound to the server loop is
        never silently skipped off-loop. Abandoned owner-loop work (owner-first
        pushes) is detached at its await point inside the same budget, so the
        runner's exit gather never waits on it
        (Vera P1, t_6d6e0583 finding 1; Vera F3/F4, t_8e57adf7). Cooperative retirement then closes the
        executor inside the SAME budget: idle pool workers exit, the loop stops
        and its thread is joined when the remaining budget allows; a resistant
        remainder is abandoned (daemon, unjoined). So every cleanup
        error or timeout is swallowed, shutdown always completes, and process
        exit is never blocked by a slow, hung or cancellation-resistant
        adapter (design §12.3).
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
        for hook in self._adapter_close_hooks():
            remaining = deadline - loop.time()
            if remaining <= 0:
                break  # budget spent: cleanup never holds exit open
            try:
                await _await_bounded(self._executor.submit(hook()), remaining)
            except Exception:
                pass  # a raising hook is best-effort, like a slow one
        sender = self.sender
        sender_close = getattr(sender, "aclose", None) if sender is not None else None
        if callable(sender_close):
            remaining = deadline - loop.time()
            if remaining > 0:
                try:
                    await _await_bounded_task(sender_close(), remaining)
                except Exception:
                    pass  # a raising sender close is best-effort, like a slow one
        self._executor.retire(max(0.0, deadline - loop.time()))
        self._settle_outstanding_pushes()

    def _adapter_close_hooks(self) -> list[Callable[[], Awaitable[Any]]]:
        """The adapter cleanup hooks: each adapter's ``aclose`` (only when it
        exposes a callable one). The sender's own close runs separately on its
        owning loop (see :meth:`stop`)."""
        hooks: list[Callable[[], Awaitable[Any]]] = []
        for target in self.bridges:
            aclose = getattr(target.bridge, "aclose", None)
            if callable(aclose):
                hooks.append(aclose)
        return hooks