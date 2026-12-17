#!/usr/bin/env python3
"""apps/skills/probe.py: Transparent skill/goal catalog, dependency probe & model-bound golden-test gatekeeper.

Lives outside the Octo Slim core budget (ARCHITECTURE.md Principle 7, stdlib-only).
Enforces four invariants:
1. Transparency: every skill declares local_bins, isolated .venv packages, required_auth,
   ephemeral_stack (Colab/Docker/Podman), verifier, and golden_test in `skill.json`.
2. No Proof = No GREEN: a skill cannot claim `verified` without a valid verifier contract,
   golden_test definition, verified auth/deps, and a fresh model-bound golden-test proof
   (real artifact SHA-256 + matching current skill_sha256 + independent judge + known-bad).
3. Model-Bound Compatibility: proofs are scoped to `(model, effort)` and `skill_sha256`.
   Switching models never inherits GREEN; editing skill files invalidates stale proofs.
4. Reuse-First / Anti-Shadow-Skill: goals must reference catalog skills (favoring `verified`),
   check compatibility for the goal's configured model, never embed private `.venv/`, and flag
   bloated routers (> 200 LOC).
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
from typing import Any

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
if str(REPO_ROOT / "core") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "core"))

from octo_store import OctoStore, StoreError  # noqa: E402

DEFAULT_WORKSPACE = pathlib.Path("~/octo-workspace").expanduser()
DEFAULT_DB_PATH = pathlib.Path("~/.local/share/octo/octo.db").expanduser()
SAFE_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
SAFE_PKG_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]{0,63}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
VALID_STATUSES = frozenset({"experimental", "verified", "deprecated"})
VALID_RUNTIMES = frozenset({"local_bins", "local_venv", "docker", "podman", "colab", "hybrid"})
VALID_VERIFIER_TYPES = frozenset({"deterministic", "blind_review", "visual_judge", "llm_judge"})
VALID_EFFORTS = frozenset({"low", "medium", "high", "xhigh"})
DISALLOWED_GATE_FLAGS = frozenset({"-c", "-m", "-e", "--eval"})
DISALLOWED_SHORT_FLAG_RE = re.compile(r"^-[A-Za-z]*[cme]")
MAX_GOAL_ROUTER_LOC = 200
MAX_GOAL_TOTAL_LOC = 300
MAX_SKILL_TOTAL_LOC = 1000
LOC_IGNORED_PARTS = frozenset({"__pycache__", ".venv", "venv", ".git", "proofs", "golden", "tests"})
IGNORED_HASH_PARTS = frozenset({"__pycache__", ".venv", "venv", ".git", "proofs"})
IGNORED_HASH_FILES = frozenset({"onboarding_proof.json"})


def _count_py_loc(root: pathlib.Path) -> int:
    total = 0
    if not root.is_dir():
        return 0
    for p in root.rglob("*.py"):
        if p.is_symlink() or not p.is_file() or not _is_within(root, p):
            continue
        rel_parts = p.relative_to(root).parts
        if any(part in LOC_IGNORED_PARTS for part in rel_parts):
            continue
        try:
            total += len(p.read_text(encoding="utf-8", errors="ignore").splitlines())
        except OSError:
            pass
    return total


def _read_json(path: pathlib.Path) -> tuple[dict[str, Any] | None, str]:
    if not path.is_file():
        return None, f"missing:{path.name}"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return None, f"invalid_json:{exc}"
    if not isinstance(data, dict):
        return None, "json_not_object"
    return data, ""


def _str_list(raw: Any, field: str, issues: list[str]) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        issues.append(f"invalid_list:{field}")
        return []
    out: list[str] = []
    bad = False
    for x in raw:
        if isinstance(x, str) and x.strip():
            out.append(x.strip())
        else:
            bad = True
    if bad:
        issues.append(f"invalid_list_item:{field}")
    return out


def _is_within(parent: pathlib.Path, child: pathlib.Path) -> bool:
    try:
        pr, cr = parent.resolve(), child.resolve()
    except (OSError, ValueError):
        return False
    return cr != pr and pr in cr.parents


def _is_hashed_rel_path(rel: pathlib.Path) -> bool:
    if any(part in IGNORED_HASH_PARTS or part.startswith(".") for part in rel.parts):
        return False
    if rel.suffix == ".pyc" or rel.as_posix() in IGNORED_HASH_FILES:
        return False
    return True


def _safe_hashed_skill_path(skill_dir: pathlib.Path, raw: str) -> pathlib.Path | None:
    s = str(raw or "").strip()
    if not s or "\x00" in s or skill_dir.is_symlink():
        return None
    p = pathlib.Path(s)
    if p.is_absolute():
        return None
    parts = p.parts
    if not parts or any(part in ("", ".", "..") for part in parts):
        return None
    rel = pathlib.Path(*parts)
    if not _is_hashed_rel_path(rel):
        return None
    cur = skill_dir
    for part in parts:
        cur = cur / part
        if cur.is_symlink():
            return None
    return cur if _is_within(skill_dir, cur) else None


def _find_unexpected_symlinks(skill_dir: pathlib.Path) -> list[str]:
    if skill_dir.is_symlink() or not skill_dir.is_dir():
        return []
    skip_dirs = frozenset({"__pycache__", ".venv", "venv", ".git"})
    found: list[str] = []
    for dirpath, dirnames, filenames in os.walk(skill_dir, followlinks=False):
        dp = pathlib.Path(dirpath)
        kept_dirs: list[str] = []
        for d in sorted(dirnames):
            cand = dp / d
            if cand.is_symlink():
                found.append(cand.relative_to(skill_dir).as_posix())
                continue
            if d in skip_dirs:
                continue
            kept_dirs.append(d)
        dirnames[:] = kept_dirs
        for f in sorted(filenames):
            cand = dp / f
            if cand.is_symlink():
                found.append(cand.relative_to(skill_dir).as_posix())
    return found


def _file_sha256(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def compute_skill_sha256(skill_dir: pathlib.Path) -> str:
    """Deterministic SHA-256 over all regular skill files (excluding venvs, caches, and proofs)."""
    base = skill_dir.resolve()
    files: list[tuple[str, pathlib.Path]] = []
    for item in sorted(base.rglob("*")):
        if item.is_symlink() or not item.is_file() or not _is_within(base, item):
            continue
        rel = item.relative_to(base)
        if not _is_hashed_rel_path(rel):
            continue
        files.append((rel.as_posix(), item))
    h = hashlib.sha256()
    for rel_posix, path in sorted(files, key=lambda x: x[0]):
        h.update(rel_posix.encode("utf-8") + b"\x00")
        h.update(_file_sha256(path).encode("ascii") + b"\n")
    return h.hexdigest()


def _model_key(model: str, effort: str) -> str:
    return f"{model}@{effort}"


def _proof_filename(model: str, effort: str) -> str:
    return f"{model}__{effort}.json"


def _load_auth_inventory(db_path: pathlib.Path | None) -> tuple[dict[str, dict[str, Any]] | None, str]:
    if db_path is None or not db_path.is_file():
        return None, "db_missing"
    try:
        store = OctoStore(db_path=db_path)
        inv = store.get_doc("system/inventory")
    except (StoreError, OSError):
        return None, "db_unreadable"
    if not isinstance(inv, dict) or not isinstance(inv.get("items"), list):
        return None, "inventory_missing"
    out: dict[str, dict[str, Any]] = {}
    for item in inv["items"]:
        if isinstance(item, dict) and item.get("id"):
            out[str(item["id"])] = item
    return out, ""


def _check_venv_packages(skill_dir: pathlib.Path, packages: list[str]) -> list[dict[str, Any]]:
    if not packages:
        return []
    py = skill_dir / ".venv" / "bin" / "python"
    if not py.is_file():
        return [{"package": p, "ok": False, "detail": "venv_missing"} for p in packages]
    code = (
        "import importlib, importlib.metadata as md, sys\n"
        "n, m = sys.argv[1], sys.argv[2]\n"
        "try:\n"
        "    print(md.version(n))\n"
        "except Exception:\n"
        "    importlib.import_module(m)\n"
        "    print('importable')\n"
    )
    results: list[dict[str, Any]] = []
    for pkg in packages:
        if not SAFE_PKG_RE.fullmatch(pkg):
            results.append({"package": pkg, "ok": False, "detail": "invalid_package_name"})
            continue
        mod = pkg.replace("-", "_")
        try:
            proc = subprocess.run([str(py), "-I", "-c", code, pkg, mod], capture_output=True, text=True, timeout=10)
            ok = proc.returncode == 0
            detail = (proc.stdout.strip() or proc.stderr.strip() or f"rc={proc.returncode}")[:80]
        except (OSError, subprocess.TimeoutExpired) as exc:
            ok, detail = False, str(exc)[:80]
        results.append({"package": pkg, "ok": ok, "detail": detail})
    return results


def _validate_verifier(skill_dir: pathlib.Path, raw: Any) -> tuple[dict[str, Any], list[str]]:
    errors: list[str] = []
    if not isinstance(raw, dict):
        return {"types": [], "green_criterion": "", "gate_cmd": [], "requires_known_bad": False}, ["missing_verifier"]
    vtypes = _str_list(raw.get("types"), "verifier.types", errors)
    if not vtypes or any(t not in VALID_VERIFIER_TYPES for t in vtypes):
        errors.append("invalid_verifier_types")
    criterion = str(raw.get("green_criterion") or "").strip()
    if not criterion:
        errors.append("missing_green_criterion")
    gate_cmd = _str_list(raw.get("gate_cmd"), "verifier.gate_cmd", errors)
    gate_files_found = 0
    for idx, tok in enumerate(gate_cmd):
        if idx == 0 and tok in ("python3", "bash", "sh"):
            continue
        if tok in DISALLOWED_GATE_FLAGS or DISALLOWED_SHORT_FLAG_RE.match(tok):
            errors.append(f"disallowed_gate_flag:{tok}")
            continue
        if tok.startswith("-"):
            continue
        resolved = _safe_hashed_skill_path(skill_dir, tok)
        if resolved is None or not resolved.is_file():
            errors.append(f"missing_gate_file:{tok}")
        else:
            gate_files_found += 1
    if "deterministic" in vtypes and gate_files_found == 0:
        errors.append("deterministic_verifier_missing_gate_file")
    req_kb = ("deterministic" in vtypes) or (raw.get("requires_known_bad") is True)
    return {"types": vtypes, "green_criterion": criterion, "gate_cmd": gate_cmd, "requires_known_bad": req_kb}, errors


def _validate_golden_test(skill_dir: pathlib.Path, raw: Any) -> tuple[dict[str, Any], list[str]]:
    errors: list[str] = []
    if not isinstance(raw, dict):
        return {"task": "", "input_path": "", "expected_artifact": "", "known_bad_fixture": ""}, ["missing_golden_test"]
    task = str(raw.get("task") or "").strip()
    expected = str(raw.get("expected_artifact") or "").strip()
    input_path = str(raw.get("input_path") or "").strip()
    kb_fixture = str(raw.get("known_bad_fixture") or "").strip()
    if not task:
        errors.append("missing_golden_task")
    if not expected:
        errors.append("missing_golden_expected_artifact")
    if input_path:
        res = _safe_hashed_skill_path(skill_dir, input_path)
        if res is None or not res.exists() or (res.is_dir() and not any(
            not f.is_symlink() and f.is_file() and _is_hashed_rel_path(f.relative_to(skill_dir))
            for f in res.rglob("*")
        )):
            errors.append(f"missing_golden_input:{input_path}")
    if kb_fixture:
        res_kb = _safe_hashed_skill_path(skill_dir, kb_fixture)
        if res_kb is None or not res_kb.exists() or (res_kb.is_dir() and not any(
            not f.is_symlink() and f.is_file() and _is_hashed_rel_path(f.relative_to(skill_dir))
            for f in res_kb.rglob("*")
        )):
            errors.append(f"missing_golden_known_bad:{kb_fixture}")
    return {"task": task, "input_path": input_path, "expected_artifact": expected, "known_bad_fixture": kb_fixture}, errors


def _validate_single_proof(
    proof: dict[str, Any],
    verifier: dict[str, Any],
    expected_skill_sha: str,
    source_name: str,
) -> dict[str, Any]:
    issues: list[str] = []
    model = str(proof.get("model") or "").strip().lower()
    effort = str(proof.get("effort") or "").strip().lower()
    if not SAFE_SLUG_RE.fullmatch(model):
        issues.append("proof_invalid_model")
    if effort not in VALID_EFFORTS:
        issues.append(f"proof_invalid_effort:{effort or 'empty'}")
    verdict = str(proof.get("verdict") or "").strip().upper()
    if verdict not in ("GREEN", "RED"):
        issues.append(f"proof_invalid_verdict:{verdict or 'empty'}")
    recorded_skill_sha = str(proof.get("skill_sha256") or "").strip().lower()
    stale = False
    if not SHA256_RE.fullmatch(recorded_skill_sha):
        issues.append("proof_invalid_skill_sha256")
    elif recorded_skill_sha != expected_skill_sha:
        stale = True
        issues.append("proof_stale_skill_sha256")
    p_types = set(_str_list(proof.get("verifier_types"), "proof.verifier_types", issues))
    if verdict == "GREEN":
        missing_types = sorted(set(verifier.get("types") or []) - p_types)
        if missing_types:
            issues.append(f"proof_missing_verifier_types:{','.join(missing_types)}")
        if proof.get("independent_judge") is not True:
            issues.append("proof_missing_independent_judge")
        if verifier.get("requires_known_bad") and proof.get("known_bad_tested") is not True:
            issues.append("proof_missing_known_bad_test")
    if not str(proof.get("checked_artifact") or "").strip():
        issues.append("proof_missing_checked_artifact")
    art_sha = str(proof.get("artifact_sha256") or "").strip().lower()
    if not SHA256_RE.fullmatch(art_sha):
        issues.append("proof_invalid_artifact_sha256")
    if not str(proof.get("verified_at") or "").strip():
        issues.append("proof_missing_verified_at")
    key = _model_key(model, effort) if (model and effort) else source_name
    fresh_green = (verdict == "GREEN") and (not issues)
    fresh_red = (verdict == "RED") and (not stale) and all(i not in ("proof_invalid_model", "proof_invalid_effort", "proof_invalid_skill_sha256") for i in issues)
    return {
        "source": source_name,
        "model": model,
        "effort": effort,
        "model_key": key,
        "verdict": verdict,
        "ok": fresh_green,
        "incompatible": fresh_red,
        "stale": stale,
        "skill_sha256": recorded_skill_sha[:12],
        "checked_artifact": str(proof.get("checked_artifact") or ""),
        "artifact_sha256": art_sha[:12],
        "independent_judge": proof.get("independent_judge") is True,
        "known_bad_tested": proof.get("known_bad_tested") is True,
        "verified_at": str(proof.get("verified_at") or ""),
        "issues": issues,
    }


def _load_model_proofs(
    skill_dir: pathlib.Path,
    verifier: dict[str, Any],
    expected_skill_sha: str,
) -> dict[str, Any]:
    proofs_dir = skill_dir / "proofs"
    entries: list[dict[str, Any]] = []
    corrupt_files: list[str] = []
    if proofs_dir.is_symlink() or (proofs_dir.exists() and not _is_within(skill_dir, proofs_dir)):
        corrupt_files.append("proofs_dir_outside_skill")
    elif proofs_dir.is_dir():
        for pf in sorted(proofs_dir.glob("*.json")):
            if pf.is_symlink() or not _is_within(proofs_dir, pf):
                corrupt_files.append(f"{pf.name}:proof_outside_dir")
                entries.append({"source": pf.name, "model_key": pf.name, "ok": False, "incompatible": False, "stale": False, "verdict": "INVALID", "issues": ["proof_outside_dir"]})
                continue
            raw, err = _read_json(pf)
            if err or raw is None:
                corrupt_files.append(f"{pf.name}:{err or 'invalid_proof'}")
                entries.append({"source": pf.name, "model_key": pf.name, "ok": False, "incompatible": False, "stale": False, "verdict": "INVALID", "issues": [err or "invalid_proof"]})
                continue
            entry = _validate_single_proof(raw, verifier, expected_skill_sha, pf.name)
            valid_identity = bool(SAFE_SLUG_RE.fullmatch(entry["model"]) and entry["effort"] in VALID_EFFORTS)
            if not valid_identity:
                entry["ok"] = False
                entry["incompatible"] = False
                corrupt_files.append(f"{pf.name}:proof_invalid_identity")
            else:
                expected_name = _proof_filename(entry["model"], entry["effort"])
                if pf.name != expected_name:
                    entry["issues"].append(f"proof_filename_mismatch:{expected_name}")
                    entry["ok"] = False
                    entry["incompatible"] = False
                    corrupt_files.append(f"{pf.name}:proof_filename_mismatch")
            entries.append(entry)
    legacy = skill_dir / "onboarding_proof.json"
    if not entries and not corrupt_files and legacy.is_file() and not legacy.is_symlink() and _is_within(skill_dir, legacy):
        raw, err = _read_json(legacy)
        if err or raw is None:
            corrupt_files.append(f"{legacy.name}:{err or 'invalid_proof'}")
            entries.append({"source": legacy.name, "model_key": legacy.name, "ok": False, "incompatible": False, "stale": False, "verdict": "INVALID", "issues": [err or "invalid_proof"]})
        else:
            leg_entry = _validate_single_proof(raw, verifier, expected_skill_sha, legacy.name)
            if not (SAFE_SLUG_RE.fullmatch(leg_entry["model"]) and leg_entry["effort"] in VALID_EFFORTS):
                leg_entry["ok"] = False
                leg_entry["incompatible"] = False
                corrupt_files.append(f"{legacy.name}:proof_invalid_identity")
            entries.append(leg_entry)
    by_model: dict[str, dict[str, Any]] = {}
    for e in entries:
        if not (SAFE_SLUG_RE.fullmatch(str(e.get("model") or "")) and e.get("effort") in VALID_EFFORTS):
            continue
        if any(i.startswith("proof_filename_mismatch") for i in e.get("issues") or []):
            continue
        mk = e["model_key"]
        if mk in by_model:
            corrupt_files.append(f"{e['source']}:duplicate_model_proof:{mk}")
            by_model[mk]["ok"] = False
            by_model[mk]["issues"].append("duplicate_model_proof")
            continue
        by_model[mk] = e
    verified_models = sorted(k for k, e in by_model.items() if e["ok"])
    incompatible_models = sorted(k for k, e in by_model.items() if e["incompatible"])
    stale_models = sorted(k for k, e in by_model.items() if e["stale"])
    return {
        "present": bool(entries),
        "ok": bool(verified_models) and not corrupt_files,
        "entries": entries,
        "by_model": by_model,
        "corrupt_files": corrupt_files,
        "verified_models": verified_models,
        "incompatible_models": incompatible_models,
        "stale_models": stale_models,
    }


def _check_skill_auth(
    required_auth: list[str],
    auth_inv: dict[str, dict[str, Any]] | None,
    auth_err: str,
    issues: list[str],
) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []
    for aid in required_auth:
        if auth_inv is None:
            checks.append({"id": aid, "ok": False, "account": "", "detail": auth_err or "inventory_unavailable"})
            issues.append(f"auth_inventory_unavailable:{aid}")
            continue
        item = auth_inv.get(aid)
        if item and str(item.get("status") or "").lower() in ("connected", "green", "ok"):
            checks.append({"id": aid, "ok": True, "account": str(item.get("account") or ""), "detail": "connected"})
        else:
            checks.append({"id": aid, "ok": False, "account": "", "detail": str((item or {}).get("status") or "missing")})
            issues.append(f"auth_not_ready:{aid}")
    return checks


def _evaluate_target_model(proof_summary: dict[str, Any], target_model: str, target_effort: str) -> tuple[bool, list[str], list[str]]:
    if not target_model:
        return bool(proof_summary["ok"]), [], []
    eff = (target_effort or "high").strip().lower()
    if not SAFE_SLUG_RE.fullmatch(target_model.strip().lower()) or eff not in VALID_EFFORTS:
        return False, [f"invalid_target_model:{target_model}@{eff}"], []
    key = _model_key(target_model.strip().lower(), eff)
    entry = proof_summary["by_model"].get(key)
    if entry is None:
        return False, [], [f"model_untested:{key}"]
    if entry["ok"]:
        return True, [], []
    if entry["incompatible"]:
        return False, [f"model_incompatible:{key}"], []
    if entry["stale"]:
        return False, [], [f"model_proof_stale:{key}"]
    return False, [f"model_proof_invalid:{key}:" + ";".join(entry.get("issues") or [])], []


def probe_skill(
    skill_dir: pathlib.Path,
    auth_inv: dict[str, dict[str, Any]] | None,
    auth_err: str = "",
    *,
    target_model: str = "",
    target_effort: str = "high",
) -> dict[str, Any]:
    slug = skill_dir.name
    issues: list[str] = []
    warnings: list[str] = []
    if not SAFE_SLUG_RE.fullmatch(slug):
        issues.append("invalid_slug")
    if skill_dir.is_symlink():
        return {"name": slug, "declared_status": "invalid", "health": "RED", "onboarding_ready": False, "used_by_goals": [], "issues": issues + ["symlink_skill_dir"], "warnings": []}
    skill_md = skill_dir / "SKILL.md"
    if skill_md.is_symlink():
        issues.append("symlink_SKILL.md")
    elif not skill_md.is_file() or not _is_within(skill_dir, skill_md):
        issues.append("missing_SKILL.md")
    skill_json = skill_dir / "skill.json"
    if skill_json.is_symlink() or (skill_json.exists() and not _is_within(skill_dir, skill_json)):
        return {"name": slug, "declared_status": "invalid", "health": "RED", "onboarding_ready": False, "used_by_goals": [], "issues": issues + ["symlink_skill.json"], "warnings": []}
    meta, err = _read_json(skill_json)
    if err or meta is None:
        return {"name": slug, "declared_status": "invalid", "health": "RED", "onboarding_ready": False, "used_by_goals": [], "issues": issues + [err], "warnings": []}
    for sym in _find_unexpected_symlinks(skill_dir):
        if sym != "SKILL.md":
            issues.append(f"unexpected_symlink:{sym}")
    if str(meta.get("name") or "").strip() != slug:
        issues.append("name_dir_mismatch")
    status = str(meta.get("status") or "experimental").strip().lower()
    if status not in VALID_STATUSES:
        issues.append(f"invalid_status:{status}")
    runtime = str(meta.get("runtime") or "").strip().lower()
    if runtime not in VALID_RUNTIMES:
        issues.append(f"invalid_runtime:{runtime}")
    bins = [{"bin": b, "ok": bool(shutil.which(b)), "path": shutil.which(b) or ""} for b in _str_list(meta.get("local_bins"), "local_bins", issues)]
    issues.extend(f"missing_bin:{b['bin']}" for b in bins if not b["ok"])
    venv_pkgs = _check_venv_packages(skill_dir, _str_list(meta.get("local_venv_packages"), "local_venv_packages", issues))
    issues.extend(f"missing_venv_pkg:{vp['package']}" for vp in venv_pkgs if not vp["ok"])
    auth_checks = _check_skill_auth(_str_list(meta.get("required_auth"), "required_auth", issues), auth_inv, auth_err, issues)
    ephemeral_stack = _str_list(meta.get("ephemeral_stack"), "ephemeral_stack", issues)
    side_effects = _str_list(meta.get("side_effects"), "side_effects", issues)
    rails = _str_list(meta.get("rails"), "rails", issues)
    if side_effects and not rails:
        issues.append("missing_side_effect_rails")
    skill_py_loc = _count_py_loc(skill_dir)
    if skill_py_loc > MAX_SKILL_TOTAL_LOC:
        issues.append(f"bloated_skill_total:{skill_py_loc}>{MAX_SKILL_TOTAL_LOC}")
    verifier, v_errs = _validate_verifier(skill_dir, meta.get("verifier"))
    golden, g_errs = _validate_golden_test(skill_dir, meta.get("golden_test"))
    issues.extend(v_errs + g_errs)
    model_independent = meta.get("model_independent") is True and verifier.get("types") == ["deterministic"]
    skill_sha = compute_skill_sha256(skill_dir)
    proof_summary = _load_model_proofs(skill_dir, verifier, skill_sha)
    if proof_summary["corrupt_files"]:
        issues.extend(f"corrupt_proof:{c}" for c in proof_summary["corrupt_files"])
    if status == "verified" and not proof_summary["ok"]:
        reason = "stale_proofs" if proof_summary["stale_models"] else "missing_or_invalid_proof"
        issues.append(f"unverified_claim:{reason}")
    if model_independent and proof_summary["ok"]:
        model_ok, m_issues, m_warnings = True, [], []
    else:
        model_ok, m_issues, m_warnings = _evaluate_target_model(proof_summary, target_model, target_effort)
    issues.extend(m_issues)
    warnings.extend(m_warnings)
    if proof_summary["stale_models"] and not target_model:
        warnings.append("stale_model_proofs:" + ",".join(proof_summary["stale_models"]))
    onboarding_ready = (status != "deprecated") and (not issues) and model_ok and all(a["ok"] is True for a in auth_checks)
    health = "RED" if issues else ("GREEN" if (status == "verified" and onboarding_ready and not warnings) else "YELLOW")
    return {
        "name": slug,
        "declared_status": status,
        "runtime": runtime,
        "skill_sha256": skill_sha,
        "health": health,
        "onboarding_ready": onboarding_ready,
        "local_bins": bins,
        "local_venv_packages": venv_pkgs,
        "required_auth": auth_checks,
        "ephemeral_stack": ephemeral_stack,
        "side_effects": side_effects,
        "rails": rails,
        "model_independent": model_independent,
        "total_py_loc": skill_py_loc,
        "verifier": verifier,
        "golden_test": golden,
        "model_proofs": proof_summary,
        "verified_models": proof_summary["verified_models"],
        "incompatible_models": proof_summary["incompatible_models"],
        "stale_models": proof_summary["stale_models"],
        "used_by_goals": [],
        "issues": issues,
        "warnings": warnings,
    }


def _check_stage_model_compat(
    sinfo: dict[str, Any],
    sname: str,
    model: str,
    effort: str,
    issues: list[str],
    warnings: list[str],
) -> str:
    if not model:
        return "unspecified"
    if sinfo.get("model_independent") and (sinfo.get("model_proofs") or {}).get("ok"):
        return "model_independent:deterministic"
    if not SAFE_SLUG_RE.fullmatch(model) or effort not in VALID_EFFORTS:
        issues.append(f"invalid_stage_model:{sname}:{model}@{effort}")
        return f"invalid:{model}@{effort}"
    key = _model_key(model, effort)
    proofs = (sinfo.get("model_proofs") or {}).get("by_model") or {}
    entry = proofs.get(key)
    if entry is None:
        warnings.append(f"skill_model_untested:{sname}:{key}")
        return f"untested:{key}"
    if entry.get("ok"):
        return f"verified:{key}"
    if entry.get("incompatible"):
        issues.append(f"skill_model_incompatible:{sname}:{key}")
        return f"incompatible:{key}"
    if entry.get("stale"):
        warnings.append(f"skill_model_stale:{sname}:{key}")
        return f"stale:{key}"
    issues.append(f"skill_model_proof_invalid:{sname}:{key}")
    return f"invalid:{key}"


def probe_goal(goal_dir: pathlib.Path, skills_by_name: dict[str, dict[str, Any]]) -> dict[str, Any]:
    slug = goal_dir.name
    issues: list[str] = []
    warnings: list[str] = []
    if not SAFE_SLUG_RE.fullmatch(slug):
        issues.append("invalid_slug")
    if goal_dir.is_symlink():
        return {"name": slug, "health": "RED", "stages": [], "issues": issues + ["symlink_goal_dir"], "warnings": []}
    goal_json = goal_dir / "goal.json"
    if goal_json.is_symlink() or (goal_json.exists() and not _is_within(goal_dir, goal_json)):
        return {"name": slug, "health": "RED", "stages": [], "issues": issues + ["symlink_goal.json"], "warnings": []}
    meta, err = _read_json(goal_json)
    if err or meta is None:
        return {"name": slug, "health": "RED", "stages": [], "issues": issues + [err], "warnings": []}
    if str(meta.get("name") or "").strip() != slug:
        issues.append("name_dir_mismatch")
    if (goal_dir / ".venv").exists() or (goal_dir / "venv").exists():
        issues.append("shadow_venv_in_goal")
    goal_model = str(meta.get("model") or "").strip().lower()
    goal_effort = str(meta.get("effort") or "high").strip().lower()
    router = goal_dir / "run.py"
    if router.is_symlink():
        issues.append("symlink_goal_router")
        router_loc = 0
    else:
        try:
            router_loc = len(router.read_text(encoding="utf-8", errors="ignore").splitlines()) if (router.is_file() and _is_within(goal_dir, router)) else 0
        except OSError:
            router_loc = 0
    if router_loc > MAX_GOAL_ROUTER_LOC:
        issues.append(f"bloated_goal_router:{router_loc}>{MAX_GOAL_ROUTER_LOC}")
    total_py_loc = _count_py_loc(goal_dir)
    if total_py_loc > MAX_GOAL_TOTAL_LOC:
        issues.append(f"bloated_goal_total:{total_py_loc}>{MAX_GOAL_TOTAL_LOC}")
    stages_out: list[dict[str, Any]] = []
    raw_stages = meta.get("stages")
    if not isinstance(raw_stages, list) or not raw_stages:
        issues.append("missing_stages")
    else:
        for st in raw_stages:
            if not isinstance(st, dict):
                issues.append("invalid_stage_entry")
                continue
            sid = str(st.get("id") or "").strip() or f"stage-{len(stages_out) + 1}"
            sname = str(st.get("skill") or "").strip()
            sinfo = skills_by_name.get(sname)
            if not sname or sinfo is None:
                issues.append(f"unknown_skill:{sname or sid}")
                stages_out.append({"id": sid, "skill": sname, "skill_status": "missing", "skill_health": "RED", "model_compat": "missing"})
                continue
            sinfo["used_by_goals"].append(slug)
            if sinfo["declared_status"] == "deprecated":
                issues.append(f"deprecated_skill:{sname}")
            elif sinfo["declared_status"] != "verified":
                warnings.append(f"unverified_skill:{sname}")
            if sinfo["health"] == "RED":
                issues.append(f"skill_red:{sname}")
            elif sinfo["health"] != "GREEN":
                warnings.append(f"skill_not_green:{sname}")
            st_model = str(st.get("model") or goal_model).strip().lower()
            st_effort = str(st.get("effort") or goal_effort).strip().lower()
            compat = _check_stage_model_compat(sinfo, sname, st_model, st_effort, issues, warnings)
            stages_out.append({
                "id": sid,
                "skill": sname,
                "skill_status": sinfo["declared_status"],
                "skill_health": sinfo["health"],
                "model_compat": compat,
                "verifier_types": sinfo.get("verifier", {}).get("types", []),
            })
    health = "RED" if issues else ("YELLOW" if warnings else "GREEN")
    return {"name": slug, "model": goal_model, "effort": goal_effort if goal_model else "", "health": health, "router_loc": router_loc, "total_py_loc": total_py_loc, "stages": stages_out, "issues": issues, "warnings": warnings}


def probe_workspace(workspace: pathlib.Path, db_path: pathlib.Path | None = None) -> dict[str, Any]:
    auth_inv, auth_err = _load_auth_inventory(db_path)
    skills_dir, goals_dir = workspace / "skills", workspace / "goals"
    skills: dict[str, dict[str, Any]] = {}
    if skills_dir.is_dir():
        for entry in sorted(skills_dir.iterdir()):
            if entry.name.startswith("."):
                continue
            if entry.is_symlink() or (entry.is_dir() and _is_within(skills_dir, entry)):
                skills[entry.name] = probe_skill(entry, auth_inv, auth_err)
    goals: list[dict[str, Any]] = []
    if goals_dir.is_dir():
        for entry in sorted(goals_dir.iterdir()):
            if entry.name.startswith("."):
                continue
            if entry.is_symlink() or (entry.is_dir() and _is_within(goals_dir, entry)):
                goals.append(probe_goal(entry, skills))
    for s in skills.values():
        s["used_by_goals"] = sorted(set(s.get("used_by_goals") or []))
    return {
        "workspace": str(workspace),
        "skills": list(skills.values()),
        "goals": goals,
        "summary": {
            "skills_total": len(skills),
            "skills_verified": sum(1 for s in skills.values() if s["declared_status"] == "verified" and s["health"] == "GREEN"),
            "skills_red": sum(1 for s in skills.values() if s["health"] == "RED"),
            "goals_total": len(goals),
            "goals_red": sum(1 for g in goals if g["health"] == "RED"),
        },
    }


def init_workspace(workspace: pathlib.Path) -> dict[str, Any]:
    created: list[str] = []
    for sub in ("skills", "goals", "runs"):
        p = workspace / sub
        if not p.exists():
            p.mkdir(parents=True, exist_ok=True)
            created.append(str(p))
    return {"workspace": str(workspace), "created": created}


def scaffold_skill(workspace: pathlib.Path, slug: str, runtime: str, verifier_types: list[str]) -> tuple[bool, str]:
    if not SAFE_SLUG_RE.fullmatch(slug):
        return False, f"invalid_slug:{slug}"
    if runtime not in VALID_RUNTIMES:
        return False, f"invalid_runtime:{runtime}"
    vtypes = [v.strip() for v in verifier_types if str(v).strip()]
    if not vtypes or any(v not in VALID_VERIFIER_TYPES for v in vtypes):
        return False, f"invalid_verifier_types:{','.join(vtypes) or 'empty'}"
    sdir = workspace / "skills" / slug
    if sdir.exists() or sdir.is_symlink():
        return False, f"skill_already_exists:{sdir}"
    for sub in ("gates", "golden", "proofs"):
        (sdir / sub).mkdir(parents=True, exist_ok=True)
    (sdir / "SKILL.md").write_text(f"---\nname: {slug}\ndescription: TODO\n---\n\n# {slug}\n", encoding="utf-8")
    manifest = {
        "name": slug,
        "status": "experimental",
        "runtime": runtime,
        "local_bins": [],
        "local_venv_packages": [],
        "required_auth": [],
        "ephemeral_stack": [],
        "golden_test": {
            "task": "TODO: reproducible mini end-to-end task executed by the candidate model",
            "input_path": "",
            "expected_artifact": "TODO: expected real output artifact",
            "known_bad_fixture": "",
        },
        "verifier": {
            "types": vtypes,
            "gate_cmd": ["python3", "gates/verify.py"] if "deterministic" in vtypes else [],
            "green_criterion": "TODO: objective green criterion verified on the real output artifact",
            "requires_known_bad": "deterministic" in vtypes,
        },
    }
    (sdir / "skill.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return True, str(sdir)


def record_model_proof(
    workspace: pathlib.Path,
    slug: str,
    *,
    model: str,
    effort: str,
    verdict: str,
    artifact_path: pathlib.Path,
    verifier_types: list[str],
    known_bad_tested: bool,
    independent_judge: bool,
    notes: str = "",
) -> tuple[bool, str]:
    m_clean, e_clean, v_clean = model.strip().lower(), effort.strip().lower(), verdict.strip().upper()
    if not SAFE_SLUG_RE.fullmatch(slug):
        return False, f"invalid_slug:{slug}"
    if not SAFE_SLUG_RE.fullmatch(m_clean) or e_clean not in VALID_EFFORTS:
        return False, f"invalid_model_or_effort:{m_clean}@{e_clean}"
    if v_clean not in ("GREEN", "RED"):
        return False, f"invalid_verdict:{v_clean}"
    sdir = workspace / "skills" / slug
    if sdir.is_symlink() or not sdir.is_dir() or not _is_within(workspace / "skills", sdir):
        return False, f"skill_not_found:{sdir}"
    art = artifact_path.expanduser().resolve()
    if not art.is_file():
        return False, f"artifact_not_found:{art}"
    vtypes = [v.strip() for v in verifier_types if str(v).strip()]
    if not vtypes or any(v not in VALID_VERIFIER_TYPES for v in vtypes):
        return False, f"invalid_verifier_types:{','.join(vtypes) or 'empty'}"
    proof_dir = sdir / "proofs"
    if proof_dir.is_symlink() or (proof_dir.exists() and (not proof_dir.is_dir() or not _is_within(sdir, proof_dir))):
        return False, f"proofs_dir_unsafe:{proof_dir}"
    try:
        proof_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return False, f"proof_write_failed:{exc}"
    if not _is_within(sdir, proof_dir):
        return False, f"proofs_dir_unsafe:{proof_dir}"
    payload = {
        "model": m_clean,
        "effort": e_clean,
        "verdict": v_clean,
        "skill_sha256": compute_skill_sha256(sdir),
        "verifier_types": vtypes,
        "checked_artifact": str(art),
        "artifact_sha256": _file_sha256(art),
        "independent_judge": bool(independent_judge),
        "known_bad_tested": bool(known_bad_tested),
        "verified_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "notes": notes.strip()[:400],
    }
    target = proof_dir / _proof_filename(m_clean, e_clean)
    tmp = target.with_suffix(".json.tmp")
    if target.is_symlink() or tmp.is_symlink() or target.is_dir() or tmp.is_dir():
        return False, f"proof_target_unsafe:{target}"
    try:
        tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        tmp.replace(target)
    except OSError as exc:
        return False, f"proof_write_failed:{exc}"
    return True, str(target)


def _format_report(rep: dict[str, Any]) -> str:
    lines = [f"Octo Workspace: {rep['workspace']}"]
    lines.append(f"Skills ({rep['summary']['skills_verified']}/{rep['summary']['skills_total']} verified, {rep['summary']['skills_red']} red):")
    for s in rep["skills"]:
        eph = f" | ephemeral={','.join(s['ephemeral_stack'])}" if s.get("ephemeral_stack") else ""
        used = ",".join(s.get("used_by_goals") or []) or "none"
        vtypes = ",".join(s.get("verifier", {}).get("types") or []) or "MISSING"
        vmods = ",".join(s.get("verified_models") or []) or "none"
        lines.append(f"  [{s['health']}] {s['name']} ({s['declared_status']}, {s.get('runtime')}, verifier={vtypes}, models={vmods}, goals={used}{eph})")
        if s.get("issues"):
            lines.append(f"         issues: {', '.join(s['issues'])}")
        if s.get("warnings"):
            lines.append(f"         warnings: {', '.join(s['warnings'])}")
    lines.append(f"Goals ({rep['summary']['goals_total']} total, {rep['summary']['goals_red']} red):")
    for g in rep["goals"]:
        chain = " -> ".join(f"{st['id']}:{st['skill']}({st['skill_status']},{st.get('model_compat', '')})" for st in g.get("stages") or []) or "none"
        mtag = f" [{g['model']}@{g['effort']}]" if g.get("model") else ""
        lines.append(f"  [{g['health']}] {g['name']}{mtag} | {chain}")
        if g.get("issues"):
            lines.append(f"         issues: {', '.join(g['issues'])}")
        if g.get("warnings"):
            lines.append(f"         warnings: {', '.join(g['warnings'])}")
    return "\n".join(lines)


def _build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Octo Slim Skill & Goal Transparency Probe + Model-Bound Golden-Test Gatekeeper")
    ap.add_argument("--workspace", default=str(DEFAULT_WORKSPACE))
    ap.add_argument("--db", default=str(DEFAULT_DB_PATH))
    ap.add_argument("--json", action="store_true")
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("init")
    sub.add_parser("probe")
    p_hash = sub.add_parser("skill-hash")
    p_hash.add_argument("skill")
    p_chk = sub.add_parser("onboard-check")
    p_chk.add_argument("skill")
    p_chk.add_argument("--model", default="")
    p_chk.add_argument("--effort", default="high")
    p_scf = sub.add_parser("scaffold-skill")
    p_scf.add_argument("skill")
    p_scf.add_argument("--runtime", default="local_venv")
    p_scf.add_argument("--verifier", default="deterministic", help="Comma-separated verifier types")
    p_rec = sub.add_parser("record-proof")
    p_rec.add_argument("skill")
    p_rec.add_argument("--model", required=True)
    p_rec.add_argument("--effort", default="high")
    p_rec.add_argument("--verdict", required=True, choices=("GREEN", "RED"))
    p_rec.add_argument("--artifact", required=True)
    p_rec.add_argument("--verifier-types", required=True, help="Comma-separated verifier types run")
    p_rec.add_argument("--known-bad-tested", action="store_true")
    p_rec.add_argument("--independent-judge", action="store_true")
    p_rec.add_argument("--notes", default="")
    return ap


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    ws = pathlib.Path(args.workspace).expanduser()
    db = pathlib.Path(args.db).expanduser() if args.db else None
    cmd = args.cmd or "probe"
    if cmd == "init":
        res = init_workspace(ws)
        print(json.dumps(res, indent=2) if args.json else f"Initialized workspace: {res['workspace']}")
        return 0
    if cmd == "skill-hash":
        sdir = ws / "skills" / args.skill
        if not SAFE_SLUG_RE.fullmatch(args.skill) or sdir.is_symlink() or not sdir.is_dir() or not _is_within(ws / "skills", sdir):
            print(json.dumps({"ok": False, "error": "skill_not_found"}) if args.json else f"skill_not_found: {sdir}")
            return 1
        sha = compute_skill_sha256(sdir)
        print(json.dumps({"skill": args.skill, "skill_sha256": sha}) if args.json else sha)
        return 0
    if cmd == "scaffold-skill":
        ok, msg = scaffold_skill(ws, args.skill, args.runtime, [x.strip() for x in args.verifier.split(",") if x.strip()])
        print(json.dumps({"ok": ok, "detail": msg}) if args.json else msg)
        return 0 if ok else 1
    if cmd == "record-proof":
        ok, msg = record_model_proof(
            ws, args.skill, model=args.model, effort=args.effort, verdict=args.verdict,
            artifact_path=pathlib.Path(args.artifact),
            verifier_types=[x.strip() for x in args.verifier_types.split(",") if x.strip()],
            known_bad_tested=args.known_bad_tested, independent_judge=args.independent_judge, notes=args.notes,
        )
        print(json.dumps({"ok": ok, "detail": msg}) if args.json else msg)
        return 0 if ok else 1
    if cmd == "onboard-check":
        sdir = ws / "skills" / args.skill
        if not SAFE_SLUG_RE.fullmatch(args.skill) or sdir.is_symlink() or not sdir.is_dir() or not _is_within(ws / "skills", sdir):
            print(json.dumps({"ok": False, "error": "skill_not_found"}) if args.json else f"skill_not_found: {sdir}")
            return 1
        auth_inv, auth_err = _load_auth_inventory(db)
        res = probe_skill(sdir, auth_inv, auth_err, target_model=args.model, target_effort=args.effort)
        summary = {"skills_total": 1, "skills_verified": int(res["onboarding_ready"]), "skills_red": int(res["health"] == "RED"), "goals_total": 0, "goals_red": 0}
        print(json.dumps(res, indent=2) if args.json else _format_report({"workspace": str(ws), "skills": [res], "goals": [], "summary": summary}))
        return 0 if res["onboarding_ready"] else 1
    rep = probe_workspace(ws, db)
    print(json.dumps(rep, indent=2) if args.json else _format_report(rep))
    return 0 if (rep["summary"]["skills_red"] == 0 and rep["summary"]["goals_red"] == 0) else 1


if __name__ == "__main__":
    raise SystemExit(main())
