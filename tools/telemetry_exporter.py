"""Metrics, trace and audit exporters that flush on shutdown.

Use case: *Observability and telemetry* in ``docs/LIFECYCLE_USE_CASES.md``.
Feature shown: every class's own ``_cleanup()`` runs, and a failing one does
not stop the others. Each exporter is a plain mixin with its own hook; the
trace exporter fails, the metrics and audit hooks still flush, the error is
logged with its traceback and re-raised once all have run. Inside a ``with``
block that is already unwinding an exception, the cleanup error is logged
and suppressed so the original exception survives.
"""

from __future__ import annotations

import logging

from boti.core.lifecycle import LifecycleCore


class MetricsExporter:
    metrics_flushed = False

    def _cleanup(self) -> None:
        self.metrics_flushed = True


class TraceExporter:
    def _cleanup(self) -> None:
        raise ConnectionError("trace collector unreachable")


class AuditWriter:
    audit_flushed = False

    def _cleanup(self) -> None:
        self.audit_flushed = True


class Telemetry(MetricsExporter, TraceExporter, AuditWriter, LifecycleCore):
    """Composed shutdown: three hooks, most-derived first, each once."""


class _Counter(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.errors = 0

    def emit(self, record: logging.LogRecord) -> None:
        self.errors += record.levelno >= logging.ERROR and record.exc_info is not None


def main() -> None:
    # Count the hook errors instead of printing their tracebacks.
    log = logging.getLogger("boti.core.lifecycle")
    log.setLevel(logging.ERROR)
    log.propagate = False
    counter = _Counter()
    log.addHandler(counter)

    telemetry = Telemetry()
    try:
        telemetry.close()
    except ConnectionError as exc:
        print(f"close() re-raised the first hook error: {exc}")
    print(f"metrics flushed: {telemetry.metrics_flushed}, audit flushed: {telemetry.audit_flushed}")
    assert telemetry.metrics_flushed and telemetry.audit_flushed

    try:
        with Telemetry() as inner:
            raise ValueError("request failed")
    except ValueError as exc:
        print(
            f"'with' block kept the original exception: {exc}; audit flushed: {inner.audit_flushed}"
        )
    print(f"cleanup errors logged with a traceback: {counter.errors}")
    assert counter.errors == 2


if __name__ == "__main__":
    main()
