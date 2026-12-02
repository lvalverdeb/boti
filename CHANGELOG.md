# Changelog

All notable changes to boti are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versions follow
[Semantic Versioning](https://semver.org/). Behaviour changes are in **bold**
under *Changed*.

## [Unreleased]

### Added
- `docs/LIFECYCLE_USE_CASES.md`: where `LifecycleCore` fits, by use-case group, with the feature each group relies on and the four limits that cut across them (`aclose()`-only objects, `closed` means finished not succeeded, pre-existing workers must not close their owner, the transient-state hook is for references). `tools/`: a runnable template per group, run by `tests/test_tools_run.py` (marker `tools`).

### Fixed
- `examples/logger_bind.py` could fail with *Directory not empty* on macOS: the logger's listener thread creates the log file while `TemporaryDirectory` is being removed. The example now closes each logger before leaving the directory.

## [1.3.0] - 2026-12-02

### Added
- `LifecycleCore.closing`: True while a `close()`/`aclose()` is running cleanup (`closed` stays False until cleanup has finished; `_assert_open()` rejects both).
- `LifecycleCore.cleanup_in_worker_thread` class switch: set it False so `aclose()` runs the `_cleanup()` hooks inline on the calling thread, for resources bound to the thread that created them (a default `sqlite3` connection, for one).
- `examples/agent_advanced.py`: a supervisor agent owning its workers, a tool-client mixin, `asyncio.Semaphore` back-pressure with a graceful drain, retry stopped by close, memory in a `SecureResource` sandbox with bound logging, and a picklable agent.
- `examples/lifecycle_hooks_and_cancellation.py`: hook dispatch along the MRO, `closing`, `wait_for`/cancellation, thread-bound resources, `aclose()` from other event loops and leak-warning routing; `has_dunder_identifier()` in `examples/security_extended.py`.
- `tests/test_examples_run.py` runs every example as a subprocess (marker `examples`; the `profile_*` benchmarks only with `BOTI_RUN_PROFILE_EXAMPLES=1`), so an example that stops working fails CI.
- `tests/lifecycle/`: a self-contained suite for the close barrier with a Hypothesis state machine of the close protocol, a control run that requires every defect-marked test to fail on the earliest revision (`scripts/lifecycle_control_run.py`), a mutation gate with a reviewed baseline (`scripts/lifecycle_mutation_gate.py`, dependency group `mutation`) and a workflow running it on 3.13 to 3.15 including the free-threaded builds (`.github/workflows/lifecycle.yml`). `pytest-timeout` joins the dev group as a backstop. See `tests/lifecycle/README.md`.

### Changed
- **`close()` and `aclose()` run every class's own `_cleanup()`/`_acleanup()` hook along the MRO, most-derived first, exactly once per close.** A stub override in the middle of a hierarchy can no longer shadow a base class's hook, overriding `_acleanup()` no longer drops `_cleanup()` (`aclose()` always runs the sync hooks after the async ones), and chaining to `super()` is harmless but unnecessary. The "leaf classes only" rule is gone.
- **Cleanup failures are always logged with the traceback**, on the module logger `boti.core.lifecycle` when the object has no logger; `debug` no longer gates the traceback. A leaked object with no logger is reported there too, instead of as a `ResourceWarning` that Python hides by default.
- **After a failed cleanup the leak finalizer stays attached**, so an object whose cleanup raised is reported at garbage collection as leaked.
- **A hook that raises no longer stops the others:** every `_cleanup()`/`_acleanup()` hook runs, each failure is logged, and the first is re-raised afterwards.
- **Cancelling `aclose()` interrupts an async hook and skips the async hooks after it, but the sync hooks still run** (the async hooks run in the caller's task, so task-bound resources such as anyio cancel scopes can be exited there, and `wait_for` works). While the sync hooks run in their worker thread the closer keeps waiting through a first cancellation and re-raises it once they finish, ahead of any hook error; a second cancellation abandons the wait, leaving transient state in place for the still-running hook. The leak report counts the cleanup as failed unless every hook ran.
- `LifecycleCore.__init__` is cooperative (`super().__init__(**kwargs)`), `aclose()` is `@final` like `close()`, `__exit__`/`__aexit__` carry the standard exception types, and `logger` is typed as a small protocol satisfied by `logging.Logger` and `boti.core.Logger`. Assigning `self.logger` at any time (`None` included), deleting it, or defining a plain `logger` attribute on a subclass, reaches both the cleanup error log and the leak warning; a subclass `logger` *property* cannot be read at leak time, so such classes should assign `self.logger` instead. The unused `debug` class attribute is gone (`Agent` and `ManagedResource` still set their own).
- `LifecycleCore` owns its per-process runtime state for pickling: `_RUNTIME_ATTRS`, `_init_runtime()`, `_state_without_runtime()` and `_restore_state()` replace the attribute lists that `PickleSecurityMixin` and `PicklableLifecycleCoreMixin` kept by hand.
- Threat model §6 now cites the cross-loop barrier, reentrancy, hook-dispatch and leak-after-failure guarantees with their tests, and lists cancellation of `aclose()` and hook-spawned threads on free-threaded builds as not defended. `FsspecMixin.require_fs()` uses `_assert_open()`; `PickleSecurityMixin.__setstate__` restores through `_restore_state()` and detaches the leak finalizer if a subclass's `_restore_runtime_state()` raises.

### Fixed
- `examples/filesystem_pyarrow.py` could hang at interpreter exit on Linux with Python 3.13 (seen on every ubuntu CI run): `pq.read_table(path, filesystem=PyFileSystem(...))` lets pyarrow release its last filesystem reference on a worker thread after finalisation, where taking the GIL blocks forever and the thread-pool shutdown waits for it. The example reads through `ParquetFile(fs.open_input_file(...))` instead; the same applies to any code reading Parquet through `get_pyarrow_filesystem()` for a non-local, non-S3 backend.
- `aclose()` from event loops in other threads: the first caller succeeded while every other caller hung or raised `RuntimeError` (the barrier was an `asyncio.Lock`, bound to one loop). Waiters now park on a future owned by their own loop and are woken with `call_soon_threadsafe`.
- A cancelled `aclose()` reported the object closed and released waiters while `_cleanup()` was still running in its worker thread; it now waits for the cleanup to finish, then re-raises the cancellation.
- A `_release_transient_state()` that raised stranded every waiter in `close()`; the barrier is now always released, the error logged, and it is re-raised only when no cleanup error is already propagating.
- A reentrant `aclose()`/`close()` from a child task (`asyncio.gather`) or an `asyncio.to_thread` worker inside the hooks deadlocked; reentrancy is now tracked with a context variable that those inherit.
- A sync `close()` landing on the worker thread that had just run `_cleanup()` for `aclose()` was mistaken for a reentrant call and returned before the close was complete.
- On free-threaded builds (or with `-X thread_inherit_context=1`), a pool thread spawned while `aclose()` submitted its sync hooks inherited the object's reentrancy token for life, so a later unrelated `close()` landing on it returned early. The job is now submitted from an empty context, with the real context applied to the hooks only.
- The leak finalizer captured the logger at construction, so a logger assigned after `super().__init__()` was never used for the leak warning.

## [1.2.0] - 2026-11-07

### Added
- `SecureResource` opens files through `openat2(RESOLVE_BENEATH | RESOLVE_NO_SYMLINKS | RESOLVE_NO_MAGICLINKS)` on Linux ≥ 5.6, enforced by the kernel in one syscall; the `O_NOFOLLOW` component walk remains the fallback on macOS, BSD and older kernels. The strategy in effect is the read-only `SecureResource.open_strategy` and is printed by `boti info`. CI asserts `openat2` on Linux and `walk` on macOS.
- Property-based tests (Hypothesis, dev dependency only) for the SSRF host rules, the secret filter, the env-binding/identifier/logger-name validators and sandbox path containment and anchoring. Profiles `ci` (deterministic) and `dev`; `property` marker.
- `boti info` reports the installed optional extras and the sandbox open strategy; `boti check` reports a missing extra as `[info]`, never an error. `main(argv=None)` for in-process testing.
- `FilesystemSettings.fs_connect_timeout` / `fs_read_timeout`, so `{PREFIX}FS_CONNECT_TIMEOUT` / `FS_READ_TIMEOUT` reach `FilesystemConfig` (`none`/`null` disable a timeout). A test pins field parity between the two models.
- `SECURITY.md`, `docs/THREAT_MODEL.md`, `RELEASING.md` and this changelog. The changelog and security policy ship in the sdist.
- Supply chain: `publish.yml` verifies the tag against `pyproject.toml`, builds with `SOURCE_DATE_EPOCH`, publishes with PEP 740 attestations and verifies them on PyPI; `audit.yml` runs `pip-audit` on the locked runtime and dev requirements on every PR and weekly; Dependabot keeps action pins current; CI runs the test job on macOS as well as Linux.

### Changed
- **Relative paths passed to `SecureResource` (`get_secure_path`, the `open_secure` family, `extra_allowed_paths`) are anchored to `project_root`, never to the process working directory; `~` is not expanded.** Code that relied on cwd anchoring must pass absolute paths or set `project_root` accordingly.
- **`LoggerConfig` no longer accepts `verbose` or `debug`** (they were read nowhere) and rejects unknown fields; use `log_level`.
- **`make publish` is gone.** Releases go through `publish.yml`; `make publish-breakglass` is the token fallback and refuses without `BOTI_BREAKGLASS=1`.
- `load_prefixed_model` defers coercion to the model's own validators when a value is neither a plain scalar nor JSON, and names the offending variable(s) on rejection. `FilesystemConfig.from_settings` passes explicitly set `None` values through.
- A `..` component reaching `open_secure` after validation (only possible if resolution was bypassed) is refused by every strategy.

### Fixed
- `PIISecretFilter`: a keyword that is a suffix of a longer name in text (`db_password=…`, `accessToken=…`, `X-Api-Key-2: …`) was not redacted; JSON embedded in JSON (`\"password\": \"…\"`) was not redacted; `credential`/`session`/`cookie` at an assignment in text were not redacted; the same plain object appearing twice in one record leaked on its second occurrence; re-filtering `{"password": [REDACTED]}` produced `[REDACTED]]`. All found by the new properties.
- `LoggerConfig` accepted a `log_file` containing a NUL byte and failed at first use.
- `examples/README.md` omitted the four `etl_*` examples; a test now keeps the index complete.

### Security
- Secret-filter leaks listed under *Fixed*.
- Dependency floors raised past two advisories the new audit found on its first run: `fsspec>=2026.6.0` (PYSEC-2026-4217 — unsandboxed Jinja2 rendering in `ReferenceFileSystem`, remote code execution from an attacker-controlled Kerchunk document; boti never instantiates that backend, but an installer could resolve the vulnerable version) and `pydantic-settings>=2.14.2` (CVE-2026-58203 — symlink escape and size-cap bypass in `NestedSecretsSettingsSource`, which boti does not use). Lock moved to fsspec 2026.9.0 and pydantic-settings 2.16.2.

## [1.1.1] - 2026-11-07

### Fixed
- **`PIISecretFilter` leaked secrets in common shapes.** Keys are matched by keyword containment after normalising case and separators (`db_password`, `AWS_SECRET_ACCESS_KEY`, `apiToken`, `X-Api-Key`, `session`, `cookie`, `credential`); quoted keys (`{"password":"…"}`, YAML) are redacted; the value of a `key=value` / `key: value` / `key is value` assignment is replaced while the key survives as context; `Bearer …` values are taken whole; URL credentials become `scheme://[REDACTED]@host`; `bytes`/`bytearray` are scanned; dataclasses and pydantic models are rendered as redacted dicts; other objects with a `__dict__` are inspected; uninspectable objects are replaced, never passed through. `SecretStr`-like values are left alone.
- **Nothing is emitted after `Logger.close()`**, including through `logging.lastResort`, which previously printed raw, unredacted text to stderr. `bind()` clones are silenced with their parent.

### Changed
- An unquoted secret value runs to the next separator (`,` `;` `}` `]` or newline), so the remainder of a free-text line after `password=` is over-redacted rather than under-redacted.

### Security
- The two filter fixes above.

## [1.1.0] - 2026-11-07

### Changed
- **`SecureResource()` with no `project_root` and no project marker raises `ValueError`** instead of sandboxing to the working directory or `$HOME`.
- **`FilesystemConfig` rejects more SSRF vectors in `fs_options`:** a wrapper backend's `target_protocol` must be an allowlisted backend and its `target_options` are checked recursively; bare `host`/`port` and `client_kwargs.base_url` are checked against the private-IP rules.
- **`FilesystemConfig` validates on assignment.**
- **`s3fs` is an optional extra** (`pip install "boti[s3]"`); `ipykernel` is no longer a dependency (41 packages instead of 67).
- `src/boti` is no longer a project-root marker.

### Fixed
- Two `Logger`s sharing a name but writing to different directories no longer receive each other's records (routing by sink).
- A closed file handler stays closed; a record in flight during `Logger.close()` no longer re-creates the log file.
- `SecureResource.open_secure` opens component by component with `O_NOFOLLOW` from the sandbox root, so a symlink planted after validation is refused rather than followed.
- `FilesystemAdapter` no longer retries permanent errors.
- `ProjectService` root detection no longer reads source context for every stack frame and ignores boti's own frames.
- `boti check` discovers all `boti.core` modules.

### Security
- Check-then-open race in `SecureResource` closed; wrapper-chain, bare-host and `base_url` SSRF vectors closed.
- GitHub Actions pinned by commit SHA; `publish.yml` runs the same gate as CI.

## [1.0.11] - 2026-11-06

### Added
- `Logger.close()` — explicit release of a logger's destinations and registry entry.
- `LoggerRuntime.remove_destinations(logger_name)`.

### Changed
- `Logger.default_logger()` keys its registry on `(log_dir, logger_name, log_file)` and applies the latest requested level to the one shared instance; the 256-entry cap is gone.
- `LoggerRuntime` destinations live in a name-keyed registry on the runtime.

### Fixed
- `stop_listener()` followed by `ensure_listener()` no longer strands loggers created before the stop.
- `Logger.set_level()` keeps `Logger.log_level` in sync.

## [1.0.10] - 2026-11-06

### Changed
- **`fs_endpoint` and `fs_options` endpoints containing userinfo, backslashes or control characters are rejected**; pass credentials via `fs_key` / `fs_secret` / `fs_token`.
- **http(s) `fs_path` values and `fs_options` endpoints pointing at private or reserved hosts are rejected** unless allowlisted.

### Fixed
- Console log lines no longer end with a spurious `| asctime='…'` tail.
- Dotted logger names no longer print child records twice or into the parent's file.
- `import boti` is lazy again (~2.5 ms instead of ~130 ms).
- `LifecycleCore.__aexit__` is `@final`.
- A `SecureResource` whose config was rejected no longer warns about being garbage-collected unclosed.

### Security
- SSRF guard closed against CGNAT, IPv6 ULA, `0.0.0.0`, multicast, IPv4-mapped IPv6, legacy IPv4 spellings (`127.1`, `0x7f.0.0.1`, `2130706433`), trailing dots and `*.localhost`; applied to every endpoint-bearing field; parser-differential URLs refused.
- `PIISecretFilter` scrubs exception text.

[Unreleased]: https://github.com/lvalverdeb/boti/compare/v1.3.0...HEAD
[1.3.0]: https://github.com/lvalverdeb/boti/compare/v1.2.0...v1.3.0
[1.2.0]: https://github.com/lvalverdeb/boti/compare/v1.1.1...v1.2.0
[1.1.1]: https://github.com/lvalverdeb/boti/compare/v1.1.0...v1.1.1
[1.1.0]: https://github.com/lvalverdeb/boti/compare/v1.0.11...v1.1.0
[1.0.11]: https://github.com/lvalverdeb/boti/compare/v1.0.10...v1.0.11
[1.0.10]: https://github.com/lvalverdeb/boti/releases/tag/v1.0.10
