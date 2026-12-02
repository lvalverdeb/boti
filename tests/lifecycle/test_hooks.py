"""Hook dispatch: every class's own hook, exactly once, errors reported and contained."""

from __future__ import annotations

import logging

import pytest
from _support import Caller, Gate, ModuleLogCapture, StubLogger, wait_until
from _under_test import LifecycleCore


class Recording(LifecycleCore):
    logger = None

    def __init__(self) -> None:
        self.calls: list[str] = []
        super().__init__()


# -- hierarchy ----------------------------------------------------------------


@pytest.mark.defect("hook-shadowing")
def test_documenting_stub_in_the_middle_does_not_shadow_base_hook() -> None:
    class Base(Recording):
        def _cleanup(self) -> None:
            self.calls.append("base")

    class Mid(Base):
        def _cleanup(self) -> None:
            """Documents the hook; must not disable Base's."""

    class Leaf(Mid):
        def _cleanup(self) -> None:
            self.calls.append("leaf")

    obj = Leaf()
    obj.close()
    assert obj.calls == ["leaf", "base"]


def test_super_chaining_runs_each_hook_once() -> None:
    class Base(Recording):
        def _cleanup(self) -> None:
            self.calls.append("base")

    class Leaf(Base):
        def _cleanup(self) -> None:
            self.calls.append("leaf")
            super()._cleanup()

    obj = Leaf()
    obj.close()
    assert obj.calls == ["leaf", "base"]


def test_plain_mixin_hook_runs_once_even_when_chained() -> None:
    class PlainMixin:
        def _cleanup(self) -> None:
            self.calls.append("mixin")  # type: ignore[attr-defined]

    class Leaf(PlainMixin, Recording):
        def _cleanup(self) -> None:
            self.calls.append("leaf")
            super()._cleanup()

    obj = Leaf()
    obj.close()
    assert obj.calls == ["leaf", "mixin"]


def test_wrapped_mixin_hook_still_works_on_a_class_that_is_not_a_lifecyclecore() -> None:
    """``__init_subclass__`` wraps a plain mixin's hook when the mixin is first
    combined with ``LifecycleCore``; the same mixin used on its own must keep working."""
    calls: list[str] = []

    class PlainMixin:
        def _cleanup(self) -> None:
            calls.append("mixin")

    class Managed(PlainMixin, Recording):
        pass

    class Standalone(PlainMixin):
        pass

    Managed().close()
    assert calls == ["mixin"]
    Standalone()._cleanup()
    Standalone()._cleanup()
    assert calls == ["mixin", "mixin", "mixin"], "the once guard must be a no-op off LifecycleCore"


@pytest.mark.defect("acleanup-override-drops-cleanup")
async def test_aclose_runs_async_hooks_then_sync_hooks_most_derived_first() -> None:
    class Base(Recording):
        async def _acleanup(self) -> None:
            self.calls.append("base-async")

        def _cleanup(self) -> None:
            self.calls.append("base-sync")

    class Leaf(Base):
        async def _acleanup(self) -> None:
            self.calls.append("leaf-async")

        def _cleanup(self) -> None:
            self.calls.append("leaf-sync")

    obj = Leaf()
    await obj.aclose()
    assert obj.calls == ["leaf-async", "base-async", "leaf-sync", "base-sync"]


async def test_async_hook_chaining_to_super_runs_parent_once() -> None:
    class Base(Recording):
        async def _acleanup(self) -> None:
            self.calls.append("base-async")

    class Leaf(Base):
        async def _acleanup(self) -> None:
            self.calls.append("leaf-async")
            await super()._acleanup()

    obj = Leaf()
    await obj.aclose()
    assert obj.calls == ["leaf-async", "base-async"]


async def test_async_hook_calling_sync_hook_explicitly_runs_it_once() -> None:
    class Explicit(Recording):
        async def _acleanup(self) -> None:
            self._cleanup()

        def _cleanup(self) -> None:
            self.calls.append("sync")

    obj = Explicit()
    await obj.aclose()
    assert obj.calls == ["sync"]


def test_hook_called_before_any_close_is_not_deduplicated() -> None:
    class Plain(Recording):
        def _cleanup(self) -> None:
            self.calls.append("sync")

    obj = Plain()
    obj._cleanup()
    obj.close()
    assert obj.calls == ["sync", "sync"]


