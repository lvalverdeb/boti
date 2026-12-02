"""Where the sync hooks run under ``aclose()``: worker thread by default, inline on request."""

from __future__ import annotations

import asyncio
import sqlite3
import threading
from typing import Any

import pytest
from _under_test import LifecycleCore


class _Where(LifecycleCore):
    logger = None

    def __init__(self) -> None:
        self.sync_thread: int | None = None
        self.async_thread: int | None = None
        self.async_task: asyncio.Task[Any] | None = None
        super().__init__()

    async def _acleanup(self) -> None:
        self.async_thread = threading.get_ident()
        self.async_task = asyncio.current_task()

    def _cleanup(self) -> None:
        self.sync_thread = threading.get_ident()


async def test_sync_hooks_run_in_a_worker_thread_by_default() -> None:
    obj = _Where()
    await obj.aclose()
    assert obj.async_thread == threading.get_ident()
    assert obj.async_task is asyncio.current_task(), "async hooks must run in the caller's task"
    assert obj.sync_thread is not None and obj.sync_thread != threading.get_ident()


@pytest.mark.defect("no-inline-cleanup-option")
async def test_cleanup_in_worker_thread_false_runs_sync_hooks_on_the_loop_thread() -> None:
    class Inline(_Where):
        cleanup_in_worker_thread = False

    obj = Inline()
    await obj.aclose()
    assert obj.sync_thread == threading.get_ident() == obj.async_thread


def test_plain_close_runs_sync_hooks_on_the_calling_thread() -> None:
    obj = _Where()
    obj.close()
    assert obj.sync_thread == threading.get_ident()
    assert obj.async_thread is None


class _Db(LifecycleCore):
    logger = None

    def __init__(self) -> None:
        self.conn = sqlite3.connect(":memory:")  # bound to the creating thread
        super().__init__()

    def _cleanup(self) -> None:
        self.conn.close()


@pytest.mark.defect("no-inline-cleanup-option")
async def test_thread_bound_resource_closes_inline() -> None:
    class InlineDb(_Db):
        cleanup_in_worker_thread = False

    db = InlineDb()
    await db.aclose()
    assert db.closed
    with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
        db.conn.execute("select 1")
    assert db._finalizer is None or not db._finalizer.alive


async def test_thread_bound_resource_fails_loudly_in_the_worker() -> None:
    db = _Db()
    with pytest.raises(sqlite3.ProgrammingError, match="thread"):
        await db.aclose()
    assert db.closed
    assert db._finalizer is not None and db._finalizer.alive, "leaked connection unreported"
    db.conn.close()
    db._detach_finalizer()


async def test_inline_sync_hooks_block_the_loop_only_for_their_duration() -> None:
    ticks: list[str] = []

    class Inline(LifecycleCore):
        logger = None
        cleanup_in_worker_thread = False

        def _cleanup(self) -> None:
            ticks.append("hook")

    async def ticker() -> None:
        ticks.append("tick")

    obj = Inline()
    task = asyncio.create_task(ticker())
    await obj.aclose()
    await task
    assert ticks == ["hook", "tick"], "the hook ran inline before the loop could run the task"
