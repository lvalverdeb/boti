"""
LifecycleCore in a real hierarchy and a real event loop.

lifecycle_core_standalone.py shows the basics: the close barrier, reentrant
close(), the GC leak warning. This example covers the guarantees that make
close()/aclose() safe once there is more than one class in the hierarchy,
more than one event loop, or a caller that gives up waiting.

Demonstrates:
  - Hook dispatch: every class's own _cleanup()/_acleanup() runs along the
    MRO, most-derived first, exactly once per close. A plain mixin's hook
    runs without super() chaining; overriding _acleanup() does not drop
    _cleanup().
  - `closing` is True while the hooks run, `closed` only afterwards, and
    _assert_open() rejects both.
  - A failing hook does not stop the others; the first error is re-raised
    once all have run, and every failure is logged with its traceback.
  - asyncio.wait_for(obj.aclose(), timeout) interrupts a hanging async hook;
    the sync hooks still run, and the object is reported at GC because its
    cleanup did not complete.
  - A cancellation that lands while the sync hooks run in the worker thread
    is deferred until they finish, so cleanup is never reported done early.
  - cleanup_in_worker_thread = False for thread-bound resources such as a
    default sqlite3 connection.
  - aclose() from event loops in different threads: one cleanup, every
    caller returns when it has finished.
  - Where leak warnings go: an instance logger, a class-level logger, or
    the module logger "boti.core.lifecycle" when there is neither.
"""

from __future__ import annotations

import asyncio
import contextlib
import gc
import logging
import sqlite3
import threading
from collections.abc import Iterator

from boti.core.lifecycle import LifecycleCore


@contextlib.contextmanager
def captured(logger_name: str) -> Iterator[list[str]]:
    """Collect the messages logged on ``logger_name`` instead of printing them."""
    messages: list[str] = []

    class Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            messages.append(record.getMessage())

    log = logging.getLogger(logger_name)
    handler = Capture()
    log.addHandler(handler)
    log.propagate = False
    try:
        yield messages
    finally:
        log.removeHandler(handler)
        log.propagate = True


def example_hooks_along_the_hierarchy() -> None:
    """Each class's own hook runs, most-derived first, with no super() needed."""
    order: list[str] = []

    class Telemetry:
        """A plain mixin: not a LifecycleCore subclass, no super() call."""

        def _cleanup(self) -> None:
            order.append("Telemetry._cleanup")

    class Connection(LifecycleCore):
        def _cleanup(self) -> None:
            order.append("Connection._cleanup")

        async def _acleanup(self) -> None:
            order.append("Connection._acleanup")

    class Service(Telemetry, Connection):
        async def _acleanup(self) -> None:
            # Overrides Connection._acleanup without calling it; it still runs.
            order.append("Service._acleanup")

    asyncio.run(Service().aclose())
    print("  aclose() ran, in order:")
    for name in order:
        print(f"    {name}")
    print("  (async hooks first, then the sync hooks; each class once)")

    order.clear()
    Service().close()
    print(f"  close() runs the sync hooks only: {order}")
    print()


def example_closing_flag() -> None:
    """`closing` covers the window in which the hooks run; `closed` follows."""
    started = threading.Event()
    release = threading.Event()

    class Slow(LifecycleCore):
        def _cleanup(self) -> None:
            started.set()
            release.wait(timeout=5)

    obj = Slow()
    closer = threading.Thread(target=obj.close)
    closer.start()
    started.wait(timeout=5)
    print(f"  during cleanup: closing={obj.closing}, closed={obj.closed}")
    try:
        obj._assert_open()
    except RuntimeError as exc:
        print(f"  _assert_open() during cleanup: RuntimeError({exc})")
    release.set()
    closer.join(timeout=5)
    print(f"  after cleanup:  closing={obj.closing}, closed={obj.closed}")
    print()


def example_failing_hook_does_not_stop_the_others() -> None:
    """Every hook runs; the first failure is re-raised afterwards."""
    ran: list[str] = []

    class Base(LifecycleCore):
        def _cleanup(self) -> None:
            ran.append("Base")

    class Flaky(Base):
        def _cleanup(self) -> None:
            ran.append("Flaky")
            raise OSError("socket already gone")

    with captured("boti.core.lifecycle") as logged:
        obj = Flaky()
        try:
            obj.close()
        except OSError as exc:
            print(f"  re-raised after all hooks ran: {exc!r}")
        print(f"  hooks that ran: {ran}; closed={obj.closed}")
        del obj  # its cleanup failed, so GC reports it too
        gc.collect()
    print("  logged (hook error with traceback, then the GC report):")
    for message in logged:
        print(f"    {message}")
    print()


