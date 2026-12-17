#!/usr/bin/env python3
"""octo_setup.py: Zero-Cloud onboarding, doctor, live inventory, NOT-AUS & systemd CLI for Octo Slim.

Layer 3 CLI entrypoint (depends only on Layer 0-2 — zero dependency on `octo_worker`).
"""
from __future__ import annotations

import argparse
import hmac
import json
import os
import pathlib
import re
import secrets
import shutil
import sys
import time
import urllib.parse
from datetime import datetime, timezone
from typing import Any

CORE_DIR = pathlib.Path(__file__).resolve().parent
REPO_ROOT = CORE_DIR.parent
if str(CORE_DIR) not in sys.path:
    sys.path.insert(0, str(CORE_DIR))

from octo_goals import clear_goal_queue_state, sanitize_goal_doc
from octo_guard import MAX_CORE_BOARD_FILES, MAX_TOTAL_LINES, check_working_tree
from octo_mcp import (
    AUTH_TYPES, SAFE_SERVER_RE, SAFE_TOOL_RE, McpAuthSource, McpError,
    atomic_write_json, build_mcp_registry, build_pkce_auth_url, dir_lock,
    exchange_oauth_code, parse_mcp_servers, validate_mcp_url, write_secret_json,
)
from octo_policy import active_stopps
from octo_preflight import cmd_check_goal, collect_live_inventory, publish_inventory, safe_target_url
from octo_store import OctoStore, StoreError, hash_password, resolve_db_path

VALID_STOP_SCOPES = ("all", "mail", "drive", "calendar", "mcp")
_TOKEN_ENV_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")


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


def _write_cfg_atomic(cfg_path: pathlib.Path, cfg: dict[str, Any]) -> None:
    atomic_write_json(cfg_path, cfg, mode=0o600)


def cmd_set_password(cfg_path: pathlib.Path, password: str) -> tuple[int, dict[str, Any]]:
    pw = str(password or "").strip()
    if len(pw) < 6:
        return 1, {"ok": False, "error": "password_too_short_min_6"}
    with dir_lock(cfg_path):
        if not cfg_path.is_file():
            return 1, {"ok": False, "error": f"config_missing:{cfg_path}"}
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg.setdefault("auth", {})["password_hash"] = hash_password(pw)
        cfg["auth"]["session_secret"] = cfg["auth"].get("session_secret") or secrets.token_hex(32)
        _write_cfg_atomic(cfg_path, cfg)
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
    mcp_servers = parse_mcp_servers(cfg)
    mcp_detail = f"{len(mcp_servers)} server(s) configured" if mcp_servers else "none configured (optional)"
    checks.append({"name": "mcp_optional", "ok": True, "detail": mcp_detail})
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
    is_mcp_srv = sc.startswith("mcp:") and SAFE_SERVER_RE.fullmatch(sc[4:]) is not None
    if sc not in VALID_STOP_SCOPES and not is_mcp_srv:
        return 1, {"ok": False, "error": f"invalid_scope:{sc}"}
    doc_id = f"mcp-{sc[4:]}" if is_mcp_srv else sc
    doc = {"scope": sc, "active": bool(active), "updated_at": _now_iso(), "updated_by": "cli"}
    try:
        store.set_doc(f"stopps/{doc_id}", doc)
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


