"""Distributed locks and leases.

Use case: *Distributed coordination* in ``docs/LIFECYCLE_USE_CASES.md``.
Feature shown: what ``closed`` promises and what it does not. A return from
``close()`` means the cleanup has *finished*; only the first closer learns
whether it *succeeded*, because the error is raised to that caller alone and
every waiter returns normally. A lease therefore records the release outcome
on the object so a waiter can check it. An in-process dict stands in for
Redis ``SET NX``, etcd or ZooKeeper.
"""

from __future__ import annotations

import logging
import threading
import time

from boti.core.lifecycle import LifecycleCore


class LockService:
    def __init__(self) -> None:
        self._held: dict[str, str] = {}
        self._lock = threading.Lock()
        self.fail_release = False

    def acquire(self, key: str, owner: str) -> bool:
        with self._lock:
            if key in self._held:
                return False
            self._held[key] = owner
            return True

    def release(self, key: str, owner: str) -> None:
        time.sleep(0.1)  # a network round trip
        if self.fail_release:
            raise ConnectionError("lock service unreachable")
        with self._lock:
            if self._held.get(key) == owner:
                del self._held[key]

    def holder(self, key: str) -> str | None:
        return self._held.get(key)


class Lease(LifecycleCore):
    def __init__(self, service: LockService, key: str, owner: str) -> None:
        # Acquire before the finalizer is attached: a lease that was never
        # held has nothing to report as leaked.
        if not service.acquire(key, owner):
            raise RuntimeError(f"{key} is held by {service.holder(key)}")
        super().__init__()
        self._service, self._key, self._owner = service, key, owner
        self.release_error: BaseException | None = None

    def _cleanup(self) -> None:
        try:
            self._service.release(self._key, self._owner)
        except Exception as exc:
            self.release_error = exc  # what a barrier waiter can inspect
            raise


def _close_recording(lease: Lease, out: dict[str, str], name: str) -> None:
    try:
        lease.close()
        out[name] = "returned normally"
    except ConnectionError as exc:
        out[name] = f"raised {exc!r}"


def main() -> None:
    logging.basicConfig(level=logging.WARNING)
    logging.getLogger("boti.core.lifecycle").setLevel(logging.CRITICAL)  # expected hook error
    service = LockService()
    with Lease(service, "jobs/nightly", owner="worker-1"):
        print("holder while leased:", service.holder("jobs/nightly"))
    print("holder after close:", service.holder("jobs/nightly"))
    assert service.holder("jobs/nightly") is None

    service.fail_release = True
    lease = Lease(service, "jobs/nightly", owner="worker-2")
    out: dict[str, str] = {}
    closer = threading.Thread(target=_close_recording, args=(lease, out, "closer"))
    waiter = threading.Thread(target=_close_recording, args=(lease, out, "waiter"))
    closer.start()
    time.sleep(0.02)
    waiter.start()
    closer.join()
    waiter.join()
    print(f"closer: {out['closer']}; waiter: {out['waiter']}; closed={lease.closed}")
    print(f"what the waiter must check instead: release_error={lease.release_error!r}")
    assert out["waiter"] == "returned normally" and lease.release_error is not None


if __name__ == "__main__":
    main()