async def example_timeout_interrupts_a_hanging_async_hook() -> None:
    """wait_for() cancels the async hook; the sync hooks still run."""

    class Hanging(LifecycleCore):
        sync_ran = False

        async def _acleanup(self) -> None:
            await asyncio.Event().wait()  # never finishes

        def _cleanup(self) -> None:
            self.sync_ran = True

    with captured("boti.core.lifecycle") as logged:
        obj = Hanging()
        try:
            await asyncio.wait_for(obj.aclose(), timeout=0.1)
        except TimeoutError:
            print(f"  aclose() timed out; sync hook still ran={obj.sync_ran}, closed={obj.closed}")
        del obj
        gc.collect()
    print(f"  reported at GC because the cleanup was interrupted: {logged}")
    print()


async def example_cancellation_is_deferred_while_sync_hooks_run() -> None:
    """A cancel() during the worker-thread step waits for the hook to finish."""
    started = threading.Event()
    release = threading.Event()

    class Blocking(LifecycleCore):
        done = False

        def _cleanup(self) -> None:
            started.set()
            release.wait(timeout=5)
            self.done = True

    obj = Blocking()
    closer = asyncio.create_task(obj.aclose())
    await asyncio.to_thread(started.wait, 5)
    closer.cancel()
    await asyncio.sleep(0.1)
    print(f"  closer still waiting after cancel() while the hook runs: {not closer.done()}")
    release.set()
    await asyncio.wait({closer}, timeout=5)
    print(
        f"  then the cancellation is re-raised: cancelled={closer.cancelled()}, "
        f"hook finished={obj.done}, closed={obj.closed}"
    )
    print()


async def example_thread_bound_resource() -> None:
    """A default sqlite3 connection must be closed on the thread that made it."""

    class Journal(LifecycleCore):
        def __init__(self) -> None:
            self.db = sqlite3.connect(":memory:")
            super().__init__()

        def _cleanup(self) -> None:
            self.db.close()

    class InlineJournal(Journal):
        cleanup_in_worker_thread = False  # run _cleanup() on the calling thread

    with captured("boti.core.lifecycle") as logged:
        try:
            async with Journal():
                pass
        except sqlite3.ProgrammingError as exc:
            print(f"  default (worker thread) fails loudly: {str(exc)[:60]}...")
    print(f"  logged: {[message.split('(')[0] for message in logged]}")

    async with InlineJournal() as journal:
        journal.db.execute("create table t (x)")
    print(f"  cleanup_in_worker_thread=False: closed={journal.closed} with no error")
    print()


def example_aclose_from_event_loops_in_other_threads() -> None:
    """Three loops close the same object; cleanup runs once, all return."""
    started = threading.Event()
    release = threading.Event()

    class Shared(LifecycleCore):
        cleanups = 0

        def _cleanup(self) -> None:
            started.set()
            release.wait(timeout=5)
            self.cleanups += 1

    obj = Shared()
    results: dict[str, bool] = {}

    def close_from_own_loop(name: str) -> None:
        asyncio.run(obj.aclose())
        results[name] = obj.closed  # True for every caller, closer or waiter

    threads = [threading.Thread(target=close_from_own_loop, args=(f"loop-{i}",)) for i in range(3)]
    for thread in threads:
        thread.start()
    started.wait(timeout=5)
    release.set()
    for thread in threads:
        thread.join(timeout=5)
    print(f"  cleanup ran {obj.cleanups} time(s); callers returned closed: {results}")
    print()


def example_leak_report_routing() -> None:
    """The leak warning goes to the instance logger, else the class logger,
    else the module logger "boti.core.lifecycle"."""

    class Audited(LifecycleCore):
        logger = logging.getLogger("examples.audited")

    with captured("examples.audited") as class_log:
        Audited()
        gc.collect()
    print(f"  class-level logger:  {class_log[0][:50]}...")

    with captured("examples.instance") as instance_log:
        obj = Audited()
        obj.logger = logging.getLogger("examples.instance")
        del obj
        gc.collect()
    print(f"  instance logger:     {instance_log[0][:50]}...")

    class Broken(LifecycleCore):
        def _cleanup(self) -> None:
            raise OSError("flush failed")

    with captured("boti.core.lifecycle") as module_log:
        obj2 = Broken()
        with contextlib.suppress(OSError):
            obj2.close()
        del obj2
        gc.collect()
    print(f"  module logger, after a failed close(): {module_log[-1][:50]}...")
    print()


def main() -> None:
    print("=== LifecycleCore: hooks, cancellation, threads and loggers ===\n")
    print("--- Hook dispatch along the hierarchy ---")
    example_hooks_along_the_hierarchy()
    print("--- closing vs closed ---")
    example_closing_flag()
    print("--- A failing hook does not stop the others ---")
    example_failing_hook_does_not_stop_the_others()
    print("--- Timeout on a hanging async hook ---")
    asyncio.run(example_timeout_interrupts_a_hanging_async_hook())
    print("--- Cancellation deferred while the sync hooks run ---")
    asyncio.run(example_cancellation_is_deferred_while_sync_hooks_run())
    print("--- Thread-bound resource ---")
    asyncio.run(example_thread_bound_resource())
    print("--- aclose() from event loops in other threads ---")
    example_aclose_from_event_loops_in_other_threads()
    print("--- Leak report routing ---")
    example_leak_report_routing()


if __name__ == "__main__":
    main()
