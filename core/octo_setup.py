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

import argparse, json, os, pathlib, re, secrets, shutil, subprocess, sys, time, urllib.parse
from datetime import datetime, timezone
from typing import Any, Callable

CORE_DIR = pathlib.Path(__file__).resolve().parent
REPO_ROOT = CORE_DIR.parent
if str(CORE_DIR) not in sys.path:
    sys.path.insert(0, str(CORE_DIR))

from octo_goals import clear_goal_queue_state, sanitize_goal_doc
from octo_google import OAuthTokenSource, default_http
from octo_guard import check_working_tree
from octo_policy import active_stopps, is_stopped
from octo_store import OctoStore, StoreError, hash_password, is_safe_doc_id, resolve_db_path
from octo_worker import is_cmd_allowed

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


def _read_allowlist(inv_cfg: dict[str, Any]) -> tuple[pathlib.Path, list[str]]:
    al_p = pathlib.Path(str(inv_cfg.get("chrome_allowlist_path") or "~/.config/octo/vm-chrome-allowlist.json")).expanduser()
    if not al_p.is_file():
        return al_p, []
    try:
        raw = json.loads(al_p.read_text(encoding="utf-8"))
        doms = raw.get("allowlist") or raw.get("domains") if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
        return al_p, [_scrub(d, 80) for d in doms if isinstance(d, str) and d.strip()]
    except Exception:
        return al_p, []


def _read_token_meta(tp: pathlib.Path) -> tuple[dict[str, Any] | None, str]:
    try:
        td = json.loads(tp.read_text(encoding="utf-8"))
        if not isinstance(td, dict):
            raise ValueError("not_json_object")
    except Exception as exc:
        return None, _scrub(f"Unlesbar: {exc}")
    exp = td.get("expires_at")
    has_ref = bool(td.get("refresh_token"))
    expired = isinstance(exp, (int, float)) and float(exp) < time.time()
    return {
        "scopes": _short_scopes(td.get("scopes") or td.get("scope")),
        "account": _scrub(td.get("account") or td.get("email") or "", 120),
        "has_refresh": has_ref, "expired": expired,
    }, ""


def _resolve_oauth_account(tok_path: pathlib.Path, scopes: list[str], http_fn: Callable[..., tuple[int, bytes]], client_secret_path: str | None = None) -> tuple[str, str]:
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
        items = data.get("items") or []
        val = (
            data.get("emailAddress") if mode == "gmail" else
            data.get("summary") if mode == "cal" else
            (data.get("user") or {}).get("emailAddress") if mode == "drive" else
            ((items[0].get("snippet") or {}).get("title") if items and isinstance(items[0], dict) else "")
        )
        return _scrub(val, 120), ""
    except Exception as exc:
        return "", f"Account-Abfrage fehlgeschlagen: {exc}"


def collect_live_inventory(cfg: dict[str, Any] | None = None, *, resolve_live_accounts: bool = False, http_fn: Callable[..., tuple[int, bytes]] = default_http, cmd_runner: Callable[[list[str]], tuple[int, str]] | None = None) -> dict[str, Any]:
    """Discover real VM connections (MCP, OAuth tokens, gcloud CLI, Browser allowlist) without leaking secrets."""
    cfg = dict(cfg or {})
    inv_cfg, items = dict(cfg.get("inventory") or {}), []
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
            scopes = ["MCP Remote" if url else "MCP Lokal"] + (["Auth-Header aktiv"] if isinstance(spec.get("headers"), dict) and spec["headers"] else [])
            items.append({"id": f"mcp-{slug}"[:48], "kind": "mcp", "name": _scrub(name, 80), "account": "", "target": target, "scopes": scopes, "status": "disabled" if spec.get("disabled") is True else "connected", "detail": "Deaktiviert" if spec.get("disabled") is True else ""})

    gcfg, tok_paths, seen_tok = dict(cfg.get("google") or {}), [], set()

    def _add_tok(raw: Any) -> None:
        if not raw:
            return
        tp = pathlib.Path(str(raw)).expanduser()
        if tp.is_file() and str(tp.resolve()) not in seen_tok:
            seen_tok.add(str(tp.resolve())); tok_paths.append(tp)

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
        meta, err = _read_token_meta(tp)
        if err or meta is None:
            items.append({"id": f"oauth-{slug}"[:48], "kind": "oauth", "name": _scrub(tp.stem, 80), "account": "", "target": _scrub(tp.name, 80), "scopes": [], "status": "red", "detail": err})
            continue
        scopes, account, status, detail = meta["scopes"], meta["account"], "connected", ""
        if meta["expired"] and not meta["has_refresh"]:
            status, detail = "red", "Token abgelaufen (kein refresh_token)"
        elif resolve_live_accounts and (meta["has_refresh"] or not meta["expired"]) and scopes:
            live_acc, lerr = _resolve_oauth_account(tp, scopes, http_fn, gcfg.get("client_secret_path"))
            if lerr:
                status, detail = "red", _scrub(lerr, 140)
            elif live_acc:
                account = live_acc
        items.append({"id": f"oauth-{slug}"[:48], "kind": "oauth", "name": _scrub(tp.stem.replace("_", " ").title(), 80), "account": account, "target": _scrub(tp.name, 80), "scopes": scopes, "status": status, "detail": detail})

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
            items.append({
                "id": "cli-gcloud", "kind": "cli", "name": "Google Cloud CLI",
                "account": _scrub(active[0], 120) if active else "", "target": f"project:{proj_s}" if proj_s else "gcloud",
                "scopes": ["gcloud CLI"] + ([f"Projekt: {proj_s}"] if proj_s else []),
                "status": "connected" if active else "red",
                "detail": (f"+{len(others)} weitere Accounts" if others else "") if active else "Kein aktiver Account",
            })
        except Exception:
            pass

    # 4) VM Chrome Allowlist (if present)
    al_path, clean_doms = _read_allowlist(inv_cfg)
    if clean_doms:
        items.append({"id": "browser-vm-chrome", "kind": "browser", "name": "VM Chrome Allowlist", "account": "", "target": _scrub(al_path.name, 80), "scopes": clean_doms[:8], "status": "connected", "detail": f"{len(clean_doms)} erlaubte Domains"})
    return {"updated_at": _now_iso(), "items": items[:40]}