def test_hooks_do_not_run_again_on_a_second_close() -> None:
    class Plain(Recording):
        def _cleanup(self) -> None:
            self.calls.append("sync")

    obj = Plain()
    obj.close()
    obj.close()
    assert obj.calls == ["sync"]


async def test_hooks_do_not_run_again_on_aclose_after_close() -> None:
    class Plain(Recording):
        async def _acleanup(self) -> None:
            self.calls.append("async")

        def _cleanup(self) -> None:
            self.calls.append("sync")

    obj = Plain()
    obj.close()
    await obj.aclose()
    assert obj.calls == ["sync"]


# -- failing hooks --------------------------------------------------------------


class _TwoFailing(Recording):
    def __init__(self, logger: StubLogger) -> None:
        super().__init__()
        self.logger = logger  # type: ignore[assignment]


@pytest.mark.defect("error-log-without-traceback")
def test_failing_sync_hook_does_not_stop_others_and_first_error_is_raised(
    stub_logger: StubLogger,
) -> None:
    class Base(_TwoFailing):
        def _cleanup(self) -> None:
            self.calls.append("base")
            raise KeyError("base failed")

    class Leaf(Base):
        def _cleanup(self) -> None:
            self.calls.append("leaf")
            raise ValueError("leaf failed")

    obj = Leaf(stub_logger)
    with pytest.raises(ValueError, match="leaf failed"):
        obj.close()
    assert obj.calls == ["leaf", "base"]
    assert obj.closed
    logged = [(e.msg.rsplit(".", 2)[-2:], e.exc_type) for e in stub_logger.errors]
    assert logged == [(["Leaf", "_cleanup()"], ValueError), (["Base", "_cleanup()"], KeyError)]
    assert all(e.msg.startswith("Error during ") and e.with_traceback for e in stub_logger.errors)
    obj._detach_finalizer()


@pytest.mark.defect("acleanup-override-drops-cleanup")
async def test_failing_async_hook_does_not_stop_later_hooks(stub_logger: StubLogger) -> None:
    class Base(_TwoFailing):
        async def _acleanup(self) -> None:
            self.calls.append("base-async")

        def _cleanup(self) -> None:
            self.calls.append("base-sync")
            raise KeyError("sync failed")

    class Leaf(Base):
        async def _acleanup(self) -> None:
            self.calls.append("leaf-async")
            raise ValueError("async failed")

    obj = Leaf(stub_logger)
    with pytest.raises(ValueError, match="async failed"):
        await obj.aclose()
    assert obj.calls == ["leaf-async", "base-async", "base-sync"]
    assert stub_logger.error_types == [ValueError, KeyError]
    assert [e.msg.rsplit(".", 2)[-2:] for e in stub_logger.errors] == [
        ["Leaf", "_acleanup()"],
        ["Base", "_cleanup()"],
    ]
    obj._detach_finalizer()


@pytest.mark.parametrize("via", ["close", "aclose"])
async def test_suppress_errors_swallows_hook_error_but_still_logs_it(
    stub_logger: StubLogger, via: str
) -> None:
    class Failing(_TwoFailing):
        def _cleanup(self) -> None:
            raise ValueError("cleanup failed")

    obj = Failing(stub_logger)
    if via == "close":
        obj.close(suppress_errors=True)
    else:
        await obj.aclose(suppress_errors=True)
    assert obj.closed
    [error] = stub_logger.errors
    assert error.msg.startswith("Error during ") and error.msg.endswith("Failing._cleanup()")
    assert error.exc_type is ValueError and error.with_traceback
    obj._detach_finalizer()


@pytest.mark.defect("no-module-logger-fallback")
def test_hook_error_without_logger_reaches_module_logger_with_traceback(
    module_log: ModuleLogCapture,
) -> None:
    class Failing(LifecycleCore):
        def _cleanup(self) -> None:
            raise ValueError("cleanup failed")

    obj = Failing()
    obj.close(suppress_errors=True)
    [entry] = module_log.messages("Failing._cleanup()")
    assert entry.levelno == logging.ERROR and entry.exc_type is ValueError
    obj._detach_finalizer()


def test_base_exception_from_hook_propagates_even_with_suppress_errors(
    stub_logger: StubLogger,
) -> None:
    class Interrupted(_TwoFailing):
        def _cleanup(self) -> None:
            self.calls.append("sync")
            raise KeyboardInterrupt

    obj = Interrupted(stub_logger)
    with pytest.raises(KeyboardInterrupt):
        obj.close(suppress_errors=True)
    assert obj.closed, "the barrier must be released even when a BaseException escapes"
    assert stub_logger.errors == [], "BaseExceptions are not cleanup errors"
    obj._detach_finalizer()


