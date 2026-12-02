# Testing `LifecycleCore`

`src/boti/core/lifecycle.py` is a thread-safe, sync/async close barrier that
most boti resources inherit from. It is intricate concurrency code: earlier
revisions fixed one defect and introduced another, and some defects only
appeared on particular interpreter builds. This directory holds a suite built
so that every claim it makes can be shown to fail when the behaviour is
broken. It is self-contained: it depends on nothing above it in `tests/`.

## The contract under test

Each item below is a promise made by the module's docstrings and comments.
The test files are organised by these groups.

**Barrier** (`test_barrier.py`)

1. The first `close()`/`aclose()` caller runs the hooks; every other caller,
   from any thread, sibling task or other event loop, returns only after
   cleanup has finished.
2. A call from inside the object's own cleanup returns at once: directly,
   from a child task, from an `asyncio.to_thread` worker, from a thread
   started with a copied context, from a nested event loop in a sync hook.
3. `close()` on the closer's own event-loop thread while `aclose()` is in
   flight on that loop raises `RuntimeError` instead of deadlocking; on any
   other thread it waits.
4. A `close()` landing on a pool thread that the close itself spawned is not
   mistaken for reentrant (what free-threaded builds do by default).
5. The reentrancy token is per object: one object's hook may close another.
6. A waiter whose loop has since been closed does not make the closer raise.

**Hooks** (`test_hooks.py`)

7. Every class's own `_cleanup`/`_acleanup` runs, most-derived first, exactly
   once per close, whoever closes and however many callers race. A stub in
   the middle of the hierarchy cannot shadow a base hook; `super()` chaining
   and plain mixins are harmless.
8. Under `aclose()` the async hooks run first, in the caller's task, then the
   sync hooks, in a worker thread unless `cleanup_in_worker_thread` is False.
9. A failing hook is logged with its traceback and does not stop the others;
   the first error is re-raised to the closer once all have run; waiters never
   receive it. `suppress_errors` swallows `Exception`s, not `BaseException`s,
   and still logs.
10. Hooks run outside the state lock, so they may call other methods.
11. The once-per-close guard is inactive before a close starts and stays on
    afterwards, so an abandoned hook chain cannot run a parent twice.
12. `_release_transient_state()` runs once, after the hooks, atomically with
    the closed transition. If it raises, waiters are still released, the error
    is logged, and it reaches the closer only when no hook error is
    propagating and `suppress_errors` was not given. It is skipped after an
    abandoned cleanup.

**State** (`test_state.py`)

13. `closing`, `closed` and `_assert_open()` agree at every stage.
14. Context managers reject a closing or closed object, always close, keep a
    body exception over a cleanup error and raise the cleanup error when the
    body succeeded. A subclass `__enter__` may return another object.
15. `__init__` is cooperative.

**Cancellation** (`test_cancellation.py`)

16. A cancellation in an async hook interrupts it, skips later async hooks,
    still runs the sync hooks and is re-raised afterwards, ahead of any hook
    error. One landing while the worker runs is deferred until the worker has
    finished. `closed` is only True once the hooks have finished.
17. A second cancellation abandons the wait: the closer returns cancelled at
    once, the hook keeps running, transient state is left in place and the
    leak report counts the cleanup as failed.
18. A cancellation is never lost: not under `suppress_errors`, not behind an
    async hook error. Loop shutdown mid-close counts as abandoned. A hook that
    raises `CancelledError` itself counts as a failed close.
19. A cancelled `aclose()` leaves no reference cycle that keeps the object
    alive until a cyclic GC pass.

**Leak warning** (`test_leak_warning.py`)

20. Fires at GC when, and only when, the object was never closed or its
    cleanup failed, with distinct messages. Never after a successful close.
    Never keeps the object alive.
21. The logger is resolved at leak time: instance logger assigned before or
    after `super().__init__()`, class attribute, `None` over a class default,
    `del` restoring the default, a property or `cached_property` (unreadable
    without the instance, so the module logger), a logger whose `warning`
    raises (module logger).

**Thread-bound resources, pickling, runtime** (`test_worker_thread.py`,
`test_pickle.py`, `test_runtime.py`)

22. `cleanup_in_worker_thread = False` closes a default `sqlite3` connection;
    the default fails loudly and keeps the finalizer.
23. `_state_without_runtime()` strips every `_RUNTIME_ATTRS` entry, carries an
    instance logger and never a class one; `_restore_state()` rebuilds fresh
    runtime state, moves the logger into the holder, does not rerun cleanup
    for a closed object and does not mutate the caller's dict.
24. The interpreter is the build the CI job claims (`BOTI_EXPECT_FREE_THREADED`).

## The layers

**Example tests.** One behaviour per test. Events are ordered with a `Gate`
the hooks wait at (`_support.py`), `threading.Event`s and joins with a
deadline; every wait fails at `TIMEOUT` (10 s), so a deadlock in the code
under test is a failed assertion, never a hung session. The only sleeps are
short watches for something that must *not* happen. pytest-timeout is a
backstop, not the mechanism. `gc.collect()` runs before every test so garbage
from an earlier test cannot warn while this one listens. Tests that need an
object collected log to `StubLogger`, which keeps neither records nor
exception objects: a retained traceback would keep the object alive.