def publish_inventory(store: Any, cfg: dict[str, Any] | None = None, *, resolve_live_accounts: bool = True, http_fn: Callable[..., tuple[int, bytes]] = default_http, cmd_runner: Callable[[list[str]], tuple[int, str]] | None = None) -> dict[str, Any]:
    inv = collect_live_inventory(cfg, resolve_live_accounts=resolve_live_accounts, http_fn=http_fn, cmd_runner=cmd_runner)
    store.set_doc("system/inventory", inv)
    return inv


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


def cmd_init(cfg_path: pathlib.Path, example_path: pathlib.Path, *, password: str | None = None, host: str = "127.0.0.1", port: int = 8787, db_path: str | None = None) -> tuple[int, dict[str, Any]]:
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
    cfg.setdefault("auth", {}).update({"owner": str(cfg.get("auth", {}).get("owner") or "owner"), "session_secret": secrets.token_hex(32), "password_hash": hash_password(raw_pw)})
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
    out: dict[str, Any] = {"ok": True, "created": True, "path": str(cfg_path), "db_path": st.db_path, "board_url": cfg["board"]["url"], "agent_cli": cli_bin or "not_found"}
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


def cmd_doctor(*, cfg_path: pathlib.Path | None = None, repo_root: pathlib.Path = REPO_ROOT, store: Any | None = None, check_live_store: bool = True) -> tuple[int, dict[str, Any]]:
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


def _check_oauth_need(svc: str, gcfg: dict[str, Any], avail: list[str], reqs: list[dict[str, str]]) -> None:
    tp = pathlib.Path(str(gcfg.get(f"{svc}_token_path") or (gcfg.get("token_path") if svc == "gmail" else None) or f"~/.config/octo/secrets/{svc}_token.json")).expanduser()
    if not tp.is_file():
        reqs.append({"category": "Zugang", "item": f"{svc.title()} OAuth-Token fehlt ({tp.name}) — Google OAuth einrichten"})
        return
    meta, err = _read_token_meta(tp)
    if err or meta is None:
        reqs.append({"category": "Zugang", "item": f"{svc.title()} OAuth-Token unlesbar ({tp.name}) — neu einrichten"})
    elif meta["expired"] and not meta["has_refresh"]:
        reqs.append({"category": "Zugang", "item": f"{svc.title()} OAuth-Token abgelaufen ({tp.name}) — neu anmelden"})
    else:
        avail.append(f"{svc.title()} OAuth aktiv (Scopes: {', '.join(meta['scopes']) or 'unbekannt'})")


