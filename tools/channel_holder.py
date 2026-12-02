"""Holder of a bidirectional channel (a WebSocket, a gRPC channel).

Use case: *Network and service clients* in ``docs/LIFECYCLE_USE_CASES.md``.
Feature shown: an object whose teardown is a coroutine is ``aclose()``-only.
``close()`` runs the ``_cleanup()`` hooks only and skips ``_acleanup()``
without a word, so the sync hook here checks that the stream is already
closing and raises otherwise. The guard cannot repair the mistake (the object
is closed by then and ``aclose()`` returns at once), but it turns a silent
leak into an error at the call site. asyncio streams stand in for
``websockets`` or ``grpc.aio``.
"""

from __future__ import annotations

import asyncio
import logging

from boti.core.lifecycle import LifecycleCore


class Channel(LifecycleCore):
    def __init__(self) -> None:
        super().__init__()
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None

    async def connect(self, host: str, port: int) -> None:
        self._assert_open()
        self._reader, self._writer = await asyncio.open_connection(host, port)

    async def call(self, payload: bytes) -> bytes:
        self._assert_open()
        assert self._reader is not None and self._writer is not None, "connect() first"
        self._writer.write(payload + b"\n")
        await self._writer.drain()
        return await self._reader.readline()

    async def _acleanup(self) -> None:
        if self._writer is not None:
            self._writer.close()
            await self._writer.wait_closed()

    def _cleanup(self) -> None:
        if self._writer is not None and not self._writer.is_closing():
            raise RuntimeError(
                f"{type(self).__name__} still holds an open stream: it must be closed "
                "with 'await aclose()', not close()"
            )


async def _echo(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    while line := await reader.readline():
        writer.write(line)
        await writer.drain()
    writer.close()


async def main() -> None:
    logging.basicConfig(level=logging.WARNING)
    logging.getLogger("boti.core.lifecycle").setLevel(logging.CRITICAL)  # expected hook error
    server = await asyncio.start_server(_echo, "127.0.0.1", 0)
    host, port = server.sockets[0].getsockname()[:2]

    channel = Channel()
    await channel.connect(host, port)
    print("echo:", await channel.call(b"ping"))
    # Three tasks close the shared channel at once: one tears it down, two wait.
    await asyncio.gather(channel.aclose(), channel.aclose(), channel.aclose())
    assert channel.closed

    leaky = Channel()
    await leaky.connect(host, port)
    try:
        leaky.close()
    except RuntimeError as exc:
        print(f"sync close(): {exc}")
    assert leaky.closed, "the object is closed even though the stream is not"
    await leaky.aclose()  # returns at once: already closed, the hooks do not run again
    assert leaky._writer is not None and not leaky._writer.is_closing()
    leaky._writer.close()  # tidy up what the guard could only report
    server.close()
    await server.wait_closed()


if __name__ == "__main__":
    asyncio.run(main())
