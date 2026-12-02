"""The close barrier across threads, sibling tasks and other event loops; reentrancy."""

from __future__ import annotations

import asyncio
import contextvars
import sys
import threading
import weakref
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import thread as cf_thread
from typing import Any

import pytest
from _support import TIMEOUT, WATCH, Caller, Gate, LoopThread, run_in_fresh_loop, wait_until
from _under_test import LifecycleCore


class Gated(LifecycleCore):
    """Blocks its sync hook at ``gate``; records when cleanup finished."""

    logger = None

    def __init__(self, gate: Gate) -> None:
        self.gate = gate
        self.finished = False
        self.runs = 0
        super().__init__()

    def _cleanup(self) -> None:
        self.runs += 1
        self.gate.wait()
        self.finished = True


class AsyncGated(LifecycleCore):
    logger = None

    def __init__(self, gate: Gate) -> None:
        self.gate = gate
        self.finished = False
        self.runs = 0
        super().__init__()

    async def _acleanup(self) -> None:
        self.runs += 1
        await self.gate.wait_async()
        self.finished = True


def _snapshot(obj: Gated | AsyncGated) -> tuple[bool, bool]:
    return obj.finished, obj.closed


# -- waiters return only after cleanup ---------------------------------------------


def test_sync_callers_from_other_threads_return_after_cleanup_finished() -> None:
    gate = Gate()
    obj = Gated(gate)
    closer = Caller(obj.close, snapshot=lambda: _snapshot(obj), name="closer").start()
    gate.wait_arrived()
    waiters = [
        Caller(obj.close, snapshot=lambda: _snapshot(obj), name=f"waiter-{i}").start()
        for i in range(4)
    ]
    assert not any(w.returned.wait(WATCH) for w in waiters), "a waiter returned mid-close"

    gate.open()
    for caller in (closer, *waiters):
        caller.join_or_fail()
        assert caller.error is None
        assert caller.snapshot == (True, True), f"{caller.name} returned before cleanup"
    assert obj.runs == 1


async def test_sibling_tasks_wait_for_the_async_closer() -> None:
    gate = Gate()
    obj = AsyncGated(gate)
    closer = asyncio.create_task(obj.aclose())
    await asyncio.to_thread(gate.wait_arrived)
    siblings = [asyncio.create_task(obj.aclose()) for _ in range(3)]
    await asyncio.sleep(WATCH)
    assert not any(t.done() for t in siblings), "a sibling returned mid-close"

    gate.open()
    await asyncio.wait_for(asyncio.gather(closer, *siblings), TIMEOUT)
    assert obj.finished and obj.closed and obj.runs == 1


async def test_aclose_waits_for_a_sync_closer_on_another_thread() -> None:
    gate = Gate()
    obj = Gated(gate)
    closer = Caller(obj.close, name="closer").start()
    await asyncio.to_thread(gate.wait_arrived)
    waiter = asyncio.create_task(obj.aclose())
    await asyncio.sleep(WATCH)
    assert not waiter.done()

    gate.open()
    await asyncio.wait_for(waiter, TIMEOUT)
    assert obj.finished and obj.closed
    closer.join_or_fail()


async def test_sync_close_from_a_plain_thread_waits_for_the_async_closer() -> None:
    gate = Gate()
    obj = AsyncGated(gate)
    closer = asyncio.create_task(obj.aclose())
    await asyncio.to_thread(gate.wait_arrived)
    waiter = Caller(obj.close, snapshot=lambda: _snapshot(obj), name="sync-waiter").start()
    assert not waiter.returned.wait(WATCH)

    gate.open()
    await asyncio.wait_for(closer, TIMEOUT)
    waiter.join_or_fail()
    assert waiter.error is None and waiter.snapshot == (True, True)


@pytest.mark.defect("cross-loop-lock")
@pytest.mark.parametrize("kind", ["async", "sync"])
def test_aclose_from_other_event_loops_returns_after_cleanup(
    kind: str, loop_thread: LoopThread, other_loop_thread: LoopThread
) -> None:
    gate = Gate()
    obj = (AsyncGated if kind == "async" else Gated)(gate)

    async def close_and_snapshot() -> tuple[bool, bool]:
        await obj.aclose()
        return _snapshot(obj)

    closer = loop_thread.submit(close_and_snapshot())
    gate.wait_arrived()
    others = [other_loop_thread.submit(close_and_snapshot()) for _ in range(2)]
    others.append(loop_thread.submit(close_and_snapshot()))
    wait_until(lambda: len(obj._async_waiters) == 3, what="three async waiters to park")

    gate.open()
    for future in (closer, *others):
        assert future.result(timeout=TIMEOUT) == (True, True)
    assert obj.runs == 1


def test_many_loops_racing_to_close_run_cleanup_once() -> None:
    for round_no in range(10):
        gate = Gate()
        gate.open()
        obj = (AsyncGated if round_no % 2 else Gated)(gate)

        async def close_and_snapshot(obj: Any = obj) -> tuple[bool, bool]:
            await obj.aclose()
            return _snapshot(obj)

        callers = [run_in_fresh_loop(close_and_snapshot) for _ in range(4)]
        for caller in callers:
            caller.join_or_fail()
            assert caller.error is None, caller.error
            assert caller.result == (True, True)
        assert obj.runs == 1