def cmd_check_goal(cfg: dict[str, Any] | None, store: Any | None = None, *, goal_id: str = "", scope: str = "all", cmd: list[str] | None = None, retry_mode: str = "no_auto_retry", heal_enabled: bool = False, needs: list[str] | None = None) -> tuple[int, dict[str, Any]]:
    """Live preflight for a new or existing goal: reports what exists vs. exact A/B/C approvals needed."""
    cfg = dict(cfg or {})
    wcfg, gcfg, inv_cfg = dict(cfg.get("worker") or {}), dict(cfg.get("google") or {}), dict(cfg.get("inventory") or {})
    avail, reqs, need_list = [], [], [str(x).strip() for x in (needs or []) if str(x).strip()]
    need = lambda cat, item: reqs.append({"category": cat, "item": item})
    if goal_id:
        if not is_safe_doc_id(goal_id) or store is None:
            return 1, {"ok": False, "error": "invalid_goal_id" if store is not None else "store_required"}
        try:
            gdoc = store.get_doc(f"goals/{goal_id}")
        except StoreError as exc:
            return 1, {"ok": False, "error": str(exc)}
        if not isinstance(gdoc, dict):
            return 1, {"ok": False, "error": "goal_not_found"}
        scope, cmd = str(gdoc.get("scope") or "all"), list(gdoc.get("cmd") or [])
        retry_mode, heal_enabled = str(gdoc.get("retry_mode") or "no_auto_retry"), gdoc.get("heal_enabled") is True
        if gdoc.get("repo_dir"):
            need_list.append(f"path:{gdoc['repo_dir']}")
        if gdoc.get("paused") is True:
            need("Status", f"Goal '{goal_id}' ist pausiert — zum Starten aktivieren")
    sc, rm = str(scope or "all").strip().lower() or "all", "safe_auto" if str(retry_mode or "") == "safe_auto" else "no_auto_retry"
    if sc in ("mail", "gmail", "drive", "calendar"):
        need_list.insert(0, sc)
    if store is not None:
        try:
            stops = active_stopps(store.list_col("stopps"))
            chk_scopes = [sc] + [s for s, k in (("mail", "mail"), ("mail", "gmail"), ("drive", "drive"), ("calendar", "calendar")) if k in [n.lower() for n in need_list] and s != sc]
            blocked_sc = next((s for s in chk_scopes if is_stopped(stops, s)), "")
            need("Stop", f"Pause/NOT-AUS aktiv ({blocked_sc}) — vorher aufheben") if blocked_sc else avail.append("Pause/NOT-AUS inaktiv")
        except Exception:
            need("Stop", "Pause/NOT-AUS Status nicht lesbar (fail-closed) — SQLite prüfen")
    eff_cmd = [str(x).strip() for x in (cmd or []) if str(x).strip()]
    head = eff_cmd[0] if eff_cmd else "/usr/bin/python3"
    avail.append(f"Ausführung erlaubt ({head})") if is_cmd_allowed([head], list(wcfg.get("allowed_cmd_prefixes") or [str(CORE_DIR)])) else need("Config", f"Binary '{_scrub(head, 80)}' in worker.allowed_cmd_prefixes (config.json) freigeben")
    if not eff_cmd:
        need("Skript", f"Neues Goal-Skript (~/.local/share/octo/goals/<slug>.py) anlegen & im Takt aktivieren ({rm})")
    elif len(eff_cmd) >= 2 and (eff_cmd[1].startswith(("/", "~", "./")) or eff_cmd[1].endswith((".py", ".sh"))):
        sp = eff_cmd[1]
        if sp.startswith("~"):
            need("Skript", f"Skriptpfad '{_scrub(sp, 100)}' ohne '~' als absoluten Pfad registrieren")
        else:
            avail.append(f"Goal-Skript vorhanden ({_scrub(sp, 100)})") if pathlib.Path(sp).is_file() else need("Skript", f"Goal-Skript '{_scrub(sp, 100)}' auf der VM anlegen & 1× live testen")
    if heal_enabled:
        if rm != "safe_auto":
            need("Policy", "Self-Heal erfordert retry_mode=safe_auto (bei no_auto_retry gesperrt)")
        elif (wcfg.get("self_heal") or {}).get("enabled") is not True:
            need("Config", "worker.self_heal.enabled in ~/.config/octo/config.json aktivieren")
        else:
            avail.append("Self-Heal global aktiviert (max. 2 Versuche)")
    raw_df = wcfg.get("allowed_drive_folders")
    drive_folders = [str(f).strip() for f in raw_df if str(f).strip()] if isinstance(raw_df, list) else []
    al_doms, seen_needs = [d.lower() for d in _read_allowlist(inv_cfg)[1]], set()
    for raw_n in need_list:
        nk = "gmail" if raw_n.lower() == "mail" else raw_n.lower()
        if nk in seen_needs:
            continue
        seen_needs.add(nk)
        if nk == "gmail":
            _check_oauth_need("gmail", gcfg, avail, reqs)
        elif nk == "drive":
            _check_oauth_need("drive", gcfg, avail, reqs)
            avail.append(f"Drive-Zielordner freigegeben ({len(drive_folders)})") if drive_folders else need("Config", "Drive-Zielordner-ID in worker.allowed_drive_folders (config.json) freigeben")
        elif nk == "calendar":
            _check_oauth_need("calendar", gcfg, avail, reqs)
        elif nk.startswith("env:") and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", raw_n[4:].strip()):
            var = raw_n[4:].strip()
            avail.append(f"Env '{var}' gesetzt") if os.environ.get(var) else need("Zugang", f"API-Key/Env '{var}' auf der VM setzen")
        elif nk.startswith("cli:") and re.fullmatch(r"[A-Za-z0-9._-]{1,40}", raw_n[4:].strip()):
            bn = raw_n[4:].strip()
            avail.append(f"CLI '{bn}' verfügbar") if shutil.which(bn) else need("Zugang", f"CLI '{bn}' installieren/einloggen")
        elif nk.startswith("path:") and raw_n[5:].strip():
            pv = raw_n[5:].strip()
            avail.append(f"Pfad vorhanden ({_scrub(pv, 100)})") if pathlib.Path(pv).expanduser().exists() else need("Zugang", f"Pfad/Repo '{_scrub(pv, 100)}' auf der VM bereitstellen/klonen")
        elif nk.startswith("browser:") and raw_n[8:].strip():
            dom = raw_n[8:].strip().lower()
            ok_dom = any(dom == d or (d.startswith("*.") and (dom == d[2:] or dom.endswith(d[1:]))) for d in al_doms)
            avail.append(f"Browser-Domain freigegeben ({dom})") if ok_dom else need("Zugang", f"Domain '{_scrub(dom, 80)}' in VM-Chrome-Allowlist freigeben")
        elif nk.startswith("external:"):
            need("Policy", f"Externe Aktion '{_scrub(raw_n[9:].strip() or 'extern', 60)}' bleibt immer 1-Klick-Karte (nie vollautomatisch)")
        else:
            need("Zugang", f"Zugang/Freigabe für '{_scrub(raw_n, 60)}' prüfen & freigeben")
    labeled = [{"label": chr(65 + i) if i < 26 else f"A{i - 25}", **r} for i, r in enumerate(reqs)]
    return 0, {"ok": True, "ready": not labeled, "scope": sc, "retry_mode": rm, "available": avail, "required_approvals": labeled}


