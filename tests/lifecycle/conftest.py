"""Fixtures and hooks for the self-contained ``LifecycleCore`` suite.

This directory depends on nothing above it: run it alone with
``pytest tests/lifecycle --confcutdir tests/lifecycle`` on an interpreter that
has only pytest, pytest-asyncio and hypothesis installed, pointing
``BOTI_LIFECYCLE_IMPL`` at ``src/boti/core/lifecycle.py``.
"""

from __future__ import annotations

import gc
import logging
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))  # for --import-mode=importlib runs

from _support import TIMEOUT, LoopThread, ModuleLogCapture, StubLogger  # noqa: E402
from _under_test import IMPL_SPEC, MODULE_LOGGER_NAME, lifecycle  # noqa: E402

HERE = Path(__file__).parent
# Backstop only: every wait in the suite already fails at TIMEOUT.
PER_TEST_TIMEOUT = TIMEOUT * 6


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "defect(name): fails on the known-bad control revision because of the named defect; "
        "scripts/lifecycle_control_run.py requires every such test to fail there",
    )


def pytest_report_header(config: pytest.Config) -> list[str]:
    gil = getattr(sys, "_is_gil_enabled", lambda: True)()
    return [
        f"LifecycleCore under test: {IMPL_SPEC} ({lifecycle.__file__})",
        f"GIL enabled: {gil}; thread_inherit_context: "
        f"{getattr(sys.flags, 'thread_inherit_context', 'n/a')}",
    ]


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if not config.pluginmanager.hasplugin("timeout"):
        return
    for item in items:
        if HERE in Path(str(item.path)).parents and item.get_closest_marker("timeout") is None:
            item.add_marker(pytest.mark.timeout(PER_TEST_TIMEOUT))


@pytest.fixture(autouse=True)
def _collect_garbage_first() -> Iterator[None]:
    """Objects leaked by an earlier test must not warn while this one listens."""
    gc.collect()
    yield


@pytest.fixture
def stub_logger() -> StubLogger:
    return StubLogger()


@pytest.fixture
def module_log() -> Iterator[ModuleLogCapture]:
    """The module logger's own output, observed before any ancestor handler sees it."""
    logger = logging.getLogger(MODULE_LOGGER_NAME)
    handler = ModuleLogCapture()
    level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    try:
        yield handler
    finally:
        logger.removeHandler(handler)
        logger.setLevel(level)


@pytest.fixture
def loop_thread() -> Iterator[LoopThread]:
    thread = LoopThread().start()
    yield thread
    thread.stop()


@pytest.fixture
def other_loop_thread() -> Iterator[LoopThread]:
    thread = LoopThread(name="other-loop-thread").start()
    yield thread
    thread.stop()
