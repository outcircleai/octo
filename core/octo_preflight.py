#!/usr/bin/env python3
"""octo_preflight.py: Live VM inventory discovery & goal A/B/C approval preflight.

Layer 2 domain module (depends only on Layer 0-1: `octo_google`, `octo_policy`, `octo_store`).
Shared cleanly by `octo_setup.py` (CLI) and `octo_worker.py` (periodic inventory publish)
so Layer 3 entrypoints never form a circular import.
"""
from __future__ import annotations

import json
import os
import pathlib
import re
import shutil
import subprocess
import time
import urllib.parse
from datetime import datetime, timezone
from typing import Any, Callable

from octo_google import OAuthTokenSource, default_http
from octo_mcp import McpAuthSource, parse_mcp_servers
from octo_policy import active_stopps, is_cmd_allowed, is_stopped
from octo_store import StoreError, is_safe_doc_id

CORE_DIR = pathlib.Path(__file__).resolve().parent
_SECRET_REDACT_RE = re.compile(
    r"(?i)(?:sk-(?:live_|test_)?[A-Za-z0-9_-]{16,}|AIza[0-9A-Za-z_-]{30,}|GOCSPX-[0-9A-Za-z_-]{16,}|"
    r"AKIA[0-9A-Z]{16}|gh[pousr]_[A-Za-z0-9]{24,}|github_pat_[A-Za-z0-9_]{20,}|xox[baprs]-[A-Za-z0-9-]{10,}|"
    r"ya29\.[0-9A-Za-z._-]{20,}|1//0[0-9A-Za-z_-]{20,}|bearer\s+[A-Za-z0-9._~+/-]{20,}|-----BEGIN)"
)
_ENV_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")
_CLI_NAME_RE = re.compile(r"[A-Za-z0-9._-]{1,40}")


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def scrub_secret(val: Any, max_len: int = 160) -> str:
    s = str(val or "").strip()
    if _SECRET_REDACT_RE.search(s):
        return "[REDACTED]"
    return s[:max_len]


def safe_target_url(raw: str) -> str:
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
    return scrub_secret(f"{scheme}://{host}{port}{p.path or ''}", 240)


def short_scopes(raw: Any) -> list[str]:
    vals = raw if isinstance(raw, list) else (str(raw).split() if isinstance(raw, str) else [])
    out: list[str] = []
    for s in vals:
        short = str(s or "").strip().removeprefix("https://www.googleapis.com/auth/")
        if short and short not in out:
            out.append(scrub_secret(short, 64))
    return out[:12]


def read_allowlist(inv_cfg: dict[str, Any]) -> tuple[pathlib.Path, list[str]]:
    al_p = pathlib.Path(str(inv_cfg.get("chrome_allowlist_path") or "~/.config/octo/vm-chrome-allowlist.json")).expanduser()
    if not al_p.is_file():
        return al_p, []
    try:
        raw = json.loads(al_p.read_text(encoding="utf-8"))
        doms = raw.get("allowlist") or raw.get("domains") if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
        return al_p, [scrub_secret(d, 80) for d in doms if isinstance(d, str) and d.strip()]
    except Exception:
        return al_p, []


def read_token_meta(tp: pathlib.Path) -> tuple[dict[str, Any] | None, str]:
    try:
        td = json.loads(tp.read_text(encoding="utf-8"))
        if not isinstance(td, dict):
            raise ValueError("not_json_object")
    except Exception as exc:
        return None, scrub_secret(f"Unlesbar: {exc}")
    exp = td.get("expires_at")
    return {
        "scopes": short_scopes(td.get("scopes") or td.get("scope")),
        "account": scrub_secret(td.get("account") or td.get("email") or "", 120),
        "has_refresh": bool(td.get("refresh_token")),
        "expired": isinstance(exp, (int, float)) and float(exp) < time.time(),
    }, ""