def _safe_load_cfg(cfg_path: pathlib.Path) -> dict[str, Any]:
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8")) if cfg_path.is_file() else {}
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Octo Slim setup & ops CLI")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_init = sub.add_parser("init")
    for fl, kw in (("--password", {"default": ""}), ("--host", {"default": "127.0.0.1"}), ("--port", {"type": int, "default": 8787}), ("--db-path", {"default": ""})):
        p_init.add_argument(fl, **kw)
    sub.add_parser("set-password").add_argument("--password", required=True)
    sub.add_parser("doctor").add_argument("--offline", action="store_true")
    p_inv = sub.add_parser("inventory")
    p_inv.add_argument("--publish", action="store_true"); p_inv.add_argument("--offline", action="store_true")
    p_sys = sub.add_parser("systemd")
    p_sys.add_argument("--install", action="store_true"); p_sys.add_argument("--unit-dir", default="~/.config/systemd/user")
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
    args = ap.parse_args(argv)

    cfg_path = pathlib.Path(os.environ.get("OCTO_CONFIG", "~/.config/octo/config.json")).expanduser()
    if args.cmd == "init":
        rc, out = cmd_init(cfg_path, REPO_ROOT / "config" / "octo.example.json", password=args.password or None, host=args.host, port=args.port, db_path=args.db_path or None)
    elif args.cmd == "set-password":
        rc, out = cmd_set_password(cfg_path, args.password)
    elif args.cmd == "doctor":
        rc, out = cmd_doctor(cfg_path=cfg_path, repo_root=REPO_ROOT, check_live_store=not args.offline)
    elif args.cmd == "inventory":
        cfg_data = _safe_load_cfg(cfg_path)
        inv = publish_inventory(OctoStore(), cfg_data, resolve_live_accounts=not args.offline) if args.publish else collect_live_inventory(cfg_data, resolve_live_accounts=not args.offline)
        rc, out = 0, {"ok": True, **inv}
    elif args.cmd == "systemd":
        units = render_systemd_units(REPO_ROOT)
        if args.install:
            udir = pathlib.Path(args.unit_dir).expanduser(); udir.mkdir(parents=True, exist_ok=True)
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
    elif args.cmd == "check-goal":
        try:
            cmd_list = json.loads(args.cmd_json) if args.cmd_json else None
        except Exception:
            cmd_list = None
        needs_l = [x.strip() for x in str(args.needs or "").split(",") if x.strip()]
        rc, out = cmd_check_goal(_safe_load_cfg(cfg_path), OctoStore(), goal_id=args.goal_id, scope=args.scope, cmd=cmd_list if isinstance(cmd_list, list) else None, retry_mode=args.retry_mode, heal_enabled=args.heal_enabled, needs=needs_l)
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