def cmd_mcp_add(
    cfg_path: pathlib.Path,
    *,
    name: str,
    url: str,
    auth_type: str = "none",
    client_secret: str = "",
    scopes: list[str] | None = None,
    token_env: str = "",
    safe_auto_tools: list[str] | None = None,
    oauth_auth_url: str = "",
    oauth_token_url: str = "",
) -> tuple[int, dict[str, Any]]:
    slug = str(name or "").strip().lower()
    if not SAFE_SERVER_RE.fullmatch(slug):
        return 1, {"ok": False, "error": "invalid_mcp_server_name"}
    clean_url, uerr = validate_mcp_url(url)
    if uerr:
        return 1, {"ok": False, "error": uerr}
    auth_t = str(auth_type or "none").strip().lower()
    if auth_t not in AUTH_TYPES:
        return 1, {"ok": False, "error": f"invalid_auth_type:{auth_t}"}
    clean_auto = [t.strip() for t in (safe_auto_tools or []) if t.strip()]
    if any(not SAFE_TOOL_RE.fullmatch(t) for t in clean_auto):
        return 1, {"ok": False, "error": "invalid_safe_auto_tool"}
    if token_env.strip() and not _TOKEN_ENV_RE.fullmatch(token_env.strip()):
        return 1, {"ok": False, "error": "invalid_token_env_name"}
    if oauth_auth_url.strip() and validate_mcp_url(oauth_auth_url)[1]:
        return 1, {"ok": False, "error": "invalid_oauth_auth_url"}
    if oauth_token_url.strip() and validate_mcp_url(oauth_token_url)[1]:
        return 1, {"ok": False, "error": "invalid_oauth_token_url"}
    with dir_lock(cfg_path):
        cfg = _safe_load_cfg(cfg_path)
        prev = ((cfg.get("mcp") or {}).get("servers") or {}).get(slug)
        prev_blocked = [str(t).strip() for t in (prev.get("blocked_tools") or []) if SAFE_TOOL_RE.fullmatch(str(t).strip())] if isinstance(prev, dict) else []
        entry: dict[str, Any] = {
            "url": clean_url, "auth_type": auth_t, "token_path": str(cfg_path.parent / "secrets" / f"mcp_{slug}.json"),
            "safe_auto_tools": [t for t in clean_auto if t not in prev_blocked], "blocked_tools": prev_blocked, "disabled": False,
        }
        if token_env.strip():
            entry["token_env"] = token_env.strip()
        if client_secret.strip():
            entry["client_secret_path"] = str(pathlib.Path(client_secret.strip()).expanduser())
        if scopes:
            entry["scopes"] = [s.strip() for s in scopes if s.strip()]
        if oauth_auth_url.strip():
            entry["oauth_auth_url"] = oauth_auth_url.strip()
        if oauth_token_url.strip():
            entry["oauth_token_url"] = oauth_token_url.strip()
        cfg.setdefault("mcp", {}).setdefault("servers", {})[slug] = entry
        _write_cfg_atomic(cfg_path, cfg)
    return 0, {"ok": True, "server": slug, "url": safe_target_url(clean_url), "auth_type": auth_t, "safe_auto_tools": entry["safe_auto_tools"]}


def cmd_mcp_list(cfg_path: pathlib.Path) -> tuple[int, dict[str, Any]]:
    cfg = _safe_load_cfg(cfg_path)
    out = []
    for slug, spec in sorted(parse_mcp_servers(cfg).items()):
        st = McpAuthSource(spec).status_meta()
        csec_ok = bool(spec.client_secret_path and pathlib.Path(spec.client_secret_path).expanduser().is_file())
        out.append({
            "name": slug, "url": safe_target_url(spec.url), "auth_type": spec.auth_type,
            "ready": st["ready"], "detail": st["detail"], "oauth_client_ready": csec_ok,
            "scopes": list(spec.scopes), "safe_auto_tools": list(spec.safe_auto_tools),
            "blocked_tools": list(spec.blocked_tools), "disabled": spec.disabled,
        })
    g_ok = (cfg_path.parent / "secrets" / "google_client_secret.json").is_file()
    return 0, {"ok": True, "servers": out, "google_client_ready": g_ok}


def cmd_mcp_perms(cfg_path: pathlib.Path, name: str, *, action: str, tool: str) -> tuple[int, dict[str, Any]]:
    """Safely restrict/block/unblock a single MCP tool (least-privilege: never elevates tools to Auto)."""
    slug, act, clean_tool = str(name or "").strip().lower(), str(action or "").strip().lower(), str(tool or "").strip()
    if not SAFE_SERVER_RE.fullmatch(slug):
        return 1, {"ok": False, "error": "invalid_mcp_server_name"}
    if not SAFE_TOOL_RE.fullmatch(clean_tool):
        return 1, {"ok": False, "error": "invalid_mcp_tool_name"}
    if act not in ("remove_auto", "block", "unblock"):
        return 1, {"ok": False, "error": f"invalid_mcp_perm_action:{act}"}
    with dir_lock(cfg_path):
        cfg = _safe_load_cfg(cfg_path)
        srvs = (cfg.get("mcp") or {}).get("servers")
        if not isinstance(srvs, dict) or not isinstance(srvs.get(slug), dict):
            return 1, {"ok": False, "error": f"mcp_server_unknown:{slug}"}
        entry = srvs[slug]
        auto = [str(x).strip() for x in (entry.get("safe_auto_tools") or []) if SAFE_TOOL_RE.fullmatch(str(x).strip())]
        blocked = [str(x).strip() for x in (entry.get("blocked_tools") or []) if SAFE_TOOL_RE.fullmatch(str(x).strip())]
        if act in ("remove_auto", "block"):
            auto = [t for t in auto if t != clean_tool]
        if act == "block" and clean_tool not in blocked:
            blocked.append(clean_tool)
        if act == "unblock":
            blocked = [t for t in blocked if t != clean_tool]
        entry["safe_auto_tools"], entry["blocked_tools"] = auto, blocked
        _write_cfg_atomic(cfg_path, cfg)
    return 0, {"ok": True, "server": slug, "action": act, "tool": clean_tool, "safe_auto_tools": auto, "blocked_tools": blocked}


