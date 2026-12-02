"""Testing: fail a test when a resource is collected without being closed.

Use case: *Testing* in ``docs/LIFECYCLE_USE_CASES.md``.
Feature shown: the leak warning is a log record, not a ``warnings`` warning.
``assert_no_leaks()`` listens on the ``boti.core.lifecycle`` module logger,
forces a collection at the end of the block and fails on any report. It sees
objects without a logger of their own (``skip_logger=True`` for
``ManagedResource`` and ``Agent``), and only objects the test has let go of:
drop the references before the block ends. ``no_leaks`` is the same thing as
a pytest fixture; ``ClosedFake`` is a fake that proves it was closed once.
"""

from __future__ import annotations

import contextlib
import gc
import logging
from collections.abc import Iterator

import pytest

from boti.core.lifecycle import LifecycleCore

_LOGGER = "boti.core.lifecycle"


class _Collector(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


@contextlib.contextmanager
def assert_no_leaks() -> Iterator[list[str]]:
    """Fail if a LifecycleCore object let go of inside the block was never closed."""
    log = logging.getLogger(_LOGGER)
    collector = _Collector()
    previous = log.level
    log.addHandler(collector)
    log.setLevel(logging.WARNING)
    try:
        yield collector.messages
    finally:
        gc.collect()
        log.removeHandler(collector)
        log.setLevel(previous)
    leaks = [m for m in collector.messages if "garbage collected" in m]
    assert not leaks, "leaked resources:\n" + "\n".join(leaks)


@pytest.fixture
def no_leaks() -> Iterator[list[str]]:
    with assert_no_leaks() as messages:
        yield messages


class ClosedFake(LifecycleCore):
    """A fake dependency that records how many times its cleanup ran."""

    def __init__(self) -> None:
        super().__init__()
        self.cleanups = 0

    def _cleanup(self) -> None:
        self.cleanups += 1

    def assert_closed_once(self) -> None:
        assert self.closed and self.cleanups == 1, (self.closed, self.cleanups)


def main() -> None:
    logging.basicConfig(level=logging.CRITICAL)
    with assert_no_leaks():
        fake = ClosedFake()
        with fake:
            pass
        fake.assert_closed_once()
        del fake
    print("closed fake: no leak reported")

    try:
        with assert_no_leaks():
            ClosedFake()  # created and dropped, never closed
    except AssertionError as exc:
        print(f"leaked fake: {exc}")
    else:
        raise SystemExit("the leak was not reported")


if __name__ == "__main__":
    main()
