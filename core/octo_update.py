#!/usr/bin/env python3
"""octo_update.py: Safe 1-click self-update (`git pull --ff-only`, verify, rollback & service restart).

Layer 2 module (stdlib + L0 `octo_store` / `octo_policy` only):
- Never overwrites dirty working trees, never force-resets away local commits (`--ff-only` only).
- Verifies pulled code with `core/octo_guard.py` before restarting any daemon; rolls back automatically on failure.
- Fail-closed on active `NOT-AUS` (`stopps/all`) and records an audit receipt in `activity/*`.
- Uses `systemctl --user restart` directly (never `systemd-run` side channels).
"""
from __future__ import annotations

import os
import pathlib
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from typing import Any, Callable

CORE_DIR = pathlib.Path(__file__).resolve().parent
if str(CORE_DIR) not in sys.path:
    sys.path.insert(0, str(CORE_DIR))

from octo_policy import active_stopps, is_stopped
from octo_store import OctoStore, StoreError

CmdRunner = Callable[[list[str], pathlib.Path, int], tuple[int, str, str]]
SpawnFn = Callable[[list[str], pathlib.Path], None]

BACKGROUND_UNITS = ("octo-worker.service", "octo-chat.service")
BOARD_UNIT = "octo-board.service"
MAX_COMMITS_PREVIEW = 10
SAFE_DETAIL_RE = re.compile(r"[^\x20-\x7e]+")
URL_CRED_RE = re.compile(r"(https?://)[^/@\s]+@")
HEX_SHA_RE = re.compile(r"^[0-9a-f]{40}$")


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _clean_detail(raw: str, limit: int = 200) -> str:
    redacted = URL_CRED_RE.sub(r"\1<REDACTED>@", str(raw or ""))
    return SAFE_DETAIL_RE.sub(" ", redacted).strip()[:limit]


def _default_run(cmd: list[str], cwd: pathlib.Path, timeout: int = 25) -> tuple[int, str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") or k in ("GIT_SSH", "GIT_SSH_COMMAND")}
    env["GIT_TERMINAL_PROMPT"] = "0"
    env.setdefault("LC_ALL", "C")
    try:
        proc = subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True, timeout=timeout, env=env, check=False)
        return int(proc.returncode), proc.stdout or "", proc.stderr or ""
    except subprocess.TimeoutExpired:
        return 124, "", "command_timeout"
    except OSError as exc:
        return 127, "", str(exc)


def _default_spawn(cmd: list[str], cwd: pathlib.Path) -> None:
    subprocess.Popen(
        cmd,
        cwd=str(cwd),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
    )


def _git_info(repo_root: pathlib.Path, run: CmdRunner, *, fetch: bool) -> tuple[int, dict[str, Any]]:
    rc, top, _ = run(["git", "rev-parse", "--show-toplevel"], repo_root, 10)
    if rc != 0 or not top.strip():
        return 1, {"ok": False, "error": "not_a_git_repo"}
    rc_b, br_out, _ = run(["git", "rev-parse", "--abbrev-ref", "HEAD"], repo_root, 10)
    branch = br_out.strip()
    if rc_b != 0 or not branch or branch == "HEAD":
        return 1, {"ok": False, "error": "detached_head"}
    rc_h, head_full, _ = run(["git", "rev-parse", "HEAD"], repo_root, 10)
    if rc_h != 0 or not head_full.strip():
        return 1, {"ok": False, "error": "git_head_unreadable"}
    head_sha = head_full.strip()
    rc_st, st_out, err_st = run(["git", "status", "--porcelain"], repo_root, 10)
    if rc_st != 0:
        return 1, {"ok": False, "error": "git_status_failed", "detail": _clean_detail(err_st)}
    dirty_lines = [ln for ln in st_out.splitlines() if ln.strip()]
    rc_u, up_out, _ = run(["git", "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"], repo_root, 10)
    upstream = up_out.strip() if rc_u == 0 else ""
    if not upstream:
        return 1, {
            "ok": False, "error": "no_upstream_configured", "branch": branch,
            "head": head_sha[:7], "head_full": head_sha, "dirty": bool(dirty_lines),
        }
    if fetch:
        rc_f, _, err_f = run(["git", "fetch", "--quiet"], repo_root, 30)
        if rc_f != 0:
            return 1, {
                "ok": False, "error": "git_fetch_failed", "branch": branch,
                "upstream": upstream, "head": head_sha[:7], "detail": _clean_detail(err_f),
            }
    return 0, {
        "branch": branch, "upstream": upstream, "head": head_sha[:7], "head_full": head_sha,
        "dirty": bool(dirty_lines), "dirty_count": len(dirty_lines),
    }


