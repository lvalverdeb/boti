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
    proc = subprocess.run(
        [sys.executable, str(example)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    tail = "\n".join((proc.stdout + proc.stderr).splitlines()[-30:])
    assert proc.returncode == 0, f"{example.name} exited {proc.returncode}:\n{tail}"
