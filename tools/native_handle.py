"""Native resources: file descriptors and a memory map, with leak detection.

Use case: *Hardware and native resources* in ``docs/LIFECYCLE_USE_CASES.md``.
Feature shown: the leak warning. A handle dropped without ``close()`` is
reported when the garbage collector finalises it, on the object's logger or
on the ``boti.core.lifecycle`` module logger when it has none. The warning
reports; it never releases the resource. Handles from C libraries wrapped
with ``ctypes`` or ``cffi`` follow the same shape: the release call in
``_cleanup()``, nothing in ``__del__``.
"""

from __future__ import annotations

import gc
import logging
import mmap
import os
import tempfile

from boti.core.lifecycle import LifecycleCore


class PipeHandle(LifecycleCore):
    def __init__(self) -> None:
        super().__init__()
        self.read_fd, self.write_fd = os.pipe()

    def _cleanup(self) -> None:
        os.close(self.write_fd)
        os.close(self.read_fd)


class MappedFile(LifecycleCore):
    def __init__(self, size: int) -> None:
        super().__init__()
        self._file = tempfile.TemporaryFile()  # noqa: SIM115 - held until _cleanup()
        self._file.truncate(size)
        self.view = mmap.mmap(self._file.fileno(), size)

    def _cleanup(self) -> None:
        self.view.close()
        self._file.close()


class _Collector(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


def main() -> None:
    logging.basicConfig(level=logging.WARNING)
    collector = _Collector()
    logging.getLogger("boti.core.lifecycle").addHandler(collector)

    with MappedFile(4096) as mapped:
        mapped.view[:5] = b"hello"
        print("mapped:", bytes(mapped.view[:5]))
    assert mapped.view.closed

    pipe = PipeHandle()
    os.write(pipe.write_fd, b"x")
    pipe.close()

    leaked = PipeHandle()
    leaked_fds = (leaked.read_fd, leaked.write_fd)
    del leaked  # dropped without close()
    gc.collect()
    print("leak report:", collector.messages)
    assert any(
        "PipeHandle was garbage collected without being closed" in m for m in collector.messages
    )
    for fd in leaked_fds:
        os.close(fd)  # the report does not release anything; the demo does


if __name__ == "__main__":
    main()
