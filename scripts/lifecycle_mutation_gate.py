#!/usr/bin/env python3
"""Mutation gate for ``src/boti/core/lifecycle.py``.

Runs mutmut (configured in ``pyproject.toml`` ``[tool.mutmut]``) over the
close barrier with the ``tests/lifecycle`` suite, then compares the surviving
mutants with ``tests/lifecycle/mutation_baseline.toml``, the list of mutants
reviewed as equivalent, each with its reason. The gate fails when a survivor
is not in the baseline. It also reports baseline entries that are now killed,
so stale entries can be removed, but that does not fail the gate.

    lifecycle_mutation_gate.py            # fresh run, then compare
    lifecycle_mutation_gate.py --no-run   # compare the existing mutants/ results only
    lifecycle_mutation_gate.py --show     # print every survivor with its source diff
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BASELINE = ROOT / "tests" / "lifecycle" / "mutation_baseline.toml"
MUTANTS = ROOT / "mutants"
META = MUTANTS / "src" / "boti" / "core" / "lifecycle.py.meta"


def run_mutmut(max_children: int | None) -> None:
    if MUTANTS.exists():
        shutil.rmtree(MUTANTS)
    cmd = [sys.executable, "-m", "mutmut", "run"]
    if max_children:
        cmd += ["--max-children", str(max_children)]
    print("+", " ".join(cmd), flush=True)
    subprocess.run(cmd, cwd=ROOT, check=False)


def results() -> dict[str, int]:
    if not META.exists():
        sys.exit(f"no mutmut results at {META}; run without --no-run first")
    data = json.loads(META.read_text())
    return {k: v for k, v in data["exit_code_by_key"].items() if v is not None}


def survivors(codes: dict[str, int]) -> list[str]:
    # mutmut exit codes: 0 survived, 1 killed, 24 timeout (killed), 33 suspicious/other
    return sorted(name for name, code in codes.items() if code == 0)


def baseline() -> dict[str, str]:
    if not BASELINE.exists():
        return {}
    entries = tomllib.loads(BASELINE.read_text()).get("equivalent", [])
    return {e["name"]: e["reason"] for e in entries}


def show(name: str) -> None:
    subprocess.run([sys.executable, "-m", "mutmut", "show", name], cwd=ROOT, check=False)


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--no-run", action="store_true")
    parser.add_argument("--show", action="store_true")
    parser.add_argument("--max-children", type=int, default=None)
    options = parser.parse_args()

    if not options.no_run:
        run_mutmut(options.max_children)
    codes = results()
    alive = survivors(codes)
    reviewed = baseline()
    killed = sum(1 for c in codes.values() if c != 0)
    total = len(codes)
    print(
        f"\n== mutants: {total}, killed: {killed}, survived: {len(alive)}, "
        f"score: {100.0 * killed / total if total else 0:.1f}%"
    )

    unreviewed = [n for n in alive if n not in reviewed]
    stale = [n for n in reviewed if n not in alive]
    for name in alive:
        tag = "equivalent" if name in reviewed else "UNREVIEWED"
        print(f"  {tag:10} {name}" + (f"  -- {reviewed[name]}" if name in reviewed else ""))
        if options.show:
            show(name)
    for name in stale:
        print(f"  stale      {name}  (in baseline but now killed; remove it)")
    if unreviewed:
        print(f"\nFAIL: {len(unreviewed)} surviving mutant(s) not in {BASELINE.relative_to(ROOT)}")
        return 1
    print(f"\nOK: every survivor is a reviewed equivalent ({len(reviewed)} in baseline)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