def _resolve_oauth_account(
    tok_path: pathlib.Path,
    scopes: list[str],
    http_fn: Callable[..., tuple[int, bytes]],
    client_secret_path: str | None = None,
) -> tuple[str, str]:
    try:
        tok = OAuthTokenSource(str(tok_path), client_secret_path=client_secret_path, http_fn=http_fn).get_access_token()
    except Exception as exc:
        return "", f"Token-Refresh fehlgeschlagen: {exc}"
    url, mode = _oauth_profile_endpoint(scopes)
    if not url:
        return "", ""
    try:
        st, body = http_fn("GET", url, {"Authorization": f"Bearer {tok}"}, None)
        if st >= 400:
            return "", f"HTTP {st}"
        data = json.loads(body.decode("utf-8") or "{}")
        return scrub_secret(_extract_oauth_account(data, mode), 120), ""
    except Exception as exc:
        return "", f"Account-Abfrage fehlgeschlagen: {exc}"


def _oauth_profile_endpoint(scopes: list[str]) -> tuple[str, str]:
    if any(s.startswith("gmail") or "mail.google.com" in s for s in scopes):
        return "https://gmail.googleapis.com/gmail/v1/users/me/profile", "gmail"
    if any(s.startswith("calendar") for s in scopes):
        return "https://www.googleapis.com/calendar/v3/calendars/primary/events?maxResults=1", "cal"
    if any(s.startswith("drive") for s in scopes):
        return "https://www.googleapis.com/drive/v3/about?fields=user(emailAddress)", "drive"
    if any(s.startswith("youtube") and "upload" not in s for s in scopes):
        return "https://www.googleapis.com/youtube/v3/channels?part=snippet&mine=true", "yt"
    return "", ""


def _extract_oauth_account(data: dict[str, Any], mode: str) -> Any:
    if mode == "gmail":
        return data.get("emailAddress")
    if mode == "cal":
        return data.get("summary")
    if mode == "drive":
        return (data.get("user") or {}).get("emailAddress")
    items = data.get("items") or []
    return (items[0].get("snippet") or {}).get("title") if items and isinstance(items[0], dict) else ""


