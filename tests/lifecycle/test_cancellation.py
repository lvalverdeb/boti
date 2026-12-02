"""Cancelling the async closer: what is interrupted, what still runs, what a second cancel does."""

from __future__ import annotations

import asyncio
import gc
import threading
import weakref

import pytest
from _support import TIMEOUT, WATCH, Caller, Gate, StubLogger, wait_event
from _under_test import LifecycleCore


class Recording(LifecycleCore):
    logger = None

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.released = False
        super().__init__()

    def _release_transient_state(self) -> None:
        self.released = True


def _alive(obj: LifecycleCore) -> bool:
    return obj._finalizer is not None and obj._finalizer.alive


@pytest.mark.defect("cancel-closes-early")
async def test_cancellation_during_the_worker_waits_for_the_sync_hook_then_reraises() -> None:
    gate = Gate()

    class Slow(Recording):
        def _cleanup(self) -> None:
            gate.wait()
            self.calls.append("sync")

    res = Slow()
    closer = asyncio.create_task(res.aclose())
    await asyncio.to_thread(gate.wait_arrived)
    closer.cancel()
    await asyncio.sleep(WATCH)
    assert not closer.done(), "cancelled closer returned while the hook was running"
    assert not res.closed

    gate.open()
    await asyncio.wait({closer}, timeout=TIMEOUT)
    assert closer.cancelled()
    assert res.calls == ["sync"] and res.closed and res.released
    assert not _alive(res), "every hook ran to completion: no leak to report"


async def test_cancellation_in_an_async_hook_skips_later_async_hooks_but_runs_sync_hooks() -> None:
    class Base(Recording):
        async def _acleanup(self) -> None:
            self.calls.append("base-async")

        def _cleanup(self) -> None:
            self.calls.append("sync")

    class Leaf(Base):
        async def _acleanup(self) -> None:
            self.calls.append("leaf-async")
            await asyncio.Event().wait()

    res = Leaf()
    closer = asyncio.create_task(res.aclose())
    await asyncio.sleep(0)
    while res.calls != ["leaf-async"]:
        await asyncio.sleep(0)
    closer.cancel()
    await asyncio.wait({closer}, timeout=TIMEOUT)
    assert closer.cancelled()
    assert res.calls == ["leaf-async", "sync"]
    assert res.closed and res.released
    assert _alive(res), "an interrupted hook means the cleanup did not fully run"
    res._detach_finalizer()


@pytest.mark.parametrize("worker", [True, False])
async def test_cancellation_in_an_async_hook_still_runs_sync_hooks_inline_or_in_worker(
    worker: bool,
) -> None:
    class Res(Recording):
        cleanup_in_worker_thread = worker

        async def _acleanup(self) -> None:
            self.calls.append("async")
            await asyncio.Event().wait()

        def _cleanup(self) -> None:
            self.calls.append(f"sync@{threading.get_ident() == loop_thread}")

    loop_thread = threading.get_ident()
    res = Res()
    closer = asyncio.create_task(res.aclose())
    while res.calls != ["async"]:
        await asyncio.sleep(0)
    closer.cancel()
    await asyncio.wait({closer}, timeout=TIMEOUT)
    assert closer.cancelled()
    assert res.calls == ["async", f"sync@{not worker}"]
    assert res.closed
    res._detach_finalizer()


async def test_second_cancellation_abandons_the_running_sync_hook() -> None:
    gate = Gate()
    finished = threading.Event()

    class Base(Recording):
        def _cleanup(self) -> None:
            self.calls.append("base")

    class Leaf(Base):
        def _cleanup(self) -> None:
            gate.wait()
            super()._cleanup()
            self.calls.append("leaf")
            finished.set()

    res = Leaf()
    closer = asyncio.create_task(res.aclose())
    await asyncio.to_thread(gate.wait_arrived)
    closer.cancel()
    await asyncio.sleep(WATCH)
    assert not closer.done(), "the first cancellation must keep waiting"
    closer.cancel()
    await asyncio.wait({closer}, timeout=TIMEOUT)
    assert closer.cancelled(), "the second cancellation must abandon the wait"
    assert res.closed and res._cleanup_abandoned
    assert not res.released, "transient state released under a still-running hook"
    assert _alive(res)

    gate.open()
    await asyncio.to_thread(wait_event, finished, what="the abandoned hook to finish")
    await asyncio.sleep(WATCH)  # let the dispatcher reach Base after Leaf returned
    assert res.calls == ["base", "leaf"], "the once guard must hold after abandonment"
    res._detach_finalizer()


async def test_second_cancellation_when_the_first_landed_in_an_async_hook() -> None:
    gate = Gate()

    class Res(Recording):
        async def _acleanup(self) -> None:
            self.calls.append("async")
            await asyncio.Event().wait()

        def _cleanup(self) -> None:
            gate.wait()

    res = Res()
    closer = asyncio.create_task(res.aclose())
    while res.calls != ["async"]:
        await asyncio.sleep(0)
    closer.cancel()  # lands in the async hook; the sync hook starts in the worker
    await asyncio.to_thread(gate.wait_arrived)
    assert not closer.done()
    closer.cancel()
    await asyncio.wait({closer}, timeout=TIMEOUT)
    assert closer.cancelled(), "a third cancellation was needed to abandon"
    assert res.closed and res._cleanup_abandoned
    gate.open()
    res._detach_finalizer()


