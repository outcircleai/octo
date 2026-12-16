#!/usr/bin/env python3
"""octo_setup.py: Zero-Cloud onboarding, doctor, live inventory, NOT-AUS & systemd CLI for Octo Slim.

Layer 3 CLI entrypoint (depends only on Layer 0-2 — zero dependency on `octo_worker`).
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import secrets
import shutil
import sys
from datetime import datetime, timezone
from typing import Any

CORE_DIR = pathlib.Path(__file__).resolve().parent
REPO_ROOT = CORE_DIR.parent
if str(CORE_DIR) not in sys.path:
    sys.path.insert(0, str(CORE_DIR))

from octo_goals import clear_goal_queue_state, sanitize_goal_doc
from octo_guard import MAX_CORE_BOARD_FILES, MAX_TOTAL_LINES, check_working_tree
from octo_policy import active_stopps
from octo_preflight import cmd_check_goal, collect_live_inventory, publish_inventory
from octo_store import OctoStore, StoreError, hash_password, resolve_db_path

VALID_STOP_SCOPES = ("all", "mail", "drive", "calendar")


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def detect_agent_cli() -> str:
    local_agy = pathlib.Path("~/.local/bin/agy").expanduser()
    if local_agy.is_file() and os.access(local_agy, os.X_OK):
        return str(local_agy)
    return next((p for n in ("agy", "claude", "codex") if (p := shutil.which(n))), "")


def render_systemd_units(repo_root: pathlib.Path, python_bin: str = "/usr/bin/python3") -> dict[str, str]:
    root = str(repo_root.resolve())
    tmpl = (
        "[Unit]\nDescription={desc}\nAfter=network-online.target\nWants=network-online.target\n\n"
        "[Service]\nType=simple\nWorkingDirectory={root}\nExecStart={py} {root}/{script}\n"
        "Restart=always\nRestartSec=5\nEnvironment=PYTHONUNBUFFERED=1\n"
        "Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin\n\n[Install]\nWantedBy=default.target\n"
    )
    return {
        "octo-board.service": tmpl.format(desc="Octo Slim Local Board Server", root=root, py=python_bin, script="board/app.py"),
        "octo-worker.service": tmpl.format(desc="Octo Slim 2-Lane Queue Worker", root=root, py=python_bin, script="core/octo_worker.py"),
        "octo-chat.service": tmpl.format(desc="Octo Slim Interactive Brain-Chat Daemon", root=root, py=python_bin, script="core/octo_chat.py"),
    }


def cmd_init(
    cfg_path: pathlib.Path,
    example_path: pathlib.Path,
    *,
    password: str | None = None,
    host: str = "127.0.0.1",
    port: int = 8787,
    db_path: str | None = None,
) -> tuple[int, dict[str, Any]]:
    if cfg_path.is_file():
        return 0, {"ok": True, "created": False, "path": str(cfg_path), "note": "already_exists"}
    if not example_path.is_file():
        return 1, {"ok": False, "error": f"example_missing:{example_path}"}
    cfg = json.loads(example_path.read_text(encoding="utf-8"))
    if db_path:
        cfg["db_path"] = db_path
    bhost = str(host or "127.0.0.1").strip()
    cfg.setdefault("board", {}).update({"host": bhost, "port": int(port), "url": f"http://{bhost}:{int(port)}"})
    raw_pw = str(password or "").strip() or secrets.token_urlsafe(12)
    owner = str(cfg.get("auth", {}).get("owner") or "owner")
    cfg.setdefault("auth", {}).update({"owner": owner, "session_secret": secrets.token_hex(32), "password_hash": hash_password(raw_pw)})
    cli_bin = detect_agent_cli()
    if cli_bin:
        cfg.setdefault("chat", {}).update({"mode": "agent", "cmd": [cli_bin]})
        if pathlib.Path(cli_bin).name == "agy":
            cfg["chat"]["agy_bin"] = cli_bin
            cfg.setdefault("mail_triage", {})["agy_bin"] = cli_bin
            cfg.setdefault("worker", {}).setdefault("self_heal", {})["agy_bin"] = cli_bin
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    with os.fdopen(os.open(str(cfg_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as fh:
        fh.write(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n")
    st = OctoStore(config_path=str(cfg_path))
    out: dict[str, Any] = {
        "ok": True, "created": True, "path": str(cfg_path), "db_path": st.db_path,
        "board_url": cfg["board"]["url"], "agent_cli": cli_bin or "not_found",
    }
    if not password:
        out["initial_password"] = raw_pw
    return 0, out


def cmd_set_password(cfg_path: pathlib.Path, password: str) -> tuple[int, dict[str, Any]]:
    pw = str(password or "").strip()
    if len(pw) < 6:
        return 1, {"ok": False, "error": "password_too_short_min_6"}
    if not cfg_path.is_file():
        return 1, {"ok": False, "error": f"config_missing:{cfg_path}"}
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    cfg.setdefault("auth", {})["password_hash"] = hash_password(pw)
    cfg["auth"]["session_secret"] = cfg["auth"].get("session_secret") or secrets.token_hex(32)
    tmp = cfg_path.with_suffix(".json.tmp")
    with os.fdopen(os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as fh:
        fh.write(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n")
    os.replace(tmp, cfg_path)
    return 0, {"ok": True, "path": str(cfg_path)}


def _doctor_config_check(cfg_path: pathlib.Path | None) -> tuple[dict[str, Any], dict[str, Any]]:
    try:
        resolved = cfg_path or pathlib.Path(os.environ.get("OCTO_CONFIG", "~/.config/octo/config.json")).expanduser()
        cfg = json.loads(resolved.read_text(encoding="utf-8"))
        if not isinstance(cfg, dict):
            raise ValueError("config_not_json_object")
        auth = dict(cfg.get("auth") or {})
        dbp = resolve_db_path(cfg)
        cfg_ok = bool(dbp and auth.get("session_secret") and auth.get("password_hash"))
        return cfg, {"name": "config", "ok": cfg_ok, "detail": f"db={dbp}" if cfg_ok else "missing db_path or auth secrets"}
    except Exception as exc:
        return {}, {"name": "config", "ok": False, "detail": str(exc)}


def cmd_doctor(
    *,
    cfg_path: pathlib.Path | None = None,
    repo_root: pathlib.Path = REPO_ROOT,
    store: Any | None = None,
    check_live_store: bool = True,
) -> tuple[int, dict[str, Any]]:
    cfg, cfg_check = _doctor_config_check(cfg_path)
    checks: list[dict[str, Any]] = [cfg_check]
    chat_cfg = dict(cfg.get("chat") or {})
    chat_cmd = chat_cfg.get("cmd") or []
    cli_head = str(chat_cfg.get("agy_bin") or (chat_cmd[0] if isinstance(chat_cmd, list) and chat_cmd else "")).strip()
    cli_ok = bool(cli_head and (pathlib.Path(cli_head).expanduser().is_file() or shutil.which(cli_head)))
    cli_detail = cli_head if cli_ok else (f"not_found:{cli_head}" if cli_head else "not configured (optional)")
    checks.append({"name": "agent_cli", "ok": cli_ok or not cli_head, "detail": cli_detail})
    gcfg = dict(cfg.get("google") or {})
    raw_tok = gcfg.get("gmail_token_path") or gcfg.get("token_path") or "~/.config/octo/secrets/gmail_token.json"
    tok_path = pathlib.Path(str(raw_tok)).expanduser()
    g_detail = f"connected ({tok_path.name})" if tok_path.is_file() else "not configured (optional)"
    checks.append({"name": "google_optional", "ok": True, "detail": g_detail})
    findings, stats = check_working_tree(repo_root)
    g_ok = f"{stats['files']}/{MAX_CORE_BOARD_FILES} files, {stats['total_lines']}/{MAX_TOTAL_LINES} LOC"
    checks.append({"name": "octo_guard", "ok": not findings, "detail": g_ok if not findings else findings[0]})
    if check_live_store:
        try:
            st = store or OctoStore(config_path=str(cfg_path) if cfg_path else None)
            stops = sorted(active_stopps(st.list_col("stopps")) or set())
            health = st.get_doc("system/health") or {}
            checks.append({"name": "sqlite", "ok": True, "detail": f"stopps={stops}, red={int(health.get('red_count') or 0)}"})
        except Exception as exc:
            checks.append({"name": "sqlite", "ok": False, "detail": str(exc)[:160]})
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
    now_s = _now_iso()
    doc, err = sanitize_goal_doc(gid, raw, now_iso=now_s)
    if err or doc is None:
        return 1, {"ok": False, "error": err}
    try:
        store.set_doc(f"goals/{gid}", doc)
    except StoreError as exc:
        return 1, {"ok": False, "error": str(exc)}
    clear_goal_queue_state(store, gid, now_iso=now_s, reason="goal_reset")
    return 0, {"ok": True, "goal_id": gid, **doc}


def cmd_delete_goal(store: Any, gid: str) -> tuple[int, dict[str, Any]]:
    now_s = _now_iso()
    try:
        if store.get_doc(f"goals/{gid}") is None:
            return 1, {"ok": False, "error": "goal_not_found"}
        store.delete_doc(f"goals/{gid}")
    except (StoreError, ValueError) as exc:
        return 1, {"ok": False, "error": str(exc)}
    clear_goal_queue_state(store, gid, now_iso=now_s, reason="goal_deleted")
    return 0, {"ok": True, "deleted": gid}


def cmd_list_goals(store: Any) -> tuple[int, dict[str, Any]]:
    try:
        goals = store.list_col("goals", limit=50)
    except StoreError as exc:
        return 1, {"ok": False, "error": str(exc)}
    return 0, {"ok": True, "goals": goals}


def _safe_load_cfg(cfg_path: pathlib.Path) -> dict[str, Any]:
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8")) if cfg_path.is_file() else {}
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Octo Slim setup & ops CLI")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_init = sub.add_parser("init")
    for fl, kw in (
        ("--password", {"default": ""}), ("--host", {"default": "127.0.0.1"}),
        ("--port", {"type": int, "default": 8787}), ("--db-path", {"default": ""}),
    ):
        p_init.add_argument(fl, **kw)
    sub.add_parser("set-password").add_argument("--password", required=True)
    sub.add_parser("doctor").add_argument("--offline", action="store_true")
    p_inv = sub.add_parser("inventory")
    p_inv.add_argument("--publish", action="store_true")
    p_inv.add_argument("--offline", action="store_true")
    p_sys = sub.add_parser("systemd")
    p_sys.add_argument("--install", action="store_true")
    p_sys.add_argument("--unit-dir", default="~/.config/systemd/user")
    sub.add_parser("stop").add_argument("scope", nargs="?", default="all")
    sub.add_parser("resume").add_argument("scope", nargs="?", default="all")
    p_ag = sub.add_parser("add-goal")
    for fl, kw in (
        ("--id", {"required": True}), ("--name", {"required": True}), ("--scope", {"default": "all"}),
        ("--green", {"default": ""}), ("--proof", {"default": ""}), ("--cmd-json", {"required": True}),
        ("--daily-at", {"default": ""}), ("--interval-s", {"type": int, "default": None}),
        ("--lane", {"default": "fast"}), ("--retry-mode", {"default": "no_auto_retry"}),
        ("--heal-enabled", {"action": "store_true"}), ("--repo-dir", {"default": ""}),
    ):
        p_ag.add_argument(fl, **kw)
    p_cg = sub.add_parser("check-goal")
    for fl, kw in (
        ("--goal-id", {"default": ""}), ("--scope", {"default": "all"}), ("--cmd-json", {"default": ""}),
        ("--retry-mode", {"default": "no_auto_retry"}), ("--heal-enabled", {"action": "store_true"}),
        ("--needs", {"default": ""}),
    ):
        p_cg.add_argument(fl, **kw)
    sub.add_parser("delete-goal").add_argument("--id", required=True)
    sub.add_parser("list-goals")
    return ap


def _dispatch_cli(args: argparse.Namespace, cfg_path: pathlib.Path) -> tuple[int, dict[str, Any]]:
    if args.cmd == "init":
        return cmd_init(
            cfg_path, REPO_ROOT / "config" / "octo.example.json",
            password=args.password or None, host=args.host, port=args.port, db_path=args.db_path or None,
        )
    if args.cmd == "set-password":
        return cmd_set_password(cfg_path, args.password)
    if args.cmd == "doctor":
        return cmd_doctor(cfg_path=cfg_path, repo_root=REPO_ROOT, check_live_store=not args.offline)
    if args.cmd == "inventory":
        cfg_data = _safe_load_cfg(cfg_path)
        inv = (
            publish_inventory(OctoStore(), cfg_data, resolve_live_accounts=not args.offline)
            if args.publish else collect_live_inventory(cfg_data, resolve_live_accounts=not args.offline)
        )
        return 0, {"ok": True, **inv}
    if args.cmd == "systemd":
        units = render_systemd_units(REPO_ROOT)
        if not args.install:
            return 0, {"ok": True, "units": units}
        udir = pathlib.Path(args.unit_dir).expanduser()
        udir.mkdir(parents=True, exist_ok=True)
        for name, content in units.items():
            (udir / name).write_text(content, encoding="utf-8")
        return 0, {"ok": True, "installed": sorted(units.keys()), "dir": str(udir)}
    if args.cmd in ("stop", "resume"):
        return cmd_stop_toggle(OctoStore(), args.scope, active=(args.cmd == "stop"))
    return _dispatch_goal_cli(args, cfg_path)


def _dispatch_goal_cli(args: argparse.Namespace, cfg_path: pathlib.Path) -> tuple[int, dict[str, Any]]:
    if args.cmd == "add-goal":
        try:
            cmd_list: Any = json.loads(args.cmd_json) if args.cmd_json else None
        except Exception:
            cmd_list = "invalid"
        return cmd_add_goal(OctoStore(), args.id, {
            "name": args.name, "scope": args.scope, "green_criterion": args.green, "proof": args.proof,
            "cmd": cmd_list, "daily_at": args.daily_at, "interval_s": args.interval_s,
            "lane": args.lane, "retry_mode": args.retry_mode, "heal_enabled": args.heal_enabled, "repo_dir": args.repo_dir,
        })
    if args.cmd == "check-goal":
        try:
            parsed_cmd = json.loads(args.cmd_json) if args.cmd_json else None
        except Exception:
            parsed_cmd = None
        needs_l = [x.strip() for x in str(args.needs or "").split(",") if x.strip()]
        return cmd_check_goal(
            _safe_load_cfg(cfg_path), OctoStore(), goal_id=args.goal_id, scope=args.scope,
            cmd=parsed_cmd if isinstance(parsed_cmd, list) else None,
            retry_mode=args.retry_mode, heal_enabled=args.heal_enabled, needs=needs_l,
        )
    if args.cmd == "delete-goal":
        return cmd_delete_goal(OctoStore(), args.id)
    if args.cmd == "list-goals":
        return cmd_list_goals(OctoStore())
    return 1, {"ok": False, "error": "unknown_cmd"}


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    cfg_path = pathlib.Path(os.environ.get("OCTO_CONFIG", "~/.config/octo/config.json")).expanduser()
    rc, out = _dispatch_cli(args, cfg_path)
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
