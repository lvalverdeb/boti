"""Every module in tools/ runs its demo to completion and is documented.

The tools are the runnable templates behind docs/LIFECYCLE_USE_CASES.md; each
demo asserts the lifecycle behaviour it illustrates, so one that fails or
hangs means the behaviour or the template changed. Each runs in its own
interpreter, like the examples.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TOOLS = sorted(path for path in (ROOT / "tools").glob("*.py") if not path.name.startswith("_"))
USE_CASES = ROOT / "docs" / "LIFECYCLE_USE_CASES.md"

pytestmark = pytest.mark.tools


@pytest.mark.parametrize("tool", TOOLS, ids=lambda path: path.name)
def test_tool_demo_runs_cleanly(tool: Path) -> None:
    proc = subprocess.run(
        [sys.executable, str(tool)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    tail = "\n".join((proc.stdout + proc.stderr).splitlines()[-30:])
    assert proc.returncode == 0, f"{tool.name} exited {proc.returncode}:\n{tail}"


def test_readme_lists_every_tool() -> None:
    readme = (ROOT / "tools" / "README.md").read_text()
    missing = [path.name for path in TOOLS if f"`{path.name}`" not in readme]
    assert not missing, f"tools/README.md does not list: {missing}"


def test_use_case_doc_points_at_existing_tools() -> None:
    referenced = set(re.findall(r"tools/(\w+\.py)", USE_CASES.read_text()))
    assert referenced, "the use-case document names no tools"
    missing = sorted(name for name in referenced if not (ROOT / "tools" / name).exists())
    assert not missing, f"docs/LIFECYCLE_USE_CASES.md refers to missing tools: {missing}"
    unreferenced = sorted(path.name for path in TOOLS if path.name not in referenced)
    assert not unreferenced, f"tools not mentioned in the use-case document: {unreferenced}"
