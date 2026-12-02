"""
Agents beyond the basics: supervision, back-pressure, graceful shutdown,
resilience, sandboxed memory and portability.

agent_basics.py shows a single Agent and a flat swarm. Production agents are
rarely that simple: a supervisor owns workers and must close them with
itself, tool calls need a concurrency ceiling and a drain on shutdown, model
calls fail transiently and must stop retrying once the agent is closing,
memory has to stay inside a sandbox, and an agent sometimes has to travel to
a worker process. Everything here is simulated (no model provider is
involved); the shape is what matters.

Demonstrates:
  - A supervisor agent that owns worker agents: fan-out with asyncio.gather,
    fault isolation with return_exceptions, replacing a crashed worker, and
    an _acleanup() that closes every worker concurrently
  - A plain mixin owning tool clients: its _cleanup() runs on close with no
    super() call, because LifecycleCore runs every class's own hook
  - Back-pressure with asyncio.Semaphore and a graceful drain in _acleanup():
    in-flight calls get a grace period, stragglers are cancelled, and the
    caller can still put a hard deadline on aclose() with asyncio.wait_for
  - Retry with exponential backoff that gives up as soon as the agent starts
    closing (_assert_open() inside the loop)
  - An agent whose memory lives in a SecureResource sandbox, with a request
    scoped Logger.bind() so every log line carries the conversation id
  - A picklable agent (PicklableLifecycleCoreMixin) that survives a
    pickle round trip with a fresh close barrier, ready for a process pool
"""

from __future__ import annotations

import asyncio
import contextlib
import gc
import logging
import pickle
import random
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from boti.core import Agent, Logger, SecureResource
from boti.core.lifecycle_pickle import PicklableLifecycleCoreMixin
from boti.core.models import ResourceConfig


class TransientModelError(RuntimeError):
    """A retryable failure from the (simulated) model provider."""


@contextlib.contextmanager
def captured_lifecycle_log() -> Iterator[list[str]]:
    """Collect what LifecycleCore logs for objects without a logger of their own."""
    messages: list[str] = []

    class Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            messages.append(record.getMessage())

    log = logging.getLogger("boti.core.lifecycle")
    handler = Capture()
    log.addHandler(handler)
    log.propagate = False
    try:
        yield messages
    finally:
        log.removeHandler(handler)
        log.propagate = True


class ToolClients:
    """A plain mixin owning tool clients; not a LifecycleCore subclass.

    Its _cleanup() still runs on close(): LifecycleCore runs each class's own
    hook along the MRO, so the mixin needs no super() plumbing.
    """

    def __init__(self, **kwargs: Any) -> None:
        self.tool_clients = {"search": "connected", "calculator": "connected"}
        super().__init__(**kwargs)

    def _cleanup(self) -> None:
        for name in self.tool_clients:
            self.tool_clients[name] = "disconnected"


class WorkerAgent(ToolClients, Agent):
    """Runs one task at a time; a task may crash the worker."""

    def __init__(self, name: str, *, failure_rate: float = 0.0, **kwargs: Any) -> None:
        self.name = name
        self.failure_rate = failure_rate
        self.completed = 0
        super().__init__(**kwargs)

    async def run(self, task: str) -> str:
        self._assert_open()
        await asyncio.sleep(random.uniform(0.005, 0.02))
        if random.random() < self.failure_rate:
            raise RuntimeError(f"{self.name} crashed on {task!r}")
        self.completed += 1
        return f"{self.name}: {task} done"


