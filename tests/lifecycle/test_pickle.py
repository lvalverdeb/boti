"""``_state_without_runtime()`` / ``_restore_state()`` and the mixin that applies them."""

from __future__ import annotations

import logging
import pickle

import pytest
from _under_test import LifecycleCore, PicklableLifecycleCoreMixin


class Thing(PicklableLifecycleCoreMixin, LifecycleCore):
    logger = None

    def __init__(self, name: str) -> None:
        self.name = name
        self.cleanup_calls = 0
        super().__init__()

    def _cleanup(self) -> None:
        self.cleanup_calls += 1


class _ClassLoggerStub:
    def __reduce__(self) -> None:  # type: ignore[override]
        raise TypeError("not picklable")

    def warning(self, msg: str) -> None:
        pass

    def error(self, msg: str, *, exc_info: BaseException | None = None) -> None:
        pass


class WithClassLogger(Thing):
    logger = _ClassLoggerStub()  # type: ignore[assignment]


def test_state_without_runtime_strips_every_runtime_attribute() -> None:
    thing = Thing("widget")
    try:
        state = thing._state_without_runtime()
        assert set(state) == {"_is_closed", "name", "cleanup_calls"}
        assert set(LifecycleCore._RUNTIME_ATTRS).isdisjoint(state)
        assert "_closing" not in state and "_leak_state" not in state
    finally:
        thing.close()


def test_roundtrip_rebuilds_independent_runtime_state() -> None:
    thing = Thing("widget")
    try:
        restored = pickle.loads(pickle.dumps(thing))
        try:
            assert restored.name == "widget" and not restored.closed
            assert restored._state_lock is not thing._state_lock
            assert restored._closed_event is not thing._closed_event
            assert restored._close_token is not thing._close_token
            assert restored._finalizer is not None and restored._finalizer.alive
            thing.close()
            assert not restored.closed, "the two barriers are independent"
        finally:
            restored.close()
    finally:
        thing.close()
    assert restored.cleanup_calls == 1 and thing.cleanup_calls == 1


def test_restored_object_is_closable_exactly_once() -> None:
    thing = Thing("widget")
    try:
        restored = pickle.loads(pickle.dumps(thing))
        restored.close()
        restored.close()
        assert restored.closed and restored.cleanup_calls == 1
    finally:
        thing.close()


def test_closed_object_stays_closed_and_does_not_rerun_cleanup() -> None:
    thing = Thing("widget")
    thing.close()
    restored = pickle.loads(pickle.dumps(thing))
    assert restored.closed and restored.cleanup_calls == 1
    assert restored._finalizer is None, "a closed object needs no leak warning"
    restored.close()
    assert restored.cleanup_calls == 1


def test_instance_logger_travels_and_lands_in_the_holder() -> None:
    thing = Thing("widget")
    thing.logger = logging.getLogger("boti.test.pickled")
    try:
        assert thing._state_without_runtime()["logger"] is thing.logger
        restored = pickle.loads(pickle.dumps(thing))
        try:
            assert restored.logger is logging.getLogger("boti.test.pickled")
            assert restored._leak_state.logger is restored.logger
            assert "logger" not in restored.__dict__
        finally:
            restored.close()
    finally:
        thing.close()


def test_class_level_logger_is_not_pickled_and_stays_the_default() -> None:
    thing = WithClassLogger("widget")
    try:
        assert "logger" not in thing._state_without_runtime()
        restored = pickle.loads(pickle.dumps(thing))
        try:
            assert restored.logger is WithClassLogger.logger
        finally:
            restored.close()
    finally:
        thing.close()


def test_restore_state_without_logger_key_leaves_the_class_default() -> None:
    thing = WithClassLogger("widget")
    try:
        restored = WithClassLogger.__new__(WithClassLogger)
        restored._restore_state(thing._state_without_runtime())
        try:
            assert restored.name == "widget" and restored.logger is WithClassLogger.logger
            assert restored._leak_state.logger is not restored.logger
        finally:
            restored.close()
    finally:
        thing.close()


def test_restore_state_does_not_mutate_the_caller_state_dict() -> None:
    thing = Thing("widget")
    try:
        state = thing._state_without_runtime()
        state["logger"] = logging.getLogger("boti.test.restored")
        restored = Thing.__new__(Thing)
        restored._restore_state(state)
        try:
            assert "logger" in state, "the caller's dict must not be popped"
            assert restored.logger is logging.getLogger("boti.test.restored")
        finally:
            restored.close()
    finally:
        thing.close()


def test_bare_lifecyclecore_without_the_mixin_is_not_picklable() -> None:
    class Bare(LifecycleCore):
        logger = None

    obj = Bare()
    try:
        with pytest.raises(Exception):  # noqa: B017 - lock/event/finalizer: TypeError or PicklingError
            pickle.dumps(obj)
    finally:
        obj.close()
