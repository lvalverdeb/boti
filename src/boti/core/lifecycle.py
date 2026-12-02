"""
Sync/async close barrier and context-manager protocol.

Provides ``LifecycleCore``, a composable base that gives any resource-like
object a thread-safe, idempotent close()/aclose() barrier, a context-manager
protocol, and a GC leak-warning finalizer. Carries no filesystem or pickle
concerns so it can back lightweight objects (e.g. an AI Agent base class)
that only need the lifecycle guarantees.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import functools
import inspect
import logging
import threading
import types
import weakref
from collections.abc import Callable, Coroutine
from types import TracebackType
from typing import Any, ClassVar, Protocol, Self, cast, final

__all__ = ["LifecycleCore"]

# Fallback for cleanup errors and leak warnings when an object has no logger.
_module_log = logging.getLogger(__name__)

# Reentrancy tokens of every object whose close is running in this context.
# The closer adds its token before running the hooks. asyncio tasks and
# ``asyncio.to_thread`` workers started by the hooks run in a copy of the
# context, so a close()/aclose() from any of them is recognised as reentrant.
# A plain ``threading.Thread`` only inherits it when started with a copied
# context (``context=`` on 3.14+, ``contextvars.copy_context().run`` before),
# which free-threaded builds do by default. That default is also why the
# worker-thread step is submitted from an empty context (see
# ``_run_cleanup_hooks_in_worker``); a hook that calls ``asyncio.to_thread``
# itself on such a build can still leave the token on a newly spawned pool
# thread.
_CLOSING: contextvars.ContextVar[frozenset[object]] = contextvars.ContextVar(
    "boti_lifecycle_closing", default=frozenset()
)

_HOOK_NAMES = ("_cleanup", "_acleanup")
_ONCE_WRAPPED = "_lifecycle_once_per_close"

_AsyncWaiter = tuple[asyncio.AbstractEventLoop, "asyncio.Future[None]"]


class _LoggerLike(Protocol):
    """What ``LifecycleCore`` needs from a logger: ``logging.Logger`` or boti's."""

    def warning(self, msg: str) -> None: ...

    def error(self, msg: str, *, exc_info: BaseException | None = ...) -> None: ...


_UNSET: Any = object()


class _LeakState:
    """What the GC finalizer reads at leak time. Must never reference the object."""

    __slots__ = ("cleanup_failed", "logger")

    def __init__(self) -> None:
        self.logger: Any = _UNSET  # the instance logger, once assigned
        self.cleanup_failed = False


def _holder_of(obj: object) -> _LeakState:
    """The object's leak holder, created on first use.

    Plain attribute access only: touching ``__dict__`` during construction
    would make CPython materialise it and slow every later attribute write.
    """
    state: _LeakState | None = getattr(obj, "_leak_state", None)
    if state is None:
        state = _LeakState()
        object.__setattr__(obj, "_leak_state", state)
    return state


class _LoggerSlot:
    """Data descriptor behind ``logger``.

    Keeps the instance value in the leak holder the GC finalizer reads.
    ``__init_subclass__`` rewraps a plain ``logger`` class attribute of a
    subclass or mixin into one of these with that value as default, so the
    class-level read, instance assignment (``None`` included) and ``del``
    all behave as for a plain attribute, at no cost to other attributes.
    """

    __slots__ = ("default",)

    def __init__(self, default: Any = None) -> None:
        self.default = default

    def __get__(self, obj: object | None, owner: type | None = None) -> Any:
        if obj is None:
            return self.default
        state: _LeakState | None = getattr(obj, "_leak_state", None)
        if state is None or state.logger is _UNSET:
            return self.default
        return state.logger

    def __set__(self, obj: object, value: Any) -> None:
        _holder_of(obj).logger = value

    def __delete__(self, obj: object) -> None:
        _holder_of(obj).logger = _UNSET


def _first_run_this_close(obj: object, hook: Callable[..., Any]) -> bool:
    guard = getattr(obj, "_first_run_this_close", None)
    return True if guard is None else bool(guard(hook))


