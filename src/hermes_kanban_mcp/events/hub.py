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
import contextlib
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

#: Bounded finalization window granted to the force-finish rounds after the
#: enforceable deadline (Vera t_1ce65718 F2 + STOP-CANCEL): a pending caller
#: cancellation is delivered and PROPAGATES inside it, late descendants are
#: re-scanned and detached like any other round; when it expires, unfinished
#: stragglers are cancelled best-effort and the lane returns, so ``stop()``
#: is bounded by timeout + this grace — never by the cleanup's length.
_EXIT_GRACE_SECONDS = 0.05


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
        waiting task (Vera F3, t_8e57adf7). The routing is TASK-SCOPED (see
        :func:`_push_window`): the host default executor is never
        replaced, so unrelated host thread work keeps the configured host
        pool and is joined at exit (Vera P1, t_bb5dc8dd finding 5). This pool
        is daemon and stays out of the interpreter-exit join table, so it
        never holds exit open, and :meth:`retire` shuts it down inside the
        stop lifecycle even when no adapter loop was ever started (Vera P2,
        t_bb5dc8dd finding 5)."""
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
            self._loop = None
            self._pool = None
            self._thread = None
        if pool is not None:
            # A pool created WITHOUT an adapter loop (owner-first thread I/O
            # only) still retires here: every stopped hub retires its idle
            # workers inside the stop lifecycle (Vera P2, t_bb5dc8dd finding
            # 5). Idle workers exit on the shutdown sentinel; a worker blocked
            # in adapter I/O is daemonized and out of the join table, so exit
            # is never held open.
            pool.shutdown(wait=False)
        if loop is None:
            return True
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


async def _await_bounded_task(aw: Any, timeout: float,
                              owned_provider: Optional[Callable[[], set]] = None):
    """Await one host-loop awaitable bounded by ``timeout`` seconds.

    Returns ``(completed, value, error, task)``. ``completed=False`` means the
    deadline expired: the task is force-finished (see
    :func:`_force_finish_owner_task`) together with its owned push children
    (``owned_provider()``) and abandoned, so the caller is never held past its
    budget AND neither the task nor its children hold the runner's exit gather
    open (Vera P1, t_6d6e0583 finding 1; Vera P1, t_bb5dc8dd finding 3). A
    caller cancelled while waiting force-finishes the same way before
    propagating ``CancelledError``. A cancellation arriving DURING
    force-finish is PRESERVED, not swallowed: the rounds complete first
    (ownership intact, exceptions retrieved) and the cancellation
    re-raises (Vera STOP-CANCEL, t_3f409037). The force-finish rounds are
    bounded by this SAME elapsed-time deadline (Vera t_1ce65718 F2):
    cleanup exceeding the budget gets one bounded finalization window and
    is then abandoned best-effort, so the caller is never held past
    ``timeout`` by cooperative cleanup.
    ``owned_provider`` computes
    the set of tasks owned by the push (creator chain rooted at the push
    task) at abandonment time AND re-scans every force-finish round for
    descendants created during terminal cleanup (Vera F3-open,
    t_562ce646); ``None`` keeps the legacy contract (cancel first, any
    task edge detached recursively)."""
    task = aw if isinstance(aw, asyncio.Task) else asyncio.ensure_future(aw)
    deadline = asyncio.get_running_loop().time() + max(0.0, timeout)

    def _owned() -> Optional[set]:
        return owned_provider() if owned_provider is not None else None

    try:
        done, _pending = await asyncio.wait({task}, timeout=max(0.0, timeout))
    except asyncio.CancelledError:
        await _force_finish_owner_task(task, _owned(),
                                       children_provider=owned_provider,
                                       deadline=deadline)
        raise
    if not done:
        _completed, cancelled_during = await _force_finish_owner_task(
            task, _owned(), children_provider=owned_provider,
            deadline=deadline)
        if cancelled_during:
            # A cancellation that arrived WHILE bounded cleanup was running
            # is PRESERVED, not swallowed (Vera STOP-CANCEL, t_3f409037):
            # the cleanup rounds completed first (ownership intact,
            # exceptions retrieved), then this caller's cancellation
            # propagates exactly as the pre-correction contract did.
            raise asyncio.CancelledError
        return False, None, None, task
    try:
        return True, task.result(), None, task
    except BaseException as exc:
        return True, None, exc, task


def _current_task() -> Optional[asyncio.Task]:
    try:
        return asyncio.current_task()
    except RuntimeError:
        return None  # no running loop: a teardown path, never ours


class _OpenPushWindow:
    """One OPEN owner-first push window on a shared host loop."""

    __slots__ = ("holder", "pool")

    def __init__(self, holder: list,
                 pool: "_DaemonThreadPoolExecutor") -> None:
        self.holder = holder
        self.pool = pool

    def owns(self, task: Optional[asyncio.Task]) -> bool:
        return (task is not None and bool(self.holder)
                and self.holder[0] is task)


class _LoopPushRegistry:
    """Per-loop instrumentation state for push windows (Vera t_d7e36739
    shared-loop ownership/cleanup contract reassessment).

    ONE wrapper pair is installed per loop while ANY window is open — never
    one per window in a nesting chain — so a closed window cannot linger as
    the saved ``_saved`` of a live window and dispatch surviving work into
    its retired pool (N1a). Routing consults only OPEN windows and creator
    tracking is pruned at window close: a closed window immediately stops
    participating in BOTH.
    """

    __slots__ = ("windows", "originals", "creators", "ancestry")

    def __init__(self, originals: tuple) -> None:
        self.windows: list = []
        self.originals = originals
        self.creators: dict = {}
        #: TASK-LOCAL creation evidence keyed by the CREATED task (Vera
        #: t_1ce65718 F1): never a Context value, so a sibling task sharing
        #: an owned child's explicit Context cannot inherit the ancestry.
        self.ancestry: dict = {}

    def route(self, current: Optional[asyncio.Task]
              ) -> Optional["_DaemonThreadPoolExecutor"]:
        """The pool of the innermost OPEN window owning ``current``'s
        creation ancestry, or None for host-default routing. Three
        ownership evidences, innermost window first: direct holder
        membership; the TASK-LOCAL creation chain recorded for ``current``
        at create_task time — an eager synchronous start routes its FIRST
        submission through it (Vera N2, t_3f409037); and the creator CHAIN
        through the central map. The ancestry evidence is keyed by the
        CREATED task in the registry, never carried in a Context value: a
        pre-existing host task sharing an owned child's explicit Context
        keeps host-default routing (Vera t_1ce65718 F1).
        """
        if current is None:
            return None
        windows = self.windows
        for window in reversed(windows):
            if window.owns(current):
                return window.pool
        chain = self.ancestry.get(current)
        if chain:
            for element in chain:
                for window in reversed(windows):
                    if window.owns(element):
                        return window.pool
        task = current
        seen: set = set()
        while task is not None and id(task) not in seen:
            seen.add(id(task))
            task = self.creators.get(task)
            for window in reversed(windows):
                if window.owns(task):
                    return window.pool
        return None

    def prune(self) -> None:
        """Drop every creator/ancestry entry that does not reach a
        STILL-OPEN window's push task: the closed window's own entries plus
        orphans recorded during its lifetime (an entry whose chain roots
        outside every window). Closed windows therefore stop participating
        in creator tracking, and surviving work takes the deterministic
        host-default disposition. Called AFTER the closed window was removed
        from ``self.windows``."""
        remaining = [w.holder[0] for w in self.windows if w.holder]
        for task in list(self.creators):
            chain = task
            seen: set = set()
            keeps = False
            while chain is not None and id(chain) not in seen:
                seen.add(id(chain))
                if any(chain is root for root in remaining):
                    keeps = True
                    break
                chain = self.creators.get(chain)
            if not keeps:
                del self.creators[task]
        for task in list(self.ancestry):
            if not any(element is root for root in remaining
                       for element in self.ancestry[task]):
                del self.ancestry[task]


@contextlib.contextmanager
def _push_window(loop: asyncio.AbstractEventLoop, task_holder: list,
                 pool: "_DaemonThreadPoolExecutor"):
    """Scope one owner-first push window (Vera P1, t_bb5dc8dd findings 3
    and 5; Vera N1/N2, t_562ce646; Vera t_d7e36739 contract reassessment).

    ``task_holder`` is a one-element list holding the push task (set by
    :meth:`EventHub._tracked_push` at its first step, BEFORE any await, so
    even an eager-factory synchronous start is scoped from its first
    submission). Every default-executor thread I/O submission
    (``asyncio.to_thread`` / ``run_in_executor(None, ...)``) from the push
    task OR from any owned descendant — by holder membership, the
    creation-ancestry stack, or the central creator chain (explicit
    ``context=`` Tasks included) — is routed to the hub's daemon pool. The
    host default executor is never replaced: unrelated host thread work
    keeps the configured host pool and is joined at exit (Vera P1,
    t_bb5dc8dd finding 5).

    Tasks created during any open window record their creator AND full
    creation chain in the per-loop registry keyed by the CREATED TASK —
    task-local evidence, never a Context value — so the abandonment
    boundary can tell the push's OWNED children (creator chain rooted at
    ``task_holder[0]``) from borrowed awaitables and from concurrent hub
    machinery (e.g. ``wait_for`` internals of the drain loop): an await
    edge or mere co-occurrence in time does NOT establish ownership
    (Vera F4-open, t_562ce646). The chain is bound during the wrapper's
    FIRST step, so even an eager-factory synchronous start with an
    explicit ``context=`` routes its FIRST thread submission through the
    ancestry evidence (Vera N2, t_3f409037) without contaminating a
    sibling task that shares the same Context object (Vera t_1ce65718
    F1).

    Yields ``(creators, tracked)``. The FIRST window to open on a loop
    installs the single wrapper pair; closing a window removes it from the
    open stack, prunes its creator entries and leaves the wrappers for the
    still-open windows; the LAST window to close restores the exact
    originals — order-independent, with no stale wrapper surviving an
    out-of-order (FIFO) close (Vera N1/N1a, t_562ce646/t_d7e36739). A loop
    whose ``run_in_executor`` / ``create_task`` are not settable instance
    attributes (uvloop) falls back to the bounded default-executor swap
    with an empty creator map and ``tracked=False`` (creation-window
    ownership only; documented residual)."""
    registry = getattr(loop, "_kanban_push_registry", None)
    if registry is None:
        saved_run = loop.run_in_executor
        saved_create = loop.create_task
        registry = _LoopPushRegistry((saved_run, saved_create))

        def _scoped(executor, func, *args,
                    _registry=registry, _saved=saved_run):
            if executor is None:
                routed = _registry.route(_current_task())
                if routed is not None:
                    executor = routed
            return _saved(executor, func, *args)

        async def _seeded_chain(_coro, _chain, _registry):
            # Record the creator chain TASK-LOCALLY, keyed by the created
            # task, during the wrapper's FIRST step — before the wrapped
            # coroutine's first submission: an eager task factory runs the
            # coroutine synchronously inside create_task, before the caller
            # could record ``creators[created]`` (Vera N2, t_3f409037).
            # The evidence lives in the registry, NEVER in a Context value,
            # so a sibling task sharing the same explicit Context keeps
            # host-default routing (Vera t_1ce65718 F1).
            task = _current_task()
            if task is not None:
                _registry.ancestry[task] = _chain
            return await _coro

        def _tracked_create(coro, *args, _registry=registry,
                            _saved=saved_create, **kwargs):
            # Stdlib validation timing: a non-coroutine raises TypeError
            # SYNCHRONOUSLY, exactly as ``Task.__init__`` does on the
            # unwrapped loop — the wrapper layer must not defer it (Vera
            # t_1ce65718 TASK-VALIDATION).
            if not asyncio.coroutines.iscoroutine(coro):
                raise TypeError(
                    "a coroutine was expected, got %s"
                    % type(coro).__name__)
            creator = _current_task()
            chain = (((creator,) + _registry.ancestry.get(creator, ()))
                     if creator is not None else ())
            wrapper = (_seeded_chain(coro, chain, _registry)
                       if creator is not None else None)
            try:
                created = _saved(wrapper if wrapper is not None else coro,
                                 *args, **kwargs)
            except BaseException:
                # A raising task factory must not leak an unstarted wrapper
                # coroutine (Vera factory-masking, t_d7e36739).
                if wrapper is not None:
                    wrapper.close()
                raise
            if creator is not None:
                # Recorded ONLY on success: a raising task factory must not
                # record an uncreated task, and its original exception must
                # not be masked by an unbound local (Vera factory-masking,
                # t_d7e36739).
                _registry.creators[created] = creator
                _registry.ancestry[created] = chain

                def _dispose(_task, _w=wrapper, _c=coro):
                    # A task cancelled BEFORE its first step never runs the
                    # wrapper; dispose both coroutine layers so the
                    # never-awaited warning never fires (Vera t_1ce65718
                    # OBS-2). close() on a started/exhausted coroutine is a
                    # no-op.
                    _c.close()
                    _w.close()

                created.add_done_callback(_dispose)
            return created

        try:
            loop.run_in_executor = _scoped
            loop.create_task = _tracked_create
        except (AttributeError, TypeError):
            saved_executor = getattr(loop, "_default_executor", None)
            loop.set_default_executor(pool)
            try:
                yield {}, False
            finally:
                loop.set_default_executor(
                    saved_executor if saved_executor is not None
                    else concurrent.futures.ThreadPoolExecutor(
                        thread_name_prefix="asyncio"))
            return
        loop._kanban_push_registry = registry
    window = _OpenPushWindow(task_holder, pool)
    registry.windows.append(window)
    try:
        yield registry.creators, True
    finally:
        try:
            registry.windows.remove(window)
        except ValueError:
            pass
        registry.prune()
        if not registry.windows:
            # The LAST window to close restores the exact originals captured
            # when the first installed (Vera N1: order-independent).
            loop.run_in_executor, loop.create_task = registry.originals
            del loop._kanban_push_registry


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


def _move_task_callbacks(task: asyncio.Task, edge: Any) -> bool:
    """Move ``task``'s OWN done-callbacks registered on ``edge`` onto a fresh
    terminal future woken with :class:`_ExitAbandonment`.

    The edge itself is never completed: a borrowed awaitable keeps its
    ordinary result for other consumers (Vera F4, t_8e57adf7). CPython C
    futures rebuild their callback tuples per access and remove only by the
    bare callback (raising ``TypeError`` once the list empties), so match on
    ``__self__`` and remove by function, tolerating that ``TypeError``.
    Returns ``False`` when nothing of ours is registered (last resort: the
    caller abandons the task as-is)."""
    entries = []
    for entry in getattr(edge, "_callbacks", None) or ():
        callback, context = entry if isinstance(entry, tuple) else (entry, None)
        if getattr(callback, "__self__", None) is task:
            entries.append((callback, context))
    if not entries:
        return False
    fresh = asyncio.get_running_loop().create_future()
    for callback, context in entries:
        try:
            edge.remove_done_callback(callback)
        except TypeError:
            pass  # CPython raises only after emptying the callback list
        if context is None:
            fresh.add_done_callback(callback)
        else:
            fresh.add_done_callback(callback, context=context)

    def _retrieve(fut: Any) -> None:
        # Retrieval-only guard: an edge we detached may still complete with
        # an exception nobody else observes (e.g. a shield outer woken by its
        # owned child's abandonment) — retrieve it quietly so GC never logs
        # ``Future exception was never retrieved`` (Vera P1, t_bb5dc8dd).
        if not fut.cancelled():
            try:
                fut.exception()
            except Exception:
                pass

    edge.add_done_callback(_retrieve)
    fresh.set_exception(_ExitAbandonment())
    return True


def _detach_await_chain(task: asyncio.Task, touched: list,
                        owned: Optional[set] = None) -> None:
    """Complete ``task`` at its CURRENT await point WITHOUT mutating anything
    it awaits (Vera F3/F4, t_8e57adf7; Vera P1, t_bb5dc8dd finding 2).

    An await edge does NOT establish ownership: only tasks created inside the
    push window (``owned``) are the push's children and are detached
    recursively here — their completion wakes the parent through the callback
    the parent had registered on them. Every other pending edge is BORROWED:
    a borrowed Task or a shared plain future stays untouched and pending for
    its own consumers, while THIS task's own done-callbacks are moved onto a
    fresh terminal future so it wakes with :class:`_ExitAbandonment` exactly
    as if its await had failed. ``owned=None`` keeps the legacy contract (any
    task edge is detached recursively). Detached children are appended to
    ``touched`` so the caller can retrieve their exceptions."""
    seen: set = set()
    while True:
        edge = getattr(task, "_fut_waiter", None)
        if edge is None or edge.done() or edge is task or id(edge) in seen:
            return
        seen.add(id(edge))
        if isinstance(edge, asyncio.Task) and (owned is None or edge in owned):
            if edge not in touched:
                touched.append(edge)
            task = edge
            continue
        _move_task_callbacks(task, edge)
        return


async def _force_finish_owner_task(task: asyncio.Task,
                                   owned: Optional[set] = None,
                                   children_provider: Optional[
                                       Callable[[], set]] = None,
                                   deadline: Optional[float] = None
                                   ) -> tuple:
    """Complete one abandoned owner-loop task so exit never waits on it.

    A task suspended on an awaitable is NEVER cancelled: ``Task.cancel()``
    travels the await chain into whatever the task waits on, which may be an
    owned child's BORROWED leaf or a shared plain future belonging to other
    consumers (Vera F4-open, t_562ce646: transitive cancellation reached a
    borrowed Future through an owned child). Detachment below completes the
    task at its await point with :class:`_ExitAbandonment`, which slips past
    cancellation-only ``except`` clauses. Only a task suspended on NOTHING
    (between awaits / running synchronously) takes the cooperative cancel.
    ``owned=None`` keeps the legacy contract (cancel first, then detach any
    task edge recursively).

    Descendants created DURING terminal cleanup are re-scanned every round
    through ``children_provider`` (Vera F3-open, t_562ce646: late_child — a
    resistant child created in the abandoned task's ``finally`` must be
    included through shutdown, not merely those present in the initial
    ownership snapshot). Completed tasks have their exceptions retrieved, so
    abandonment never logs ``Task exception was never retrieved``. The round
    loop is COMPLETION-DRIVEN, not ceiling-driven (Vera F3, t_3f409037), so
    a supported finite async cleanup composes at ANY length within budget —
    each round yields exactly one loop turn of cleanup progress and a fixed
    round ceiling lost a 40-turn cleanup's late child. ``deadline`` (loop
    time) is the ENFORCEABLE elapsed-time bound (Vera t_1ce65718 F2): when
    it passes, the rounds get one bounded finalization window — a pending
    caller cancellation propagates, late descendants are re-scanned and
    detached like any other round — and when the window expires, unfinished
    stragglers are cancelled best-effort (the documented abandonment
    disposition), so ``stop(timeout)`` is bounded by its budget plus that
    window, never by the cleanup's length. Returns
    ``(completed, cancelled_during)``: ``cancelled_during`` reports a
    cancellation the rounds swallowed so the caller PRESERVES it (Vera
    STOP-CANCEL, t_3f409037). Only cleanup that never completes is the
    documented resistant last resort: it holds the lane until the runner
    cancels it, exactly as before."""
    if task.done():
        return True, False
    edge = getattr(task, "_fut_waiter", None)
    if owned is None or edge is None:
        task.cancel()
    touched: list = []
    children = list(owned) if owned else []
    seen = {id(child) for child in children}

    def _rescan() -> None:
        # Re-scan BEFORE the completion check: a descendant created during
        # terminal cleanup (the abandoned task's ``finally``) appears only
        # after the previous round's detachment woke it (Vera F3-open,
        # t_562ce646) and must not be missed by an early break.
        if children_provider is None:
            return
        for child in children_provider():
            if id(child) not in seen:
                seen.add(id(child))
                if not child.done():
                    children.append(child)

    cancelled_during = False
    grace_end: Optional[float] = None
    # Completion-driven rounds (Vera F3, t_3f409037): any finite cleanup
    # composes — descendants created mid-cleanup are re-scanned BEFORE the
    # completion check, and each round's sleep(0) yields exactly one turn
    # of the cleanup's own progress. The ENFORCEABLE elapsed-time bound
    # (Vera t_1ce65718 F2): when ``deadline`` passes, the rounds get ONE
    # bounded finalization window (``_EXIT_GRACE_SECONDS``) — a pending
    # caller cancellation is delivered and PROPAGATES (reported, never
    # lost — Vera t_1ce65718 STOP-CANCEL), late descendants created during
    # the cleanup's finally are re-scanned and detached like any other
    # round, and a cancelled task's own finally gets its steps. When the
    # window expires, unfinished stragglers are cancelled best-effort (the
    # documented abandonment disposition) and the lane returns: stop() is
    # bounded by timeout + this grace, never by the cleanup's length.
    while True:
        _rescan()
        if task.done() and all(child.done() for child in touched + children):
            break
        now = asyncio.get_running_loop().time()
        if deadline is not None and now >= deadline:
            if grace_end is None:
                grace_end = now + _EXIT_GRACE_SECONDS
            elif now >= grace_end:
                task.cancel()
                for child in touched + children:
                    if not child.done():
                        child.cancel()
                break
        _detach_await_chain(task, touched, owned)
        for child in children:
            if not child.done():
                _detach_await_chain(child, touched, owned)
        try:
            await asyncio.sleep(0)
        except asyncio.CancelledError:
            # A concurrent stop() cancelling this lifecycle must NOT abandon
            # cleanup ownership mid-flight (Vera F3 race, t_d7e36739): the
            # rounds are sleep(0)-bounded (microseconds per turn), detached
            # descendants complete with :class:`_ExitAbandonment` instead of
            # staying pending, and the swallowed cancellation is REPORTED so
            # the caller re-raises it (Vera STOP-CANCEL, t_3f409037).
            cancelled_during = True
    for candidate in [task, *touched, *children]:
        if candidate.done() and not candidate.cancelled():
            try:
                candidate.exception()  # mark retrieved: no GC warning
            except Exception:
                pass
    return task.done(), cancelled_during


def _bridge_state_values(bridge: Any) -> list:
    """Every value the bridge's reachable state can hold: instance
    ``__dict__`` values, ``__slots__`` values across the whole MRO (Vera F2,
    t_8e57adf7: a slotted adapter's future is invisible to a dict-only scan)
    and ``push``'s closure nonlocals.

    ``__slots__`` declarations are normalized (Vera P2, t_bb5dc8dd finding
    4): a single-string declaration (``__slots__ = "ready"``) would otherwise
    be iterated character by character, and private slot names are stored
    mangled (``_ClassName__pending``), so both the declared name and its
    per-class mangled form are probed."""
    values: list = []
    try:
        values.extend(getattr(bridge, "__dict__", {}).values())
    except Exception:
        pass
    for klass in type(bridge).__mro__:
        slots = getattr(klass, "__slots__", ()) or ()
        if isinstance(slots, str):
            slots = (slots,)
        for slot in slots:
            names = [slot]
            if (isinstance(slot, str) and slot.startswith("__")
                    and not slot.endswith("__")):
                # CPython mangles a private name with the class name's
                # LEADING UNDERScores stripped (Vera F2-open, t_562ce646:
                # ``_Private.__slots__ = "__ready"`` stores
                # ``_Private__ready``); probe both raw and stripped forms.
                names.append("_" + klass.__name__ + slot)
                names.append("_" + klass.__name__.lstrip("_") + slot)
            for name in names:
                try:
                    values.append(getattr(bridge, name))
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
    pre-await side effect is ever repeated. Supported slot declarations are
    normalized and mangled per class (Vera P2, t_bb5dc8dd finding 4).

    Tasks created INSIDE the push window are the push's owned children: an
    abandonment force-finishes them too so they never hold the runner's exit
    gather open (Vera P1, t_bb5dc8dd finding 3). Awaitables created BEFORE
    the window are borrowed: the cancellation boundary preserves them — an
    await edge does not establish ownership (Vera P1, t_bb5dc8dd finding 2)."""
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
                            tracker: _PushTracker,
                            holder: Optional[list] = None) -> Any:
        """Run one adapter push, marking ``tracker`` only on REAL completion
        (including a propagated cancellation): a swallowed cancellation leaves
        the work outstanding against the target's ``max_pending`` bound.

        When ``holder`` is given (the push window's task holder), the FIRST
        statement records the running push task — before any await — so an
        eager-factory synchronous start is scoped from its first submission
        (Vera N2, t_562ce646)."""
        if holder is not None:
            current = asyncio.current_task()
            if current is not None:
                holder[0] = current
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
        Outcome/ack
        contract: ``push`` returns True on acceptance (``bridge_pushed``) or
        False on refusal (``bridge_rejected``); raising adapters are treated as
        refusals. There is no delivery retry at all — a refusal is settled
        once; the webhook outbox keeps the durable at-least-once
        semantics.

        v3.2 ownership/lifecycle contract (Vera t_562ce646 disposition;
        t_3f409037 and t_1ce65718 corrections): a push-owned task is
        EXACTLY a task whose creator chain roots at the push task (recorded
        at ``create_task`` time) — window co-occurrence claims nothing.
        Abandonment force-finishes the owner task and every owned
        descendant at its await point with ``_ExitAbandonment``; the round
        loop is COMPLETION-DRIVEN (Vera F3, t_3f409037) and bounded by the
        shared ENFORCEABLE elapsed-time deadline (Vera t_1ce65718 F2):
        cleanup exceeding the budget gets one bounded finalization window
        and is then abandoned best-effort, so a supported finite cleanup
        composes within budget at any length. A suspended owner task is
        never ``cancel()``led, so the cancel travels no borrowed leaf.
        Owned work's thread I/O —
        including eager-factory synchronous starts and descendants — is
        scoped from the window's FIRST submission to the hub's daemon pool:
        the creation ancestry is recorded TASK-LOCALLY in the per-loop
        registry keyed by the created task (never a Context value), so an
        explicit ``context=`` task routes its first submission (Vera N2,
        t_3f409037) while a sibling task sharing the same Context keeps
        host-default routing (Vera t_1ce65718 F1); the host default
        executor is never replaced. Push windows on a shared loop install
        ONE wrapper pair per loop while any window is open (per-loop
        registry); the last closer restores the exact originals,
        order-independently (Vera N1/N1a)."""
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
                # t_8e57adf7).
                #
                # The window is opened BEFORE the push task is created, so
                # even an eager-factory synchronous start runs inside the
                # instrumentation (Vera N2, t_562ce646): thread I/O the push
                # or any owned descendant delegates lands on the hub's daemon
                # pool through a task- and ancestry-scoped ``run_in_executor``
                # interception — the host default executor is never replaced,
                # so unrelated ``asyncio.to_thread`` work stays on the
                # configured host pool and is joined at exit (Vera P1,
                # t_bb5dc8dd finding 5).
                #
                # OWNERSHIP EVIDENCE is the creator chain only (Vera
                # F4-open, t_562ce646): tasks created by the push itself (and
                # their descendants) are owned children, force-finished at
                # abandonment so neither they nor the resistant parent hold
                # the runner's exit gather open; window co-occurrence alone
                # claims NOTHING — an independent host callback's task stays
                # borrowed and untouched (Vera P1, t_bb5dc8dd finding 2).
                # Descendants created DURING terminal cleanup are re-scanned
                # every round (Vera F3-open, t_562ce646).
                before = asyncio.all_tasks()
                task_holder: list = [None]
                with _push_window(loop, task_holder,
                                  self._executor.pool) as (creators, tracked):
                    push_task = asyncio.ensure_future(
                        self._tracked_push(target.bridge, envelope, tracker,
                                           task_holder))
                    task_holder[0] = push_task

                    def _owned_children(_before=before, _task=push_task,
                                        _creators=creators,
                                        _tracked=tracked):
                        if not _tracked:
                            # uvloop fallback: creation-window ownership only
                            # (documented residual).
                            return {t for t in asyncio.all_tasks()
                                    if t not in _before and t is not _task}
                        owned: set = set()
                        frontier = [_task]
                        while frontier:
                            parent = frontier.pop()
                            for t, creator in list(_creators.items()):
                                if (creator is parent and t not in owned
                                        and t not in _before and t is not _task):
                                    owned.add(t)
                                    frontier.append(t)
                        return owned

                    try:
                        completed, accepted, error, _handle = await _await_bounded_task(
                            push_task, target.push_timeout,
                            owned_provider=_owned_children)
                    except asyncio.CancelledError:
                        # cancelled mid-push: settle NOW — the abandoned work
                        # belongs to this lifecycle and must not be replayed by a
                        # restart (Vera P2, t_6d6e0583 finding 3).
                        self._retire_push(target, envelope)
                        raise
                if not completed:
                    outcome = "bridge_timeout"
                    outstanding = tracker
                elif error is None:
                    outcome = "bridge_pushed" if accepted else "bridge_rejected"
                    self._retire_push(target, envelope)
                elif isinstance(error, asyncio.CancelledError):
                    # Push-originated cancellation settles as an audited
                    # refusal and the lane SURVIVES (Vera P2, t_bb5dc8dd
                    # finding 6): only ``stop()`` cancelling the lane itself
                    # ends the lane; a cancelled push must not strand the next
                    # healthy envelope without an audit.
                    outcome = "bridge_rejected"
                    self._retire_push(target, envelope)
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
                    # Push-originated cancellation: audited refusal, the lane
                    # survives (Vera P2, t_bb5dc8dd finding 6).
                    outcome = "bridge_rejected"
                    self._retire_push(target, envelope)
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
        (Vera P1, t_6d6e0583 finding 1; Vera F3/F4, t_8e57adf7). A
        cancellation of the ``stop()`` call itself is PRESERVED: the bounded
        cleanup completes first (ownership intact, exceptions retrieved),
        then ``CancelledError`` propagates (Vera STOP-CANCEL, t_3f409037) —
        and the retirement below runs in a ``finally``, so a cancelled
        ``stop()`` STILL retires the executor inside the same budget: no
        caller retry is required, and the single-stop lifespan use at
        server.py:340 composes cancellation with retirement (Vera
        t_1ce65718 STOP-CANCEL). Cooperative retirement then closes the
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
        try:
            if tasks:
                await asyncio.wait(tasks,
                                   timeout=max(0.0, deadline - loop.time()))
            for hook in self._adapter_close_hooks():
                remaining = deadline - loop.time()
                if remaining <= 0:
                    break  # budget spent: cleanup never holds exit open
                try:
                    await _await_bounded(self._executor.submit(hook()),
                                         remaining)
                except Exception:
                    pass  # a raising hook is best-effort, like a slow one
            sender = self.sender
            sender_close = (getattr(sender, "aclose", None)
                            if sender is not None else None)
            if callable(sender_close):
                remaining = deadline - loop.time()
                if remaining > 0:
                    try:
                        await _await_bounded_task(sender_close(), remaining)
                    except Exception:
                        pass  # a raising sender close is best-effort
            # Cancellation-safe retirement (Vera t_1ce65718 STOP-CANCEL):
            # the ``finally`` runs even when a caller cancellation
            # propagates out of the bounded cleanup above, so the executor
            # is retired and pushes settled in this SAME call.
        finally:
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