def cmd_mcp_client_save(cfg_path: pathlib.Path, raw_json: str, *, slot: str = "google") -> tuple[int, dict[str, Any]]:
    clean_slot = str(slot or "google").strip().lower()
    if not SAFE_SERVER_RE.fullmatch(clean_slot):
        return 1, {"ok": False, "error": "invalid_client_slot"}
    if not raw_json or len(raw_json.encode("utf-8")) > 32768:
        return 1, {"ok": False, "error": "invalid_client_json_size"}
    try:
        parsed = json.loads(raw_json)
    except Exception:
        return 1, {"ok": False, "error": "invalid_client_json"}
    if not isinstance(parsed, dict):
        return 1, {"ok": False, "error": "invalid_client_json_root"}
    ctype = "installed" if isinstance(parsed.get("installed"), dict) else ("web" if isinstance(parsed.get("web"), dict) else "raw")
    node = parsed[ctype] if ctype in ("installed", "web") else parsed
    cid, csec = str(node.get("client_id") or "").strip(), str(node.get("client_secret") or "").strip()
    if not cid or not csec:
        return 1, {"ok": False, "error": "client_id_or_secret_missing"}
    dest = cfg_path.parent / "secrets" / f"{clean_slot}_client_secret.json"
    write_secret_json(dest, parsed)
    return 0, {"ok": True, "slot": clean_slot, "client_type": ctype, "client_id_hint": f"{cid[:12]}…", "saved": dest.name}


def cmd_mcp_remove(cfg_path: pathlib.Path, name: str) -> tuple[int, dict[str, Any]]:
    slug = str(name or "").strip().lower()
    with dir_lock(cfg_path):
        cfg = _safe_load_cfg(cfg_path)
        srvs = (cfg.get("mcp") or {}).get("servers")
        if not isinstance(srvs, dict) or slug not in srvs:
            return 1, {"ok": False, "error": f"mcp_server_not_found:{slug}"}
        entry = srvs.pop(slug)
        _write_cfg_atomic(cfg_path, cfg)
    sec_dir = (cfg_path.parent / "secrets").resolve()
    still_used = {
        pathlib.Path(str(v["token_path"])).expanduser().resolve()
        for v in srvs.values()
        if isinstance(v, dict) and str(v.get("token_path") or "").strip()
    }
    candidates = [sec_dir / f"mcp_{slug}.json", sec_dir / f".mcp_oauth_pending_{slug}.json"]
    if isinstance(entry, dict) and str(entry.get("token_path") or "").strip():
        candidates.append(pathlib.Path(str(entry["token_path"])).expanduser())
    cleaned, seen = [], set()
    for p in candidates:
        if p.is_symlink():
            continue
        try:
            rp = p.resolve()
        except OSError:
            continue
        if rp.parent != sec_dir or rp in still_used or rp.name in seen or not rp.is_file():
            continue
        if not rp.name.startswith(("mcp_", ".mcp_oauth_pending_")) or rp.name.endswith("_client_secret.json"):
            continue
        seen.add(rp.name)
        try:
            rp.unlink()
            cleaned.append(rp.name)
        except OSError:
            pass
    return 0, {"ok": True, "removed": slug, "cleaned_secrets": cleaned}


