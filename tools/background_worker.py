"""Owners of a worker thread, an asyncio task and a child process.

Use case: *Processes, threads and background work* in
``docs/LIFECYCLE_USE_CASES.md``. Feature shown: what reentrancy detection
does and does not cover. The reentrancy token is a context variable set when
the close starts, so only tasks and threads *spawned by the hooks* inherit it.
A worker that already existed must never call ``close()`` on its owner from
inside: its call is not reentrant, it would wait on the barrier while the
owner's hook waits in ``join()``, and that is a deadlock. The worker watches
``closing`` or a stop signal instead. The thread owner also guards against
joining itself, for the case where the worker is the first and only closer.
"""

from __future__ import annotations

import asyncio
import logging
import subprocess
import sys
import threading

from boti.core.lifecycle import LifecycleCore


class WorkerThreadOwner(LifecycleCore):
    def __init__(self) -> None:
        super().__init__()
        self.ticks = 0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="worker")
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.wait(0.005) and not self.closing:
            self.ticks += 1

    def _cleanup(self) -> None:
        self._stop.set()
        if threading.current_thread() is not self._thread:
            self._thread.join()

    @property
    def worker_alive(self) -> bool:
        return self._thread.is_alive()


class TaskOwner(LifecycleCore):
    def __init__(self) -> None:
        super().__init__()
        self.beats = 0
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        self._assert_open()
        self._task = asyncio.create_task(self._heartbeat())

    async def _heartbeat(self) -> None:
        while True:
            await asyncio.sleep(0.005)
            self.beats += 1

    async def _acleanup(self) -> None:
        if self._task is not None:
            self._task.cancel()
            # asyncio.wait, not 'await task': the task's own cancellation must
            # not be mistaken for a cancellation of this aclose().
            await asyncio.wait({self._task})

    def _cleanup(self) -> None:
        if self._task is not None and not self._task.done():
            raise RuntimeError("the heartbeat task is still running: use 'await aclose()'")


class SubprocessOwner(LifecycleCore):
    def __init__(self) -> None:
        super().__init__()
        self.proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])

    def _cleanup(self) -> None:
        self.proc.terminate()
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()


async def demo_task_owner() -> None:
    owner = TaskOwner()
    owner.start()
    await asyncio.sleep(0.05)
    await owner.aclose()
    print(f"TaskOwner: {owner.beats} heartbeats, task done: {owner._task and owner._task.done()}")


def main() -> None:
    logging.basicConfig(level=logging.WARNING)
    worker = WorkerThreadOwner()
    threading.Event().wait(0.05)
    worker.close()
    print(f"WorkerThreadOwner: {worker.ticks} ticks, worker alive: {worker.worker_alive}")
    assert not worker.worker_alive

    asyncio.run(demo_task_owner())

    child = SubprocessOwner()
    child.close()
    print(f"SubprocessOwner: child exited with {child.proc.returncode}")
    assert child.proc.returncode is not None


if __name__ == "__main__":
    main()
