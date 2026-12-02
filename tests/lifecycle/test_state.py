"""``closed``, ``closing`` and ``_assert_open()`` agree; context managers; construction."""

from __future__ import annotations

from typing import Any

import pytest
from _support import Caller, Gate
from _under_test import LifecycleCore


def _state(obj: LifecycleCore) -> tuple[bool, bool, bool]:
    """(closing, closed, _assert_open raises)."""
    try:
        obj._assert_open()
        raises = False
    except RuntimeError as exc:
        assert type(obj).__name__ in str(exc) and "is closed" in str(exc)
        raises = True
    return obj.closing, obj.closed, raises


def test_fresh_object_is_open() -> None:
    obj = LifecycleCore()
    assert _state(obj) == (False, False, False)
    obj.close()


@pytest.mark.defect("no-closing-property")
def test_states_during_hook_after_hooks_and_after_close() -> None:
    seen: dict[str, tuple[bool, bool, bool]] = {}

    class Observe(LifecycleCore):
        def _cleanup(self) -> None:
            seen["in-hook"] = _state(self)

        def _release_transient_state(self) -> None:
            seen["in-release"] = _state(self)

    obj = Observe()
    obj.close()
    assert seen["in-hook"] == (True, False, True)
    assert seen["in-release"] == (False, True, True)
    assert _state(obj) == (False, True, True)


async def test_states_during_async_close_seen_from_a_sibling_task() -> None:
    gate = Gate()

    class Slow(LifecycleCore):
        async def _acleanup(self) -> None:
            await gate.wait_async()

    obj = Slow()
    import asyncio

    closer = asyncio.create_task(obj.aclose())
    await asyncio.to_thread(gate.wait_arrived)
    assert _state(obj) == (True, False, True)
    gate.open()
    await asyncio.wait_for(closer, 5)
    assert _state(obj) == (False, True, True)


def test_states_observed_from_another_thread_mid_close() -> None:
    gate = Gate()

    class Slow(LifecycleCore):
        def _cleanup(self) -> None:
            gate.wait()

    obj = Slow()
    closer = Caller(obj.close, name="closer").start()
    gate.wait_arrived()
    assert _state(obj) == (True, False, True)
    gate.open()
    closer.join_or_fail()
    assert _state(obj) == (False, True, True)


# -- context managers -----------------------------------------------------------


def test_sync_context_manager_closes_and_returns_self() -> None:
    class Res(LifecycleCore):
        def _cleanup(self) -> None:
            self.cleaned = True

    res = Res()
    with res as entered:
        assert entered is res
        assert not res.closed
    assert res.closed and res.cleaned


async def test_async_context_manager_closes_and_returns_self() -> None:
    class Res(LifecycleCore):
        async def _acleanup(self) -> None:
            self.cleaned = True

    res = Res()
    async with res as entered:
        assert entered is res
        assert not res.closed
    assert res.closed and res.cleaned


def test_sync_exit_keeps_the_body_exception_over_a_cleanup_error(stub_logger: Any) -> None:
    class Failing(LifecycleCore):
        def _cleanup(self) -> None:
            raise ValueError("cleanup failed")

    res = Failing()
    res.logger = stub_logger
    with pytest.raises(KeyError), res:
        raise KeyError("body")
    assert res.closed
    assert stub_logger.error_types == [ValueError]
    res._detach_finalizer()


def test_sync_exit_raises_the_cleanup_error_when_the_body_succeeded() -> None:
    class Failing(LifecycleCore):
        logger = None

        def _cleanup(self) -> None:
            raise ValueError("cleanup failed")

    res = Failing()
    with pytest.raises(ValueError, match="cleanup failed"), res:
        pass
    res._detach_finalizer()


async def test_async_exit_keeps_the_body_exception_over_a_cleanup_error(stub_logger: Any) -> None:
    class Failing(LifecycleCore):
        async def _acleanup(self) -> None:
            raise ValueError("cleanup failed")

    res = Failing()
    res.logger = stub_logger
    with pytest.raises(KeyError):
        async with res:
            raise KeyError("body")
    assert res.closed
    assert stub_logger.error_types == [ValueError]
    res._detach_finalizer()


async def test_async_exit_raises_the_cleanup_error_when_the_body_succeeded() -> None:
    class Failing(LifecycleCore):
        logger = None

        async def _acleanup(self) -> None:
            raise ValueError("cleanup failed")

    res = Failing()
    with pytest.raises(ValueError, match="cleanup failed"):
        async with res:
            pass
    res._detach_finalizer()


def test_entering_a_closed_object_raises() -> None:
    res = LifecycleCore()
    res.close()
    with pytest.raises(RuntimeError, match="is closed"), res:
        pass


async def test_async_entering_a_closed_object_raises() -> None:
    res = LifecycleCore()
    res.close()
    with pytest.raises(RuntimeError, match="is closed"):
        async with res:
            pass


def test_entering_a_closing_object_from_its_own_hook_raises() -> None:
    class Res(LifecycleCore):
        def _cleanup(self) -> None:
            with pytest.raises(RuntimeError, match="is closed"), self:
                pass
            self.refused = True

    res = Res()
    res.close()
    assert res.refused


def test_subclass_enter_may_return_another_object_and_exit_still_closes() -> None:
    class Session(LifecycleCore):
        def __enter__(self) -> dict[str, str]:  # type: ignore[override]
            self._assert_open()
            return {"client": "c"}

    res = Session()
    with res as client:
        assert client == {"client": "c"}
    assert res.closed


# -- construction -----------------------------------------------------------------


@pytest.mark.defect("init-not-cooperative")
def test_init_is_cooperative_and_forwards_kwargs() -> None:
    class Tail:
        def __init__(self, *, tag: str, **kwargs: Any) -> None:
            self.tag = tag
            super().__init__(**kwargs)

    class Both(LifecycleCore, Tail):
        pass

    obj = Both(tag="t")
    assert obj.tag == "t"
    obj.close()


def test_runtime_state_exists_right_after_init() -> None:
    obj = LifecycleCore()
    for attr in LifecycleCore._RUNTIME_ATTRS:
        assert hasattr(obj, attr), attr
    assert obj._finalizer is not None and obj._finalizer.alive
    obj.close()
    assert not obj._finalizer.alive


def test_attribute_writes_are_not_slowed_by_the_logger_descriptor() -> None:
    class Managed(LifecycleCore):
        pass

    assert type(Managed).__setattr__ is type.__setattr__
    assert Managed.__setattr__ is object.__setattr__
    obj = Managed()
    assert "_leak_state" in obj.__dict__ or hasattr(obj, "_leak_state")
    obj.close()
