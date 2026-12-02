"""Files and storage: a scratch directory, a buffered writer and a lock file.

Use case: *Files and storage* in ``docs/LIFECYCLE_USE_CASES.md``.
Feature shown: where the work goes. Flushing, unlinking and deleting are I/O
and belong in ``_cleanup()``, which runs outside the state lock;
``_release_transient_state()`` runs *under* that lock and is only for
dropping a reference atomically with the closed transition, which is what
``FsspecMixin`` does with its filesystem. Memory-mapped files and shared
memory follow the same split: ``close()``/``unlink()`` in the hook, the
reference drop in the transient-state hook.
"""

from __future__ import annotations

import logging
import os
import tempfile
from pathlib import Path
from typing import IO

from boti.core.lifecycle import LifecycleCore


class ScratchWorkspace(LifecycleCore):
    def __init__(self, prefix: str = "scratch-") -> None:
        super().__init__()
        self._tmp = tempfile.TemporaryDirectory(prefix=prefix)
        self.root = Path(self._tmp.name)
        self._lock_path = self.root / ".lock"
        self._lock_fd = os.open(self._lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        self.writer: IO[str] | None = open(  # noqa: SIM115 - held until _cleanup()
            self.root / "events.log", "w", buffering=1 << 16
        )

    def write(self, line: str) -> None:
        self._assert_open()
        assert self.writer is not None
        self.writer.write(line + "\n")

    def _cleanup(self) -> None:
        # I/O, in the order the resources depend on each other.
        assert self.writer is not None
        self.writer.flush()
        self.writer.close()
        os.close(self._lock_fd)
        self._lock_path.unlink(missing_ok=True)
        self._tmp.cleanup()

    def _release_transient_state(self) -> None:
        self.writer = None  # a reference drop, nothing that can block
        super()._release_transient_state()


def main() -> None:
    logging.basicConfig(level=logging.WARNING)
    with ScratchWorkspace() as ws:
        for i in range(3):
            ws.write(f"event {i}")
        on_disk = (ws.root / "events.log").stat().st_size
        print(
            f"before close: {on_disk} bytes on disk (buffered), lock held: {ws._lock_path.exists()}"
        )
        root = ws.root
    print(f"after close: writer={ws.writer}, directory exists: {root.exists()}")
    assert ws.writer is None and not root.exists()


if __name__ == "__main__":
    main()
