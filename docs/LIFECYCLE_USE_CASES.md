# Where `LifecycleCore` fits

`LifecycleCore` suits any object that owns something which must be released
exactly once, from synchronous code, asynchronous code, or both. This page
lists the use cases by group, names the feature of the class each group
leans on, and states the limits that apply. Every group has a runnable
template in [`tools/`](../tools/README.md). The behaviour described here is
that of `boti.core.lifecycle` as released; the tests under `tests/lifecycle/`
hold it in place.

## Four rules that cut across every group

1. **An object whose teardown is a coroutine is `aclose()`-only.** `close()`
   runs the `_cleanup()` hooks and skips `_acleanup()` without a word; the
   object then reports `closed` while its async resources are still open.
   Give such classes a `_cleanup()` that checks the async teardown happened
   and raises otherwise, so a stray `close()` or `with` block fails at the
   call site instead of leaking. `tools/channel_holder.py` shows the guard.
2. **`closed` means the cleanup has finished, not that it succeeded.** The
   first closer gets the exception; every caller that waited on the barrier
   returns normally. A cancelled `aclose()` that is cancelled a second time,
   or an event loop shut down mid-close, leaves `closed` True while a sync
   hook is still running in its worker thread. Callers that must know the
   outcome keep the result of their own `close()` call or read a flag the
   hook sets, never `closed` alone.
3. **A worker that already exists must not close its owner from inside.**
   Reentrancy is tracked with a context variable set when the close starts,
   so only tasks and threads spawned *by the hooks* inherit it. A worker
   thread or task started earlier that calls `close()` or `await aclose()`
   while its owner is closing and waiting for it will deadlock. Workers watch
   `closing` or a stop signal; `tools/background_worker.py` shows the shape.
4. **`_release_transient_state()` is for dropping a reference, not for I/O.**
   It runs under the state lock, atomically with the closed transition, and is
   skipped after an abandoned cleanup. Flushing, deleting, unmapping and
   releasing locks belong in `_cleanup()`.

## Network and service clients

The barrier matters most: several threads or tasks may close a shared client
at once, and all of them return only when the one teardown has finished.

- HTTP client wrappers that own a connection pool or session
  (`tools/http_client.py`).
- Database clients and connection pools: PostgreSQL, MySQL, MongoDB, Redis.
  A `sqlite3` connection is bound to its creating thread and sets
  `cleanup_in_worker_thread = False`; async drivers such as asyncpg are
  `aclose()`-only, rule 1 (`tools/database_pool.py`).
- Message-broker producers and consumers (Kafka, RabbitMQ, NATS) that flush
  before closing. The flush lives in `_acleanup()` and is what a timeout
  around `aclose()` interrupts; the sync hook should report an unflushed
  buffer rather than drop it (`tools/broker_producer.py`).
- WebSocket and gRPC channel holders, `aclose()`-only
  (`tools/channel_holder.py`).
- SMTP, FTP and SSH/SFTP sessions. `__enter__` may return the client; the
  final `__exit__` still runs `close()` (`tools/remote_session.py`).
- Cloud SDK clients: object storage, queues, secrets managers
  (`tools/cloud_client.py`).
- LLM and embedding API clients with pooled connections. `_assert_open()`
  refuses new requests once `closing` is True while the async hook drains the
  accepted ones (`tools/llm_client.py`).

## AI agents and tooling

Async hooks run in the task that called `aclose()`, so task-bound resources
such as anyio cancel scopes and `AsyncExitStack`s can be exited there. A
cancelled `aclose()` interrupts the hook it lands in and skips the async
hooks after it; the sync hooks still run.

- An agent base class owning model clients, tool sessions and memory stores
  (`boti.core.Agent`, `tools/agent_session.py`, `examples/agent_advanced.py`).
- MCP client sessions and other tool-server connections, `aclose()`-only.
- Browser automation sessions (Playwright, Selenium drivers).
- Sandboxes an agent starts and must tear down (`boti.core.SecureResource`
  for the filesystem case).
- Vector-store and retrieval-index handles.
- Conversation or session objects that persist a transcript on close. Inside
  a `with` block that is already unwinding an exception, a failing persist is
  logged and suppressed so the original exception survives.

## Files and storage

The work goes in `_cleanup()`; the transient-state hook only drops the
reference afterwards (rule 4).