def cmd_mcp_test(cfg_path: pathlib.Path, name: str, *, http_fn: Any = None) -> tuple[int, dict[str, Any]]:
    slug = str(name or "").strip().lower()
    cfg = _safe_load_cfg(cfg_path)
    reg = build_mcp_registry(cfg, http_fn=http_fn) if http_fn else build_mcp_registry(cfg)
    spec = reg.get(slug)
    if spec is None:
        return 1, {"ok": False, "error": f"mcp_server_not_found:{slug}"}
    try:
        tools = reg.list_tools(slug)
    except McpError as exc:
        return 1, {"ok": False, "server": slug, "error": str(exc)}
    names = [str(t.get("name") or "") for t in tools if t.get("name")]
    return 0, {"ok": True, "server": slug, "url": safe_target_url(spec.url), "tool_count": len(names), "tools": names[:40]}


def _extract_oauth_callback(raw: str, explicit_state: str = "") -> tuple[str, str]:
    s = str(raw or "").strip()
    if "://" in s and "code=" in s:
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(s).query)
        code = str(q["code"][0]).strip() if q.get("code") else s
        st = str(q["state"][0]).strip() if q.get("state") else str(explicit_state or "").strip()
        return code, st
    return s, str(explicit_state or "").strip()


def cmd_mcp_login(
    cfg_path: pathlib.Path,
    name: str,
    *,
    token: str = "",
    redirect_uri: str = "http://127.0.0.1:8765/callback",
    code: str = "",
    state: str = "",
    http_fn: Any = None,
) -> tuple[int, dict[str, Any]]:
    slug = str(name or "").strip().lower()
    spec = parse_mcp_servers(_safe_load_cfg(cfg_path)).get(slug)
    if spec is None:
        return 1, {"ok": False, "error": f"mcp_server_not_found:{slug}"}
    tp = McpAuthSource(spec).token_file()
    if spec.auth_type == "bearer":
        if not str(token or "").strip():
            return 1, {"ok": False, "error": "bearer_token_required"}
        write_secret_json(tp, {"access_token": str(token).strip(), "token_type": "Bearer"})
        return 0, {"ok": True, "server": slug, "saved": tp.name}
    if spec.auth_type != "oauth":
        return 0, {"ok": True, "server": slug, "note": "no_login_required"}
    pending_path = tp.parent / f".mcp_oauth_pending_{slug}.json"
    if not code.strip():
        try:
            pkce = build_pkce_auth_url(spec, redirect_uri=redirect_uri, state=f"{slug}.{secrets.token_urlsafe(18)}")
        except McpError as exc:
            return 1, {"ok": False, "error": str(exc)}
        write_secret_json(pending_path, {
            "code_verifier": pkce["code_verifier"], "redirect_uri": pkce["redirect_uri"],
            "state": pkce["state"], "created_at": int(time.time()),
        })
        return 0, {
            "ok": True, "server": slug, "step": "open_browser_and_finish", "auth_url": pkce["auth_url"],
            "redirect_uri": pkce["redirect_uri"],
            "next_cmd": f"octo_setup.py mcp-login --name {slug} --code '<redirect-url-oder-code>'",
        }
    return _finish_mcp_oauth(spec, pending_path, code=code, state=state, redirect_uri=redirect_uri, http_fn=http_fn)