# -- _release_transient_state -----------------------------------------------------


class _Releasing(Recording):
    def __init__(self, logger: StubLogger, *, release_error: Exception | None = None) -> None:
        super().__init__()
        self.logger = logger  # type: ignore[assignment]
        self.release_error = release_error
        self.release_saw_closed: bool | None = None

    def _release_transient_state(self) -> None:
        self.calls.append("release")
        self.release_saw_closed = self._is_closed
        if self.release_error is not None:
            raise self.release_error


def test_release_runs_once_after_hooks_atomically_with_the_closed_transition(
    stub_logger: StubLogger,
) -> None:
    class Res(_Releasing):
        def _cleanup(self) -> None:
            self.calls.append("sync")

    obj = Res(stub_logger)
    obj.close()
    obj.close()
    assert obj.calls == ["sync", "release"]
    assert obj.release_saw_closed is True


def test_release_error_reaches_closer_when_hooks_succeeded(stub_logger: StubLogger) -> None:
    obj = _Releasing(stub_logger, release_error=ValueError("release failed"))
    with pytest.raises(ValueError, match="release failed"):
        obj.close()
    assert obj.closed
    [error] = stub_logger.errors
    assert error.msg == "Error during _release_transient_state()"
    assert error.exc_type is ValueError and error.with_traceback
    assert obj._finalizer is None or not obj._finalizer.alive, "cleanup itself did not fail"


@pytest.mark.parametrize("via", ["close", "aclose"])
async def test_release_error_is_logged_but_does_not_replace_hook_error(
    stub_logger: StubLogger, via: str
) -> None:
    class Both(_Releasing):
        def _cleanup(self) -> None:
            raise KeyError("cleanup failed")

    obj = Both(stub_logger, release_error=ValueError("release failed"))
    with pytest.raises(KeyError):
        if via == "close":
            obj.close()
        else:
            await obj.aclose()
    assert stub_logger.error_types == [KeyError, ValueError]
    obj._detach_finalizer()


async def test_release_error_is_swallowed_with_suppress_errors(stub_logger: StubLogger) -> None:
    obj = _Releasing(stub_logger, release_error=ValueError("release failed"))
    await obj.aclose(suppress_errors=True)
    assert obj.closed
    assert stub_logger.error_types == [ValueError]


@pytest.mark.defect("release-error-strands-waiters")
def test_release_error_still_releases_sync_and_async_waiters(
    stub_logger: StubLogger, loop_thread
) -> None:
    gate = Gate()

    class Slow(_Releasing):
        def _cleanup(self) -> None:
            gate.wait()

    obj = Slow(stub_logger, release_error=ValueError("release failed"))
    closer = Caller(obj.close, name="closer").start()
    gate.wait_arrived()
    sync_waiter = Caller(obj.close, snapshot=lambda: obj.closed, name="sync-waiter").start()
    async_waiter = loop_thread.submit(obj.aclose())
    wait_until(lambda: len(obj._async_waiters) == 1, what="the async waiter to park")

    gate.open()
    closer.join_or_fail()
    sync_waiter.join_or_fail()
    assert isinstance(closer.error, ValueError)
    assert sync_waiter.error is None and sync_waiter.snapshot is True
    assert async_waiter.result(timeout=5) is None
    assert obj.closed


def test_hook_may_use_other_methods_because_cleanup_runs_outside_the_state_lock() -> None:
    class Probing(Recording):
        def _cleanup(self) -> None:
            # Another thread must be able to take the state lock mid-hook.
            probe = Caller(lambda: self.closing, name="probe").start()
            probe.join_or_fail()
            self.calls.append(f"closing={probe.result}")

    obj = Probing()
    obj.close()
    assert obj.calls == ["closing=True"]


def test_hooks_see_closing_and_can_be_told_apart_from_other_objects() -> None:
    """A hook of one object may close another object: no false reentrancy."""
    other = Recording()

    class Closer(Recording):
        def _cleanup(self) -> None:
            other.close()
            self.calls.append(f"other-closed={other.closed}")

    obj = Closer()
    obj.close()
    assert obj.calls == ["other-closed=True"]