def check_update(
    repo_root: pathlib.Path,
    *,
    fetch: bool = True,
    runner: CmdRunner | None = None,
) -> tuple[int, dict[str, Any]]:
    """Inspect local git state and upstream commits without modifying the repo."""
    run = runner or _default_run
    rc, info = _git_info(repo_root, run, fetch=fetch)
    if rc != 0:
        return rc, info
    rc_cnt, cnt_out, err_cnt = run(["git", "rev-list", "--left-right", "--count", "HEAD...@{u}"], repo_root, 10)
    if rc_cnt != 0:
        return 1, {"ok": False, "error": "git_rev_list_failed", "detail": _clean_detail(err_cnt)}
    parts = cnt_out.strip().split()
    ahead = int(parts[0]) if len(parts) >= 2 and parts[0].isdigit() else 0
    behind = int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else 0
    rc_us, up_sha, err_us = run(["git", "rev-parse", "@{u}"], repo_root, 10)
    up_full = up_sha.strip() if rc_us == 0 else ""
    if not HEX_SHA_RE.fullmatch(up_full):
        return 1, {"ok": False, "error": "git_upstream_unreadable", "detail": _clean_detail(err_us)}
    commits: list[str] = []
    if behind > 0:
        rc_l, log_out, _ = run(
            ["git", "log", "--oneline", f"-n{MAX_COMMITS_PREVIEW}", f"HEAD..{up_full}"],
            repo_root, 10,
        )
        if rc_l == 0:
            commits = [ln.strip()[:140] for ln in log_out.splitlines() if ln.strip()]
    can_update = behind > 0 and ahead == 0 and not info["dirty"]
    return 0, {
        "ok": True,
        "branch": info["branch"],
        "upstream": info["upstream"],
        "head": info["head"],
        "head_full": info["head_full"],
        "upstream_head": up_full[:7],
        "upstream_full": up_full,
        "ahead": ahead,
        "behind": behind,
        "dirty": info["dirty"],
        "dirty_count": info["dirty_count"],
        "up_to_date": behind == 0,
        "can_update": can_update,
        "commits": commits,
        "checked_at": _now_iso(),
    }


def _resolve_store(store: Any, config_path: pathlib.Path | None) -> tuple[Any, str | None]:
    if store is not None:
        return store, None
    if config_path is None:
        return None, None
    try:
        return OctoStore(config_path=str(config_path)), None
    except (StoreError, OSError, RuntimeError, ValueError):
        return None, "stopps_unreadable_fail_closed"


def _check_not_aus_for_update(store: Any) -> str | None:
    if store is None:
        return None
    try:
        docs = store.list_col("stopps")
        stops = active_stopps(docs)
    except (StoreError, OSError, RuntimeError, ValueError, TypeError):
        return "stopps_unreadable_fail_closed"
    if is_stopped(stops, "all"):
        return "blocked_by_not_aus"
    return None


def _record_update_activity(
    store: Any, old_sha: str, new_sha: str, branch: str, count: int, restart_failed: list[str],
) -> None:
    if store is None:
        return
    try:
        doc_id = f"update-{int(time.time())}-{new_sha[:7]}"
        status = "NEEDS_OWNER" if restart_failed else "GREEN"
        fail_note = f" — Neustart fehlgeschlagen: {', '.join(restart_failed)}" if restart_failed else ""
        now_s = _now_iso()
        store.set_doc(f"activity/{doc_id}", {
            "kind": "system_update",
            "mode": "OWNER",
            "op": "system.update",
            "status": status,
            "branch": branch,
            "old_sha": old_sha[:7],
            "new_sha": new_sha[:7],
            "commits_pulled": count,
            "restart_failed": list(restart_failed),
            "summary": f"Octo Slim aktualisiert ({branch}: {old_sha[:7]} -> {new_sha[:7]}, {count} Commit(s)){fail_note}",
            "ts": now_s,
            "created_at": now_s,
        })
    except Exception:
        return


def _restart_services(
    repo_root: pathlib.Path,
    run: CmdRunner,
    spawn: SpawnFn,
    *,
    has_systemctl: bool | None = None,
) -> tuple[list[str], list[str], bool]:
    if has_systemctl is None:
        has_systemctl = bool(shutil.which("systemctl"))
    if not has_systemctl:
        return [], [], False
    restarted: list[str] = []
    failed: list[str] = []
    for unit in BACKGROUND_UNITS:
        rc_a, state_out, _ = run(["systemctl", "--user", "is-active", unit], repo_root, 10)
        if rc_a == 0 or state_out.strip() in ("active", "activating"):
            rc_r, _, _ = run(["systemctl", "--user", "restart", unit], repo_root, 15)
            (restarted if rc_r == 0 else failed).append(unit)
    rc_b, b_out, _ = run(["systemctl", "--user", "is-active", BOARD_UNIT], repo_root, 10)
    board_restarting = False
    if rc_b == 0 or b_out.strip() in ("active", "activating"):
        setup_py = repo_root / "core" / "octo_setup.py"
        try:
            spawn([sys.executable, str(setup_py), "update", "--restart-board-delay", "1.5"], repo_root)
            board_restarting = True
        except OSError:
            failed.append(BOARD_UNIT)
    return restarted, failed, board_restarting


