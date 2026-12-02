"""LLM and embedding API client with pooled connections and a graceful drain.

Use case: *Network and service clients* in ``docs/LIFECYCLE_USE_CASES.md``.
Features shown: ``closing`` and ``_assert_open()``. Once ``aclose()`` has
started, ``_assert_open()`` rejects new requests while the async hook lets
the in-flight ones finish before the pooled connections go. The sync hook
makes a plain ``close()`` fail loudly, since the drain is a coroutine. A
sleep stands in for the model call.
"""

from __future__ import annotations

import asyncio
import logging

from boti.core.lifecycle import LifecycleCore


class LlmClient(LifecycleCore):
    def __init__(self, *, concurrency: int = 2) -> None:
        super().__init__()
        self._slots = asyncio.Semaphore(concurrency)
        self._inflight: set[asyncio.Task[object]] = set()
        self._connections_open = True

    async def complete(self, prompt: str) -> str:
        self._assert_open()  # refuses once closing, not only once closed
        task = asyncio.current_task()
        assert task is not None
        self._inflight.add(task)
        try:
            async with self._slots:
                await asyncio.sleep(0.05)  # the pooled HTTP call
                return f"echo: {prompt}"
        finally:
            self._inflight.discard(task)

    async def _acleanup(self) -> None:
        pending = [task for task in self._inflight if task is not asyncio.current_task()]
        if pending:
            await asyncio.wait(pending)  # drain: let accepted requests finish
        self._connections_open = False  # the pooled client's own aclose() goes here

    def _cleanup(self) -> None:
        if self._connections_open:
            raise RuntimeError(f"{type(self).__name__} must be closed with 'await aclose()'")


async def main() -> None:
    logging.basicConfig(level=logging.WARNING)
    client = LlmClient(concurrency=2)
    requests = [asyncio.create_task(client.complete(f"p{i}")) for i in range(5)]
    await asyncio.sleep(0)  # let them start
    closing = asyncio.create_task(client.aclose())
    await asyncio.sleep(0)
    print("closing:", client.closing, "closed:", client.closed)
    try:
        await client.complete("late request")
    except RuntimeError as exc:
        print(f"request during drain refused: {exc}")
    results = await asyncio.gather(*requests)
    await closing
    print(f"{len(results)} in-flight requests completed before the connections closed")
    assert client.closed and not client._connections_open


if __name__ == "__main__":
    asyncio.run(main())