class SupervisorAgent(Agent):
    """Owns its workers: they are closed with it, concurrently."""

    def __init__(self, worker_count: int, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.workers = [WorkerAgent(f"worker-{i}", failure_rate=0.3) for i in range(worker_count)]
        self.replaced = 0

    async def dispatch(self, tasks: list[str]) -> list[str]:
        """Fan tasks out; a crashed worker is closed and replaced, the rest go on."""
        self._assert_open()
        results = await asyncio.gather(
            *(worker.run(task) for worker, task in zip(self.workers, tasks, strict=True)),
            return_exceptions=True,
        )
        done: list[str] = []
        for index, result in enumerate(results):
            if isinstance(result, BaseException):
                await self.workers[index].aclose()
                self.workers[index] = WorkerAgent(f"worker-{index}r", failure_rate=0.3)
                self.replaced += 1
            else:
                done.append(result)
        return done

    async def _acleanup(self) -> None:
        await asyncio.gather(*(worker.aclose() for worker in self.workers))


async def example_supervisor_owns_workers() -> None:
    random.seed(7)
    async with SupervisorAgent(worker_count=4, skip_logger=True) as supervisor:
        for round_number in range(3):
            done = await supervisor.dispatch([f"r{round_number}-t{i}" for i in range(4)])
            replaced = supervisor.replaced
            print(f"  round {round_number}: {len(done)} done, workers replaced so far: {replaced}")
        workers = supervisor.workers
    all_closed = all(worker.closed for worker in workers)
    print(f"  supervisor closed={supervisor.closed}; all workers closed={all_closed}")
    print(f"  mixin hook ran on close: tool clients={workers[0].tool_clients}")
    print()


class RateLimitedAgent(Agent):
    """At most `max_concurrency` tool calls in flight; drains them on close."""

    def __init__(self, *, max_concurrency: int, drain_grace: float, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._slots = asyncio.Semaphore(max_concurrency)
        self._inflight: set[asyncio.Task[str]] = set()
        self.drain_grace = drain_grace
        self.running = 0
        self.peak = 0
        self.cancelled_on_close = 0

    def submit(self, tool: str, duration: float) -> asyncio.Task[str]:
        self._assert_open()
        task = asyncio.create_task(self._call(tool, duration))
        self._inflight.add(task)
        task.add_done_callback(self._inflight.discard)
        return task

    async def _call(self, tool: str, duration: float) -> str:
        async with self._slots:
            self.running += 1
            self.peak = max(self.peak, self.running)
            try:
                await asyncio.sleep(duration)
            finally:
                self.running -= 1
            return f"{tool} ok"

    async def _acleanup(self) -> None:
        """Let in-flight calls finish within the grace period, then cancel the rest."""
        if not self._inflight:
            return
        _, pending = await asyncio.wait(set(self._inflight), timeout=self.drain_grace)
        for task in pending:
            task.cancel()
        self.cancelled_on_close = len(pending)
        await asyncio.gather(*pending, return_exceptions=True)


async def example_backpressure_and_graceful_drain() -> None:
    agent = RateLimitedAgent(max_concurrency=2, drain_grace=0.05, skip_logger=True)
    quick = [agent.submit(f"quick-{i}", 0.01) for i in range(4)]
    slow = agent.submit("slow-report", 10.0)  # will not finish within the grace period
    await asyncio.sleep(0.03)
    await agent.aclose()
    finished = sum(1 for t in quick if t.done() and not t.cancelled())
    print(f"  peak concurrency: {agent.peak} (limit 2)")
    print(f"  quick calls finished before/during the drain: {finished}/4")
    print(f"  stragglers cancelled on close: {agent.cancelled_on_close}, slow={slow.cancelled()}")
    try:
        agent.submit("late", 0.01)
    except RuntimeError as exc:
        print(f"  submit after close: RuntimeError({exc})")

    with captured_lifecycle_log() as reports:
        stuck = RateLimitedAgent(max_concurrency=1, drain_grace=30.0, skip_logger=True)
        never = stuck.submit("never-returns", 60.0)
        try:
            await asyncio.wait_for(stuck.aclose(), timeout=0.05)
        except TimeoutError:
            print(f"  caller deadline beats a too-long drain: closed={stuck.closed}")
        never.cancel()
        await asyncio.wait({never})
        del stuck, never  # the cancelled task's traceback still refers to the agent
        gc.collect()
    print(f"  an interrupted close is a failed cleanup, reported at GC: {reports}")
    print()


class ResilientAgent(Agent):
    """Retries transient model errors with backoff; stops once closing."""

    def __init__(self, *, max_attempts: int, outage: bool = False, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.max_attempts = max_attempts
        self.outage = outage  # simulate a provider that never recovers
        self.attempts = 0

    async def _model_call(self, prompt: str) -> str:
        self.attempts += 1
        if self.outage or self.attempts < 3:
            raise TransientModelError("rate limited")
        return f"answer to {prompt!r}"

    async def ask(self, prompt: str) -> str:
        delay = 0.005
        for attempt in range(1, self.max_attempts + 1):
            self._assert_open()  # a closing agent does not keep retrying
            try:
                return await self._model_call(prompt)
            except TransientModelError:
                if attempt == self.max_attempts:
                    raise
                await asyncio.sleep(delay + random.uniform(0, delay))
                delay *= 2
        raise AssertionError("unreachable")


async def example_retry_stops_when_closing() -> None:
    async with ResilientAgent(max_attempts=5, skip_logger=True) as agent:
        print(f"  {await agent.ask('capital of Peru')} after {agent.attempts} attempts")

    agent = ResilientAgent(max_attempts=50, outage=True, skip_logger=True)
    asking = asyncio.create_task(agent.ask("will not converge"))
    await asyncio.sleep(0.02)
    await agent.aclose()
    try:
        await asking
    except RuntimeError as exc:
        print(f"  retry loop stopped by aclose() after {agent.attempts} attempts: {exc}")
    print()


class MemoryAgent(Agent):
    """Keeps conversation memory inside a SecureResource sandbox."""

    def __init__(self, workspace: Path, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.store = SecureResource(config=ResourceConfig(project_root=workspace, skip_logger=True))
        # get_secure_path() validates the directory against the sandbox too.
        self.store.get_secure_path("memory").mkdir(exist_ok=True)

    def remember(self, conversation_id: str, line: str) -> None:
        self._assert_open()
        log = self.logger.bind(conversation_id=conversation_id) if self.logger else None
        path = f"memory/{conversation_id}.log"
        previous = ""
        with contextlib.suppress(FileNotFoundError):
            previous = self.store.read_text_secure(path)
        self.store.write_text_secure(path, previous + line + "\n")
        if log is not None:
            log.info(f"remembered {len(line)} chars")

    def recall(self, conversation_id: str) -> list[str]:
        self._assert_open()
        return self.store.read_text_secure(f"memory/{conversation_id}.log").splitlines()

    def _cleanup(self) -> None:
        self.store.close()


def example_sandboxed_memory_with_bound_logging() -> None:
    records: list[logging.LogRecord] = []

    class Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    with tempfile.TemporaryDirectory() as workspace:
        log = Logger.default_logger(logger_name="memory-agent", base_dir=workspace)
        # boti's Logger writes through the stdlib logger of the same name.
        logging.getLogger("memory-agent").addHandler(Capture())
        with MemoryAgent(Path(workspace), logger=log) as agent:
            agent.remember("conv-42", "user: remember I prefer metric units")
            agent.remember("conv-42", "assistant: noted")
            print(f"  recalled: {agent.recall('conv-42')}")
            try:
                agent.store.write_text_secure("/etc/agent-memory.log", "escape attempt")
            except PermissionError as exc:
                print(f"  write outside the sandbox rejected: {str(exc)[:60]}...")
        print(f"  agent closed={agent.closed}, store closed={agent.store.closed}")
    bound = [getattr(r, "conversation_id", None) for r in records if "remembered" in r.getMessage()]
    print(f"  conversation ids on the log records: {bound}")
    print()


class PortableAgent(PicklableLifecycleCoreMixin, Agent):
    """Travels to a worker process: the barrier is rebuilt on unpickle."""

    def __init__(self, name: str, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.name = name
        self.handled = 0

    def handle(self, item: str) -> str:
        self._assert_open()
        self.handled += 1
        return f"{self.name} handled {item}"


def example_portable_agent() -> None:
    original = PortableAgent("portable", skip_logger=True)
    original.handle("warm-up")
    payload = pickle.dumps(original)
    restored: PortableAgent = pickle.loads(payload)  # our own payload, same process
    print(f"  restored carries state: name={restored.name}, handled={restored.handled}")
    print(f"  fresh barrier: closed={restored.closed}, independent of the original")
    original.close()
    print(f"  original closed={original.closed}; restored still open={not restored.closed}")
    with restored:
        print(f"  {restored.handle('item-1')}")
    print(f"  payload size: {len(payload)} bytes (no locks, events or finalizer inside)")
    print()


def main() -> None:
    print("=== Advanced agents ===\n")
    print("--- Supervisor owning workers ---")
    asyncio.run(example_supervisor_owns_workers())
    print("--- Back-pressure and graceful drain ---")
    asyncio.run(example_backpressure_and_graceful_drain())
    print("--- Retry with backoff, stopped by close ---")
    asyncio.run(example_retry_stops_when_closing())
    print("--- Sandboxed memory with bound logging ---")
    example_sandboxed_memory_with_bound_logging()
    print("--- Portable (picklable) agent ---")
    example_portable_agent()


if __name__ == "__main__":
    main()
