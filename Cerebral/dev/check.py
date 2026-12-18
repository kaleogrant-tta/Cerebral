#!/usr/bin/env python3
"""
check.py -- one command that says whether the Cerebral app code is safe to ship.

    python dev/check.py            # run from the Cerebral/ folder
    python dev/check.py --keep     # reuse dev/fixture/ if it is already built

What it runs, in order (it stops at the first failure):
  1. compile   every .py file in Cerebral/ must at least parse
  2. fixture   build the made-up data file (dev/make_fixture.py)
  3. smoke     open every tab of the app against it (dev/smoke_test.py)
  4. tests     the unit tests in dev/test_*.py (needs pytest)

It uses made-up numbers only. No Drive access, no secrets, no real data.
GitHub runs this same script on every push (.github/workflows/checks.yml).

Exit code 0 = everything passed. Anything else = do not ship.
The data checks on the real database are a separate thing: checks.py, which
the Monday refresh runs before it uploads.
"""
from __future__ import annotations

import argparse
import py_compile
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
APP_DIR = HERE.parent
FIXTURE = HERE / "fixture" / "cerebral_dash.duckdb"


def step_compile() -> bool:
    bad = []
    files = sorted(APP_DIR.glob("*.py")) + sorted(HERE.glob("*.py"))
    for f in files:
        try:
            py_compile.compile(str(f), doraise=True)
        except py_compile.PyCompileError as e:
            bad.append((f.name, str(e).strip().splitlines()[-1]))
    for name, why in bad:
        print(f"   {name}: {why}")
    print(f"   {len(files) - len(bad)} of {len(files)} files parse")
    return not bad


def run(cmd: list[str]) -> bool:
    return subprocess.run(cmd, cwd=str(APP_DIR)).returncode == 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--keep", action="store_true",
                    help="reuse an existing dev/fixture/ instead of rebuilding it")
    args = ap.parse_args()
    py = sys.executable

    tests = sorted(str(p.relative_to(APP_DIR)) for p in HERE.glob("test_*.py"))
    steps = [("compile", step_compile)]
    if not (args.keep and FIXTURE.exists()):
        steps.append(("fixture", lambda: run([py, "dev/make_fixture.py"])))
    steps.append(("smoke", lambda: run([py, "dev/smoke_test.py"])))
    if tests:
        steps.append(("tests", lambda: run([py, "-m", "pytest", "-q", *tests])))

    t0 = time.time()
    for i, (name, fn) in enumerate(steps, 1):
        print(f"\n[{i}/{len(steps)}] {name} ...", flush=True)
        t = time.time()
        ok = fn()
        print(f"[{i}/{len(steps)}] {name}: {'ok' if ok else 'FAILED'} ({time.time() - t:.0f}s)", flush=True)
        if not ok:
            print(f"\nRESULT: FAIL at '{name}' - do not ship this change")
            return 1
    print(f"\nRESULT: PASS - {len(steps)} steps in {time.time() - t0:.0f}s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
