#!/usr/bin/env python3
"""octo_setup.py: Minimal onboarding, doctor, NOT-AUS & systemd unit CLI for Octo Slim.

Subcommands:
- `init`: create `~/.config/octo/config.json` from `config/octo.example.json` (0600) if missing
- `doctor`: verify config, Firestore health/stopps, Google OAuth tokens, Drive allowlist & octo_guard
- `systemd [--install]`: render (or install to ~/.config/systemd/user) Type=simple units
  (`octo-worker.service`, `octo-chat.service` — zero standalone Goal timers!)
- `stop <scope>` / `resume <scope>`: toggle `stopps/<scope>` in Firestore
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import sys
from datetime import datetime, timezone
from typing import Any

CORE_DIR = pathlib.Path(__file__).resolve().parent
REPO_ROOT = CORE_DIR.parent
if str(CORE_DIR) not in sys.path:
    sys.path.insert(0, str(CORE_DIR))

from octo_goals import sanitize_goal_doc
from octo_guard import check_working_tree
from octo_policy import active_stopps
from octo_store import FirestoreStore, StoreError

VALID_STOP_SCOPES = ("all", "mail", "drive", "calendar")


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def render_systemd_units(repo_root: pathlib.Path, python_bin: str = "/usr/bin/python3") -> dict[str, str]:
    """Render minimal Type=simple user systemd units (zero standalone Goal timers)."""
    root = str(repo_root.resolve())
    worker_unit = (
        "[Unit]\n"
        "Description=Octo Slim 2-Lane Queue Worker\n"
        "After=network-online.target\n"
        "Wants=network-online.target\n\n"
        "[Service]\n"
        "Type=simple\n"
        f"WorkingDirectory={root}\n"
        f"ExecStart={python_bin} {root}/core/octo_worker.py\n"
        "Restart=always\n"
        "RestartSec=5\n"
        "Environment=PYTHONUNBUFFERED=1\n\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )
    chat_unit = (
        "[Unit]\n"
        "Description=Octo Slim Read-Only Chat Daemon\n"
        "After=network-online.target\n"
        "Wants=network-online.target\n\n"
        "[Service]\n"
        "Type=simple\n"
        f"WorkingDirectory={root}\n"
        f"ExecStart={python_bin} {root}/core/octo_chat.py\n"
        "Restart=always\n"
        "RestartSec=5\n"
        "Environment=PYTHONUNBUFFERED=1\n\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )
    return {"octo-worker.service": worker_unit, "octo-chat.service": chat_unit}


def cmd_init(cfg_path: pathlib.Path, example_path: pathlib.Path) -> tuple[int, dict[str, Any]]:
    if cfg_path.is_file():
        return 0, {"ok": True, "created": False, "path": str(cfg_path), "note": "already_exists"}
    if not example_path.is_file():
        return 1, {"ok": False, "error": f"example_missing:{example_path}"}
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(cfg_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(example_path.read_text(encoding="utf-8"))
    return 0, {"ok": True, "created": True, "path": str(cfg_path)}


def cmd_doctor(
    *,
    cfg_path: pathlib.Path | None = None,
    repo_root: pathlib.Path = REPO_ROOT,
    store: Any | None = None,
    check_live_store: bool = True,
) -> tuple[int, dict[str, Any]]:
    checks: list[dict[str, Any]] = []
    cfg: dict[str, Any] = {}
    try:
        resolved = cfg_path or pathlib.Path(os.environ.get("OCTO_CONFIG", "~/.config/octo/config.json")).expanduser()
        cfg = json.loads(resolved.read_text(encoding="utf-8"))
        if not isinstance(cfg, dict):
            raise ValueError("config_not_json_object")
        proj = str(cfg.get("project") or "").strip()
        checks.append({"name": "config", "ok": bool(proj), "detail": f"project={proj}" if proj else "project missing"})
    except Exception as exc:
        checks.append({"name": "config", "ok": False, "detail": str(exc)})

    folders = [f for f in ((cfg.get("worker") or {}).get("allowed_drive_folders") or []) if str(f).strip()]
    checks.append({"name": "drive_allowlist", "ok": bool(folders), "detail": f"{len(folders)} folder(s)" if folders else "empty (drive uploads fail-closed)"})

    gcfg = dict(cfg.get("google") or {})
    tok_path = pathlib.Path(str(gcfg.get("gmail_token_path") or gcfg.get("token_path") or "~/.config/octo/secrets/gmail_token.json")).expanduser()
    checks.append({"name": "google_token", "ok": tok_path.is_file(), "detail": str(tok_path)})

    findings, stats = check_working_tree(repo_root)
    checks.append({"name": "octo_guard", "ok": not findings, "detail": f"{stats['files']}/20 files, {stats['total_lines']}/7500 LOC" if not findings else findings[0]})

    if check_live_store:
        try:
            st = store or FirestoreStore(config_path=str(cfg_path) if cfg_path else None)
            stops = sorted(active_stopps(st.list_col("stopps")))
            health = st.get_doc("system/health") or {}
            checks.append({"name": "firestore", "ok": True, "detail": f"stopps={stops}, red={int(health.get('red_count') or 0)}"})
        except Exception as exc:
            checks.append({"name": "firestore", "ok": False, "detail": str(exc)[:160]})

    all_ok = all(c["ok"] for c in checks)
    return (0 if all_ok else 1), {"ok": all_ok, "checks": checks}


def cmd_stop_toggle(store: Any, scope: str, active: bool) -> tuple[int, dict[str, Any]]:
    sc = str(scope or "all").strip().lower()
    if sc not in VALID_STOP_SCOPES:
        return 1, {"ok": False, "error": f"invalid_scope:{sc}"}
    doc = {"scope": sc, "active": bool(active), "updated_at": _now_iso(), "updated_by": "cli"}
    try:
        store.set_doc(f"stopps/{sc}", doc)
    except StoreError as exc:
        return 1, {"ok": False, "error": str(exc)}
    return 0, {"ok": True, **doc}


def cmd_add_goal(store: Any, gid: str, raw: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    doc, err = sanitize_goal_doc(gid, raw, now_iso=_now_iso())
    if err or doc is None:
        return 1, {"ok": False, "error": err}
    try:
        store.set_doc(f"goals/{gid}", doc)
    except StoreError as exc:
        return 1, {"ok": False, "error": str(exc)}
    return 0, {"ok": True, "goal_id": gid, **doc}


def cmd_list_goals(store: Any) -> tuple[int, dict[str, Any]]:
    try:
        goals = store.list_col("goals", limit=50)
    except StoreError as exc:
        return 1, {"ok": False, "error": str(exc)}
    return 0, {"ok": True, "goals": goals}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Octo Slim setup & ops CLI")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init")
    p_doc = sub.add_parser("doctor")
    p_doc.add_argument("--offline", action="store_true")
    p_sys = sub.add_parser("systemd")
    p_sys.add_argument("--install", action="store_true")
    p_sys.add_argument("--unit-dir", default="~/.config/systemd/user")
    p_stop = sub.add_parser("stop")
    p_stop.add_argument("scope", nargs="?", default="all")
    p_res = sub.add_parser("resume")
    p_res.add_argument("scope", nargs="?", default="all")
    p_ag = sub.add_parser("add-goal")
    p_ag.add_argument("--id", required=True)
    p_ag.add_argument("--name", required=True)
    p_ag.add_argument("--scope", default="all")
    p_ag.add_argument("--green", default="")
    p_ag.add_argument("--proof", default="")
    p_ag.add_argument("--cmd-json", default="")
    p_ag.add_argument("--daily-at", default="")
    p_ag.add_argument("--interval-s", type=int, default=None)
    p_ag.add_argument("--lane", default="fast")
    p_ag.add_argument("--retry-mode", default="no_auto_retry")
    p_ag.add_argument("--heal-enabled", action="store_true")
    p_ag.add_argument("--repo-dir", default="")
    sub.add_parser("list-goals")
    args = ap.parse_args(argv)

    cfg_path = pathlib.Path(os.environ.get("OCTO_CONFIG", "~/.config/octo/config.json")).expanduser()
    if args.cmd == "init":
        rc, out = cmd_init(cfg_path, REPO_ROOT / "config" / "octo.example.json")
    elif args.cmd == "doctor":
        rc, out = cmd_doctor(cfg_path=cfg_path, repo_root=REPO_ROOT, check_live_store=not args.offline)
    elif args.cmd == "systemd":
        units = render_systemd_units(REPO_ROOT)
        if args.install:
            udir = pathlib.Path(args.unit_dir).expanduser()
            udir.mkdir(parents=True, exist_ok=True)
            for name, content in units.items():
                (udir / name).write_text(content, encoding="utf-8")
            rc, out = 0, {"ok": True, "installed": sorted(units.keys()), "dir": str(udir)}
        else:
            rc, out = 0, {"ok": True, "units": units}
    elif args.cmd in ("stop", "resume"):
        rc, out = cmd_stop_toggle(FirestoreStore(), args.scope, active=(args.cmd == "stop"))
    elif args.cmd == "add-goal":
        try:
            cmd_list = json.loads(args.cmd_json) if args.cmd_json else None
        except Exception:
            cmd_list = "invalid"
        rc, out = cmd_add_goal(FirestoreStore(), args.id, {
            "name": args.name, "scope": args.scope, "green_criterion": args.green, "proof": args.proof,
            "cmd": cmd_list, "daily_at": args.daily_at, "interval_s": args.interval_s, "lane": args.lane,
            "retry_mode": args.retry_mode, "heal_enabled": args.heal_enabled, "repo_dir": args.repo_dir,
        })
    elif args.cmd == "list-goals":
        rc, out = cmd_list_goals(FirestoreStore())
    else:
        rc, out = 1, {"ok": False, "error": "unknown_cmd"}

    print(json.dumps(out, ensure_ascii=False, indent=2))
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
