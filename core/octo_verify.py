#!/usr/bin/env python3
"""octo_verify.py: Mechanical verification runner for Octo Slim.

Runs:
  1. core/octo_guard.py (stdlib-only, acyclic layers, <=650 LOC/file, <=26 files, <=9,000 LOC, <=80 LOC/fn, CC<=30, 0 semicolons, syntax & secrets)
  2. Unit/security/airbag/worker test suite under tests/
  3. Optional live SQLite health check when --live is passed
"""
from __future__ import annotations

import argparse
import pathlib
import subprocess
import sys

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
CORE_DIR = REPO_ROOT / "core"


def run_step(label: str, cmd: list[str]) -> bool:
    print(f"[octo-verify] {label} ...")
    res = subprocess.run(cmd, cwd=str(REPO_ROOT), text=True)
    if res.returncode != 0:
        print(f"[octo-verify] FAIL: {label} (rc={res.returncode})", file=sys.stderr)
        return False
    return True


def check_live_health() -> bool:
    if str(CORE_DIR) not in sys.path:
        sys.path.insert(0, str(CORE_DIR))
    from octo_store import OctoStore, StoreError

    try:
        store = OctoStore()
        health = store.get_doc("system/health")
    except (OSError, StoreError, KeyError) as exc:
        print(f"[octo-verify] FAIL: live health unreadable ({exc})", file=sys.stderr)
        return False
    if not isinstance(health, dict):
        print("[octo-verify] FAIL: system/health missing", file=sys.stderr)
        return False
    red = int(health.get("red_count") or 0)
    if red > 0:
        print(f"[octo-verify] FAIL: system/health reports {red} RED job(s)", file=sys.stderr)
        return False
    print(f"[octo-verify] live health ok (updated_at={health.get('updated_at')})")
    return True


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Octo Slim mechanical verification")
    ap.add_argument("--unit-only", action="store_true", help="Run guard + unit tests only (default)")
    ap.add_argument("--live", action="store_true", help="Also verify live SQLite system/health")
    args = ap.parse_args(argv)

    ok = run_step("octo_guard (architecture, complexity, anti-code-golf, budget & secrets)", [sys.executable, str(CORE_DIR / "octo_guard.py")])
    if not ok:
        return 1
    ok = run_step("unittest suite", [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py", "-v"])
    if not ok:
        return 1
    if args.live and not args.unit_only:
        if not check_live_health():
            return 1
    print("[octo-verify] ALL GREEN")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
