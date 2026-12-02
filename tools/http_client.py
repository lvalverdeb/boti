"""HTTP client wrapper that owns a connection pool.

Use case: *Network and service clients* in ``docs/LIFECYCLE_USE_CASES.md``.
Feature shown: the close barrier. Several threads share one pool and any of
them may close it; whichever thread's ``close()`` returns first, the pool was
drained exactly once, every other closer waited for that, and every later
``get()`` raises. ``http.client`` stands in for ``httpx``/``urllib3``; the
lifecycle code is the same with those.
"""

from __future__ import annotations

import contextlib
import logging
import queue
import threading
from collections.abc import Iterator
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from boti.core.lifecycle import LifecycleCore


class HttpPool(LifecycleCore):
    """A bounded pool of keep-alive connections to one host."""

    def __init__(self, host: str, port: int, *, size: int = 4) -> None:
        super().__init__()
        self._host, self._port, self.size = host, port, size
        self._idle: queue.LifoQueue[HTTPConnection] = queue.LifoQueue()
        self._all: list[HTTPConnection] = []
        self._grow = threading.Lock()

    @contextlib.contextmanager
    def connection(self) -> Iterator[HTTPConnection]:
        """Lease a connection; refused once the pool is closing or closed."""
        self._assert_open()
        conn = self._acquire()
        try:
            yield conn
        finally:
            self._idle.put(conn)

    def _acquire(self) -> HTTPConnection:
        with contextlib.suppress(queue.Empty):
            return self._idle.get_nowait()
        with self._grow:
            if len(self._all) < self.size:
                conn = HTTPConnection(self._host, self._port, timeout=5)
                self._all.append(conn)
                return conn
        return self._idle.get(timeout=5)

    def get(self, path: str) -> tuple[int, bytes]:
        with self.connection() as conn:
            conn.request("GET", path)
            response = conn.getresponse()
            return response.status, response.read()

    def _cleanup(self) -> None:
        # Runs once, on the first closer's thread; the others are waiting on
        # the barrier and return when this has finished.
        for conn in self._all:
            conn.close()


class _OkHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802 - http.server API
        body = b"ok"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: object) -> None:
        """Keep the demo output to the lifecycle events."""


def main() -> None:
    logging.basicConfig(level=logging.WARNING)
    server = ThreadingHTTPServer(("127.0.0.1", 0), _OkHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    host, port = server.server_address[:2]
    pool = HttpPool(str(host), int(port), size=3)

    statuses: list[int] = []
    requests = [
        threading.Thread(target=lambda: statuses.append(pool.get("/")[0])) for _ in range(8)
    ]
    for thread in requests:
        thread.start()
    for thread in requests:
        thread.join()
    print(
        f"{len(statuses)} requests over at most {pool.size} connections, statuses {set(statuses)}"
    )

    # Three threads race to close the shared pool: one drains it, two wait.
    closers = [threading.Thread(target=pool.close) for _ in range(3)]
    for thread in closers:
        thread.start()
    for thread in closers:
        thread.join()
    assert pool.closed
    try:
        pool.get("/")
    except RuntimeError as exc:
        print(f"after close: {exc}")
    server.shutdown()
    server.server_close()


if __name__ == "__main__":
    main()
