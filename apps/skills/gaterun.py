#!/usr/bin/env python3
"""apps/skills/gaterun.py: Runtime anti-hallucination goal wrapper for Octo Slim.

Lives outside the core budget (ARCHITECTURE.md Principle 7, stdlib-only).
Enforces three invariants at every goal execution:
1. Pre-flight strict check: goal & all referenced skills must be GREEN with fresh
   SHA-256 hashes and real `probe.run_gate` proofs for deterministic skills.
2. No self-certified GREEN: `run.py` must write its real output artifact to
   `OCTO_RESULT_PATH`; `gaterun.py` ignores self-claimed GREEN and only emits
   GREEN if the deterministic runtime `gate_cmd` exits 0 on that real artifact.
3. Drift/mutation guard: goal and skill hashes must remain unchanged during the run.
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import subprocess
import sys
import tempfile
from typing import Any

SKILLS_APP_DIR = pathlib.Path(__file__).resolve().parent
if str(SKILLS_APP_DIR) not in sys.path:
    sys.path.insert(0, str(SKILLS_APP_DIR))

import probe as skills_probe  # noqa: E402


def _parse_last_json(stdout: str) -> dict[str, Any]:
    for line in reversed((stdout or "").splitlines()):
        s = line.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
            if isinstance(obj, dict):
                return obj
        except ValueError:
            pass
    return {}


def _resolve_runtime_gates(
    workspace: pathlib.Path,
    goal_dir: pathlib.Path,
    goal_info: dict[str, Any],
) -> tuple[list[tuple[list[str], pathlib.Path]], tuple[str, pathlib.Path, list[str], str] | None, str]:
    """Return proven stage skill gate_cmd (mandatory) plus primary gate metadata and optional additive goal verify_cmd."""
    gates: list[tuple[list[str], pathlib.Path]] = []
    primary_gate: tuple[str, pathlib.Path, list[str], str] | None = None
    stages = goal_info.get("stages") or []
    for st in reversed(stages):
        sname = str(st.get("skill") or "").strip()
        if not sname:
            continue
        sdir = workspace / "skills" / sname
        meta, err = skills_probe._read_json(sdir / "skill.json")
        if err or meta is None:
            continue
        verifier, v_errs = skills_probe._validate_verifier(sdir, meta.get("verifier"))
        if not v_errs and "deterministic" in verifier["types"] and verifier["gate_cmd"]:
            argv = skills_probe.resolve_local_cmd(sdir, verifier["gate_cmd"])
            golden, _ = skills_probe._validate_golden_test(sdir, meta.get("golden_test"))
            gates.append((argv, sdir))
            primary_gate = (sname, sdir, argv, str(golden.get("known_bad_fixture") or ""))
            break
    if not gates or primary_gate is None:
        return [], None, "missing_proven_skill_gate_cmd"
    verify_cmd = goal_info.get("verify_cmd") or []
    if verify_cmd:
        gates.append((skills_probe.resolve_local_cmd(goal_dir, list(verify_cmd)), goal_dir))
    return gates, primary_gate, ""


def _verify_gate_rejects_bad_inputs(
    primary_gate: tuple[str, pathlib.Path, list[str], str],
    timeout_s: int,
) -> str:
    """Live anti-hallucination check: primary runtime gate must reject known_bad and empty inputs."""
    sname, sdir, gate_argv, kb_rel = primary_gate
    kb_path = skills_probe._safe_hashed_skill_path(sdir, kb_rel) if kb_rel else None
    if kb_path is None:
        return f"missing_known_bad_fixture:{sname}"
    kb_rc, _ = skills_probe._exec_cmd([*gate_argv, str(kb_path)], cwd=sdir, timeout_s=min(timeout_s, 30))
    if kb_rc in (0, 124):
        return f"verifier_accepts_known_bad:{sname}"
    with tempfile.TemporaryDirectory(prefix="octo-gatecheck-") as td:
        empty_f = pathlib.Path(td) / "empty.tmp"
        empty_f.write_bytes(b"")
        emp_rc, _ = skills_probe._exec_cmd([*gate_argv, str(empty_f)], cwd=sdir, timeout_s=min(timeout_s, 30))
    if emp_rc in (0, 124):
        return f"verifier_accepts_empty_input:{sname}"
    return ""


def _stage_skill_hashes(workspace: pathlib.Path, goal_info: dict[str, Any]) -> dict[str, str]:
    hashes: dict[str, str] = {}
    for st in goal_info.get("stages") or []:
        sname = str(st.get("skill") or "").strip()
        if sname and sname not in hashes:
            sdir = workspace / "skills" / sname
            hashes[sname] = skills_probe.compute_skill_sha256(sdir) if sdir.is_dir() else ""
    return hashes


def _check_mutations(
    workspace: pathlib.Path,
    goal_dir: pathlib.Path,
    goal_info: dict[str, Any],
    goal_sha_before: str,
    skill_shas_before: dict[str, str],
) -> str:
    if skills_probe._find_unexpected_symlinks(goal_dir):
        return "goal_symlink_created_during_run"
    if skills_probe.compute_goal_sha256(goal_dir) != goal_sha_before:
        return "goal_mutated_during_run"
    for sname in skill_shas_before:
        sdir = workspace / "skills" / sname
        if sdir.is_dir() and skills_probe._find_unexpected_symlinks(sdir):
            return "skill_symlink_created_during_run"
    if _stage_skill_hashes(workspace, goal_info) != skill_shas_before:
        return "skill_mutated_during_run"
    return ""


def _effective_timeout(requested: int) -> int:
    raw = os.environ.get("OCTO_JOB_JSON") or ""
    if raw:
        try:
            job = json.loads(raw)
            jt = int(job.get("timeout_s") or 0)
            if jt > 5:
                return min(requested, jt - 3)
        except (ValueError, TypeError):
            pass
    return requested


def run_gated_goal(
    workspace: pathlib.Path,
    goal_slug: str,
    db_path: pathlib.Path | None = None,
    *,
    timeout_s: int = 120,
    worker_mode: bool | None = None,
) -> tuple[int, dict[str, Any]]:
    in_worker = bool(os.environ.get("OCTO_JOB_JSON")) if worker_mode is None else bool(worker_mode)
    eff_timeout = max(1, _effective_timeout(timeout_s))
    ok, goal_info = skills_probe.check_goal_strict(workspace, goal_slug, db_path, require_fresh_proofs=False)
    if not ok:
        reasons = list(goal_info.get("issues") or []) or list(goal_info.get("warnings") or [])
        return (0 if in_worker else 1), {"outcome": "RED", "summary": f"gaterun_blocked:{','.join(reasons) or 'strict_check_failed'}"[:240]}
    goal_dir = workspace / "goals" / goal_slug
    gates, primary_gate, gate_err = _resolve_runtime_gates(workspace, goal_dir, goal_info)
    if gate_err or not gates or primary_gate is None:
        return (0 if in_worker else 1), {"outcome": "RED", "summary": f"gaterun_blocked:{gate_err or 'missing_proven_skill_gate_cmd'}"[:240]}
    gate_sanity_err = _verify_gate_rejects_bad_inputs(primary_gate, eff_timeout)
    if gate_sanity_err:
        return (0 if in_worker else 1), {"outcome": "RED", "summary": f"gaterun_blocked:{gate_sanity_err}"[:240]}
    goal_sha_before = skills_probe.compute_goal_sha256(goal_dir)
    skill_shas_before = _stage_skill_hashes(workspace, goal_info)
    with tempfile.TemporaryDirectory(prefix="octo-gaterun-") as td:
        tdir = pathlib.Path(td)
        out_path = tdir / skills_probe.safe_artifact_name(str(goal_info.get("expected_artifact") or ""), "result.json")
        env = dict(os.environ, OCTO_RESULT_PATH=str(out_path), OCTO_WORKSPACE=str(workspace))
        if db_path is not None:
            env["OCTO_DB_PATH"] = str(db_path)
        try:
            proc = subprocess.run(
                [sys.executable, str(goal_dir / "run.py")],
                cwd=str(goal_dir),
                env=env,
                capture_output=True,
                text=True,
                timeout=eff_timeout,
            )
        except subprocess.TimeoutExpired:
            return 1, {"outcome": "RED", "summary": f"goal_timeout:{eff_timeout}s"}
        except OSError as exc:
            return 1, {"outcome": "RED", "summary": f"goal_exec_error:{exc}"[:240]}
        mut_err = _check_mutations(workspace, goal_dir, goal_info, goal_sha_before, skill_shas_before)
        if mut_err:
            return (0, {"outcome": "NEEDS_OWNER", "summary": mut_err}) if in_worker else (1, {"outcome": "RED", "summary": mut_err})
        parsed = _parse_last_json(proc.stdout)
        summary = str(parsed.get("summary") or "").strip()
        reported = str(parsed.get("outcome") or "").strip().upper()
        if proc.returncode != 0:
            err_tail = (proc.stderr.strip() or summary or f"rc={proc.returncode}")[:200]
            return 1, {"outcome": "RED", "summary": f"goal_run_failed:{err_tail}"[:240]}
        if reported == "RED":
            return (0 if in_worker else 1), {"outcome": "RED", "summary": (summary or "goal_reported_red")[:240]}
        if reported == "NEEDS_OWNER":
            return 0, {"outcome": "NEEDS_OWNER", "summary": (summary or "needs_owner")[:240]}
        if out_path.is_symlink() or not out_path.is_file() or not skills_probe._is_within(tdir, out_path) or out_path.stat().st_size == 0:
            return 1, {"outcome": "RED", "summary": "missing_or_empty_result_artifact"}
        art_sha = skills_probe._file_sha256(out_path)
        for gate_argv, gate_cwd in gates:
            gate_rc, gate_detail = skills_probe._exec_cmd([*gate_argv, str(out_path)], cwd=gate_cwd, timeout_s=eff_timeout)
            if gate_rc != 0:
                return 1, {"outcome": "RED", "summary": f"runtime_gate_failed:rc={gate_rc}:{gate_detail}"[:240]}
    mut_after = _check_mutations(workspace, goal_dir, goal_info, goal_sha_before, skill_shas_before)
    if mut_after:
        return (0, {"outcome": "NEEDS_OWNER", "summary": mut_after}) if in_worker else (1, {"outcome": "RED", "summary": mut_after})
    final_summary = f"{summary} [artifact:{art_sha[:12]}]" if summary else f"verified [artifact:{art_sha[:12]}]"
    return 0, {"outcome": "GREEN", "summary": final_summary[:240], "artifact_sha256": art_sha}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Octo Slim anti-hallucination runtime gate wrapper")
    ap.add_argument("goal", help="Goal slug inside <workspace>/goals/")
    ap.add_argument("--workspace", default=str(skills_probe.DEFAULT_WORKSPACE))
    ap.add_argument("--db", default=str(skills_probe.DEFAULT_DB_PATH))
    ap.add_argument("--timeout", type=int, default=120)
    args = ap.parse_args(argv)
    ws = pathlib.Path(args.workspace).expanduser()
    db = pathlib.Path(args.db).expanduser() if args.db else None
    rc, payload = run_gated_goal(ws, args.goal, db, timeout_s=max(1, int(args.timeout)))
    print(json.dumps(payload, ensure_ascii=False))
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