**State machine.** `test_statemachine.py` is a Hypothesis
`RuleBasedStateMachine`. Hypothesis draws the configuration (1-3 class
levels, which define sync and async hooks, which fail, a reentrant call of
one of five styles, `super()` chaining, worker thread or inline, a raising
release hook) and then the events: `close()` from plain threads, `aclose()`
from sibling tasks on loop A or from loop B in another thread, `close()`
scheduled on a loop thread. After every step the three state readers must
agree and no caller may have returned, except the documented refusal on the
closer's loop thread. Teardown opens the gate, joins every caller and checks
the model: each hook ran exactly once in the predicted order, every caller
returned after cleanup, the predicted exception reached the closer only,
logged errors match the failing hooks, the finalizer is alive iff a hook
failed, sync hooks ran on the predicted thread, and late callers return at
once. Cancellation is left to the example tests to keep the model
deterministic.

**Control run.** `scripts/lifecycle_control_run.py` runs the suite against
the earliest revision of the module in git history (`e0d7e54`) and requires
every test marked `@pytest.mark.defect(name)` to fail there. It exits
non-zero if one passes. The defect names record which historical bug each
test would catch. Each test runs in its own pytest process with a hard
timeout: on the control revision most failures are deadlocks, and a thread
stuck in an executor would keep a shared interpreter from exiting. A killed
process counts as failed. `--all` reports the whole suite instead (informational),
`--existing` the tests outside this directory that touch the barrier, through
a module swap. Shrinking is disabled for this run.

**Mutation gate.** `scripts/lifecycle_mutation_gate.py` runs mutmut over
`lifecycle.py` with this suite and compares the survivors with
`mutation_baseline.toml`, where every mutant judged equivalent is listed with
its reason. An unreviewed survivor fails the gate. Do not add to the baseline
to make a run pass: a survivor that is not equivalent needs a test.

**CI.** `.github/workflows/lifecycle.yml` runs the suite and the control run
on 3.13, 3.14, 3.14t, 3.15 and 3.15t, and checks the free-threaded jobs
really run without the GIL after the module and its dependencies are
imported. The mutation gate runs on 3.13 only: it measures the tests, not
the interpreter.

## The older tests

`tests/core/test_lifecycle_core.py` and `tests/core/test_lifecycle_pickle.py`
and the close-barrier section of `tests/core/test_lifecycle.py` were measured
against this suite before being removed: together they killed no mutant this
suite misses (84.5% against 92.7%), and every behaviour they checked has a
test here that fails on the control revision or kills a mutant. The one
assertion they made that this suite lacked, that async hooks run in the
caller's task, moved into `test_worker_thread.py`. `tests/core/test_lifecycle.py`
keeps the `ManagedResource` and `FsspecMixin` tests, and
`tests/core/test_agent.py` the `Agent` ones: they test those classes, not the
barrier.

## Running it

```sh
uv run pytest tests/lifecycle                      # the suite
uv run python scripts/lifecycle_control_run.py     # defect tests must fail on e0d7e54
uv run python scripts/lifecycle_control_run.py --all        # whole suite, informational
uv run python scripts/lifecycle_control_run.py --existing   # tests/core, informational
uv sync --group dev --group mutation
uv run python scripts/lifecycle_mutation_gate.py   # takes a while
uv run python scripts/lifecycle_mutation_gate.py --no-run --show
```

Selecting the implementation:

```sh
BOTI_LIFECYCLE_IMPL=boti.core.lifecycle            # default: the installed module
BOTI_LIFECYCLE_IMPL=path/to/lifecycle.py           # a file, loaded without importing boti
```

On an interpreter where boti's dependencies do not install (pyarrow has no
3.15 wheels at the time of writing), install only pytest, pytest-asyncio,
hypothesis and pytest-timeout and run:

```sh
BOTI_LIFECYCLE_IMPL=src/boti/core/lifecycle.py pytest tests/lifecycle --confcutdir=tests/lifecycle
```

Other knobs: `BOTI_LIFECYCLE_EXAMPLES` (state machine examples, default 40),
`BOTI_LIFECYCLE_NO_SHRINK=1` (used by the control run),
`BOTI_EXPECT_FREE_THREADED=0|1` (fails `test_runtime.py` if the GIL state
does not match).

## Traps this suite plans for

- A log handler that retains records keeps a failed object alive through the
  record's traceback. GC-sensitive tests use `StubLogger`.
- pytest's assertion rewriting keeps temporaries alive until the assert has
  been evaluated: `collected = _dropped(X()); assert collected`, never
  `assert _dropped(X())`.
- Sync `close()` callers must never occupy every default-executor thread
  while `aclose()` needs one. Callers here run in their own threads, and the
  async gate parks on a future, not on `to_thread`.
- On free-threaded builds a new thread inherits the context of the code that
  starts it. `test_barrier.py` reproduces that deterministically on standard
  builds with a context-inheriting pool.
- Garbage from one test can warn during the next: `gc.collect()` is an
  autouse fixture.
