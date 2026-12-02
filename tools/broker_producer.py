"""Message-broker producer that must flush before closing.

Use case: *Network and service clients* in ``docs/LIFECYCLE_USE_CASES.md``.
Features shown: the async hook runs in the caller's task, and what a
cancelled ``aclose()`` does to it. The flush in ``_acleanup()`` is the thing
``asyncio.wait_for`` interrupts: the buffer keeps its messages, the sync hook
reports them, and the leak report counts the cleanup as failed. The sync hook
also turns a plain ``close()`` of a producer with buffered messages into an
error instead of a silent loss. An in-process queue stands in for Kafka,
RabbitMQ or NATS.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging

from boti.core.lifecycle import LifecycleCore


class Broker:
    """In-process stand-in for a broker client with a publish coroutine."""

    def __init__(self, *, latency: float = 0.0) -> None:
        self.published: list[str] = []
        self._latency = latency

    async def publish(self, batch: list[str]) -> None:
        await asyncio.sleep(self._latency)
        self.published.extend(batch)


class Producer(LifecycleCore):
    """Buffers messages and publishes them in batches; the last batch goes on close."""

    def __init__(self, broker: Broker, *, batch_size: int = 10) -> None:
        super().__init__()
        self._broker = broker
        self._batch_size = batch_size
        self._buffer: list[str] = []

    @property
    def unflushed(self) -> int:
        return len(self._buffer)

    async def send(self, message: str) -> None:
        self._assert_open()
        self._buffer.append(message)
        if len(self._buffer) >= self._batch_size:
            await self.flush()

    async def flush(self) -> None:
        if self._buffer:
            # Clear only after the broker accepted the batch, so a cancelled
            # publish leaves the messages in the buffer, not in limbo.
            await self._broker.publish(list(self._buffer))
            self._buffer.clear()

    async def _acleanup(self) -> None:
        await self.flush()

    def _cleanup(self) -> None:
        if self._buffer:
            raise RuntimeError(
                f"{len(self._buffer)} messages were never flushed: close a Producer "
                "with 'await aclose()' and do not cancel it"
            )


async def demo_clean_close() -> None:
    broker = Broker()
    producer = Producer(broker, batch_size=10)
    for i in range(25):
        await producer.send(f"m{i}")
    await producer.aclose()
    print(f"clean aclose(): published {len(broker.published)}, unflushed {producer.unflushed}")
    assert len(broker.published) == 25


async def demo_cancelled_close() -> None:
    broker = Broker(latency=0.5)
    producer = Producer(broker, batch_size=100)
    for i in range(7):
        await producer.send(f"m{i}")
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(producer.aclose(), timeout=0.05)
    print(
        f"cancelled aclose(): closed={producer.closed}, published {len(broker.published)}, "
        f"unflushed {producer.unflushed} (the leak report will say the cleanup failed)"
    )
    assert producer.closed and producer.unflushed == 7


def demo_sync_close_is_loud() -> None:
    producer = Producer(Broker())
    producer._buffer.append("never sent")  # as if send() had buffered it
    try:
        producer.close()
    except RuntimeError as exc:
        print(f"sync close(): {exc}")


def main() -> None:
    logging.basicConfig(level=logging.WARNING)
    logging.getLogger("boti.core.lifecycle").setLevel(logging.CRITICAL)  # expected hook errors
    asyncio.run(demo_clean_close())
    asyncio.run(demo_cancelled_close())
    demo_sync_close_is_loud()


if __name__ == "__main__":
    main()
