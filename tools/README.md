# Lifecycle tools

Runnable implementations of the use cases in
[`docs/LIFECYCLE_USE_CASES.md`](../docs/LIFECYCLE_USE_CASES.md), one module
per group and one per client in the *Network and service clients* group.
Each module is a template to copy: a `LifecycleCore` subclass with the hooks
in the right place, a docstring naming the feature it relies on, and a demo
under `python tools/<module>.py` that runs offline against a standard-library
stand-in (an `http.server`, `sqlite3`, asyncio streams, an in-process queue)
and asserts what it prints. `tests/test_tools_run.py` runs every demo.

These modules are not part of the `boti` package. They depend on `boti` and
the standard library only; the real client library each one stands in for is
named in its docstring.

| Module | Use case | Feature it relies on |
|---|---|---|
| `http_client.py` | HTTP client owning a connection pool | the close barrier across threads |
| `database_pool.py` | database connection and pool (`sqlite3`) | `cleanup_in_worker_thread = False` for thread-bound connections |
| `broker_producer.py` | broker producer that flushes before closing | the async hook in the caller's task; what a cancelled `aclose()` skips |
| `channel_holder.py` | WebSocket or gRPC channel holder | an `aclose()`-only object whose sync hook fails loudly |
| `remote_session.py` | SMTP, FTP, SSH/SFTP session | `__enter__` returning the client under a final `__exit__` |
| `cloud_client.py` | object storage over fsspec, an SDK client | `_release_transient_state()` for a reference, `_cleanup()` for I/O |
| `llm_client.py` | LLM client with pooled connections and a drain | `closing` and `_assert_open()` refusing work during shutdown |
| `agent_session.py` | agent owning MCP-style tool sessions | an `AsyncExitStack` exited in the closing task, on `boti.core.Agent` |
| `scratch_workspace.py` | temp directory, buffered writer, lock file | I/O in `_cleanup()`, the reference drop in the transient hook |
| `background_worker.py` | worker thread, asyncio task, child process | what reentrancy detection does not cover; a self-join guard |
| `lease.py` | distributed lock or lease | `closed` means finished, not succeeded; recording the release outcome |
| `telemetry_exporter.py` | metrics, trace and audit exporters | every mixin's hook runs; one failure does not stop the others |
| `service_container.py` | unit of work, persisted cache, request context | close means roll back; children closed in reverse order |
| `native_handle.py` | file descriptors and a memory map | the leak report at garbage collection |
| `testing_support.py` | fail a test on a leaked resource | the leak report as a log record; `assert_no_leaks()` and a pytest fixture |
