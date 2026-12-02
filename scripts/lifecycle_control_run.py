#!/usr/bin/env python3
"""Control run: the lifecycle suite against a known-bad ``lifecycle.py``.

A test that cannot fail proves nothing, so this script runs the suite against
the earliest revision of ``src/boti/core/lifecycle.py`` in git history
(``e0d7e54``, overridable with ``--rev``) and requires every test marked
``@pytest.mark.defect(...)`` to fail there. It exits non-zero if any passes.

Every test runs in its own pytest process with a hard timeout: on the control
revision failures are mostly deadlocks, and a thread stuck forever in an
executor would otherwise keep one shared interpreter from exiting. A test
whose process has to be killed counts as failed ("hung").

Modes::

    lifecycle_control_run.py                 # defect-marked tests, must all fail
    lifecycle_control_run.py --all           # the whole new suite (informational)
    lifecycle_control_run.py --existing      # the pre-existing tests (informational)

``--existing`` swaps the control module in as ``boti.core.lifecycle`` through
the ``_control_swap`` plugin, so tests that import it directly see it.
Hypothesis shrinking is disabled (``BOTI_LIFECYCLE_NO_SHRINK=1``).
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_REV = "e0d7e54"
NEW_SUITE = ["tests/lifecycle"]
EXISTING = [
    "tests/core/test_lifecycle.py",
    "tests/core/test_agent.py",
]
BASE_ARGS = ["-p", "no:cacheprovider", "-q", "--no-header"]


def git_show(rev: str, path: str) -> str | None:
    proc = subprocess.run(
        ["git", "show", f"{rev}:{path}"], cwd=ROOT, capture_output=True, text=True, check=False
    )
    return proc.stdout if proc.returncode == 0 else None


def extract(rev: str, into: Path) -> Path:
    """Write the revision's ``lifecycle.py`` and, next to it, ``lifecycle_pickle.py``.

    ``tests/lifecycle/_under_test.py`` takes the pickle mixin from the file next to
    a file-loaded core, falling back to the installed boti. Revisions older than the
    mixin get the current one, so the suite also loads where boti is not installed.
    """
    core = git_show(rev, "src/boti/core/lifecycle.py")
    if core is None:
        sys.exit(f"no src/boti/core/lifecycle.py at {rev}")
    pickle_mixin = git_show(rev, "src/boti/core/lifecycle_pickle.py") or git_show(
        "HEAD", "src/boti/core/lifecycle_pickle.py"
    )
    path = into / "lifecycle_control.py"
    path.write_text(core)
    if pickle_mixin is not None:
        (into / "lifecycle_pickle.py").write_text(pickle_mixin)
    return path


def collect(paths: list[str], extra: list[str], env: dict[str, str]) -> list[str]:
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", *BASE_ARGS, *extra, *paths],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    ids = [line for line in proc.stdout.splitlines() if "::" in line]
    if not ids:
        sys.exit(f"collected nothing:\n{proc.stdout}\n{proc.stderr}")
    return ids


def run_one(test_id: str, extra: list[str], env: dict[str, str], timeout: float) -> str:
    cmd = [sys.executable, "-m", "pytest", *BASE_ARGS, *extra, test_id]
    try:
        proc = subprocess.run(cmd, cwd=ROOT, env=env, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return "hung"
    return {0: "passed", 1: "failed", 5: "no-test"}.get(
        proc.returncode, f"error({proc.returncode})"
    )


def run_all(
    ids: list[str], extra: list[str], env: dict[str, str], timeout: float
) -> dict[str, str]:
    results: dict[str, str] = {}
    for test_id in ids:
        results[test_id] = run_one(test_id, extra, env, timeout)
        print(f"  {results[test_id]:9} {test_id}", flush=True)
    return results


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--rev", default=DEFAULT_REV)
    parser.add_argument(
        "--all", action="store_true", help="run the whole new suite (informational)"
    )
    parser.add_argument(
        "--existing", action="store_true", help="run the pre-existing tests (informational)"
    )
    parser.add_argument("--timeout", type=float, default=60.0, help="seconds per test process")
    options = parser.parse_args()

    with tempfile.TemporaryDirectory(prefix="lifecycle-control-") as tmp:
        control = extract(options.rev, Path(tmp))
        env = dict(os.environ, BOTI_LIFECYCLE_NO_SHRINK="1", BOTI_LIFECYCLE_EXAMPLES="10")
        print(f"control revision {options.rev} -> {control}")

        if options.existing:
            env["BOTI_LIFECYCLE_CONTROL_FILE"] = str(control)
            env["PYTHONPATH"] = os.pathsep.join(
                filter(None, [str(ROOT / "scripts"), env.get("PYTHONPATH")])
            )
            extra = ["-p", "_control_swap"]
            results = run_all(collect(EXISTING, extra, env), extra, env, options.timeout)
            print(f"\n== existing tests against {options.rev}: {dict(Counter(results.values()))}")
            return 0

        env["BOTI_LIFECYCLE_IMPL"] = str(control)
        # The suite is self-contained; cutting conftest discovery at its directory
        # keeps tests/conftest.py (which imports boti) out of interpreters that only
        # have the test tools installed.
        extra = [f"--confcutdir={NEW_SUITE[0]}"]
        selection = [] if options.all else ["-m", "defect"]
        results = run_all(
            collect(NEW_SUITE, [*extra, *selection], env), extra, env, options.timeout
        )
        title = "whole suite" if options.all else "defect-marked tests"
        print(f"\n== {title} against {options.rev}: {dict(Counter(results.values()))}")
        if options.all:
            return 0
        passing = sorted(t for t, outcome in results.items() if outcome in ("passed", "no-test"))
        if passing:
            print(f"\nFAIL: {len(passing)} defect test(s) pass on the known-bad revision:")
            for test_id in passing:
                print(f"  !! {test_id}")
            return 1
        print(f"\nOK: all {len(results)} defect-marked tests fail on {options.rev}")
        return 0


if __name__ == "__main__":
    sys.exit(main())
