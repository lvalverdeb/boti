"""Hypothesis model of the close protocol: open, closing, closed.

Hypothesis draws the class hierarchy (levels, which define sync/async hooks,
which hooks fail, a reentrant call, ``super()`` chaining, worker thread or
inline, a raising ``_release_transient_state``) and then the order of events:
``close()`` from plain threads, ``aclose()`` from sibling tasks on loop A or
from loop B in another thread, ``close()`` scheduled on a loop thread, and
finally ``settle``, which opens the gate every hook waits at and joins every
caller. The model is checked after every step.

Cancellation is left to ``test_cancellation.py``: it would make the model
non-deterministic.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import os
import threading
from concurrent.futures import Future
from dataclasses import dataclass, field
from typing import Any

import pytest
from _support import TIMEOUT, Caller, Gate, LoopThread, StubLogger, wait_until
from _under_test import LifecycleCore
from hypothesis import HealthCheck, Phase, event, settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, initialize, invariant, precondition, rule

CALLER: contextvars.ContextVar[int | None] = contextvars.ContextVar(
    "lifecycle_caller", default=None
)
REENTRANT_STYLES = ("sync-direct", "async-direct", "async-sync", "child-task", "to_thread")
ASYNC_STYLES = REENTRANT_STYLES[1:]


class HookError(Exception):
    pass


class ReleaseError(Exception):
    pass


@dataclass(frozen=True)
class Config:
    levels: int
    sync_hooks: tuple[bool, ...]  # per level, leaf (0) first; the leaf always has one
    async_hooks: tuple[bool, ...]
    failing: frozenset[tuple[int, str]]
    reentrant: str | None
    chain_super: bool
    worker: bool
    release_raises: bool

    def hooks(self, kind: str) -> list[int]:
        flags = self.sync_hooks if kind == "sync" else self.async_hooks
        return [lvl for lvl in range(self.levels) if flags[lvl]]

    def expected_sequence(self, via: str) -> list[tuple[int, str]]:
        order = [(lvl, "async") for lvl in self.hooks("async")] if via == "aclose" else []
        return order + [(lvl, "sync") for lvl in self.hooks("sync")]

    def expected_errors(self, via: str) -> list[tuple[int, str]]:
        """Failing hooks whose error is logged, in logging order.

        With ``super()`` chaining the whole chain runs inside the leaf's hook,
        so the error of the base-most failing level aborts the levels above
        it and is the only one logged (against the leaf's hook).
        """
        errors: list[tuple[int, str]] = []
        kinds = ["async", "sync"] if via == "aclose" else ["sync"]
        for kind in kinds:
            failing = [lvl for lvl in self.hooks(kind) if (lvl, kind) in self.failing]
            if not failing:
                continue
            errors += (
                [(max(failing), kind)] if self.chain_super else [(lvl, kind) for lvl in failing]
            )
        return errors


@st.composite
def configs(draw: st.DrawFn) -> Config:
    levels = draw(st.integers(1, 3))
    sync_hooks = (True, *(draw(st.booleans()) for _ in range(levels - 1)))
    async_hooks = tuple(draw(st.booleans()) for _ in range(levels))
    hooks = [(lvl, "sync") for lvl in range(levels) if sync_hooks[lvl]]
    hooks += [(lvl, "async") for lvl in range(levels) if async_hooks[lvl]]
    failing = frozenset(h for h in hooks if draw(st.booleans()))
    reentrant = draw(st.sampled_from((None, *REENTRANT_STYLES)))
    if reentrant in ASYNC_STYLES and not async_hooks[0]:
        reentrant = None
    return Config(
        levels=levels,
        sync_hooks=sync_hooks,
        async_hooks=async_hooks,
        failing=failing,
        reentrant=reentrant,
        chain_super=draw(st.booleans()),
        worker=draw(st.booleans()),
        release_raises=draw(st.booleans()),
    )


@dataclass
class Record:
    level: int
    kind: str
    caller: int | None
    thread: int


@dataclass
class Call:
    id: int
    kind: str  # thread-close | A-aclose | B-aclose | A-close | B-close | late-close | late-aclose
    suppress: bool
    future: Future[Any]
    snapshot: dict[str, Any] = field(default_factory=dict)


class CloseMachine(RuleBasedStateMachine):
    def __init__(self) -> None:
        super().__init__()
        self.cfg: Config | None = None
        self.gate = Gate()
        self.log = StubLogger()
        self.records: list[Record] = []
        self.reentrant_returns = 0
        self.calls: list[Call] = []
        self.threads: list[Caller] = []
        self.loops: dict[str, LoopThread] = {}
        self.settled = False
        self.error_types: dict[tuple[int, str], type[HookError]] = {}

    # -- building the object under test ------------------------------------------

    @initialize(cfg=configs())
    def build(self, cfg: Config) -> None:
        self.cfg = cfg
        self.loops = {"A": LoopThread("loop-A").start(), "B": LoopThread("loop-B").start()}
        self.res = self._build_class(cfg)()
        self.res.logger = self.log
        assert self._state() == (False, False, False)

    def _build_class(self, cfg: Config) -> type[LifecycleCore]:
        base: type = LifecycleCore
        for lvl in reversed(range(cfg.levels)):
            holder: list[type] = []
            namespace: dict[str, Any] = {"cleanup_in_worker_thread": cfg.worker}
            if cfg.sync_hooks[lvl]:
                namespace["_cleanup"] = self._sync_hook(lvl, holder)
            if cfg.async_hooks[lvl]:
                namespace["_acleanup"] = self._async_hook(lvl, holder)
            if lvl == 0 and cfg.release_raises:
                namespace["_release_transient_state"] = _raising_release
            base = type(f"L{lvl}", (base,), namespace)
            holder.append(base)
        return base

    def _error_for(self, lvl: int, kind: str) -> type[HookError]:
        key = (lvl, kind)
        if key not in self.error_types:
            self.error_types[key] = type(f"HookError_{kind}{lvl}", (HookError,), {})
        return self.error_types[key]

    def _sync_hook(self, lvl: int, holder: list[type]) -> Any:
        cfg = self.cfg
        assert cfg is not None

        def _cleanup(obj: Any) -> None:
            self.records.append(Record(lvl, "sync", CALLER.get(), threading.get_ident()))
            if lvl == 0 and cfg.reentrant == "sync-direct":
                obj.close()
                self.reentrant_returns += 1
            self.gate.wait()
            if cfg.chain_super:
                super(holder[0], obj)._cleanup()
            if (lvl, "sync") in cfg.failing:
                raise self._error_for(lvl, "sync")(f"sync hook {lvl} failed")

        return _cleanup

    def _async_hook(self, lvl: int, holder: list[type]) -> Any:
        cfg = self.cfg
        assert cfg is not None

        async def _acleanup(obj: Any) -> None:
            self.records.append(Record(lvl, "async", CALLER.get(), threading.get_ident()))
            if lvl == 0 and cfg.reentrant in ASYNC_STYLES:
                await self._reenter(obj, cfg.reentrant)
                self.reentrant_returns += 1
            await self.gate.wait_async()
            if cfg.chain_super:
                await super(holder[0], obj)._acleanup()
            if (lvl, "async") in cfg.failing:
                raise self._error_for(lvl, "async")(f"async hook {lvl} failed")

        return _acleanup

    @staticmethod
    async def _reenter(obj: Any, style: str) -> None:
        if style == "async-direct":
            await obj.aclose()
        elif style == "async-sync":
            obj.close()
        elif style == "child-task":
            await asyncio.gather(obj.aclose())
        else:
            await asyncio.to_thread(obj.close)

    # -- events ------------------------------------------------------------------

    def _new_call(self, kind: str, suppress: bool) -> Call:
        call = Call(id=len(self.calls) + 1, kind=kind, suppress=suppress, future=Future())
        self.calls.append(call)
        return call

    def _finish(self, call: Call, fn: Any) -> None:
        CALLER.set(call.id)
        try:
            result = fn()
        except BaseException as exc:  # noqa: BLE001 - recorded for the model
            call.snapshot = {"closed": self.res.closed, "hooks": len(self.records)}
            call.future.set_exception(exc)
        else:
            call.snapshot = {"closed": self.res.closed, "hooks": len(self.records)}
            call.future.set_result(result)

    async def _afinish(self, call: Call) -> None:
        CALLER.set(call.id)
        try:
            await self.res.aclose(suppress_errors=call.suppress)
        except BaseException as exc:  # noqa: BLE001 - recorded for the model
            call.snapshot = {"closed": self.res.closed, "hooks": len(self.records)}
            call.future.set_exception(exc)
        else:
            call.snapshot = {"closed": self.res.closed, "hooks": len(self.records)}
            call.future.set_result(None)

    @precondition(lambda self: self.cfg is not None)
    @rule(suppress=st.booleans())
    def close_from_a_thread(self, suppress: bool) -> None:
        call = self._new_call("thread-close", suppress)
        thread = Caller(
            lambda: self._finish(call, lambda: self.res.close(suppress_errors=call.suppress)),
            name=f"closer-{call.id}",
        ).start()
        self.threads.append(thread)

    @precondition(lambda self: self.cfg is not None)
    @rule(loop=st.sampled_from("AB"), suppress=st.booleans())
    def aclose_on_a_loop(self, loop: str, suppress: bool) -> None:
        call = self._new_call(f"{loop}-aclose", suppress)
        self.loops[loop].submit(self._afinish(call))

    @precondition(lambda self: self.cfg is not None)
    @rule(loop=st.sampled_from("AB"), suppress=st.booleans())
    def close_on_a_loop_thread(self, loop: str, suppress: bool) -> None:
        call = self._new_call(f"{loop}-close", suppress)
        self.loops[loop].call(
            lambda: self._finish(call, lambda: self.res.close(suppress_errors=call.suppress))
        )

    def _settle(self) -> None:
        """Open the gate, join every caller, check the whole model."""
        self.settled = True
        self.gate.open()
        for call in self.calls:
            with contextlib.suppress(Exception):  # outcomes are checked in _check_settled
                call.future.result(timeout=TIMEOUT)
            assert call.future.done(), f"{call.kind} #{call.id} never returned: deadlock"
        for thread in self.threads:
            thread.join_or_fail()
        self._check_settled()

    def _late_calls(self) -> None:
        """Callers arriving after the close return at once without re-running hooks."""
        before = len(self.records)
        self.res.close()
        self.loops["A"].run(self.res.aclose())
        assert len(self.records) == before, "a late call re-ran hooks"
        assert self._state() == (False, True, True)

    # -- the model ---------------------------------------------------------------

    def _state(self) -> tuple[bool, bool, bool]:
        try:
            self.res._assert_open()
            raises = False
        except RuntimeError:
            raises = True
        return self.res.closing, self.res.closed, raises

    @invariant()
    def states_agree(self) -> None:
        if self.cfg is None:
            return
        if not self.calls:
            assert self._state() == (False, False, False)
            return
        wait_until(lambda: self.records, what="the first caller to reach a hook")
        assert self._state() == (True, False, True)
        closer = self._closer()
        for call in self.calls:
            if self._refused_on_loop_thread(self.cfg, call, closer):
                # The documented refusal: the only way a caller returns mid-close.
                wait_until(call.future.done, what=f"{call.kind} #{call.id} to be refused")
                assert isinstance(call.future.exception(), RuntimeError)
            else:
                assert not call.future.done(), f"{call.kind} #{call.id} returned mid-close"

    def _refused_on_loop_thread(self, cfg: Config, call: Call, closer: Call) -> bool:
        return (
            call.kind in ("A-close", "B-close")
            and closer.kind == f"{call.kind[0]}-aclose"
            and self._loop_was_free(cfg)
        )

    def _closer(self) -> Call:
        callers = {r.caller for r in self.records}
        assert len(callers) == 1, f"hooks ran under several callers: {callers}"
        [closer_id] = callers
        return next(c for c in self.calls if c.id == closer_id)

    def _expected_closer_error(self, cfg: Config, via: str) -> type[Exception] | None:
        errors = cfg.expected_errors(via)
        if errors:
            lvl, kind = errors[0]
            return self._error_for(lvl, kind)
        return ReleaseError if cfg.release_raises else None

    def _loop_was_free(self, cfg: Config) -> bool:
        return bool(cfg.hooks("async")) or cfg.worker

    def _check_settled(self) -> None:
        cfg = self.cfg
        assert cfg is not None
        closer = self._closer()
        via = "aclose" if closer.kind.endswith("aclose") else "close"
        event(f"closer={closer.kind}")
        event(f"callers={len(self.calls)}")
        event(f"levels={cfg.levels} async={len(cfg.hooks('async'))} failing={len(cfg.failing)}")
        event(f"reentrant={cfg.reentrant} chain={cfg.chain_super} worker={cfg.worker}")
        sequence = [(r.level, r.kind) for r in self.records]
        assert sequence == cfg.expected_sequence(via), f"hooks ran {sequence}"
        if cfg.reentrant is not None and (via == "aclose" or cfg.reentrant == "sync-direct"):
            assert self.reentrant_returns == 1, "the reentrant call did not return"
        self._check_errors(cfg, closer, via)
        self._check_threads(cfg, closer, via)
        for call in self.calls:
            self._check_call(cfg, call, closer, via)
        any_hook_failed = bool(cfg.expected_errors(via))
        finalizer = self.res._finalizer
        assert (finalizer is not None and finalizer.alive) == any_hook_failed
        assert not self.res._cleanup_abandoned

    def _check_errors(self, cfg: Config, closer: Call, via: str) -> None:
        expected = [self._error_for(lvl, kind) for lvl, kind in cfg.expected_errors(via)]
        if cfg.release_raises:
            expected.append(ReleaseError)
        assert self.log.error_types == expected, f"logged {self.log.errors}"
        assert all(e.with_traceback for e in self.log.errors)
        assert self.log.warnings == []

    def _check_threads(self, cfg: Config, closer: Call, via: str) -> None:
        loop_thread = self.loops[closer.kind[0]].ident if closer.kind[0] in "AB" else None
        for record in self.records:
            if via == "close" or record.kind == "async":
                continue  # a sync close runs where it is called; async hooks in the task
            on_loop_thread = record.thread == loop_thread
            assert on_loop_thread == (not cfg.worker), f"sync hook {record.level} on wrong thread"

    def _check_call(self, cfg: Config, call: Call, closer: Call, via: str) -> None:
        error = call.future.exception()
        if call is closer:
            expected = None if call.suppress else self._expected_closer_error(cfg, via)
            assert type(error) is expected if expected else error is None, (call, error)
        elif self._refused_on_loop_thread(cfg, call, closer):
            assert isinstance(error, RuntimeError) and "await aclose" in str(error), call
            assert call.snapshot["closed"] is False
            return
        else:
            assert error is None, (call, error)
        assert call.snapshot["closed"] is True, f"{call.kind} #{call.id} returned before closed"
        assert call.snapshot["hooks"] == len(self.records), f"{call.kind} #{call.id} returned early"

    def teardown(self) -> None:
        """Every example ends settled: the gate opens, every caller is joined and
        the whole model is checked; then late callers must return at once."""
        try:
            if self.cfg is not None and self.calls:
                self._settle()
                self._late_calls()
        finally:
            self.gate.open()
            for thread in self.threads:
                thread.join(TIMEOUT)
            for loop in self.loops.values():
                loop.stop()
            if self.cfg is not None:
                self.res._detach_finalizer()


def _raising_release(self: Any) -> None:
    raise ReleaseError("release failed")


_phases = [Phase.explicit, Phase.reuse, Phase.generate, Phase.target, Phase.shrink, Phase.explain]
if os.environ.get("BOTI_LIFECYCLE_NO_SHRINK"):
    # Against a known-bad implementation failures are deadlocks that each take
    # TIMEOUT to surface; do not spend minutes shrinking them.
    _phases = [Phase.generate]

TestCloseProtocol = pytest.mark.defect("protocol")(CloseMachine.TestCase)
TestCloseProtocol.settings = settings(
    max_examples=int(os.environ.get("BOTI_LIFECYCLE_EXAMPLES", "40")),
    stateful_step_count=8,
    deadline=None,
    phases=_phases,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large],
)
