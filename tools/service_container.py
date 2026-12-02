"""Application structure: a unit of work, a persisted cache, a request context.

Use case: *Application structure* in ``docs/LIFECYCLE_USE_CASES.md``.
Features shown: a unit of work whose ``close()`` means roll back. ``__exit__``
is final and passes the hooks nothing about the exception, so close cannot
choose between commit and roll back; commit is an explicit call and close
rolls back whatever was not committed. The request context owns a unit of
work and a cache and closes them in reverse order, every child even when one
fails. ``sqlite3`` and a JSON file stand in for the database and the cache
store.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import tempfile
from pathlib import Path
from typing import Any

from boti.core.lifecycle import LifecycleCore


class UnitOfWork(LifecycleCore):
    cleanup_in_worker_thread = False  # sqlite3 connections are thread-bound

    def __init__(self, conn: sqlite3.Connection) -> None:
        super().__init__()
        self._conn = conn
        self.committed = False

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> None:
        self._assert_open()
        self._conn.execute(sql, params)

    def commit(self) -> None:
        self._assert_open()
        self._conn.commit()
        self.committed = True

    def _cleanup(self) -> None:
        if not self.committed:
            self._conn.rollback()


class PersistentCache(LifecycleCore):
    def __init__(self, path: Path) -> None:
        super().__init__()
        self._path = path
        self.data: dict[str, Any] = json.loads(path.read_text()) if path.exists() else {}

    def _cleanup(self) -> None:
        self._path.write_text(json.dumps(self.data))


class RequestContext(LifecycleCore):
    """Per-request owner of a unit of work and a cache."""

    def __init__(self, conn: sqlite3.Connection, cache_path: Path) -> None:
        super().__init__()
        self.uow = UnitOfWork(conn)
        self.cache = PersistentCache(cache_path)
        self._children: list[LifecycleCore] = [self.uow, self.cache]

    def _cleanup(self) -> None:
        errors: list[Exception] = []
        for child in reversed(self._children):
            try:
                child.close()
            except Exception as exc:  # noqa: BLE001 - every child must get its close
                errors.append(exc)
        if errors:
            raise errors[0]


def main() -> None:
    logging.basicConfig(level=logging.WARNING)
    conn = sqlite3.connect(":memory:")
    conn.execute("create table orders (id)")
    cache_path = Path(tempfile.mkdtemp()) / "cache.json"

    with RequestContext(conn, cache_path) as request:
        request.uow.execute("insert into orders values (1)")
        request.uow.commit()
        request.cache.data["last_order"] = 1
    with RequestContext(conn, cache_path) as request:
        request.uow.execute("insert into orders values (2)")  # no commit: rolled back on close
        assert request.cache.data == {"last_order": 1}, "the cache was persisted and reloaded"

    rows = conn.execute("select count(*) from orders").fetchone()[0]
    print(f"orders after two requests: {rows} (the uncommitted one was rolled back)")
    print(f"cache file: {cache_path.read_text()}")
    assert rows == 1


if __name__ == "__main__":
    main()
