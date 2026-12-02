"""The GC leak warning: when it fires, which logger it reaches, and that it never keeps
the object alive. GC-sensitive tests log to a stub, never through the logging framework."""

from __future__ import annotations

import functools
import gc
import logging
import weakref

import pytest
from _support import ModuleLogCapture, StubLogger
from _under_test import LifecycleCore

UNCLOSED = "garbage collected without being closed"
FAILED = "garbage collected after its cleanup failed"
UNCLOSED_MESSAGE = (
    "{cls} was garbage collected without being closed. "
    "Resources may have leaked. Please use context managers or call .close()."
)
FAILED_MESSAGE = "{cls} was garbage collected after its cleanup failed. Resources may have leaked."


def _collected(ref: weakref.ref[LifecycleCore]) -> bool:
    gc.collect()
    return ref() is None


def _dropped(obj: LifecycleCore) -> bool:
    """For a temporary: drop the only reference and report whether it was collected."""
    ref = weakref.ref(obj)
    del obj
    return _collected(ref)


# -- when it fires -----------------------------------------------------------------


@pytest.mark.defect("logger-captured-at-init")
def test_unclosed_object_warns_through_a_logger_assigned_after_init(
    stub_logger: StubLogger,
) -> None:
    class Late(LifecycleCore):
        pass

    obj = Late()
    obj.logger = stub_logger
    ref = weakref.ref(obj)
    del obj
    assert _collected(ref)
    assert stub_logger.warnings == [UNCLOSED_MESSAGE.format(cls="Late")]


def test_unclosed_object_is_reported_without_a_cyclic_gc_pass(stub_logger: StubLogger) -> None:
    class Plain(LifecycleCore):
        pass

    obj = Plain()
    obj.logger = stub_logger
    gc.disable()
    try:
        del obj  # refcount alone must free it: the finalizer holds no reference back
        assert [w for w in stub_logger.warnings if UNCLOSED in w]
    finally:
        gc.enable()


def test_closed_object_does_not_warn(stub_logger: StubLogger) -> None:
    obj = LifecycleCore()
    obj.logger = stub_logger
    obj.close()
    assert obj._finalizer is not None and not obj._finalizer.alive
    ref = weakref.ref(obj)
    del obj
    assert _collected(ref)
    assert stub_logger.warnings == []


async def test_object_closed_with_aclose_does_not_warn(stub_logger: StubLogger) -> None:
    class Res(LifecycleCore):
        async def _acleanup(self) -> None:
            pass

        def _cleanup(self) -> None:
            pass

    obj = Res()
    obj.logger = stub_logger
    await obj.aclose()
    ref = weakref.ref(obj)
    del obj
    assert _collected(ref)
    assert stub_logger.warnings == []


@pytest.mark.defect("finalizer-detached-after-failure")
@pytest.mark.parametrize("via", ["close", "aclose"])
async def test_failed_cleanup_keeps_the_finalizer_and_reports_at_gc(
    stub_logger: StubLogger, via: str
) -> None:
    class Failing(LifecycleCore):
        def _cleanup(self) -> None:
            raise ValueError("cleanup failed")

    obj = Failing()
    obj.logger = stub_logger
    if via == "close":
        obj.close(suppress_errors=True)
    else:
        await obj.aclose(suppress_errors=True)
    assert obj.closed
    assert obj._finalizer is not None and obj._finalizer.alive
    assert len(stub_logger.errors) == 1
    ref = weakref.ref(obj)
    del obj
    assert _collected(ref)
    assert stub_logger.warnings == [FAILED_MESSAGE.format(cls="Failing")]


def test_warning_fires_once_even_if_the_finalizer_is_poked(stub_logger: StubLogger) -> None:
    obj = LifecycleCore()
    obj.logger = stub_logger
    finalizer = obj._finalizer
    assert finalizer is not None
    ref = weakref.ref(obj)
    del obj
    assert _collected(ref)
    finalizer()  # a finalizer runs at most once
    assert len(stub_logger.warnings) == 1


