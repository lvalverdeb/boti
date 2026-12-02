"""Every script in examples/ runs to completion from the repository root.

The scripts are the documented usage of the library; one that fails or hangs
is a regression even when the unit tests pass (the GC-warning sections broke
silently once before). Each runs in its own interpreter so a leaked global,
a changed cwd or a stray event loop cannot bleed into the suite.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = sorted((ROOT / "examples").glob("*.py"))
# Benchmarks: tens of seconds each and they prove nothing about correctness.
RUN_PROFILES = bool(os.environ.get("BOTI_RUN_PROFILE_EXAMPLES"))

pytestmark = pytest.mark.examples


@pytest.mark.parametrize("example", EXAMPLES, ids=lambda path: path.name)
def test_example_runs_cleanly(example: Path) -> None:
    if example.name.startswith("profile_") and not RUN_PROFILES:
        pytest.skip("benchmark; set BOTI_RUN_PROFILE_EXAMPLES=1 to run it")
    # DIAGNOSTIC (branch only): dump every thread's stack if the example hangs.
    import signal

    env = dict(os.environ, PYTHONFAULTHANDLER="1")
    with subprocess.Popen(
        [sys.executable, str(example)],
        cwd=ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    ) as proc:
        try:
            out, err = proc.communicate(timeout=60)
        except subprocess.TimeoutExpired:
            state = f"child poll={proc.poll()} pid={proc.pid}"
            ps = subprocess.run(
                ["ps", "-eo", "pid,ppid,etime,stat,args", "--forest"],
                capture_output=True,
                text=True,
                check=False,
            ).stdout
            proc.send_signal(signal.SIGABRT)
            try:
                out, err = proc.communicate(timeout=30)
            except subprocess.TimeoutExpired:
                proc.kill()
                out, err = proc.communicate()
            pytest.fail(
                f"{example.name} hung; {state}\n--- ps ---\n{ps[-6000:]}\n--- stdout ---\n"
                f"{out[-800:]}\n--- stderr ---\n{err[-4000:]}"
            )
    tail = "\n".join((out + err).splitlines()[-30:])
    assert proc.returncode == 0, f"{example.name} exited {proc.returncode}:\n{tail}"