async def test_cancellation_is_not_lost_when_a_sync_hook_fails_and_errors_are_suppressed(
    stub_logger: StubLogger,
) -> None:
    gate = Gate()

    class Failing(Recording):
        def _cleanup(self) -> None:
            gate.wait()
            raise ValueError("hook failed")

    res = Failing()
    res.logger = stub_logger
    closer = asyncio.create_task(res.aclose(suppress_errors=True))
    await asyncio.to_thread(gate.wait_arrived)
    closer.cancel()
    gate.open()
    await asyncio.wait({closer}, timeout=TIMEOUT)
    assert closer.cancelled(), "cancellation swallowed along with the hook error"
    assert res.closed
    assert stub_logger.error_types == [ValueError]
    res._detach_finalizer()


@pytest.mark.parametrize("suppress_errors", [False, True])
async def test_pending_cancellation_wins_over_an_async_hook_error(
    stub_logger: StubLogger, suppress_errors: bool
) -> None:
    gate = Gate()

    class Mixed(Recording):
        async def _acleanup(self) -> None:
            raise OSError("async hook failed")

        def _cleanup(self) -> None:
            gate.wait()

    res = Mixed()
    res.logger = stub_logger
    closer = asyncio.create_task(res.aclose(suppress_errors=suppress_errors))
    await asyncio.to_thread(gate.wait_arrived)
    closer.cancel()
    gate.open()
    await asyncio.wait({closer}, timeout=TIMEOUT)
    assert closer.cancelled(), "cancellation lost or replaced by the hook error"
    assert res.closed
    assert stub_logger.error_types == [OSError]
    res._detach_finalizer()


async def test_hook_error_is_raised_when_no_cancellation_is_pending() -> None:
    class Failing(Recording):
        def _cleanup(self) -> None:
            raise ValueError("hook failed")

    res = Failing()
    with pytest.raises(ValueError, match="hook failed"):
        await res.aclose()
    assert res.closed
    res._detach_finalizer()


async def test_a_hook_raising_cancelled_error_counts_as_a_failed_close() -> None:
    class SelfCancelling(Recording):
        async def _acleanup(self) -> None:
            raise asyncio.CancelledError

        def _cleanup(self) -> None:
            self.calls.append("sync")

    res = SelfCancelling()
    with pytest.raises(asyncio.CancelledError):
        await res.aclose()
    assert res.closed and res.calls == ["sync"]
    assert _alive(res)
    res._detach_finalizer()


async def test_a_cancelled_waiter_does_not_disturb_the_closer() -> None:
    gate = Gate()

    class Slow(Recording):
        async def _acleanup(self) -> None:
            await gate.wait_async()

    res = Slow()
    closer = asyncio.create_task(res.aclose())
    waiter = asyncio.create_task(res.aclose())
    await asyncio.to_thread(gate.wait_arrived)
    while not res._async_waiters:
        await asyncio.sleep(0)
    waiter.cancel()
    await asyncio.wait({waiter}, timeout=TIMEOUT)
    assert waiter.cancelled() and not closer.done()

    gate.open()
    await asyncio.wait_for(closer, TIMEOUT)
    assert res.closed and not _alive(res)


async def test_a_hanging_async_hook_can_be_timed_out_and_the_object_is_closed() -> None:
    class Hanging(Recording):
        async def _acleanup(self) -> None:
            await asyncio.Event().wait()

    res = Hanging()
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(res.aclose(), WATCH)
    assert res.closed and _alive(res)
    res._detach_finalizer()


def test_loop_shutdown_mid_close_counts_as_failed_and_keeps_transient_state() -> None:
    gate = Gate()

    class Slow(Recording):
        def _cleanup(self) -> None:
            gate.wait()

    res = Slow()

    async def main() -> None:
        asyncio.create_task(res.aclose())
        await asyncio.to_thread(gate.wait_arrived)
        # Returning cancels the pending aclose() task; asyncio.run then joins the worker.

    shutdown = Caller(lambda: asyncio.run(main()), name="shutdown").start()
    wait_event(res._closed_event, what="shutdown to mark the object closed")
    assert shutdown.is_alive(), "asyncio.run abandoned the running sync hook"
    assert res.closed and not res.released and res._cleanup_abandoned
    gate.open()
    shutdown.join_or_fail()
    assert shutdown.error is None
    assert _alive(res)
    res._detach_finalizer()


@pytest.mark.parametrize("where", ["async-hook", "sync-hook"])
async def test_cancelled_aclose_does_not_keep_the_object_alive_until_cyclic_gc(where: str) -> None:
    gate = Gate()

    class Slow(LifecycleCore):
        logger = None

        async def _acleanup(self) -> None:
            if where == "async-hook":
                await gate.wait_async()

        def _cleanup(self) -> None:
            if where == "sync-hook":
                gate.wait()

    res = Slow()
    ref = weakref.ref(res)
    closer = asyncio.create_task(res.aclose())
    del res
    await asyncio.to_thread(gate.wait_arrived)
    closer.cancel()
    gate.open()
    await asyncio.wait({closer}, timeout=TIMEOUT)
    assert closer.cancelled()
    await asyncio.sleep(0)  # asyncio.wait() bookkeeping on 3.14 clears next iteration
    gc.disable()
    try:
        del closer
        assert ref() is None, "object survives a cancelled aclose() until a cyclic GC pass"
    finally:
        gc.enable()