def _once_per_close(hook: Callable[..., Any]) -> Callable[..., Any]:
    """Wrap a cleanup hook so it runs at most once per close.

    ``close()``/``aclose()`` call every class's own hook along the MRO; a hook
    that also chains to ``super()`` would otherwise run its parent's twice.
    Plain mixins are wrapped too; on an object that is not a ``LifecycleCore``
    the guard is a no-op.
    """
    wrapper: Callable[..., Any]
    if inspect.iscoroutinefunction(hook):

        @functools.wraps(hook)
        async def async_wrapper(self: object) -> None:
            if _first_run_this_close(self, hook):
                await hook(self)

        wrapper = async_wrapper
    else:

        @functools.wraps(hook)
        def sync_wrapper(self: object) -> None:
            if _first_run_this_close(self, hook):
                hook(self)

        wrapper = sync_wrapper
    setattr(wrapper, _ONCE_WRAPPED, True)
    return wrapper


def _wake(waiter: asyncio.Future[None]) -> None:
    if not waiter.done():
        waiter.set_result(None)


# WMC is concentrated in the close/aclose barrier state machine, which is one
# cohesive invariant around _state_lock/_closing/_closing_loop/_closed_event/
# _async_waiters/_CLOSING, not several bolted-together responsibilities.
# Do not split it to satisfy a linter threshold.
# spaghetti-ignore[god-class]: see above
class LifecycleCore:
    """
    Sync/async close barrier and context-manager protocol.

    The first ``close()``/``aclose()`` caller runs the cleanup hooks; every
    other caller — any thread, any task, any event loop — waits until that
    cleanup has finished, so a return from either means cleanup is done. A
    call from inside the object's own cleanup (directly, from a child task,
    or from an ``asyncio.to_thread`` worker) returns immediately.

    Subclasses release resources in ``_cleanup()``/``_acleanup()``; every
    class's own hook runs, most-derived first, so a mixin's hook can never be
    shadowed. Mixins that own transient runtime state (e.g. a filesystem
    handle) override ``_release_transient_state()``.
    """

    # Logger for cleanup errors and the leak warning; the module logger when
    # None. Define it as a plain attribute on a subclass, or assign
    # ``self.logger`` at any time (before ``super().__init__()`` included):
    # both reach the holder the GC finalizer reads. A subclass *property* (or
    # other descriptor) cannot be read without the instance, so such classes
    # should assign ``self.logger`` instead.
    logger: _LoggerLike | None = _LoggerSlot()  # type: ignore[assignment]
    # ``aclose()`` runs the ``_cleanup()`` hooks in a worker thread so the
    # event loop stays free. Resources bound to the thread that created them
    # (a default ``sqlite3`` connection, for one) cannot be closed from there:
    # such subclasses set this False and accept that the loop is blocked for
    # the duration of their sync hooks.
    cleanup_in_worker_thread: bool = True

    # Per-process runtime state, rebuilt by _init_runtime() and never pickled.
    _RUNTIME_ATTRS: ClassVar[tuple[str, ...]] = (
        "_state_lock",
        "_closing",
        "_closing_loop",
        "_closed_event",
        "_async_waiters",
        "_hooks_run",
        "_close_token",
        "_cleanup_abandoned",
        "_leak_state",
        "_finalizer",
    )

    def __init__(self, **kwargs: Any) -> None:
        self._is_closed = False
        self._init_runtime()
        super().__init__(**kwargs)
        self._attach_finalizer()

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        for klass in cls.__mro__:
            if klass is LifecycleCore or klass is object:
                continue
            if "logger" in vars(klass) and not hasattr(vars(klass)["logger"], "__get__"):
                klass.logger = _LoggerSlot(vars(klass)["logger"])  # type: ignore[attr-defined]
            for name in _HOOK_NAMES:
                hook = klass.__dict__.get(name)
                if isinstance(hook, types.FunctionType) and not hasattr(hook, _ONCE_WRAPPED):
                    setattr(klass, name, _once_per_close(hook))

    def _init_runtime(self) -> None:
        """Create fresh per-process runtime state.

        Called from ``__init__`` and, via ``_restore_state()``, from the
        pickle mixins' ``__setstate__``: locks, events, loops, futures and the
        leak report never travel in a pickle. Must not touch ``__dict__``
        (see ``_holder_of``).
        """
        self._state_lock = threading.RLock()
        self._closing = False
        # Loop of an in-flight aclose() closer, to refuse a blocking close()
        # on that loop's thread (it could never finish).
        self._closing_loop: asyncio.AbstractEventLoop | None = None
        # Set once cleanup has fully finished; sync callers wait on it.
        self._closed_event = threading.Event()
        # aclose() callers park on a future owned by their own loop.
        self._async_waiters: list[_AsyncWaiter] = []
        self._hooks_run: set[Callable[..., Any]] = set()
        # Identity in _CLOSING; unique for as long as any context holds it.
        self._close_token = object()
        # True once a sync hook was left running in its worker thread.
        self._cleanup_abandoned = False
        # A logger assigned before __init__ already lives in a holder: keep it.
        self._leak_state = _holder_of(self)
        self._finalizer: weakref.finalize[Any, Any] | None = None

    def _state_without_runtime(self) -> dict[str, Any]:
        """Copy of ``__dict__`` minus the runtime state, for ``__getstate__``.

        A logger assigned on the instance travels as a plain ``"logger"``
        entry (it must be picklable itself); one defined on the class never
        does.
        """
        state = self.__dict__.copy()
        for attr in self._RUNTIME_ATTRS:
            state.pop(attr, None)
        if self._leak_state.logger is not _UNSET:
            state["logger"] = self._leak_state.logger
        return state

    def _restore_state(self, state: dict[str, Any]) -> None:
        """Counterpart of ``_state_without_runtime()`` for ``__setstate__``.

        Installs ``state``, rebuilds the runtime state, moves a restored
        instance logger into the holder and re-attaches the finalizer.
        """
        state = dict(state)
        logger = state.pop("logger", _UNSET)
        self.__dict__.update(state)
        self._init_runtime()
        if logger is not _UNSET:
            self.logger = logger
        self._attach_finalizer()

    def _attach_finalizer(self) -> None:
        """Install the leak warning for a live resource.

        The finalizer is handed only the leak holder, never the object or its
        ``__dict__`` (an attribute referring back to the object would keep it
        alive forever), and reads the logger and the cleanup outcome from it
        when the leak is detected, not at construction.
        """
        if self._is_closed:
            self._finalizer = None
            return
        self._finalizer = weakref.finalize(
            self, LifecycleCore._warn_leak, type(self), self._leak_state
        )

    @staticmethod
    def _class_logger(cls: type) -> _LoggerLike | None:
        """The class-level ``logger`` default, if any.

        Any other descriptor (a property, a ``cached_property``) is skipped:
        it cannot be evaluated without the instance.
        """
        for klass in cls.__mro__:
            if "logger" in vars(klass):
                value: Any = vars(klass)["logger"]
                if isinstance(value, _LoggerSlot):
                    return value.default  # type: ignore[no-any-return]
                return None if hasattr(value, "__get__") else value
        return None

    @staticmethod
    def _warn_leak(cls: type, state: _LeakState) -> None:
        """Called by weakref.finalize when an object is GC'd without a successful close.

        Receives only the class (which cannot keep the object alive) and the
        leak holder; the logger is resolved at leak time.
        """
        class_name = cls.__name__
        if state.cleanup_failed:
            msg = (
                f"{class_name} was garbage collected after its cleanup failed. "
                "Resources may have leaked."
            )
        else:
            msg = (
                f"{class_name} was garbage collected without being closed. "
                "Resources may have leaked. Please use context managers or call .close()."
            )
        logger = state.logger if state.logger is not _UNSET else LifecycleCore._class_logger(cls)
        try:
            (logger or _module_log).warning(msg)
        except Exception:
            # Never raise during interpreter shutdown or GC; still report.
            with contextlib.suppress(Exception):
                _module_log.warning(msg, exc_info=True)

    @property
    def closed(self) -> bool:
        """True once cleanup has finished, successfully or not."""
        with self._state_lock:
            return self._is_closed

    @property
    def closing(self) -> bool:
        """True while a ``close()``/``aclose()`` is running cleanup.

        ``_assert_open()`` rejects both closing and closed objects; ``closed``
        stays False until cleanup has actually finished.
        """
        with self._state_lock:
            return self._closing

    def _cleanup(self) -> None:
        """Synchronous cleanup hook. Override to release non-async resources.

        ``close()`` and ``aclose()`` run every class's own ``_cleanup()`` along
        the MRO, most-derived first, each at most once per close: a subclass
        cannot shadow a base class's hook, and chaining to ``super()`` is
        harmless but unnecessary. A failing hook is logged and does not stop
        the others; the first error is re-raised once all have run. Under
        ``aclose()`` the sync hooks run after the async ones, in a worker
        thread unless ``cleanup_in_worker_thread`` is False.
        """

    async def _acleanup(self) -> None:
        """Asynchronous cleanup hook. Override to release async resources.

        Same hierarchy and error semantics as ``_cleanup()``. Runs in the
        task that called ``aclose()``, so task-bound resources (an anyio
        cancel scope, for one) can be exited here; a cancellation of that task
        interrupts the hook and skips the async hooks after it, but the
        ``_cleanup()`` hooks still run. ``aclose()`` runs those afterwards
        regardless, so an override here need not call them.
        """

    def _release_transient_state(self) -> None:
        """Hook for mixins to drop transient runtime state after cleanup.

        Runs in close()/aclose() after the cleanup hooks, with _state_lock
        held so the release is atomic with the _is_closed transition. If it
        raises, waiters are still released; the error is logged and re-raised
        to the closer unless a cleanup error is already propagating or
        ``suppress_errors`` was given. No-op here; e.g. a filesystem mixin
        would override this to drop an owned filesystem reference.
        """

    def _assert_open(self) -> None:
        """Raises RuntimeError if the resource is closed or closing."""
        with self._state_lock:
            if self._is_closed or self._closing:
                raise RuntimeError(f"{self.__class__.__name__} is closed")

    def _detach_finalizer(self) -> None:
        """Safely detaches the GC finalizer to prevent duplicate warnings."""
        finalizer = getattr(self, "_finalizer", None)
        if finalizer is not None and finalizer.alive:
            with contextlib.suppress(Exception):
                finalizer.detach()

    def _log_hook_error(self, name: str, exc: BaseException) -> None:
        """Report a failed cleanup hook, always with the traceback attached."""
        (self.logger or _module_log).error(f"Error during {name}()", exc_info=exc)

    # -- hook dispatch ------------------------------------------------------

    def _own_hooks(self, name: str) -> list[Callable[[], Any]]:
        """Each class's own hook ``name`` bound to self, most-derived first."""
        return [
            cls.__dict__[name].__get__(self, cls)
            for cls in type(self).__mro__
            if name in cls.__dict__
        ]

    def _first_run_this_close(self, hook: Callable[..., Any]) -> bool:
        """Record ``hook`` as run during this close; False if it already was.

        Before a close has started there is nothing to deduplicate against;
        once one has, the guard stays on (an abandoned hook may still be
        running after the object is closed).
        """
        with self._state_lock:
            if not (self._closing or self._is_closed):
                return True
            if hook in self._hooks_run:
                return False
            self._hooks_run.add(hook)
            return True

    def _run_cleanup_hooks(self) -> None:
        """Run every ``_cleanup()`` hook; re-raise the first failure after all ran."""
        errors: list[Exception] = []
        for hook in self._own_hooks("_cleanup"):
            try:
                hook()
            except Exception as exc:
                self._log_hook_error(hook.__qualname__, exc)
                errors.append(exc)
        if errors:
            # pop: a local still holding the exception would form a reference
            # cycle through its traceback and keep self alive until a cyclic GC.
            raise errors.pop(0)

    async def _run_acleanup_hooks(self) -> None:
        """Run the ``_acleanup()`` hooks in this task, then the ``_cleanup()`` hooks.

        A cancellation interrupts the async hook it lands in and skips the
        async hooks after it; the sync hooks still run (the worker-thread step
        defers a first cancellation, see ``_await_despite_cancellation``) and
        the cancellation is re-raised afterwards, ahead of any hook error,
        which has already been logged. The leak report counts the cleanup as
        failed unless every hook ran to completion.
        """
        self._leak_state.cleanup_failed = True
        errors: list[Exception] = []
        interrupted = await self._run_async_hooks(errors)
        deferred: asyncio.CancelledError | None = None
        try:
            if self.cleanup_in_worker_thread:
                deferred = await self._await_despite_cancellation(
                    self._run_cleanup_hooks_in_worker(), cancelled=interrupted
                )
            else:
                self._run_cleanup_hooks()
        except Exception as exc:  # already logged per hook
            errors.append(exc)
        if not errors and interrupted is None:
            self._leak_state.cleanup_failed = False
        # pop/del: a local still holding the raised exception would form a
        # reference cycle through its traceback (see _run_cleanup_hooks).
        cancellation = interrupted or deferred
        del interrupted, deferred
        if cancellation is not None:
            box = [cancellation]
            del cancellation
            raise box.pop()
        if errors:
            raise errors.pop(0)

    async def _run_async_hooks(self, errors: list[Exception]) -> asyncio.CancelledError | None:
        """Run every ``_acleanup()`` hook; a cancellation stops the loop and is returned."""
        for hook in self._own_hooks("_acleanup"):
            try:
                result = hook()
                if inspect.isawaitable(result):
                    await result
            except asyncio.CancelledError as exc:
                return exc
            except Exception as exc:
                self._log_hook_error(hook.__qualname__, exc)
                errors.append(exc)
        return None

    async def _run_cleanup_hooks_in_worker(self) -> None:
        """Run the sync hooks in the default executor, in a copy of this context.

        The job is submitted from an *empty* context: on free-threaded builds
        (or with ``-X thread_inherit_context=1``) a pool thread spawned by the
        submission inherits the submitter's context and would carry this
        object's reentrancy token for life, so a later unrelated ``close()``
        landing on it would be taken for reentrant and return early. The hooks
        themselves still run under a copy of this context, so a reentrant
        ``close()`` from inside them is recognised.
        """
        loop = asyncio.get_running_loop()
        ctx = contextvars.copy_context()

        def submit() -> asyncio.Future[Any]:
            return loop.run_in_executor(None, ctx.run, self._run_cleanup_hooks)

        await contextvars.Context().run(submit)

    async def _await_despite_cancellation(
        self, coro: Coroutine[Any, Any, None], *, cancelled: asyncio.CancelledError | None
    ) -> asyncio.CancelledError | None:
        """Await ``coro`` as a task the caller's cancellation does not interrupt.

        A first cancellation (``cancelled`` if one already landed in an async
        hook) is deferred until the task has finished and returned for the
        caller to re-raise; a second one abandons the wait:
        the task is cancelled (its worker thread keeps running), the cleanup
        counts as abandoned and the cancellation is raised at once. A task
        cancelled from outside (event-loop shutdown) counts as abandoned too.
        A failed task propagates, unless a cancellation is pending, which
        takes precedence (the failure has already been logged).
        """
        task = asyncio.ensure_future(coro)
        cancellation = cancelled
        del cancelled, coro
        while not task.done():
            try:
                await asyncio.wait({task})
            except asyncio.CancelledError as exc:
                # Kept without its traceback: that runs through asyncio.wait(),
                # whose frame on 3.14+ refers back to this task, so the task
                # holding the exception would form a cycle keeping self alive
                # until a cyclic GC pass. It only points at the wait anyway.
                if cancellation is not None:
                    task.cancel()
                    self._cleanup_abandoned = True
                    del cancellation, task
                    raise exc.with_traceback(None) from None
                cancellation = exc.with_traceback(None)
        if task.cancelled():
            self._cleanup_abandoned = True
        # Single-item boxes from here on: no local may still hold the task or
        # an exception once one is raised or returned, or the traceback kept
        # through this frame would form a reference cycle that keeps self
        # alive until a cyclic GC pass.
        task_box, cancel_box = [task], [cancellation]
        del task, cancellation
        failed = task_box[0].cancelled() or task_box[0].exception() is not None
        if cancel_box[0] is not None and failed:
            raise cast(asyncio.CancelledError, cancel_box.pop())
        task_box.pop().result()
        return cancel_box.pop()

    # -- barrier ------------------------------------------------------------

    def _reentrant(self) -> bool:
        """Whether the caller is inside this object's own in-flight cleanup."""
        return self._close_token in _CLOSING.get()

    def _raise_if_barrier_wait_would_deadlock(self) -> None:
        """Refuse to block on the barrier from the closer's own event-loop thread.

        An async closer's cleanup only completes once its loop runs again; a
        blocking wait on that loop's thread would prevent that forever. Must
        be called with ``_state_lock`` held.
        """
        if self._closing_loop is None:
            return
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if running_loop is self._closing_loop:
            raise RuntimeError(
                f"{self.__class__.__name__}.close() called on an event-loop thread "
                "while aclose() is in progress on the same loop — blocking on the "
                "close barrier here would deadlock the loop; use 'await aclose()' "
                "instead."
            )

    def _enter_barrier(self) -> bool:
        """Claim the barrier for a sync ``close()``, or wait for the closer.

        True if the caller is now the closer and must run the cleanup hooks.
        """
        with self._state_lock:
            if self._is_closed or self._reentrant():
                return False
            if not self._closing:
                self._closing = True
                return True
            self._raise_if_barrier_wait_would_deadlock()
        self._closed_event.wait()
        return False

    async def _aenter_barrier(self) -> bool:
        """Claim the barrier for ``aclose()``, or wait for the closer.

        A waiter parks on a future owned by *its own* loop; whoever finishes
        the close — sync or async, on any thread — wakes it with
        ``call_soon_threadsafe``, so loops in other threads are safe.
        """
        loop = asyncio.get_running_loop()
        with self._state_lock:
            if self._is_closed or self._reentrant():
                return False
            if not self._closing:
                self._closing = True
                self._closing_loop = loop
                return True
            waiter: asyncio.Future[None] = loop.create_future()
            self._async_waiters.append((loop, waiter))
        await waiter
        return False

    def _finish_close(self, *, raise_errors: bool) -> None:
        """Mark the object closed and release every waiter, whatever happens.

        ``_release_transient_state()`` runs under the state lock; if it
        raises, the barrier is still released and the error logged; it is
        re-raised only when ``raise_errors``. It is skipped when a sync hook
        was abandoned in its worker thread, since that hook may still use the
        state. The finalizer stays attached after a failed cleanup so a
        leaked resource is still reported at GC.
        """
        waiters: list[_AsyncWaiter] = []
        try:
            with self._state_lock:
                self._is_closed = True
                self._closing = False
                self._closing_loop = None
                waiters, self._async_waiters = self._async_waiters, []
                # An abandoned sync hook may still be using transient state.
                if not self._cleanup_abandoned:
                    self._release_transient_state()
        except Exception as exc:
            self._log_hook_error("_release_transient_state", exc)
            if raise_errors:
                raise
        finally:
            self._closed_event.set()
            for loop, waiter in waiters:
                # RuntimeError: the waiter's loop is already closed.
                with contextlib.suppress(RuntimeError):
                    loop.call_soon_threadsafe(_wake, waiter)
            if not self._leak_state.cleanup_failed:
                self._detach_finalizer()

    @final
    def close(self, *, suppress_errors: bool = False) -> None:
        """Synchronously release managed resources.

        Thread-safe and idempotent. The first caller runs the ``_cleanup()``
        hooks; concurrent callers block until that cleanup has finished, so
        ``close()`` is a barrier — when it returns, cleanup is done. A
        reentrant call from within the closer's own cleanup returns
        immediately. The state lock guards only the brief state transitions;
        cleanup runs outside it so hooks can freely call other methods.

        Raises RuntimeError if called on an event-loop thread while aclose()
        is in flight on that loop (except reentrantly from the closer's own
        cleanup): waiting would deadlock the loop — ``await aclose()`` instead.
        """
        if not self._enter_barrier():
            return
        token = _CLOSING.set(_CLOSING.get() | {self._close_token})
        self._leak_state.cleanup_failed = True  # until every hook has run
        ok = False
        try:
            self._run_cleanup_hooks()
            self._leak_state.cleanup_failed = False
            ok = True
        except BaseException as exc:
            if not isinstance(exc, Exception) or not suppress_errors:
                raise
        finally:
            _CLOSING.reset(token)
            self._finish_close(raise_errors=ok and not suppress_errors)

    @final
    async def aclose(self, *, suppress_errors: bool = False) -> None:
        """Asynchronously release managed resources.

        Same barrier as ``close()``: the first caller runs the ``_acleanup()``
        hooks in its own task and then the ``_cleanup()`` hooks; concurrent
        callers — sibling tasks, other threads, other event loops — wait until
        cleanup has finished. Cancelling the closer interrupts an async hook
        and skips the async hooks after it, but the sync hooks still run;
        while they run in their worker thread the closer keeps waiting
        through a first cancellation and re-raises it once they have
        finished, so ``closed`` never lies. A second cancellation abandons
        the wait (the hooks keep running in the worker, transient state is
        left in place) and the leak report then counts the cleanup as failed.
        """
        if not await self._aenter_barrier():
            return
        token = _CLOSING.set(_CLOSING.get() | {self._close_token})
        ok = False
        try:
            await self._run_acleanup_hooks()
            ok = True
        except BaseException as exc:
            if not isinstance(exc, Exception) or not suppress_errors:
                raise
        finally:
            _CLOSING.reset(token)
            self._finish_close(raise_errors=ok and not suppress_errors)

    def __enter__(self) -> Self:
        """Enter the resource context.

        Subclasses may override to return a different object (e.g. a session
        yielding its client) but must call ``_assert_open()`` first.
        ``__exit__`` remains final, so ``close()`` always runs regardless of
        what ``__enter__`` returned.
        """
        self._assert_open()
        return self

    @final
    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        # Suppress cleanup errors only when an exception is already propagating,
        # so the original exception is not replaced by a cleanup failure.
        self.close(suppress_errors=exc_type is not None)

    async def __aenter__(self) -> Self:
        self._assert_open()
        return self

    @final
    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        # Same rationale as __exit__: preserve the original exception.
        await self.aclose(suppress_errors=exc_type is not None)