def apply_update(
    repo_root: pathlib.Path,
    *,
    store: Any = None,
    config_path: pathlib.Path | None = None,
    restart_services: bool = True,
    verify_cmd: list[str] | None = None,
    runner: CmdRunner | None = None,
    spawn_fn: SpawnFn | None = None,
    has_systemctl: bool | None = None,
) -> tuple[int, dict[str, Any]]:
    """Fast-forward merge fetched upstream SHA, verify (rollback on failure), restart services & audit."""
    eff_store, store_err = _resolve_store(store, config_path)
    if store_err:
        return 1, {"ok": False, "error": store_err}
    if block_err := _check_not_aus_for_update(eff_store):
        return 1, {"ok": False, "error": block_err}
    run = runner or _default_run
    spawn = spawn_fn or _default_spawn
    rc, status = check_update(repo_root, fetch=True, runner=run)
    if rc != 0:
        return rc, status
    if status["dirty"]:
        return 1, {"ok": False, "error": "working_tree_dirty", "dirty_count": status["dirty_count"], "branch": status["branch"]}
    if status["behind"] == 0:
        return 0, {**status, "updated": False, "restarted": [], "restart_failed": [], "board_restarting": False}
    if status["ahead"] > 0:
        return 1, {
            "ok": False, "error": "branch_diverged_ff_only_required",
            "ahead": status["ahead"], "behind": status["behind"], "branch": status["branch"],
        }
    old_full, target_full = str(status["head_full"]), str(status["upstream_full"])
    if not HEX_SHA_RE.fullmatch(old_full) or not HEX_SHA_RE.fullmatch(target_full):
        return 1, {"ok": False, "error": "invalid_commit_sha"}
    rc_m, _, err_m = run(["git", "merge", "--ff-only", "--quiet", target_full], repo_root, 15)
    if rc_m != 0:
        return 1, {"ok": False, "error": "git_merge_ff_failed", "detail": _clean_detail(err_m)}
    rc_n, new_out, _ = run(["git", "rev-parse", "HEAD"], repo_root, 10)
    new_full = new_out.strip() if rc_n == 0 and HEX_SHA_RE.fullmatch(new_out.strip()) else old_full
    v_cmd = verify_cmd or [sys.executable, str(repo_root / "core" / "octo_guard.py")]
    rc_v, v_out, v_err = run(v_cmd, repo_root, 30)
    if rc_v != 0:
        rc_rb, _, err_rb = run(["git", "reset", "--hard", old_full], repo_root, 15)
        return 1, {
            "ok": False,
            "error": "update_verification_failed_rolled_back" if rc_rb == 0 else "update_verification_and_rollback_failed",
            "rolled_back": rc_rb == 0,
            "rolled_back_to": old_full[:7],
            "detail": _clean_detail(v_err or v_out or err_rb),
        }
    restarted, restart_failed, board_restarting = (
        _restart_services(repo_root, run, spawn, has_systemctl=has_systemctl)
        if restart_services
        else ([], [], False)
    )
    _record_update_activity(eff_store, old_full, new_full, status["branch"], int(status["behind"]), restart_failed)
    payload: dict[str, Any] = {
        "ok": not restart_failed,
        "updated": True,
        "branch": status["branch"],
        "old_sha": old_full[:7],
        "new_sha": new_full[:7],
        "commits_pulled": int(status["behind"]),
        "commits": list(status.get("commits") or []),
        "restarted": restarted,
        "restart_failed": restart_failed,
        "board_restarting": board_restarting,
        "updated_at": _now_iso(),
    }
    if restart_failed:
        payload["error"] = "service_restart_failed"
        payload["detail"] = ", ".join(restart_failed)
        return 1, payload
    return 0, payload


def restart_board_delayed(delay_s: float = 1.5, *, runner: CmdRunner | None = None) -> tuple[int, dict[str, Any]]:
    """Sleep briefly so HTTP 200 reaches the browser, then ask systemd --user to restart octo-board.service."""
    clamped = max(0.5, min(10.0, float(delay_s)))
    time.sleep(clamped)
    run = runner or _default_run
    rc, _, err = run(["systemctl", "--user", "restart", "--no-block", BOARD_UNIT], CORE_DIR.parent, 15)
    return (0 if rc == 0 else 1), {"ok": rc == 0, "unit": BOARD_UNIT, "detail": _clean_detail(err)}
