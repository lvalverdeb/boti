"""Database clients and connection pools.

Use case: *Network and service clients* in ``docs/LIFECYCLE_USE_CASES.md``.
Feature shown: ``cleanup_in_worker_thread``. A ``sqlite3`` connection is bound
to the thread that created it, so a resource holding one sets the switch to
False and ``aclose()`` runs ``_cleanup()`` inline on the loop thread, blocking
the loop for as long as the close takes. A pool opened with
``check_same_thread=False`` has no such binding and keeps the default. For
asyncpg, psycopg, motor or redis pools the teardown is a coroutine: see
``channel_holder.py`` for how to make a sync ``close()`` fail loudly there.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import queue
import sqlite3
import tempfile
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from boti.core.lifecycle import LifecycleCore


class SqliteConnection(LifecycleCore):
    """One thread-bound connection, closable from async code."""

    cleanup_in_worker_thread = False

    def __init__(self, path: str = ":memory:") -> None:
        super().__init__()
        self._conn = sqlite3.connect(path)

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> sqlite3.Cursor:
        self._assert_open()
        return self._conn.execute(sql, params)

    def _cleanup(self) -> None:
        self._conn.close()


class WorkerClosedConnection(SqliteConnection):
    """The same connection with the default switch: its aclose() fails."""

    cleanup_in_worker_thread = True


class SqlitePool(LifecycleCore):
    """Connections to one database file, shared across threads.

    Closing them from a worker thread is fine. (Each ``:memory:`` connection
    would be its own database, so a pool needs a file.)
    """

    def __init__(self, path: str, *, size: int = 4) -> None:
        super().__init__()
        self._idle: queue.LifoQueue[sqlite3.Connection] = queue.LifoQueue()
        self._all = [sqlite3.connect(path, check_same_thread=False) for _ in range(size)]
        for conn in self._all:
            self._idle.put(conn)

    @contextlib.contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        self._assert_open()
        conn = self._idle.get(timeout=5)
        try:
            yield conn
        finally:
            self._idle.put(conn)

    def _cleanup(self) -> None:
        for conn in self._all:
            conn.close()


async def demo_thread_bound_connection() -> None:
    conn = SqliteConnection()
    conn.execute("create table t (x)")
    await conn.aclose()  # the hook ran on this thread, so sqlite3 accepted it
    print("SqliteConnection: aclose() ran _cleanup() inline on the loop thread")

    broken = WorkerClosedConnection()
    broken.execute("create table t (x)")
    try:
        await broken.aclose()
    except sqlite3.ProgrammingError as exc:
        print(f"WorkerClosedConnection: aclose() in a worker thread failed: {exc}")
    assert broken.closed, "closed is True after a failed cleanup too"


def demo_pool() -> None:
    pool = SqlitePool(str(Path(tempfile.mkdtemp()) / "pool.db"), size=2)
    with pool.connection() as conn:
        conn.execute("create table hits (n)")
    threads = [threading.Thread(target=_insert, args=(pool,)) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    with pool.connection() as conn:
        print(
            "SqlitePool: rows inserted from 6 threads:",
            conn.execute("select count(*) from hits").fetchone()[0],
        )
    pool.close()


def _insert(pool: SqlitePool) -> None:
    with pool.connection() as conn:
        conn.execute("insert into hits values (1)")
        conn.commit()


def main() -> None:
    logging.basicConfig(level=logging.WARNING)
    # The failed close above is logged with its traceback; keep the demo quiet.
    logging.getLogger("boti.core.lifecycle").setLevel(logging.CRITICAL)
    asyncio.run(demo_thread_bound_connection())
    demo_pool()


if __name__ == "__main__":
    main()