# -- the loop-thread deadlock refusal -------------------------------------------------


async def test_sync_close_from_a_sibling_task_on_the_closer_loop_raises() -> None:
    gate = Gate()
    obj = AsyncGated(gate)
    closer = asyncio.create_task(obj.aclose())
    await asyncio.to_thread(gate.wait_arrived)
    with pytest.raises(RuntimeError, match="await aclose"):
        obj.close()
    assert not obj.finished
    gate.open()
    await asyncio.wait_for(closer, TIMEOUT)
    assert obj.closed


async def test_sync_close_from_the_loop_thread_while_sync_hooks_run_in_the_worker_raises() -> None:
    gate = Gate()
    obj = Gated(gate)
    closer = asyncio.create_task(obj.aclose())
    await asyncio.to_thread(gate.wait_arrived)
    with pytest.raises(RuntimeError, match="await aclose"):
        obj.close()
    gate.open()
    await asyncio.wait_for(closer, TIMEOUT)
    assert obj.closed


def test_sync_close_on_a_different_loop_thread_waits_instead_of_raising(
    loop_thread: LoopThread, other_loop_thread: LoopThread
) -> None:
    gate = Gate()
    obj = AsyncGated(gate)
    closer = loop_thread.submit(obj.aclose())
    gate.wait_arrived()
    waiter = other_loop_thread.call(lambda: (obj.close(), _snapshot(obj))[1])
    assert not waiter.done()
    gate.open()
    assert closer.result(timeout=TIMEOUT) is None
    assert waiter.result(timeout=TIMEOUT) == (True, True)


# -- reentrancy ----------------------------------------------------------------------


class Reentering(LifecycleCore):
    logger = None

    def __init__(self) -> None:
        self.reentered = False
        super().__init__()


def test_close_from_inside_the_sync_hook_returns() -> None:
    class Res(Reentering):
        def _cleanup(self) -> None:
            self.close()
            self.reentered = True

    res = Res()
    closer = Caller(res.close, name="closer").start()
    closer.join_or_fail()
    assert closer.error is None and res.reentered and res.closed


async def test_aclose_from_inside_the_async_hook_returns() -> None:
    class Res(Reentering):
        async def _acleanup(self) -> None:
            await self.aclose()
            self.reentered = True

    res = Res()
    await asyncio.wait_for(res.aclose(), TIMEOUT)
    assert res.reentered and res.closed


async def test_sync_close_from_inside_the_async_hook_returns() -> None:
    class Res(Reentering):
        async def _acleanup(self) -> None:
            self.close()
            self.reentered = True

    res = Res()
    await asyncio.wait_for(res.aclose(), TIMEOUT)
    assert res.reentered and res.closed


async def test_close_from_the_worker_running_the_sync_hook_under_aclose_returns() -> None:
    class Res(Reentering):
        def _cleanup(self) -> None:
            self.close()
            self.reentered = True

    res = Res()
    await asyncio.wait_for(res.aclose(), TIMEOUT)
    assert res.reentered and res.closed


@pytest.mark.defect("child-task-reentrancy-deadlock")
async def test_aclose_from_a_child_task_inside_the_async_hook_returns() -> None:
    class Res(Reentering):
        async def _acleanup(self) -> None:
            async def child() -> None:
                await self.aclose()
                self.reentered = True

            await asyncio.gather(child())

    res = Res()
    await asyncio.wait_for(res.aclose(), TIMEOUT)
    assert res.reentered and res.closed


@pytest.mark.defect("to-thread-reentrancy-deadlock")
async def test_close_from_to_thread_inside_the_async_hook_returns() -> None:
    class Res(Reentering):
        async def _acleanup(self) -> None:
            await asyncio.to_thread(self.close)
            self.reentered = True

    res = Res()
    await asyncio.wait_for(res.aclose(), TIMEOUT)
    assert res.reentered and res.closed


def test_close_from_a_helper_thread_with_a_copied_context_returns() -> None:
    class Res(Reentering):
        def _cleanup(self) -> None:
            ctx = contextvars.copy_context()
            helper = Caller(lambda: ctx.run(self.close), name="helper").start()
            helper.join_or_fail()
            self.reentered = helper.error is None

    res = Res()
    res.close()
    assert res.reentered and res.closed


def test_close_from_a_helper_thread_with_a_fresh_context_waits_for_the_barrier() -> None:
    """Without the closer's context the helper is an ordinary waiter: it must not deadlock
    the closer either, so the hook only checks it is still waiting and lets it go."""
    helper_box: list[Caller] = []

    class Res(Reentering):
        def _cleanup(self) -> None:
            helper = Caller(
                lambda: contextvars.Context().run(self.close),
                snapshot=lambda: self.closed,
                name="helper",
            ).start()
            helper_box.append(helper)
            assert not helper.returned.wait(WATCH), "helper returned before cleanup finished"

    res = Res()
    res.close()
    [helper] = helper_box
    helper.join_or_fail()
    assert helper.error is None and helper.snapshot is True


