"""Cloud SDK clients: object storage over fsspec, and a client with close().

Use case: *Network and service clients* in ``docs/LIFECYCLE_USE_CASES.md``.
Feature shown: ``_release_transient_state()`` as ``FsspecMixin`` uses it. The
owned filesystem reference is dropped under the state lock, atomically with
the closed transition, so no thread can observe a closed store that still
exposes a filesystem. I/O does not belong in that hook; an SDK client's
``close()`` goes in ``_cleanup()``. ``fsspec``'s memory filesystem stands in
for an S3 or GCS bucket; a tiny class stands in for an SDK queue client.
"""

from __future__ import annotations

import logging

import fsspec

from boti.core.lifecycle import LifecycleCore
from boti.core.managed_resource import ManagedResource


class ObjectStore(ManagedResource):
    """Bucket client built on ManagedResource: lazy filesystem, dropped on close."""

    def put(self, key: str, data: bytes) -> None:
        self.require_fs().pipe(key, data)

    def get(self, key: str) -> bytes:
        return bytes(self.require_fs().cat(key))


class _SdkQueueClient:
    """Stand-in for an SDK client (SQS, Pub/Sub, Service Bus) with a close()."""

    def __init__(self) -> None:
        self.open = True
        self.sent: list[str] = []

    def send(self, body: str) -> None:
        self.sent.append(body)

    def close(self) -> None:
        self.open = False


class QueueClient(LifecycleCore):
    def __init__(self) -> None:
        super().__init__()
        self._sdk = _SdkQueueClient()

    def send(self, body: str) -> None:
        self._assert_open()
        self._sdk.send(body)

    def _cleanup(self) -> None:
        self._sdk.close()  # network I/O: a cleanup hook, outside the state lock

    @property
    def sdk_open(self) -> bool:
        return self._sdk.open


def main() -> None:
    logging.basicConfig(level=logging.WARNING)
    store = ObjectStore(fs_factory=lambda: fsspec.filesystem("memory"), skip_logger=True)
    store.put("/bucket/report.csv", b"a,b\n1,2\n")
    print("object store read back:", store.get("/bucket/report.csv"))
    assert store.fs is not None
    store.close()
    assert store.fs is None, "the transient-state hook dropped the owned filesystem"
    try:
        store.get("/bucket/report.csv")
    except RuntimeError as exc:
        print(f"after close: {exc}")

    queue = QueueClient()
    queue.send("job-1")
    with queue:
        queue.send("job-2")
    assert queue.closed and not queue.sdk_open
    print("queue client closed its SDK client once; sent", len(queue._sdk.sent), "messages")


if __name__ == "__main__":
    main()