- Filesystem handles: `FsspecMixin` and `ManagedResource` cover the fsspec
  case, dropping the owned filesystem in `_release_transient_state()`.
- Temporary directories and scratch workspaces that must be deleted
  (`tools/scratch_workspace.py`).
- Buffered writers that must flush: Parquet, CSV, log shippers.
- Memory-mapped files and shared-memory segments (`tools/native_handle.py`).
- File locks and lock files.
- Embedded databases. `sqlite3` connections are thread-bound and need
  `cleanup_in_worker_thread = False`; DuckDB connections are not bound in the
  same way and keep the default.

## Processes, threads and background work

Reentrancy detection covers a `close()` from a child task or an
`asyncio.to_thread` worker started by the hooks. It does not cover a
long-lived worker (rule 3); the owner's hook signals it and joins it, with a
guard against joining itself in case the worker was the first closer.

- Subprocess wrappers that terminate and reap a child process.
- Thread-pool or process-pool owners.
- Background worker threads with a stop signal and a join
  (`tools/background_worker.py`).
- Owners of long-running asyncio tasks (pollers, heartbeats, schedulers),
  `aclose()`-only: cancel and await the task in `_acleanup()`.
- Local servers started for a test or a tool.
- Container or VM handles started through an SDK.

A sync `close()` on the event-loop thread while `aclose()` runs on that loop
raises `RuntimeError` instead of deadlocking the loop.

## Distributed coordination

`closed` means the release has finished, not that it succeeded (rule 2). A
lease records its release outcome on the object so a waiter can check it
(`tools/lease.py`).

- Distributed locks and leases: Redis, etcd, ZooKeeper.
- Leader-election participants.
- Service-registry registrations that must be withdrawn.
- Subscriptions and change-stream listeners.
- Rate-limiter or quota tokens that must be returned.

## Observability and telemetry

Every class's own hook runs and a failing one does not stop the others: one
broken exporter cannot block the rest of shutdown. The first error is
re-raised once all hooks have run; each failure is logged with its traceback
(`tools/telemetry_exporter.py`).

- Metrics and trace exporters that flush a buffer on shutdown.
- Batching log handlers.
- Audit-trail writers.
- Profilers and samplers that stop and write a report.

## Application structure

Every class's `_cleanup()`/`_acleanup()` runs along the MRO, most-derived
first, once per close, so an object composed from several mixins releases
everything each mixin owns. `closing` plus `_assert_open()` let a component
refuse new work while it drains (`tools/service_container.py`,
`tools/llm_client.py`).

- An application or service container that owns the above and closes them in
  order.
- Per-request or per-job contexts in a web server or worker.
- Plugin or extension instances with a defined unload step.
- Pipeline stages in ETL or streaming jobs, each owning a source or sink.
- Caches with a persistence step on close.
- Unit-of-work objects **where close means roll back**. `__exit__` is final
  and passes the hooks nothing about the exception, so close cannot choose
  between commit and roll back; commit is an explicit call.
- Feature-flag or configuration watchers that hold a subscription.

## Objects shipped to other processes

`_state_without_runtime()` and `_restore_state()` strip the locks, events,
loops and leak report from a pickle and rebuild them on the other side; a
closed object round-trips as closed, with no finalizer. `ManagedResource`
adds the opt-in gate (`PickleSecurityMixin`); bare composers use
`PicklableLifecycleCoreMixin`.

- Resource definitions sent to Dask or multiprocessing workers, reopened
  there (`examples/managed_resource_pickle.py`,
  `examples/etl_multiprocessing_pool.py`).

## Hardware and native resources

Leak detection matters most: a handle dropped without `close()` is reported
when the garbage collector finalises it. The report goes to the object's
logger, or to the `boti.core.lifecycle` module logger when it has none; it
never releases the resource (`tools/native_handle.py`).

- Serial ports, USB devices, cameras and audio streams.
- GPU contexts and loaded model weights.
- Handles from C libraries wrapped through `ctypes` or `cffi`.
- Sockets and raw file descriptors.

## Testing

The leak report is a log record, not a `warnings` warning. A test fails on
it by listening on the module logger (or the fake's own logger), letting go
of the object and forcing `gc.collect()` (`tools/testing_support.py`).

- Test fixtures and fakes that prove they were closed exactly once.
- Leak detection in a test suite.
- Mock servers and temporary databases started per test.