# -- never keeps the object alive ------------------------------------------------------


def test_finalizer_holds_only_the_leak_holder(stub_logger: StubLogger) -> None:
    obj = LifecycleCore()
    obj.logger = stub_logger
    finalizer = obj._finalizer
    assert finalizer is not None
    peeked = finalizer.peek()
    assert peeked is not None
    _, func, args, kwargs = peeked
    assert func is LifecycleCore._warn_leak
    assert args == (LifecycleCore, obj._leak_state) and kwargs == {}
    obj.close()


def test_self_referencing_object_is_collected_and_reported(stub_logger: StubLogger) -> None:
    class Callback(LifecycleCore):
        def __init__(self) -> None:
            super().__init__()
            self.logger = stub_logger
            self.on_event = self.handle  # bound method: __dict__ refers back to self

        def handle(self) -> None:
            pass

    obj = Callback()
    ref = weakref.ref(obj)
    del obj
    assert _collected(ref), "an object with a self-reference was never collected"
    assert [w for w in stub_logger.warnings if UNCLOSED in w]


def test_leak_holder_never_references_the_object() -> None:
    obj = LifecycleCore()
    state = obj._leak_state
    assert set(type(state).__slots__) == {"cleanup_failed", "logger"}
    assert not hasattr(state, "__dict__")
    obj.close()


# -- which logger --------------------------------------------------------------------


def test_class_level_logger_receives_the_warning() -> None:
    log = StubLogger()

    class Classy(LifecycleCore):
        logger = log  # type: ignore[assignment]

    assert Classy.logger is log
    obj = Classy()
    assert obj.logger is log
    ref = weakref.ref(obj)
    del obj
    assert _collected(ref)
    assert [w for w in log.warnings if w.startswith("Classy was ") and UNCLOSED in w]


def test_class_attribute_logger_assigned_after_class_creation_is_used() -> None:
    log = StubLogger()

    class LateClassy(LifecycleCore):
        pass

    LateClassy.logger = log  # type: ignore[assignment]  # a plain attribute, never rewrapped
    obj = LateClassy()
    assert obj.logger is log
    ref = weakref.ref(obj)
    del obj
    assert _collected(ref)
    assert log.warnings == [UNCLOSED_MESSAGE.format(cls="LateClassy")]


def test_logger_read_before_super_init_returns_the_class_default() -> None:
    class_log = StubLogger()
    seen: list[object] = []

    class Early(LifecycleCore):
        logger = class_log  # type: ignore[assignment]

        def __init__(self) -> None:
            seen.append(self.logger)  # no holder exists yet
            super().__init__()

    class Bare(LifecycleCore):
        def __init__(self) -> None:
            seen.append(self.logger)
            super().__init__()

    Early().close()
    Bare().close()
    assert seen == [class_log, None]


@pytest.mark.parametrize("assign", ["before", "after"])
def test_instance_logger_overrides_the_class_default_for_both_outputs(assign: str) -> None:
    class_log, instance_log = StubLogger(), StubLogger()

    class Defaulted(LifecycleCore):
        logger = class_log  # type: ignore[assignment]

        def __init__(self, *, failing: bool) -> None:
            self.failing = failing
            if assign == "before":
                self.logger = instance_log
            super().__init__()
            if assign == "after":
                self.logger = instance_log

        def _cleanup(self) -> None:
            if self.failing:
                raise ValueError("cleanup failed")

    failing = Defaulted(failing=True)
    failing.close(suppress_errors=True)
    assert instance_log.error_types == [ValueError] and class_log.errors == []
    failing._detach_finalizer()

    collected = _dropped(Defaulted(failing=False))
    assert collected
    assert len(instance_log.warnings) == 1 and class_log.warnings == []


