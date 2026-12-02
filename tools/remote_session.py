"""SMTP, FTP and SSH/SFTP sessions: a sync client with a quit() call.

Use case: *Network and service clients* in ``docs/LIFECYCLE_USE_CASES.md``.
Feature shown: ``__enter__`` may return the wrapped client while ``__exit__``
stays final, so ``close()`` runs whatever the ``with`` block was handed. For
the real libraries pass ``connect=lambda: smtplib.SMTP(host)`` with
``quit=smtplib.SMTP.quit``, ``ftplib.FTP`` with ``FTP.quit``, or a paramiko
``SSHClient`` with ``SSHClient.close``. A line-protocol TCP server stands in.
"""

from __future__ import annotations

import logging
import socket
import socketserver
import threading
from collections.abc import Callable

from boti.core.lifecycle import LifecycleCore


class RemoteSession[T](LifecycleCore):
    """Owns one connected client; closing the session quits the client once."""

    def __init__(self, connect: Callable[[], T], quit: Callable[[T], None]) -> None:
        super().__init__()
        self._quit = quit
        self.client = connect()

    def __enter__(self) -> T:
        self._assert_open()
        return self.client

    def _cleanup(self) -> None:
        self._quit(self.client)


class LineClient:
    """Stand-in for smtplib.SMTP / ftplib.FTP: commands get a numbered reply."""

    def __init__(self, address: tuple[str, int]) -> None:
        self._sock = socket.create_connection(address, timeout=5)
        self._file = self._sock.makefile("rwb")

    def command(self, verb: str) -> str:
        self._file.write(f"{verb}\n".encode())
        self._file.flush()
        return self._file.readline().decode().strip()

    def quit(self) -> None:
        reply = self.command("QUIT")
        self._file.close()
        self._sock.close()
        assert reply.startswith("221"), reply


class _Handler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        while line := self.rfile.readline():
            verb = line.decode().strip()
            self.server.seen.append(verb)  # type: ignore[attr-defined]
            if verb == "QUIT":
                self.wfile.write(b"221 bye\n")
                return
            self.wfile.write(b"250 ok\n")


class _Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.seen: list[str] = []


def main() -> None:
    logging.basicConfig(level=logging.WARNING)
    server = _Server()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    address = server.server_address[:2]

    session = RemoteSession(lambda: LineClient((str(address[0]), int(address[1]))), LineClient.quit)
    with session as client:
        print("NOOP ->", client.command("NOOP"))
    assert session.closed
    print("server saw:", server.seen)
    assert server.seen[-1] == "QUIT", "close() quit the client exactly once"
    server.shutdown()
    server.server_close()


if __name__ == "__main__":
    main()