def _discover_mcp_items(inv_cfg: dict[str, Any], cfg: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    mcp_paths = inv_cfg.get("mcp_config_paths") or ["~/.gemini/config/mcp_config.json", "~/.mcp.json"]
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    for slug, spec in sorted(parse_mcp_servers(cfg).items()):
        seen.add(slug)
        st = McpAuthSource(spec).status_meta()
        status = "disabled" if spec.disabled else ("connected" if st["ready"] else "red")
        scopes = ["MCP Remote", f"Auth: {spec.auth_type}"]
        if spec.safe_auto_tools:
            scopes.append(f"Auto-Tools: {len(spec.safe_auto_tools)}")
        items.append({
            "id": f"mcp-{slug}"[:48], "kind": "mcp", "name": scrub_secret(slug, 80), "account": "",
            "target": safe_target_url(spec.url), "scopes": scopes,
            "status": status, "detail": "Deaktiviert" if spec.disabled else scrub_secret(st["detail"], 120),
        })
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
            if slug in seen or not isinstance(spec, dict):
                continue
            seen.add(slug)
            url = safe_target_url(str(spec.get("serverUrl") or spec.get("url") or ""))
            cmd_name = pathlib.Path(str(spec.get("command") or "")).name if spec.get("command") else ""
            target = url or (f"stdio:{scrub_secret(cmd_name, 60)}" if cmd_name else "mcp")
            has_hdr = isinstance(spec.get("headers"), dict) and bool(spec["headers"])
            scopes = ["MCP Remote" if url else "MCP Lokal"] + (["Auth-Header aktiv"] if has_hdr else [])
            disabled = spec.get("disabled") is True
            items.append({
                "id": f"mcp-{slug}"[:48], "kind": "mcp", "name": scrub_secret(name, 80), "account": "",
                "target": target, "scopes": scopes,
                "status": "disabled" if disabled else "connected",
                "detail": "Deaktiviert" if disabled else "",
            })
    return items


def _collect_token_paths(cfg: dict[str, Any], inv_cfg: dict[str, Any]) -> list[pathlib.Path]:
    gcfg = dict(cfg.get("google") or {})
    tok_paths: list[pathlib.Path] = []
    seen: set[str] = set()

    def _add(raw: Any) -> None:
        if not raw:
            return
        tp = pathlib.Path(str(raw)).expanduser()
        if tp.is_file() and str(tp.resolve()) not in seen:
            seen.add(str(tp.resolve()))
            tok_paths.append(tp)

    for k in ("gmail_token_path", "drive_token_path", "calendar_token_path", "token_path"):
        _add(gcfg.get(k))
    if "token_dirs" in inv_cfg:
        scan_dirs = [pathlib.Path(str(d)).expanduser() for d in (inv_cfg.get("token_dirs") or []) if str(d).strip()]
    else:
        sdir = pathlib.Path(str(cfg.get("secret_dir") or "~/.config/octo/secrets")).expanduser()
        scan_dirs = [sdir, sdir.parent, pathlib.Path("~/.config/octo/secrets").expanduser(), pathlib.Path("~/.config/octo").expanduser()]
    for scan_dir in scan_dirs:
        if scan_dir.is_dir():
            for fp in sorted(scan_dir.glob("*token*.json")):
                _add(fp)
    return tok_paths[:12]


def _discover_oauth_items(
    cfg: dict[str, Any],
    inv_cfg: dict[str, Any],
    *,
    resolve_live_accounts: bool,
    http_fn: Callable[..., tuple[int, bytes]],
) -> list[dict[str, Any]]:
    gcfg = dict(cfg.get("google") or {})
    items: list[dict[str, Any]] = []
    for tp in _collect_token_paths(cfg, inv_cfg):
        slug = re.sub(r"[^a-z0-9._-]+", "-", tp.stem.lower()).strip("-") or "oauth"
        meta, err = read_token_meta(tp)
        if err or meta is None:
            items.append({
                "id": f"oauth-{slug}"[:48], "kind": "oauth", "name": scrub_secret(tp.stem, 80),
                "account": "", "target": scrub_secret(tp.name, 80), "scopes": [], "status": "red", "detail": err,
            })
            continue
        scopes, account, status, detail = meta["scopes"], meta["account"], "connected", ""
        if meta["expired"] and not meta["has_refresh"]:
            status, detail = "red", "Token abgelaufen (kein refresh_token)"
        elif resolve_live_accounts and (meta["has_refresh"] or not meta["expired"]) and scopes:
            live_acc, lerr = _resolve_oauth_account(tp, scopes, http_fn, gcfg.get("client_secret_path"))
            if lerr:
                status, detail = "red", scrub_secret(lerr, 140)
            elif live_acc:
                account = live_acc
        items.append({
            "id": f"oauth-{slug}"[:48], "kind": "oauth", "name": scrub_secret(tp.stem.replace("_", " ").title(), 80),
            "account": account, "target": scrub_secret(tp.name, 80), "scopes": scopes, "status": status, "detail": detail,
        })
    return items


def _discover_gcloud_item(cmd_runner: Callable[[list[str]], tuple[int, str]] | None) -> dict[str, Any] | None:
    def _run_cmd(argv: list[str]) -> tuple[int, str]:
        if cmd_runner is not None:
            return cmd_runner(argv)
        if not shutil.which(argv[0]):
            return 127, ""
        try:
            res = subprocess.run(argv, capture_output=True, text=True, timeout=5)
            return res.returncode, (res.stdout or "").strip()
        except Exception:
            return 1, ""

    rc_g, out_g = _run_cmd(["gcloud", "auth", "list", "--format=json"])
    if rc_g != 0 or not out_g:
        return None
    try:
        accs = json.loads(out_g)
        active = [str(a.get("account") or "") for a in accs if isinstance(a, dict) and a.get("status") == "ACTIVE"]
        others = [str(a.get("account") or "") for a in accs if isinstance(a, dict) and a.get("status") != "ACTIVE" and a.get("account")]
        _, proj = _run_cmd(["gcloud", "config", "get-value", "project"])
        proj_s = scrub_secret(proj if proj and "(unset)" not in proj else "", 80)
    except Exception:
        return None
    return {
        "id": "cli-gcloud", "kind": "cli", "name": "Google Cloud CLI",
        "account": scrub_secret(active[0], 120) if active else "",
        "target": f"project:{proj_s}" if proj_s else "gcloud",
        "scopes": ["gcloud CLI"] + ([f"Projekt: {proj_s}"] if proj_s else []),
        "status": "connected" if active else "red",
        "detail": (f"+{len(others)} weitere Accounts" if others else "") if active else "Kein aktiver Account",
    }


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
    items = _discover_mcp_items(inv_cfg, cfg=cfg)
    items.extend(_discover_oauth_items(cfg, inv_cfg, resolve_live_accounts=resolve_live_accounts, http_fn=http_fn))
    if gcloud_item := _discover_gcloud_item(cmd_runner):
        items.append(gcloud_item)
    al_path, clean_doms = read_allowlist(inv_cfg)
    if clean_doms:
        items.append({
            "id": "browser-vm-chrome", "kind": "browser", "name": "VM Chrome Allowlist", "account": "",
            "target": scrub_secret(al_path.name, 80), "scopes": clean_doms[:8], "status": "connected",
            "detail": f"{len(clean_doms)} erlaubte Domains",
        })
    return {"updated_at": _now_iso(), "items": items[:40]}


def publish_inventory(
    store: Any,
    cfg: dict[str, Any] | None = None,
    *,
    resolve_live_accounts: bool = True,
    http_fn: Callable[..., tuple[int, bytes]] = default_http,
    cmd_runner: Callable[[list[str]], tuple[int, str]] | None = None,
) -> dict[str, Any]:
    inv = collect_live_inventory(cfg, resolve_live_accounts=resolve_live_accounts, http_fn=http_fn, cmd_runner=cmd_runner)
    store.set_doc("system/inventory", inv)
    return inv


def _check_oauth_need(svc: str, gcfg: dict[str, Any], avail: list[str], reqs: list[dict[str, str]]) -> None:
    fallback = gcfg.get("token_path") if svc == "gmail" else None
    raw_tp = gcfg.get(f"{svc}_token_path") or fallback or f"~/.config/octo/secrets/{svc}_token.json"
    tp = pathlib.Path(str(raw_tp)).expanduser()
    if not tp.is_file():
        reqs.append({"category": "Zugang", "item": f"{svc.title()} OAuth-Token fehlt ({tp.name}) — Google OAuth einrichten"})
        return
    meta, err = read_token_meta(tp)
    if err or meta is None:
        reqs.append({"category": "Zugang", "item": f"{svc.title()} OAuth-Token unlesbar ({tp.name}) — neu einrichten"})
    elif meta["expired"] and not meta["has_refresh"]:
        reqs.append({"category": "Zugang", "item": f"{svc.title()} OAuth-Token abgelaufen ({tp.name}) — neu anmelden"})
    else:
        avail.append(f"{svc.title()} OAuth aktiv (Scopes: {', '.join(meta['scopes']) or 'unbekannt'})")


def _check_goal_stopps(store: Any | None, scope: str, need_list: list[str], avail: list[str], reqs: list[dict[str, str]]) -> None:
    if store is None:
        return
    try:
        stops = active_stopps(store.list_col("stopps"))
        low_needs = {n.lower() for n in need_list}
        extra = [s for s, k in (("mail", "mail"), ("mail", "gmail"), ("drive", "drive"), ("calendar", "calendar")) if k in low_needs and s != scope]
        for n in low_needs:
            if n.startswith("mcp:") and n[4:].strip():
                srv = n[4:].strip()
                extra.extend(["mcp", n])
                if srv in ("gmail", "mail"):
                    extra.append("mail")
                elif srv in ("drive", "calendar"):
                    extra.append(srv)
        blocked_sc = next((s for s in [scope, *extra] if is_stopped(stops, s)), "")
        if blocked_sc:
            reqs.append({"category": "Stop", "item": f"Pause/NOT-AUS aktiv ({blocked_sc}) — vorher aufheben"})
        else:
            avail.append("Pause/NOT-AUS inaktiv")
    except Exception:
        reqs.append({"category": "Stop", "item": "Pause/NOT-AUS Status nicht lesbar (fail-closed) — SQLite prüfen"})


def _check_goal_cmd_and_heal(
    eff_cmd: list[str],
    rm: str,
    heal_enabled: bool,
    wcfg: dict[str, Any],
    avail: list[str],
    reqs: list[dict[str, str]],
) -> None:
    head = eff_cmd[0] if eff_cmd else "/usr/bin/python3"
    allowed_prefs = list(wcfg.get("allowed_cmd_prefixes") or [str(CORE_DIR)])
    if is_cmd_allowed([head], allowed_prefs):
        avail.append(f"Ausführung erlaubt ({head})")
    else:
        reqs.append({"category": "Config", "item": f"Binary '{scrub_secret(head, 80)}' in worker.allowed_cmd_prefixes (config.json) freigeben"})
    if not eff_cmd:
        reqs.append({"category": "Skript", "item": f"Neues Goal-Skript (~/.local/share/octo/goals/<slug>.py) anlegen & im Takt aktivieren ({rm})"})
    elif len(eff_cmd) >= 2 and (eff_cmd[1].startswith(("/", "~", "./")) or eff_cmd[1].endswith((".py", ".sh"))):
        sp = eff_cmd[1]
        if sp.startswith("~"):
            reqs.append({"category": "Skript", "item": f"Skriptpfad '{scrub_secret(sp, 100)}' ohne '~' als absoluten Pfad registrieren"})
        elif pathlib.Path(sp).is_file():
            avail.append(f"Goal-Skript vorhanden ({scrub_secret(sp, 100)})")
        else:
            reqs.append({"category": "Skript", "item": f"Goal-Skript '{scrub_secret(sp, 100)}' auf der VM anlegen & 1× live testen"})
    if not heal_enabled:
        return
    if rm != "safe_auto":
        reqs.append({"category": "Policy", "item": "Self-Heal erfordert retry_mode=safe_auto (bei no_auto_retry gesperrt)"})
    elif (wcfg.get("self_heal") or {}).get("enabled") is not True:
        reqs.append({"category": "Config", "item": "worker.self_heal.enabled in ~/.config/octo/config.json aktivieren"})
    else:
        avail.append("Self-Heal global aktiviert (max. 2 Versuche)")


def _check_mcp_need(
    srv: str,
    cfg: dict[str, Any],
    inv_cfg: dict[str, Any],
    avail: list[str],
    reqs: list[dict[str, str]],
) -> None:
    slug = re.sub(r"[^a-z0-9_-]+", "-", srv.strip().lower()).strip("-")
    if not slug:
        reqs.append({"category": "Zugang", "item": "Ungültiger MCP-Servername — prüfen"})
        return
    reg = parse_mcp_servers(cfg)
    if slug in reg:
        spec = reg[slug]
        if spec.disabled:
            reqs.append({"category": "Zugang", "item": f"MCP-Server '{slug}' ist deaktiviert — in config.json aktivieren"})
            return
        st = McpAuthSource(spec).status_meta()
        if st["ready"]:
            avail.append(f"MCP-Server '{slug}' bereit ({safe_target_url(spec.url)})")
        else:
            reqs.append({"category": "Zugang", "item": f"MCP-Server '{slug}' braucht Login/Token ({scrub_secret(st['detail'], 80)}) — via octo_setup.py mcp-login --name {slug}"})
        return
    cli_items = {str(it.get("id") or ""): it for it in _discover_mcp_items(inv_cfg)}
    hit = cli_items.get(f"mcp-{slug}")
    if hit and hit.get("status") == "connected":
        avail.append(f"MCP-Server 'mcp:{slug}' über Agent-CLI konfiguriert ({hit.get('target')})")
    else:
        reqs.append({"category": "Zugang", "item": f"MCP-Server 'mcp:{slug}' einrichten — via octo_setup.py mcp-add --name {slug} --url https://..."})


def _check_single_need(
    raw_n: str,
    nk: str,
    *,
    cfg: dict[str, Any],
    inv_cfg: dict[str, Any],
    gcfg: dict[str, Any],
    drive_folders: list[str],
    al_doms: list[str],
    avail: list[str],
    reqs: list[dict[str, str]],
) -> None:
    if nk in ("gmail", "drive", "calendar"):
        if nk in parse_mcp_servers(cfg):
            _check_mcp_need(nk, cfg, inv_cfg, avail, reqs)
        else:
            _check_oauth_need(nk, gcfg, avail, reqs)
        if nk == "drive":
            if drive_folders:
                avail.append(f"Drive-Zielordner freigegeben ({len(drive_folders)})")
            else:
                reqs.append({"category": "Config", "item": "Drive-Zielordner-ID in worker.allowed_drive_folders (config.json) freigeben"})
    elif nk.startswith("mcp:") and raw_n[4:].strip():
        _check_mcp_need(raw_n[4:].strip(), cfg, inv_cfg, avail, reqs)
    elif nk.startswith("env:") and _ENV_NAME_RE.fullmatch(raw_n[4:].strip()):
        var = raw_n[4:].strip()
        if os.environ.get(var):
            avail.append(f"Env '{var}' gesetzt")
        else:
            reqs.append({"category": "Zugang", "item": f"API-Key/Env '{var}' auf der VM setzen"})
    elif nk.startswith("cli:") and _CLI_NAME_RE.fullmatch(raw_n[4:].strip()):
        bn = raw_n[4:].strip()
        if shutil.which(bn):
            avail.append(f"CLI '{bn}' verfügbar")
        else:
            reqs.append({"category": "Zugang", "item": f"CLI '{bn}' installieren/einloggen"})
    elif nk.startswith("path:") and raw_n[5:].strip():
        pv = raw_n[5:].strip()
        if pathlib.Path(pv).expanduser().exists():
            avail.append(f"Pfad vorhanden ({scrub_secret(pv, 100)})")
        else:
            reqs.append({"category": "Zugang", "item": f"Pfad/Repo '{scrub_secret(pv, 100)}' auf der VM bereitstellen/klonen"})
    elif nk.startswith("browser:") and raw_n[8:].strip():
        dom = raw_n[8:].strip().lower()
        ok_dom = any(dom == d or (d.startswith("*.") and (dom == d[2:] or dom.endswith(d[1:]))) for d in al_doms)
        if ok_dom:
            avail.append(f"Browser-Domain freigegeben ({dom})")
        else:
            reqs.append({"category": "Zugang", "item": f"Domain '{scrub_secret(dom, 80)}' in VM-Chrome-Allowlist freigeben"})
    elif nk.startswith("external:"):
        act = scrub_secret(raw_n[9:].strip() or "extern", 60)
        reqs.append({"category": "Policy", "item": f"Externe Aktion '{act}' bleibt immer 1-Klick-Karte (nie vollautomatisch)"})
    else:
        reqs.append({"category": "Zugang", "item": f"Zugang/Freigabe für '{scrub_secret(raw_n, 60)}' prüfen & freigeben"})


def cmd_check_goal(
    cfg: dict[str, Any] | None,
    store: Any | None = None,
    *,
    goal_id: str = "",
    scope: str = "all",
    cmd: list[str] | None = None,
    retry_mode: str = "no_auto_retry",
    heal_enabled: bool = False,
    needs: list[str] | None = None,
) -> tuple[int, dict[str, Any]]:
    """Live preflight for a new or existing goal: reports what exists vs. exact A/B/C approvals needed."""
    cfg = dict(cfg or {})
    wcfg, gcfg, inv_cfg = dict(cfg.get("worker") or {}), dict(cfg.get("google") or {}), dict(cfg.get("inventory") or {})
    avail: list[str] = []
    reqs: list[dict[str, str]] = []
    need_list = [str(x).strip() for x in (needs or []) if str(x).strip()]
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
            reqs.append({"category": "Status", "item": f"Goal '{goal_id}' ist pausiert — zum Starten aktivieren"})
    sc = str(scope or "all").strip().lower() or "all"
    rm = "safe_auto" if str(retry_mode or "") == "safe_auto" else "no_auto_retry"
    if sc in ("mail", "gmail", "drive", "calendar"):
        need_list.insert(0, sc)
    _check_goal_stopps(store, sc, need_list, avail, reqs)
    eff_cmd = [str(x).strip() for x in (cmd or []) if str(x).strip()]
    _check_goal_cmd_and_heal(eff_cmd, rm, heal_enabled, wcfg, avail, reqs)
    raw_df = wcfg.get("allowed_drive_folders")
    drive_folders = [str(f).strip() for f in raw_df if str(f).strip()] if isinstance(raw_df, list) else []
    al_doms = [d.lower() for d in read_allowlist(inv_cfg)[1]]
    seen_needs: set[str] = set()
    for raw_n in need_list:
        nk = "gmail" if raw_n.lower() == "mail" else raw_n.lower()
        if nk in seen_needs:
            continue
        seen_needs.add(nk)
        _check_single_need(raw_n, nk, cfg=cfg, inv_cfg=inv_cfg, gcfg=gcfg, drive_folders=drive_folders, al_doms=al_doms, avail=avail, reqs=reqs)
    labeled = [{"label": chr(65 + i) if i < 26 else f"A{i - 25}", **r} for i, r in enumerate(reqs)]
    return 0, {"ok": True, "ready": not labeled, "scope": sc, "retry_mode": rm, "available": avail, "required_approvals": labeled}