def test_none_assigned_over_a_class_default_sends_both_outputs_to_the_module_logger(
    module_log: ModuleLogCapture,
) -> None:
    class_log = StubLogger()

    class Defaulted(LifecycleCore):
        logger = class_log  # type: ignore[assignment]

        def _cleanup(self) -> None:
            raise ValueError("cleanup failed")

    failing = Defaulted()
    failing.logger = None
    assert failing.logger is None
    failing.close(suppress_errors=True)
    [error] = module_log.messages("_cleanup()")
    assert error.levelno == logging.ERROR and class_log.errors == []
    failing._detach_finalizer()

    module_log.entries.clear()
    leaked = Defaulted()
    leaked.logger = None
    ref = weakref.ref(leaked)
    del leaked
    assert _collected(ref)
    [leak] = module_log.messages(UNCLOSED)
    assert leak.levelno == logging.WARNING and class_log.warnings == []


def test_deleting_the_instance_logger_restores_the_class_default() -> None:
    class_log = StubLogger()

    class Defaulted(LifecycleCore):
        logger = class_log  # type: ignore[assignment]

        def __init__(self) -> None:
            super().__init__()
            self.logger = StubLogger()
            del self.logger

        def _cleanup(self) -> None:
            raise ValueError("cleanup failed")

    failing = Defaulted()
    assert failing.logger is class_log
    failing.close(suppress_errors=True)
    assert class_log.error_types == [ValueError]
    failing._detach_finalizer()
    collected = _dropped(Defaulted())
    assert collected
    assert len(class_log.warnings) == 1


@pytest.mark.defect("no-module-logger-fallback")
def test_without_any_logger_the_module_logger_warns(module_log: ModuleLogCapture) -> None:
    class Bare(LifecycleCore):
        pass

    collected = _dropped(Bare())
    assert collected
    [entry] = module_log.messages("Bare was ")
    assert entry.levelno == logging.WARNING and UNCLOSED in entry.msg


def test_property_logger_cannot_be_read_at_leak_time_so_the_module_logger_warns(
    module_log: ModuleLogCapture,
) -> None:
    class LateProperty(LifecycleCore):
        def __init__(self) -> None:
            super().__init__()
            self.name = "late"

        @property
        def logger(self) -> logging.Logger:  # type: ignore[override]
            return logging.getLogger(f"boti.test.{self.name}")

    obj = LateProperty()
    assert obj.logger.name == "boti.test.late"
    ref = weakref.ref(obj)
    del obj
    assert _collected(ref)
    [entry] = module_log.messages("LateProperty was ")
    assert entry.exc_type is None, "a descriptor logger is skipped cleanly, not by failing"


def test_cached_property_logger_falls_back_to_the_module_logger(
    module_log: ModuleLogCapture,
) -> None:
    class Cached(LifecycleCore):
        @functools.cached_property
        def logger(self) -> logging.Logger:  # type: ignore[override]
            return logging.getLogger("boti.test.cached")

    collected = _dropped(Cached())
    assert collected
    [entry] = module_log.messages("Cached was ")
    assert entry.exc_type is None


def test_a_logger_that_raises_falls_back_to_the_module_logger(
    module_log: ModuleLogCapture,
) -> None:
    class Broken:
        def warning(self, msg: str) -> None:
            raise RuntimeError("logger torn down")

        def error(self, msg: str, *, exc_info: BaseException | None = None) -> None:
            pass

    class WithBroken(LifecycleCore):
        logger = Broken()  # type: ignore[assignment]

    collected = _dropped(WithBroken())
    assert collected
    [entry] = module_log.messages("WithBroken was ")
    assert entry.exc_type is RuntimeError, "the fallback must carry the logger's own failure"


def test_hook_error_log_carries_the_exception(stub_logger: StubLogger) -> None:
    class Failing(LifecycleCore):
        def _cleanup(self) -> None:
            raise ValueError("cleanup failed")

    obj = Failing()
    obj.logger = stub_logger
    obj.close(suppress_errors=True)
    [error] = stub_logger.errors
    assert error.msg.endswith("Failing._cleanup()")
    assert error.exc_type is ValueError and error.with_traceback
    obj._detach_finalizer()