async def test_nested_event_loop_aclose_inside_the_sync_hook_returns() -> None:
    class Res(Reentering):
        def _cleanup(self) -> None:
            asyncio.run(self.aclose())
            self.reentered = True

    res = Res()
    await asyncio.wait_for(res.aclose(), TIMEOUT)
    assert res.reentered and res.closed


def test_reentrancy_token_is_per_object() -> None:
    other = Reentering()

    class Res(Reentering):
        def _cleanup(self) -> None:
            other.close()
            self.reentered = other.closed

    res = Res()
    res.close()
    assert res.reentered, "closing another object from a hook must really close it"


# -- worker-thread identity is not reentrancy -----------------------------------------


@pytest.mark.defect("reused-worker-false-reentrant")
async def test_close_queued_on_the_reused_worker_thread_waits_for_the_barrier() -> None:
    pool = ThreadPoolExecutor(max_workers=1)
    asyncio.get_running_loop().set_default_executor(pool)
    probes: list[Any] = []

    class SyncOnly(LifecycleCore):
        logger = None

        def _cleanup(self) -> None:
            # Runs on this same thread right after the hook returns.
            probes.append(pool.submit(lambda: (res.close(), res.closed)[1]))

    res = SyncOnly()
    await asyncio.wait_for(res.aclose(), TIMEOUT)
    [probe] = probes
    assert await asyncio.wait_for(asyncio.wrap_future(probe), TIMEOUT) is True
    assert res.closed


class _InheritingPool(ThreadPoolExecutor):
    """Threads inherit the spawner's context, as every thread does on free-threaded
    builds and under ``-X thread_inherit_context=1``. Mirrors the private
    ``_adjust_thread_count`` of 3.13 and 3.14+."""

    def _adjust_thread_count(self) -> None:
        if self._idle_semaphore.acquire(timeout=0):
            return
        if len(self._threads) >= self._max_workers:
            return

        def weakref_cb(_: object, q: Any = self._work_queue) -> None:
            q.put(None)

        ctx = contextvars.copy_context()
        if sys.version_info >= (3, 14):
            args = (weakref.ref(self, weakref_cb), self._create_worker_context(), self._work_queue)
            thread = threading.Thread(target=cf_thread._worker, args=args, context=ctx)
        else:
            args = (
                weakref.ref(self, weakref_cb),
                self._work_queue,
                self._initializer,
                self._initargs,
            )
            thread = threading.Thread(target=ctx.run, args=(cf_thread._worker, *args))
        thread.start()
        self._threads.add(thread)
        cf_thread._threads_queues[thread] = self._work_queue


def _context_inheriting_pool() -> ThreadPoolExecutor:
    if getattr(sys.flags, "thread_inherit_context", 0):
        return ThreadPoolExecutor(max_workers=1)  # the interpreter already does it
    return _InheritingPool(max_workers=1)


@pytest.mark.defect("pool-thread-inherits-token")
async def test_pool_thread_spawned_by_the_close_does_not_inherit_the_token() -> None:
    pool = _context_inheriting_pool()
    asyncio.get_running_loop().set_default_executor(pool)
    probes: list[Any] = []

    class SyncOnly(LifecycleCore):
        logger = None

        def _cleanup(self) -> None:
            probes.append(pool.submit(lambda: (res.close(), res.closed)[1]))

    res = SyncOnly()
    await asyncio.wait_for(res.aclose(), TIMEOUT)  # cold pool: this close spawns the thread
    [probe] = probes
    assert await asyncio.wait_for(asyncio.wrap_future(probe), TIMEOUT) is True


async def test_unrelated_object_closed_on_a_thread_spawned_by_another_close_really_closes() -> None:
    pool = _context_inheriting_pool()
    asyncio.get_running_loop().set_default_executor(pool)
    other = Reentering()

    class SyncOnly(LifecycleCore):
        logger = None

        def _cleanup(self) -> None:
            pass

    res = SyncOnly()
    await asyncio.wait_for(res.aclose(), TIMEOUT)  # spawns the pool thread
    gate = Gate()
    gate.open()
    victim = Gated(gate)
    closed_at_return = await asyncio.wait_for(
        asyncio.get_running_loop().run_in_executor(
            pool, lambda: (victim.close(), victim.closed)[1]
        ),
        TIMEOUT,
    )
    assert closed_at_return is True and victim.runs == 1
    other.close()


# -- waiters on a loop that went away ----------------------------------------------------


def test_closer_survives_a_waiter_whose_loop_was_closed(loop_thread: LoopThread) -> None:
    gate = Gate()
    obj = Gated(gate)
    closer = Caller(obj.close, name="closer").start()
    gate.wait_arrived()
    waiter = loop_thread.submit(obj.aclose())
    wait_until(lambda: len(obj._async_waiters) == 1, what="the async waiter to park")
    loop_thread.stop()  # the waiter's loop is gone; its future can never be woken
    assert waiter.cancelled() or not waiter.done()

    gate.open()
    closer.join_or_fail()
    assert closer.error is None and obj.closed
