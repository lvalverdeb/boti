"""Deterministic concurrency helpers for the ``LifecycleCore`` suite.

Every wait is bounded by ``TIMEOUT`` and a timeout is an assertion failure,
so a deadlock in the code under test shows up as a failed test, never as a
hung session. Nothing here sleeps to order events.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
import time
from collections.abc import Callable, Coroutine
from concurrent.futures import Future
from typing import Any, NamedTuple

TIMEOUT = 10.0
# How long to watch for something that must *not* happen (a waiter returning
# early, a second cancellation being needed). The only sleeps in the suite.
WATCH = 0.05


class LoggedError(NamedTuple):
    msg: str
    exc_type: type[BaseException] | None
    with_traceback: bool


class Captured(NamedTuple):
    levelno: int
    msg: str
    exc_type: type[BaseException] | None


class ModuleLogCapture(logging.Handler):
    """What the module logger emits, seen on that logger itself.

    Attached directly to the module logger so that no handler further up the
    chain can alter the record first (boti's own log filters strip ``exc_info``
    once they have rendered it). Keeps the exception *type* only: a traceback
    would keep a leaked object alive.
    """

    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.entries: list[Captured] = []

    def emit(self, record: logging.LogRecord) -> None:
        exc = record.exc_info
        self.entries.append(Captured(record.levelno, record.getMessage(), exc[0] if exc else None))

    def messages(self, containing: str) -> list[Captured]:
        return [entry for entry in self.entries if containing in entry.msg]


class StubLogger:
    """Record-keeping logger that retains nothing a framework would.

    pytest's log capture keeps every record, and an error record's traceback
    refers to the object, so tests that need the object collected log here.
    Only the exception *type* is kept, for the same reason.
    """

    def __init__(self) -> None:
        self.warnings: list[str] = []
        self.errors: list[LoggedError] = []

    def warning(self, msg: str) -> None:
        self.warnings.append(msg)

    def error(self, msg: str, *, exc_info: BaseException | None = None) -> None:
        exc_type = None if exc_info is None else type(exc_info)
        with_tb = exc_info is not None and exc_info.__traceback__ is not None
        self.errors.append(LoggedError(msg, exc_type, with_tb))

    @property
    def error_types(self) -> list[type[BaseException] | None]:
        return [e.exc_type for e in self.errors]


def wait_until(predicate: Callable[[], bool], *, what: str, timeout: float = TIMEOUT) -> None:
    """Poll ``predicate`` until true; fail the test at the deadline."""
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out after {timeout}s waiting for {what}")
        time.sleep(0.001)


def join(thread: threading.Thread, *, what: str | None = None, timeout: float = TIMEOUT) -> None:
    thread.join(timeout)
    assert not thread.is_alive(), f"{what or thread.name} still running after {timeout}s: deadlock"


def wait_event(event: threading.Event, *, what: str, timeout: float = TIMEOUT) -> None:
    assert event.wait(timeout), f"timed out after {timeout}s waiting for {what}"


class Gate:
    """A barrier a hook waits at until the test opens it.

    Sync hooks call ``wait()``; async hooks ``await wait_async()``, which parks
    on a future of the running loop instead of occupying an executor thread
    (sync ``close()`` callers must never be able to starve ``aclose()`` of the
    worker it needs).
    """

    def __init__(self) -> None:
        self.arrived = threading.Event()
        self._opened = threading.Event()
        self._lock = threading.Lock()
        self._waiters: list[tuple[asyncio.AbstractEventLoop, asyncio.Future[None]]] = []

    @property
    def is_open(self) -> bool:
        return self._opened.is_set()

    def wait(self) -> None:
        self.arrived.set()
        wait_event(self._opened, what="the gate to open")

    async def wait_async(self) -> None:
        self.arrived.set()
        loop = asyncio.get_running_loop()
        future: asyncio.Future[None] = loop.create_future()
        with self._lock:
            if self._opened.is_set():
                return
            self._waiters.append((loop, future))
        await asyncio.wait_for(future, TIMEOUT)

    def open(self) -> None:
        with self._lock:
            self._opened.set()
            waiters, self._waiters = self._waiters, []
        for loop, future in waiters:
            with contextlib.suppress(RuntimeError):  # that loop is already closed
                loop.call_soon_threadsafe(_resolve, future)

    def wait_arrived(self) -> None:
        wait_event(self.arrived, what="a hook to reach the gate")


def _resolve(future: asyncio.Future[None]) -> None:
    if not future.done():
        future.set_result(None)


class Caller(threading.Thread):
    """Runs ``fn`` in a daemon thread; records its outcome and a snapshot at return."""

    def __init__(
        self,
        fn: Callable[[], Any],
        *,
        snapshot: Callable[[], Any] | None = None,
        name: str = "caller",
    ) -> None:
        super().__init__(daemon=True, name=name)
        self._fn = fn
        self._snapshot = snapshot
        self.result: Any = None
        self.error: BaseException | None = None
        self.snapshot: Any = None
        self.returned = threading.Event()

    def run(self) -> None:
        try:
            self.result = self._fn()
        except BaseException as exc:  # noqa: BLE001 - handed to the test thread
            self.error = exc
        finally:
            if self._snapshot is not None:
                self.snapshot = self._snapshot()
            self.returned.set()

    def start(self) -> Caller:
        super().start()
        return self

    def join_or_fail(self, *, timeout: float = TIMEOUT) -> Caller:
        join(self, what=self.name, timeout=timeout)
        return self


class LoopThread:
    """An event loop running in its own daemon thread until ``stop()``."""

    def __init__(self, name: str = "loop-thread") -> None:
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self._run, daemon=True, name=name)
        self._started = threading.Event()

    def _run(self) -> None:
        asyncio.set_event_loop(self.loop)
        self.loop.call_soon(self._started.set)
        self.loop.run_forever()
        self.loop.run_until_complete(self.loop.shutdown_default_executor())
        self.loop.close()

    def start(self) -> LoopThread:
        self.thread.start()
        wait_event(self._started, what=f"{self.thread.name} to start")
        return self

    @property
    def ident(self) -> int | None:
        return self.thread.ident

    def submit(self, coro: Coroutine[Any, Any, Any]) -> Future[Any]:
        return asyncio.run_coroutine_threadsafe(coro, self.loop)

    def run(self, coro: Coroutine[Any, Any, Any], *, timeout: float = TIMEOUT) -> Any:
        return self.submit(coro).result(timeout)

    def call(self, fn: Callable[[], Any]) -> Future[Any]:
        """Run ``fn`` on the loop thread as a plain callback; outcome in the future."""
        future: Future[Any] = Future()

        def wrapper() -> None:
            try:
                future.set_result(fn())
            except BaseException as exc:  # noqa: BLE001 - handed to the test thread
                future.set_exception(exc)

        self.loop.call_soon_threadsafe(wrapper)
        return future

    def stop(self, *, timeout: float = TIMEOUT) -> None:
        if self.loop.is_closed():
            return
        self.loop.call_soon_threadsafe(self.loop.stop)
        join(self.thread, what=self.thread.name, timeout=timeout)


def run_in_fresh_loop(coro_factory: Callable[[], Coroutine[Any, Any, Any]]) -> Caller:
    """``asyncio.run`` the coroutine on a new thread; join with ``join_or_fail``."""
    return Caller(lambda: asyncio.run(coro_factory()), name="fresh-loop").start()
