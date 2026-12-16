#!/usr/bin/env python3
"""octo_setup.py: Zero-Cloud onboarding, doctor, live inventory, NOT-AUS & systemd CLI for Octo Slim.

Subcommands:
- `init [--password PW] [--host H] [--port P]`: create `~/.config/octo/config.json` (0600) + SQLite DB
- `set-password --password PW`: update local owner login password hash in config.json
- `doctor`: verify config, local SQLite health/stopps, agent CLI & octo_guard (optional Google info)
- `inventory [--publish] [--offline]`: discover live VM MCPs, OAuth accounts/scopes, CLIs & Chrome allowlist
- `systemd [--install]`: render (or install to ~/.config/systemd/user) Type=simple units
  (`octo-board.service`, `octo-worker.service`, `octo-chat.service` — zero standalone Goal timers!)
- `stop <scope>` / `resume <scope>`: toggle `stopps/<scope>` in local SQLite store
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import secrets
import shutil
import subprocess
import sys
import time
import urllib.parse
from datetime import datetime, timezone
from typing import Any, Callable

CORE_DIR = pathlib.Path(__file__).resolve().parent
REPO_ROOT = CORE_DIR.parent
if str(CORE_DIR) not in sys.path:
    sys.path.insert(0, str(CORE_DIR))

from octo_goals import clear_goal_queue_state, sanitize_goal_doc
from octo_google import OAuthTokenSource, default_http
from octo_guard import check_working_tree
from octo_policy import active_stopps
from octo_store import OctoStore, StoreError, hash_password, resolve_db_path

VALID_STOP_SCOPES = ("all", "mail", "drive", "calendar")
_SECRET_REDACT_RE = re.compile(
    r"(?i)(?:sk-(?:live_|test_)?[A-Za-z0-9_-]{16,}|AIza[0-9A-Za-z_-]{30,}|GOCSPX-[0-9A-Za-z_-]{16,}|"
    r"AKIA[0-9A-Z]{16}|gh[pousr]_[A-Za-z0-9]{24,}|github_pat_[A-Za-z0-9_]{20,}|xox[baprs]-[A-Za-z0-9-]{10,}|"
    r"ya29\.[0-9A-Za-z._-]{20,}|1//0[0-9A-Za-z_-]{20,}|bearer\s+[A-Za-z0-9._~+/-]{20,}|-----BEGIN)"
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _scrub(val: Any, max_len: int = 160) -> str:
    s = str(val or "").strip()
    if _SECRET_REDACT_RE.search(s):
        return "[REDACTED]"
    return s[:max_len]


def _safe_target_url(raw: str) -> str:
    s = str(raw or "").strip()
    if not s or any(c.isspace() for c in s):
        return ""
    try:
        p = urllib.parse.urlparse(s)
        scheme, host = p.scheme.lower(), (p.hostname or "").lower()
        port = f":{p.port}" if p.port else ""
    except ValueError:
        return ""
    if not host or (scheme != "https" and not (scheme == "http" and host in ("127.0.0.1", "localhost"))):
        return ""
    return _scrub(f"{scheme}://{host}{port}{p.path or ''}", 240)


def _short_scopes(raw: Any) -> list[str]:
    vals = raw if isinstance(raw, list) else (str(raw).split() if isinstance(raw, str) else [])
    out: list[str] = []
    for s in vals:
        short = str(s or "").strip().removeprefix("https://www.googleapis.com/auth/")
        if short and short not in out:
            out.append(_scrub(short, 64))
    return out[:12]


def _resolve_oauth_account(
    tok_path: pathlib.Path, scopes: list[str], http_fn: Callable[..., tuple[int, bytes]], client_secret_path: str | None = None
) -> tuple[str, str]:
    try:
        tok = OAuthTokenSource(str(tok_path), client_secret_path=client_secret_path, http_fn=http_fn).get_access_token()
    except Exception as exc:
        return "", f"Token-Refresh fehlgeschlagen: {exc}"
    hdr = {"Authorization": f"Bearer {tok}"}
    if any(s.startswith("gmail") or "mail.google.com" in s for s in scopes):
        url, mode = "https://gmail.googleapis.com/gmail/v1/users/me/profile", "gmail"
    elif any(s.startswith("calendar") for s in scopes):
        url, mode = "https://www.googleapis.com/calendar/v3/calendars/primary/events?maxResults=1", "cal"
    elif any(s.startswith("drive") for s in scopes):
        url, mode = "https://www.googleapis.com/drive/v3/about?fields=user(emailAddress)", "drive"
    elif any(s.startswith("youtube") and "upload" not in s for s in scopes):
        url, mode = "https://www.googleapis.com/youtube/v3/channels?part=snippet&mine=true", "yt"
    else:
        return "", ""
    try:
        st, body = http_fn("GET", url, hdr, None)
        if st >= 400:
            return "", f"HTTP {st}"
        data = json.loads(body.decode("utf-8") or "{}")
        if mode == "gmail":
            val = data.get("emailAddress")
        elif mode == "cal":
            val = data.get("summary")
        elif mode == "drive":
            val = (data.get("user") or {}).get("emailAddress")
        else:
            items = data.get("items") or []
            val = ((items[0].get("snippet") or {}).get("title") if items and isinstance(items[0], dict) else "")
        return _scrub(val, 120), ""
    except Exception as exc:
        return "", f"Account-Abfrage fehlgeschlagen: {exc}"


def collect_live_inventory(
    cfg: dict[str, Any] | None = None,
    *,
    resolve_live_accounts: bool = False,
    http_fn: Callable[..., tuple[int, bytes]] = default_http,
    cmd_runner: Callable[[list[str]], tuple[int, str]] | None = None,
) -> dict[str, Any]:
    """Discover real VM connections (MCP, OAuth tokens, gcloud CLI, Browser allowlist) without leaking secrets."""
    cfg = dict(cfg or {})
    inv_cfg = dict(cfg.get("inventory") or {})
    items: list[dict[str, Any]] = []

    # 1) MCP Servers (never reads or exports auth headers/env secrets)
    mcp_paths = inv_cfg.get("mcp_config_paths") or ["~/.gemini/config/mcp_config.json", "~/.mcp.json"]
    seen_mcp: set[str] = set()
    for raw_p in mcp_paths:
        p = pathlib.Path(str(raw_p)).expanduser()
        if not p.is_file():
            continue
        try:
            servers = (json.loads(p.read_text(encoding="utf-8")) or {}).get("mcpServers") or {}
        except Exception:
            continue
        if not isinstance(servers, dict):
            continue
        for name, spec in sorted(servers.items()):
            slug = re.sub(r"[^a-z0-9._-]+", "-", str(name).lower()).strip("-") or "mcp"
            if slug in seen_mcp or not isinstance(spec, dict):
                continue
            seen_mcp.add(slug)
            url = _safe_target_url(str(spec.get("serverUrl") or spec.get("url") or ""))
            cmd_name = pathlib.Path(str(spec.get("command") or "")).name if spec.get("command") else ""
            target = url or (f"stdio:{_scrub(cmd_name, 60)}" if cmd_name else "mcp")
            scopes = ["MCP Remote" if url else "MCP Lokal"]
            if isinstance(spec.get("headers"), dict) and spec["headers"]:
                scopes.append("Auth-Header aktiv")
            items.append({
                "id": f"mcp-{slug}"[:48], "kind": "mcp", "name": _scrub(name, 80), "account": "",
                "target": target, "scopes": scopes, "status": "disabled" if spec.get("disabled") is True else "connected",
                "detail": "Deaktiviert" if spec.get("disabled") is True else "",
            })

    # 2) Local Google OAuth tokens (metadata + optional live email lookup; zero token export)
    gcfg = dict(cfg.get("google") or {})
    tok_paths: list[pathlib.Path] = []
    seen_tok: set[str] = set()

    def _add_tok(raw: Any) -> None:
        if not raw:
            return
        tp = pathlib.Path(str(raw)).expanduser()
        if tp.is_file():
            rk = str(tp.resolve())
            if rk not in seen_tok:
                seen_tok.add(rk)
                tok_paths.append(tp)

    for k in ("gmail_token_path", "drive_token_path", "calendar_token_path", "token_path"):
        _add_tok(gcfg.get(k))
    if "token_dirs" in inv_cfg:
        scan_dirs = [pathlib.Path(str(d)).expanduser() for d in (inv_cfg.get("token_dirs") or []) if str(d).strip()]
    else:
        sdir = pathlib.Path(str(cfg.get("secret_dir") or "~/.config/octo/secrets")).expanduser()
        scan_dirs = [sdir, sdir.parent, pathlib.Path("~/.config/octo/secrets").expanduser(), pathlib.Path("~/.config/octo").expanduser()]
    for scan_dir in scan_dirs:
        if scan_dir.is_dir():
            for fp in sorted(scan_dir.glob("*token*.json")):
                _add_tok(fp)

    for tp in tok_paths[:12]:
        slug = re.sub(r"[^a-z0-9._-]+", "-", tp.stem.lower()).strip("-") or "oauth"
        try:
            tdata = json.loads(tp.read_text(encoding="utf-8"))
            if not isinstance(tdata, dict):
                raise ValueError("not_json_object")
        except Exception as exc:
            items.append({"id": f"oauth-{slug}"[:48], "kind": "oauth", "name": _scrub(tp.stem, 80), "account": "", "target": _scrub(tp.name, 80), "scopes": [], "status": "red", "detail": _scrub(f"Unlesbar: {exc}")})
            continue
        scopes = _short_scopes(tdata.get("scopes") or tdata.get("scope"))
        account = _scrub(tdata.get("account") or tdata.get("email") or "", 120)
        has_refresh = bool(tdata.get("refresh_token"))
        exp_raw = tdata.get("expires_at")
        expired = isinstance(exp_raw, (int, float)) and float(exp_raw) < time.time()
        status, detail = "connected", ""
        if expired and not has_refresh:
            status, detail = "red", "Token abgelaufen (kein refresh_token)"
        elif resolve_live_accounts and (has_refresh or not expired) and scopes:
            live_acc, err = _resolve_oauth_account(tp, scopes, http_fn, gcfg.get("client_secret_path"))
            if err:
                status, detail = "red", _scrub(err, 140)
            elif live_acc:
                account = live_acc
        items.append({
            "id": f"oauth-{slug}"[:48], "kind": "oauth", "name": _scrub(tp.stem.replace("_", " ").title(), 80),
            "account": account, "target": _scrub(tp.name, 80), "scopes": scopes, "status": status, "detail": detail,
        })

    # 3) Google Cloud CLI (gcloud)
    def _run_cmd(argv: list[str]) -> tuple[int, str]:
        if cmd_runner is not None:
            return cmd_runner(argv)
        if not shutil.which(argv[0]):
            return 127, ""
        try:
            r = subprocess.run(argv, capture_output=True, text=True, timeout=5)
            return r.returncode, (r.stdout or "").strip()
        except Exception:
            return 1, ""

    rc_g, out_g = _run_cmd(["gcloud", "auth", "list", "--format=json"])
    if rc_g == 0 and out_g:
        try:
            accs = json.loads(out_g)
            active = [str(a.get("account") or "") for a in accs if isinstance(a, dict) and a.get("status") == "ACTIVE"]
            others = [str(a.get("account") or "") for a in accs if isinstance(a, dict) and a.get("status") != "ACTIVE" and a.get("account")]
            _, proj = _run_cmd(["gcloud", "config", "get-value", "project"])
            proj_s = _scrub(proj if proj and "(unset)" not in proj else "", 80)
            scopes = ["gcloud CLI"] + ([f"Projekt: {proj_s}"] if proj_s else [])
            detail = f"+{len(others)} weitere Accounts" if others else ""
            items.append({
                "id": "cli-gcloud", "kind": "cli", "name": "Google Cloud CLI",
                "account": _scrub(active[0], 120) if active else "", "target": f"project:{proj_s}" if proj_s else "gcloud",
                "scopes": scopes, "status": "connected" if active else "red", "detail": detail if active else "Kein aktiver Account",
            })
        except Exception:
            pass

    # 4) VM Chrome Allowlist (if present)
    al_path = pathlib.Path(str(inv_cfg.get("chrome_allowlist_path") or "~/.config/octo/vm-chrome-allowlist.json")).expanduser()
    if al_path.is_file():
        try:
            raw_al = json.loads(al_path.read_text(encoding="utf-8"))
            doms = raw_al.get("allowlist") or raw_al.get("domains") if isinstance(raw_al, dict) else (raw_al if isinstance(raw_al, list) else [])
            clean_doms = [_scrub(d, 80) for d in doms if isinstance(d, str) and d.strip()]
            if clean_doms:
                items.append({
                    "id": "browser-vm-chrome", "kind": "browser", "name": "VM Chrome Allowlist",
                    "account": "", "target": _scrub(al_path.name, 80),
                    "scopes": clean_doms[:8], "status": "connected",
                    "detail": f"{len(clean_doms)} erlaubte Domains",
                })
        except Exception:
            pass

    return {"updated_at": _now_iso(), "items": items[:40]}


def publish_inventory(
    store: Any,
    cfg: dict[str, Any] | None = None,
    *,
    resolve_live_accounts: bool = True,
    http_fn: Callable[..., tuple[int, bytes]] = default_http,
    cmd_runner: Callable[[list[str]], tuple[int, str]] | None = None,
) -> dict[str, Any]:
    """Collect live VM inventory and publish sanitized metadata to `system/inventory`."""
    inv = collect_live_inventory(cfg, resolve_live_accounts=resolve_live_accounts, http_fn=http_fn, cmd_runner=cmd_runner)
    store.set_doc("system/inventory", inv)
    return inv


def detect_agent_cli() -> str:
    local_agy = pathlib.Path("~/.local/bin/agy").expanduser()
    if local_agy.is_file() and os.access(local_agy, os.X_OK):
        return str(local_agy)
    for name in ("agy", "claude", "codex"):
        found = shutil.which(name)
        if found:
            return found
    return ""


def render_systemd_units(repo_root: pathlib.Path, python_bin: str = "/usr/bin/python3") -> dict[str, str]:
    """Render minimal Type=simple user systemd units (zero standalone Goal timers)."""
    root = str(repo_root.resolve())
    tmpl = (
        "[Unit]\nDescription={desc}\nAfter=network-online.target\nWants=network-online.target\n\n"
        "[Service]\nType=simple\nWorkingDirectory={root}\nExecStart={py} {root}/{script}\n"
        "Restart=always\nRestartSec=5\nEnvironment=PYTHONUNBUFFERED=1\n"
        "Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin\n\n"
        "[Install]\nWantedBy=default.target\n"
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
    cfg.setdefault("board", {})
    cfg["board"]["host"] = str(host or "127.0.0.1").strip()
    cfg["board"]["port"] = int(port)
    cfg["board"]["url"] = f"http://{cfg['board']['host']}:{cfg['board']['port']}"
    raw_pw = str(password or "").strip() or secrets.token_urlsafe(12)
    cfg.setdefault("auth", {})
    cfg["auth"]["owner"] = str(cfg["auth"].get("owner") or "owner")
    cfg["auth"]["session_secret"] = secrets.token_hex(32)
    cfg["auth"]["password_hash"] = hash_password(raw_pw)
    cli_bin = detect_agent_cli()
    if cli_bin:
        cfg.setdefault("chat", {})
        cfg["chat"]["mode"] = "agent"
        cfg["chat"]["cmd"] = [cli_bin]
        if pathlib.Path(cli_bin).name == "agy":
            cfg["chat"]["agy_bin"] = cli_bin
            cfg.setdefault("mail_triage", {})["agy_bin"] = cli_bin
            cfg.setdefault("worker", {}).setdefault("self_heal", {})["agy_bin"] = cli_bin
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(cfg_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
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
    cfg.setdefault("auth", {})
    cfg["auth"]["password_hash"] = hash_password(pw)
    if not cfg["auth"].get("session_secret"):
        cfg["auth"]["session_secret"] = secrets.token_hex(32)
    tmp = cfg_path.with_suffix(".json.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n")
    os.replace(tmp, cfg_path)
    return 0, {"ok": True, "path": str(cfg_path)}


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
        auth = dict(cfg.get("auth") or {})
        dbp = resolve_db_path(cfg)
        cfg_ok = bool(dbp and auth.get("session_secret") and auth.get("password_hash"))
        checks.append({"name": "config", "ok": cfg_ok, "detail": f"db={dbp}" if cfg_ok else "missing db_path or auth secrets"})
    except Exception as exc:
        checks.append({"name": "config", "ok": False, "detail": str(exc)})

    chat_cfg = dict(cfg.get("chat") or {})
    chat_cmd = chat_cfg.get("cmd") or []
    cli_head = str(chat_cfg.get("agy_bin") or (chat_cmd[0] if isinstance(chat_cmd, list) and chat_cmd else "")).strip()
    cli_ok = bool(cli_head and (pathlib.Path(cli_head).expanduser().is_file() or shutil.which(cli_head)))
    checks.append({"name": "agent_cli", "ok": cli_ok or not cli_head, "detail": cli_head if cli_ok else (f"not_found:{cli_head}" if cli_head else "not configured (optional)")})

    gcfg = dict(cfg.get("google") or {})
    tok_path = pathlib.Path(str(gcfg.get("gmail_token_path") or gcfg.get("token_path") or "~/.config/octo/secrets/gmail_token.json")).expanduser()
    checks.append({"name": "google_optional", "ok": True, "detail": f"connected ({tok_path.name})" if tok_path.is_file() else "not configured (optional)"})

    findings, stats = check_working_tree(repo_root)
    checks.append({"name": "octo_guard", "ok": not findings, "detail": f"{stats['files']}/20 files, {stats['total_lines']}/7500 LOC" if not findings else findings[0]})

    if check_live_store:
        try:
            st = store or OctoStore(config_path=str(cfg_path) if cfg_path else None)
            stops = sorted(active_stopps(st.list_col("stopps")))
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


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Octo Slim setup & ops CLI")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_init = sub.add_parser("init")
    p_init.add_argument("--password", default="")
    p_init.add_argument("--host", default="127.0.0.1")
    p_init.add_argument("--port", type=int, default=8787)
    p_init.add_argument("--db-path", default="")
    p_pw = sub.add_parser("set-password")
    p_pw.add_argument("--password", required=True)
    p_doc = sub.add_parser("doctor")
    p_doc.add_argument("--offline", action="store_true")
    p_inv = sub.add_parser("inventory")
    p_inv.add_argument("--publish", action="store_true")
    p_inv.add_argument("--offline", action="store_true")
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
    p_ag.add_argument("--cmd-json", required=True)
    p_ag.add_argument("--daily-at", default="")
    p_ag.add_argument("--interval-s", type=int, default=None)
    p_ag.add_argument("--lane", default="fast")
    p_ag.add_argument("--retry-mode", default="no_auto_retry")
    p_ag.add_argument("--heal-enabled", action="store_true")
    p_ag.add_argument("--repo-dir", default="")
    p_dg = sub.add_parser("delete-goal")
    p_dg.add_argument("--id", required=True)
    sub.add_parser("list-goals")
    args = ap.parse_args(argv)

    cfg_path = pathlib.Path(os.environ.get("OCTO_CONFIG", "~/.config/octo/config.json")).expanduser()
    if args.cmd == "init":
        rc, out = cmd_init(
            cfg_path, REPO_ROOT / "config" / "octo.example.json",
            password=args.password or None, host=args.host, port=args.port, db_path=args.db_path or None,
        )
    elif args.cmd == "set-password":
        rc, out = cmd_set_password(cfg_path, args.password)
    elif args.cmd == "doctor":
        rc, out = cmd_doctor(cfg_path=cfg_path, repo_root=REPO_ROOT, check_live_store=not args.offline)
    elif args.cmd == "inventory":
        cfg_data = json.loads(cfg_path.read_text(encoding="utf-8")) if cfg_path.is_file() else {}
        if args.publish:
            inv = publish_inventory(OctoStore(), cfg_data, resolve_live_accounts=not args.offline)
        else:
            inv = collect_live_inventory(cfg_data, resolve_live_accounts=not args.offline)
        rc, out = 0, {"ok": True, **inv}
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
        rc, out = cmd_stop_toggle(OctoStore(), args.scope, active=(args.cmd == "stop"))
    elif args.cmd == "add-goal":
        try:
            cmd_list = json.loads(args.cmd_json) if args.cmd_json else None
        except Exception:
            cmd_list = "invalid"
        rc, out = cmd_add_goal(OctoStore(), args.id, {
            "name": args.name, "scope": args.scope, "green_criterion": args.green, "proof": args.proof,
            "cmd": cmd_list, "daily_at": args.daily_at, "interval_s": args.interval_s,
            "lane": args.lane, "retry_mode": args.retry_mode, "heal_enabled": args.heal_enabled, "repo_dir": args.repo_dir,
        })
    elif args.cmd == "delete-goal":
        rc, out = cmd_delete_goal(OctoStore(), args.id)
    elif args.cmd == "list-goals":
        rc, out = cmd_list_goals(OctoStore())
    else:
        rc, out = 1, {"ok": False, "error": "unknown_cmd"}

    print(json.dumps(out, ensure_ascii=False, indent=2))
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