def _finish_mcp_oauth(
    spec: Any, pending_path: pathlib.Path, *, code: str, state: str, redirect_uri: str, http_fn: Any,
) -> tuple[int, dict[str, Any]]:
    if not pending_path.is_file():
        return 1, {"ok": False, "error": "oauth_pending_state_missing"}
    try:
        pend = json.loads(pending_path.read_text(encoding="utf-8"))
        verifier = str(pend.get("code_verifier") or "")
        eff_redirect = str(pend.get("redirect_uri") or redirect_uri)
        expected_state = str(pend.get("state") or "")
        created_at = int(pend.get("created_at") or 0)
    except Exception:
        return 1, {"ok": False, "error": "oauth_pending_state_unreadable"}
    if created_at and (time.time() - created_at) > 900:
        pending_path.unlink(missing_ok=True)
        return 1, {"ok": False, "error": "oauth_state_expired"}
    eff_code, got_state = _extract_oauth_callback(code, state)
    if not expected_state or not got_state or not hmac.compare_digest(got_state, expected_state):
        return 1, {"ok": False, "error": "oauth_state_mismatch"}
    try:
        saved = exchange_oauth_code(
            spec, code=eff_code, redirect_uri=eff_redirect, code_verifier=verifier,
            **({"http_fn": http_fn} if http_fn else {}),
        )
    except McpError as exc:
        return 1, {"ok": False, "error": str(exc)}
    pending_path.unlink(missing_ok=True)
    return 0, {"ok": True, "server": spec.name, "saved": saved.name, "scopes": list(spec.scopes)}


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
    p_ma = sub.add_parser("mcp-add")
    for fl, kw in (
        ("--name", {"required": True}), ("--url", {"required": True}), ("--auth-type", {"default": "none"}),
        ("--client-secret", {"default": ""}), ("--scopes", {"default": ""}), ("--token-env", {"default": ""}),
        ("--safe-auto-tools", {"default": ""}), ("--oauth-auth-url", {"default": ""}), ("--oauth-token-url", {"default": ""}),
    ):
        p_ma.add_argument(fl, **kw)
    sub.add_parser("mcp-list")
    sub.add_parser("mcp-remove").add_argument("--name", required=True)
    sub.add_parser("mcp-test").add_argument("--name", required=True)
    p_mp = sub.add_parser("mcp-perms")
    for fl in ("--name", "--action", "--tool"):
        p_mp.add_argument(fl, required=True)
    p_ml = sub.add_parser("mcp-login")
    for fl, kw in (
        ("--name", {"required": True}), ("--token", {"default": ""}), ("--token-stdin", {"action": "store_true"}),
        ("--redirect-uri", {"default": "http://127.0.0.1:8765/callback"}), ("--code", {"default": ""}),
        ("--code-stdin", {"action": "store_true"}), ("--state", {"default": ""}),
    ):
        p_ml.add_argument(fl, **kw)
    p_mc = sub.add_parser("mcp-client-save")
    p_mc.add_argument("--slot", default="google")
    p_mc.add_argument("--stdin", action="store_true")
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
        inv = publish_inventory(OctoStore(), cfg_data) if args.publish else collect_live_inventory(cfg_data)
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
    return _dispatch_mcp_cli(args, cfg_path)


def _dispatch_mcp_cli(args: argparse.Namespace, cfg_path: pathlib.Path) -> tuple[int, dict[str, Any]]:
    if args.cmd == "mcp-add":
        return cmd_mcp_add(
            cfg_path, name=args.name, url=args.url, auth_type=args.auth_type, client_secret=args.client_secret,
            scopes=[s.strip() for s in str(args.scopes or "").split(",") if s.strip()],
            token_env=args.token_env,
            safe_auto_tools=[t.strip() for t in str(args.safe_auto_tools or "").split(",") if t.strip()],
            oauth_auth_url=args.oauth_auth_url, oauth_token_url=args.oauth_token_url,
        )
    if args.cmd == "mcp-list":
        return cmd_mcp_list(cfg_path)
    if args.cmd == "mcp-remove":
        return cmd_mcp_remove(cfg_path, args.name)
    if args.cmd == "mcp-test":
        return cmd_mcp_test(cfg_path, args.name)
    if args.cmd == "mcp-perms":
        return cmd_mcp_perms(cfg_path, args.name, action=args.action, tool=args.tool)
    if args.cmd == "mcp-login":
        tok = sys.stdin.read().strip() if args.token_stdin else args.token
        code, state = args.code, args.state
        if args.code_stdin:
            raw_in = sys.stdin.read().strip()
            try:
                obj = json.loads(raw_in) if raw_in.startswith("{") else None
            except Exception:
                obj = None
            if isinstance(obj, dict):
                code, state = str(obj.get("code") or ""), str(obj.get("state") or state)
            else:
                code = raw_in
        return cmd_mcp_login(cfg_path, args.name, token=tok, redirect_uri=args.redirect_uri, code=code, state=state)
    if args.cmd == "mcp-client-save":
        raw = sys.stdin.read() if args.stdin else ""
        return cmd_mcp_client_save(cfg_path, raw, slot=args.slot)
    return 1, {"ok": False, "error": "unknown_cmd"}


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    cfg_path = pathlib.Path(os.environ.get("OCTO_CONFIG", "~/.config/octo/config.json")).expanduser()
    rc, out = _dispatch_cli(args, cfg_path)
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
