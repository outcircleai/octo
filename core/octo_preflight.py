#!/usr/bin/env python3
"""octo_preflight.py: Live VM inventory discovery & goal A/B/C approval preflight (MCP-first).

Layer 2 domain module (depends only on Layer 0-1: `octo_mcp`, `octo_policy`, `octo_store`).
Shared cleanly by `octo_setup.py` (CLI) and `octo_worker.py` (periodic inventory publish)
so Layer 3 entrypoints never form a circular import.
"""
from __future__ import annotations

import hashlib
import json
import os
import pathlib
import re
import shutil
import subprocess
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Any, Callable

from octo_agy import read_agy_account
from octo_mcp import McpAuthSource, _extract_jwt_email, parse_mcp_servers, resolve_access_mode
from octo_policy import active_stopps, is_cmd_allowed, is_stopped
from octo_store import StoreError, is_safe_doc_id

CORE_DIR = pathlib.Path(__file__).resolve().parent
MAX_INVENTORY_ITEMS = 80
_COLAB_EMAIL_CACHE: dict[str, str] = {}
_SECRET_REDACT_RE = re.compile(
    r"(?i)(?:sk-(?:live_|test_)?[A-Za-z0-9_-]{16,}|AIza[0-9A-Za-z_-]{30,}|GOCSPX-[0-9A-Za-z_-]{16,}|"
    r"AKIA[0-9A-Z]{16}|gh[pousr]_[A-Za-z0-9]{24,}|github_pat_[A-Za-z0-9_]{20,}|xox[baprs]-[A-Za-z0-9-]{10,}|"
    r"ya29\.[0-9A-Za-z._-]{20,}|1//0[0-9A-Za-z_-]{20,}|bearer\s+[A-Za-z0-9._~+/-]{20,}|-----BEGIN)"
)
_ENV_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")
_CLI_NAME_RE = re.compile(r"[A-Za-z0-9._-]{1,40}")
_GH_ACC_RE = re.compile(r"Logged in to\s+(\S+)\s+(?:account|as)\s+([A-Za-z0-9._-]+)", re.IGNORECASE)
_SSH_REMOTE_RE = re.compile(r"^[^@:/\s]+@([A-Za-z0-9.-]+):(.+)$")
_GOOGLE_MCP_SUGGESTIONS = (
    ("gmail", "Gmail (MCP)", "https://gmailmcp.googleapis.com/mcp/v1"),
    ("drive", "Google Drive (MCP)", "https://drivemcp.googleapis.com/mcp/v1"),
    ("calendar", "Google Calendar (MCP)", "https://calendarmcp.googleapis.com/mcp/v1"),
)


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


def _safe_loopback_cdp_url(raw: str) -> str:
    s = str(raw or "").strip()
    if not s or any(c.isspace() for c in s):
        return ""
    try:
        p = urllib.parse.urlsplit(s)
        host, port = (p.hostname or "").lower(), p.port
    except ValueError:
        return ""
    if p.scheme.lower() != "http" or host not in ("127.0.0.1", "localhost", "::1") or not port or not (1 <= port <= 65535):
        return ""
    return f"http://[{host}]:{port}" if ":" in host else f"http://{host}:{port}"


def _cdp_url_from_args(args_l: list[str], inv_cfg: dict[str, Any] | None = None) -> str:
    for i, a in enumerate(args_l):
        if a.startswith("--browserUrl="):
            return _safe_loopback_cdp_url(a.split("=", 1)[1])
        if a == "--browserUrl" and i + 1 < len(args_l):
            return _safe_loopback_cdp_url(args_l[i + 1])
    return _safe_loopback_cdp_url(str((inv_cfg or {}).get("cdp_url") or ""))


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        return None


def _default_cdp_probe(cdp_url: str, auto_connect: bool) -> bool | None:
    safe_cdp = _safe_loopback_cdp_url(cdp_url)
    if safe_cdp:
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirectHandler())
            with opener.open(f"{safe_cdp}/json/version", timeout=0.8) as r:
                return r.status == 200
        except Exception:
            return False
    if auto_connect:
        return pathlib.Path("~/.config/google-chrome/DevToolsActivePort").expanduser().is_file()
    return None


def _mcp_config_item(name: str, slug: str, spec: dict[str, Any], mcp_accs: dict[str, Any], inv_cfg: dict[str, Any] | None = None, cdp_probe: Callable[[str, bool], bool | None] | None = None) -> dict[str, Any]:
    url = safe_target_url(str(spec.get("serverUrl") or spec.get("url") or ""))
    cmd_name = pathlib.Path(str(spec.get("command") or "")).name if spec.get("command") else ""
    args_l = [str(a) for a in (spec.get("args") or []) if isinstance(a, str)] if isinstance(spec.get("args"), list) else []
    is_cdp = any("chrome-devtools-mcp" in a for a in args_l) or "chrome-devtools-mcp" in cmd_name
    target = url or ("chrome-devtools-mcp" if is_cdp else (f"stdio:{scrub_secret(cmd_name, 60)}" if cmd_name else "mcp"))
    scopes = ["MCP Remote" if url else ("Chrome DevTools MCP" if is_cdp else "MCP Local")]
    if isinstance(spec.get("headers"), dict) and spec["headers"]:
        scopes.append("Auth header active")
    auto_conn = "--autoConnect" in args_l
    cdp_url = _cdp_url_from_args(args_l, inv_cfg) if is_cdp else ""
    if is_cdp:
        scopes.append("Auto-Connect" if auto_conn else ("CDP Loopback" if cdp_url else "CDP"))
    disabled = spec.get("disabled") is True
    status, detail = ("disabled", "Disabled") if disabled else ("connected", "")
    if is_cdp and not disabled:
        cdp_ok = (cdp_probe or _default_cdp_probe)(cdp_url, auto_conn)
        status, detail = ("red", "Chrome/CDP unreachable — start browser") if cdp_ok is False else (status, "Chrome DevTools MCP ready (CDP active)" if cdp_ok else "Standard Browser MCP (controlled per goal)")
    return {"id": f"mcp-{slug}"[:48], "kind": "mcp", "name": scrub_secret(name, 80), "account": scrub_secret(mcp_accs.get(name) or mcp_accs.get(slug) or "", 120), "target": target, "scopes": scopes, "status": status, "detail": detail}


def _discover_mcp_items(inv_cfg: dict[str, Any], cfg: dict[str, Any] | None = None, cdp_probe: Callable[[str, bool], bool | None] | None = None, mcp_http_fn: Any = None) -> list[dict[str, Any]]:
    mcp_paths = inv_cfg.get("mcp_config_paths") or ["~/.gemini/config/mcp_config.json", "~/.mcp.json"]
    items, seen = [], set()
    for slug, spec in sorted(parse_mcp_servers(cfg).items()):
        seen.add(slug)
        auth = McpAuthSource(spec, http_fn=mcp_http_fn) if mcp_http_fn is not None else McpAuthSource(spec)
        st, mode = auth.status_meta(), resolve_access_mode(spec)
        acc = st.get("account") or (auth.resolve_account() if st["ready"] and not spec.disabled else "")
        status = "disabled" if spec.disabled else ("connected" if st["ready"] else "red")
        scopes = ["Official MCP", f"Auth: {spec.auth_type}"] + (["Read-Only" if mode == "read" else "Read & Write"] if mode else []) + ([f"Auto-Tools: {len(spec.safe_auto_tools)}"] if spec.safe_auto_tools else [])
        items.append({"id": f"mcp-{slug}"[:48], "kind": "mcp", "name": scrub_secret(slug, 80), "account": scrub_secret(acc, 120), "target": safe_target_url(spec.url), "scopes": scopes, "status": status, "detail": "Disabled" if spec.disabled else scrub_secret(st["detail"], 120)})
    mcp_accs = inv_cfg.get("mcp_accounts") if isinstance(inv_cfg.get("mcp_accounts"), dict) else {}
    for raw_p in mcp_paths:
        p = pathlib.Path(str(raw_p)).expanduser()
        if not p.is_file():
            continue
        try:
            servers = (json.loads(p.read_text(encoding="utf-8")) or {}).get("mcpServers") or {}
        except Exception:
            continue
        if isinstance(servers, dict):
            for name, spec in sorted(servers.items()):
                slug = re.sub(r"[^a-z0-9._-]+", "-", str(name).lower()).strip("-") or "mcp"
                if slug not in seen and isinstance(spec, dict):
                    seen.add(slug)
                    items.append(_mcp_config_item(str(name), slug, spec, mcp_accs, inv_cfg=inv_cfg, cdp_probe=cdp_probe))
    return items


def _cli_search_path() -> str:
    extra = (str(pathlib.Path("~/.local/bin").expanduser()), "/snap/bin", "/usr/local/bin", "/opt/homebrew/bin")
    parts = [p for p in str(os.environ.get("PATH") or "").split(os.pathsep) if p]
    return os.pathsep.join(parts + [e for e in extra if e not in parts])


def _make_cmd_runner(cmd_runner: Callable[[list[str]], tuple[int, str]] | None) -> Callable[[list[str]], tuple[int, str]]:
    def _run(argv: list[str]) -> tuple[int, str]:
        if cmd_runner is not None:
            return cmd_runner(argv)
        sp = _cli_search_path()
        exe = shutil.which(argv[0], path=sp) if argv else None
        if not exe:
            return 127, ""
        try:
            res = subprocess.run([exe, *argv[1:]], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=8, env={**os.environ, "PATH": sp})
            out, err, name = (res.stdout or "").strip(), (res.stderr or "").strip(), pathlib.Path(argv[0]).name
            if name == "colab":
                out = "\n".join(p for p in (out, err) if p)
            elif not out and name == "gh":
                out = err
            return res.returncode, out
        except Exception:
            return 1, ""
    return _run


def _discover_gcloud_item(run_cmd: Callable[[list[str]], tuple[int, str]]) -> dict[str, Any] | None:
    rc_g, out_g = run_cmd(["gcloud", "auth", "list", "--format=json"])
    if rc_g != 0 or not out_g:
        return None
    try:
        accs = json.loads(out_g)
        active = [str(a.get("account") or "") for a in accs if isinstance(a, dict) and a.get("status") == "ACTIVE"]
        others = [str(a.get("account") or "") for a in accs if isinstance(a, dict) and a.get("status") != "ACTIVE" and a.get("account")]
        _, proj = run_cmd(["gcloud", "config", "get-value", "project"])
        proj_s = scrub_secret(proj if proj and "(unset)" not in proj else "", 80)
    except Exception:
        return None
    return {"id": "cli-gcloud", "kind": "cli", "name": "Google Cloud (gcloud)", "account": scrub_secret(active[0], 120) if active else "", "target": f"project:{proj_s}" if proj_s else "gcloud", "scopes": ["Official CLI"] + ([f"Project: {proj_s}"] if proj_s else []), "status": "connected" if active else "needs_auth", "detail": (f"+{len(others)} more accounts" if others else "") if active else "Not logged in — sign in via Connect"}


def _discover_gh_item(run_cmd: Callable[[list[str]], tuple[int, str]]) -> dict[str, Any] | None:
    rc, out = run_cmd(["gh", "auth", "status"])
    if rc == 127 or not out:
        return None
    matches = _GH_ACC_RE.findall(out)
    if matches:
        host, acc = matches[0]
        if "Active account: true" in out:
            for block in out.split("Logged in to "):
                if "Active account: true" in block and (m := _GH_ACC_RE.search("Logged in to " + block)):
                    host, acc = m.group(1), m.group(2)
                    break
        return {"id": "cli-gh", "kind": "cli", "name": "GitHub (gh)", "account": scrub_secret(acc, 120), "target": safe_target_url(f"https://{host}") or scrub_secret(host, 80), "scopes": ["Official CLI", scrub_secret(host, 60)], "status": "connected", "detail": f"+{len(matches) - 1} more accounts" if len(matches) > 1 else "GitHub CLI logged in"}
    if "not logged" in out.lower() or "gh auth login" in out.lower():
        return {"id": "cli-gh", "kind": "cli", "name": "GitHub (gh)", "account": "", "target": "https://github.com", "scopes": ["Official CLI"], "status": "needs_auth", "detail": "Not logged in — sign in via Connect"}
    return None


def _valid_email(raw: Any) -> str:
    em = str(raw or "").strip()
    return scrub_secret(em, 120) if ("@" in em and not any(c.isspace() for c in em)) else ""


def _default_google_userinfo(access_token: str) -> str:
    req = urllib.request.Request("https://www.googleapis.com/oauth2/v3/userinfo", headers={"Authorization": f"Bearer {access_token}", "Accept": "application/json"})
    try:
        with urllib.request.build_opener(_NoRedirectHandler()).open(req, timeout=2.5) as r:
            obj = json.loads(r.read(16384).decode("utf-8", "replace"))
        return _valid_email(obj.get("email") if isinstance(obj, dict) else "")
    except Exception:
        return ""


def _read_colab_account(cfg: dict[str, Any], inv_cfg: dict[str, Any], userinfo_fn: Callable[[str], str] | None = None) -> str:
    sec_dir = pathlib.Path(str(cfg.get("secret_dir") or os.environ.get("OCTO_CONFIG_DIR", "~/.config/octo") + "/secrets")).expanduser()
    kr_p = pathlib.Path(str(inv_cfg.get("colab_keyring_path") or (sec_dir / "cli_keyring.json"))).expanduser()
    if kr_p.is_symlink() or not kr_p.is_file():
        return ""
    try:
        kr = json.loads(kr_p.read_text(encoding="utf-8"))
        raw = kr.get('["google-colab-cli", "oauth_token"]') if isinstance(kr, dict) else None
        tok = json.loads(raw) if isinstance(raw, str) else (raw if isinstance(raw, dict) else None)
    except Exception:
        return ""
    if not isinstance(tok, dict):
        return ""
    if direct := (_valid_email(tok.get("account")) or _valid_email(tok.get("email")) or _extract_jwt_email(str(tok.get("id_token") or ""))):
        return direct
    at = str(tok.get("token") or tok.get("access_token") or "").strip()
    if not at:
        return ""
    fp = hashlib.sha256(at.encode("utf-8")).hexdigest()[:16]
    if fp in _COLAB_EMAIL_CACHE:
        return _COLAB_EMAIL_CACHE[fp]
    if em := _valid_email((userinfo_fn or _default_google_userinfo)(at)):
        if len(_COLAB_EMAIL_CACHE) >= 8:
            _COLAB_EMAIL_CACHE.clear()
        _COLAB_EMAIL_CACHE[fp] = em
    return em


def _discover_agy_item(cfg: dict[str, Any], inv_cfg: dict[str, Any], run_cmd: Callable[[list[str]], tuple[int, str]]) -> dict[str, Any] | None:
    agy_bin = str((cfg.get("chat") or {}).get("agy_bin") or "agy").strip() or "agy"
    rc, out = run_cmd([agy_bin, "--version"])
    if rc != 0 or not out:
        return None
    ver = scrub_secret(out.splitlines()[0].strip(), 40)
    cli_accs = inv_cfg.get("cli_accounts") if isinstance(inv_cfg.get("cli_accounts"), dict) else {}
    tok_p = str(inv_cfg.get("agy_token_path") or "~/.gemini/antigravity-cli/antigravity-oauth-token-unified")
    acc = scrub_secret(read_agy_account(tok_p) or cli_accs.get("agy") or "", 120)
    return {"id": "cli-agy", "kind": "cli", "name": "Antigravity (agy)", "account": acc, "target": f"v{ver}" if ver and not ver.startswith("v") else ver, "scopes": ["Official CLI", "Brain Chat"], "status": "connected", "detail": "Local agent CLI ready"}


def _discover_colab_item(cfg: dict[str, Any], inv_cfg: dict[str, Any], run_cmd: Callable[[list[str]], tuple[int, str]], userinfo_fn: Callable[[str], str] | None = None) -> dict[str, Any] | None:
    rc, out = run_cmd(["colab", "version"])
    if rc != 0 or not out:
        return None
    ver_line = next((ln.strip() for ln in out.splitlines() if ln.strip() and not ln.strip().startswith("[")), out.splitlines()[0].strip())
    ver = scrub_secret(ver_line.replace("Version:", "").strip(), 40)
    cli_accs = inv_cfg.get("cli_accounts") if isinstance(inv_cfg.get("cli_accounts"), dict) else {}
    rc_u, out_u = run_cmd(["colab", "usage"])
    low_u = (out_u or "").lower()
    logged_in = rc_u == 0 and "to authorize" not in low_u and "enter the authorization code" not in low_u
    sess_cnt = 0
    if logged_in:
        sess_p = pathlib.Path(str(inv_cfg.get("colab_sessions_path") or "~/.config/colab-cli/sessions.json")).expanduser()
        try:
            raw_s = json.loads(sess_p.read_text(encoding="utf-8")) if sess_p.is_file() else []
            sess_cnt = len(raw_s) if isinstance(raw_s, (dict, list)) else 0
        except Exception:
            sess_cnt = 0
    acc = scrub_secret(_read_colab_account(cfg, inv_cfg, userinfo_fn=userinfo_fn) or cli_accs.get("colab") or "", 120) if logged_in else ""
    return {"id": "cli-colab", "kind": "cli", "name": "Google Colab (colab)", "account": acc, "target": f"v{ver}" if ver and not ver.startswith("v") else ver, "scopes": ["Official CLI", f"Sessions: {sess_cnt}"] if logged_in else ["Official CLI"], "status": "connected" if logged_in else "needs_auth", "detail": "Colab GPU CLI ready" if logged_in else "Not logged in — sign in via Connect"}


def _safe_git_remote(raw: str) -> str:
    s = str(raw or "").strip()
    if not s:
        return ""
    if m := _SSH_REMOTE_RE.match(s):
        host, path = m.group(1), m.group(2).lstrip("/").removesuffix(".git")
        return safe_target_url(f"https://{host}/{path}")
    try:
        p = urllib.parse.urlparse(s)
        if p.scheme.lower() == "https" and p.hostname:
            path, port = (p.path or "").removesuffix(".git"), (f":{p.port}" if p.port else "")
            return safe_target_url(f"https://{p.hostname}{port}{path}")
    except ValueError:
        return ""
    return ""


def _short_home_path(p: pathlib.Path) -> str:
    home = str(pathlib.Path.home())
    raw = str(p)
    return "~" + raw[len(home):] if raw == home or raw.startswith(home + "/") else raw


def _collect_repo_candidates(inv_cfg: dict[str, Any], store: Any | None) -> tuple[list[pathlib.Path], dict[str, list[str]]]:
    goal_links: dict[str, list[str]] = {}
    ordered: list[pathlib.Path] = []
    seen: set[str] = set()

    def _add(p: pathlib.Path, gid: str = "") -> None:
        try:
            rp = p.expanduser().resolve()
        except OSError:
            return
        if not rp.is_dir() or not (rp / ".git").exists():
            return
        key = str(rp)
        if gid and gid not in goal_links.setdefault(key, []):
            goal_links[key].append(gid)
        if key not in seen:
            seen.add(key)
            ordered.append(rp)

    if store is not None:
        try:
            for g in store.list_col("goals", limit=50):
                if isinstance(g, dict) and g.get("repo_dir"):
                    _add(pathlib.Path(str(g["repo_dir"])), str(g.get("id") or ""))
        except Exception:
            pass
    for raw_r in inv_cfg.get("repos") or []:
        if isinstance(raw_r, str) and raw_r.strip():
            _add(pathlib.Path(raw_r.strip()))
    for raw_root in inv_cfg.get("repo_roots") or []:
        if isinstance(raw_root, str) and raw_root.strip():
            root = pathlib.Path(raw_root.strip()).expanduser()
            try:
                children = sorted(root.iterdir(), key=lambda x: x.name.lower()) if root.is_dir() else []
            except OSError:
                children = []
            for child in children:
                if child.is_dir() and not child.name.startswith("."):
                    _add(child)
    if inv_cfg.get("include_self_repo", True):
        _add(CORE_DIR.parent)
    return ordered[:15], goal_links


def _discover_repo_items(inv_cfg: dict[str, Any], store: Any | None, run_cmd: Callable[[list[str]], tuple[int, str]]) -> list[dict[str, Any]]:
    repos, goal_links = _collect_repo_candidates(inv_cfg, store)
    items: list[dict[str, Any]] = []
    used_ids: set[str] = set()
    for rp in repos:
        rc_b, branch = run_cmd(["git", "-C", str(rp), "rev-parse", "--abbrev-ref", "HEAD"])
        if rc_b != 0 or not branch:
            continue
        _, rem = run_cmd(["git", "-C", str(rp), "remote", "get-url", "origin"])
        _, email = run_cmd(["git", "-C", str(rp), "config", "user.email"])
        rc_s, porcelain = run_cmd(["git", "-C", str(rp), "status", "--porcelain"])
        dirty = len([ln for ln in porcelain.splitlines() if ln.strip()]) if rc_s == 0 else 0
        linked = goal_links.get(str(rp)) or []
        short_p = scrub_secret(_short_home_path(rp), 120)
        slug = re.sub(r"[^a-z0-9._-]+", "-", rp.name.lower()).strip("-") or "repo"
        rid, n = f"repo-{slug}"[:48], 2
        while rid in used_ids:
            rid, n = f"repo-{slug[:40]}-{n}", n + 1
        used_ids.add(rid)
        scopes = [f"Branch: {scrub_secret(branch, 40)}", f"{dirty} dirty" if dirty else "Clean"] + ([f"Goals: {', '.join(linked[:3])}"] if linked else [])
        items.append({"id": rid, "kind": "repo", "name": scrub_secret(rp.name, 80), "account": scrub_secret(email, 120), "target": _safe_git_remote(rem) or short_p, "scopes": scopes, "status": "connected", "detail": short_p})
    return items


def _browser_site_item(
    raw: dict[str, Any],
    site_states: dict[str, Any],
    cdp_ready: bool | None,
    *,
    default_cdp: str = "",
) -> tuple[str, dict[str, Any]] | None:
    target = safe_target_url(str(raw.get("url") or ""))
    if not target:
        return None
    host = (urllib.parse.urlsplit(target).hostname or "").lower()
    sid = re.sub(r"[^a-z0-9._-]+", "-", str(raw.get("id") or host).lower()).strip("-")[:40] or "site"
    mode = "on_demand" if str(raw.get("mode") or "").lower() == "on_demand" else "persistent"
    probe = site_states.get(sid) if isinstance(site_states.get(sid), dict) else {}
    p_st = str(probe.get("status") or "").lower()
    site_cdp = _safe_loopback_cdp_url(str(raw.get("cdp_url") or "")) if raw.get("cdp_url") else ""
    uses_custom_cdp = bool(site_cdp and default_cdp and site_cdp != default_cdp)
    if cdp_ready is False and not uses_custom_cdp:
        st, det = "red", "Chrome/CDP offline"
    elif p_st in ("connected", "needs_auth", "on_demand", "red"):
        ts = str(probe.get("checked_at") or "")
        st, det = p_st, scrub_secret(probe.get("detail") or "", 120) + (f" ({ts[11:16]} UTC)" if len(ts) >= 16 else "")
    elif mode == "on_demand":
        st, det = "on_demand", "Short-lived session — sign in via VM Chrome when needed"
    else:
        st, det = "needs_auth", "Not checked yet — click Check"
    acc = scrub_secret((probe.get("account") if st == "connected" else "") or raw.get("account") or "", 120)
    prof = scrub_secret(raw.get("profile") or "", 40) or "VM Chrome"
    return host, {"id": f"browser-{sid}"[:48], "site_id": sid, "mode": mode, "kind": "browser", "name": scrub_secret(raw.get("name") or host, 80), "account": acc, "target": target, "scopes": [prof, "On demand" if mode == "on_demand" else "Persistent"], "status": st, "detail": det}


def _discover_browser_items(inv_cfg: dict[str, Any], store: Any | None = None, cdp_ready: bool | None = None) -> list[dict[str, Any]]:
    st_doc = store.get_doc("system/browser_status") if store is not None else None
    site_states = st_doc.get("sites") if isinstance(st_doc, dict) and isinstance(st_doc.get("sites"), dict) else {}
    default_cdp = _safe_loopback_cdp_url(str(inv_cfg.get("cdp_url") or ""))
    items, seen_hosts = [], set()
    for raw in (inv_cfg.get("browser_sites") if isinstance(inv_cfg.get("browser_sites"), list) else [])[:16]:
        if isinstance(raw, dict) and (built := _browser_site_item(raw, site_states, cdp_ready, default_cdp=default_cdp)):
            seen_hosts.add(built[0])
            items.append(built[1])
    _, clean_doms = read_allowlist(inv_cfg)
    br_accs = inv_cfg.get("browser_accounts") if isinstance(inv_cfg.get("browser_accounts"), dict) else {}
    for dom in clean_doms[:16]:
        clean_dom = dom.lstrip("*.").strip().lower()
        if not clean_dom or clean_dom in seen_hosts:
            continue
        seen_hosts.add(clean_dom)
        slug = re.sub(r"[^a-z0-9._-]+", "-", clean_dom).strip("-") or "site"
        items.append({"id": f"browser-{slug}"[:48], "kind": "browser", "name": scrub_secret(clean_dom, 80), "account": scrub_secret(br_accs.get(dom) or br_accs.get(clean_dom) or "", 120), "target": safe_target_url(f"https://{clean_dom}") or clean_dom, "scopes": ["VM Chrome", "Allowlist"], "status": "red" if cdp_ready is False else "connected", "detail": "Chrome/CDP offline" if cdp_ready is False else "Browser fallback (only without MCP/API/CLI)"})
    return items


def _build_suggestions(items: list[dict[str, Any]], cfg: dict[str, Any], inv_cfg: dict[str, Any]) -> list[dict[str, Any]]:
    if inv_cfg.get("suggestions_enabled") is False:
        return []
    mcp_slugs = {str(it.get("id") or "").removeprefix("mcp-") for it in items if it.get("kind") == "mcp"}
    all_clis = {str(it.get("id") or "") for it in items if it.get("kind") == "cli"}
    ok_clis = {str(it.get("id") or "") for it in items if it.get("kind") == "cli" and it.get("status") == "connected"}
    sec_dir = pathlib.Path(str(cfg.get("secret_dir") or os.environ.get("OCTO_CONFIG_DIR", "~/.config/octo") + "/secrets")).expanduser()
    has_google = bool((sec_dir / "google_client_secret.json").is_file() or (mcp_slugs & {"gmail", "drive", "calendar"}) or ({"cli-gcloud", "cli-colab"} & ok_clis))
    has_gh_repo = any("github.com" in str(it.get("target") or "").lower() for it in items if it.get("kind") == "repo")
    has_browser = any(it.get("kind") == "browser" for it in items)
    has_browser_mcp = any(it.get("kind") == "mcp" and (any(k in str(it.get("id") or "").lower() for k in ("chrome", "browser")) or "chrome-devtools-mcp" in str(it.get("target") or "").lower()) for it in items)
    out: list[dict[str, Any]] = []
    if has_google:
        for slug, name, url in _GOOGLE_MCP_SUGGESTIONS:
            if slug not in mcp_slugs:
                out.append({"id": f"suggest-mcp-{slug}", "kind": "suggestion", "name": name, "account": "", "target": url, "scopes": ["Official MCP", "Recommended"], "status": "suggestion", "detail": "Official Google MCP available (MCP-First)"})
        if "cli-colab" not in all_clis:
            out.append({"id": "suggest-cli-colab", "kind": "suggestion", "name": "Google Colab (colab CLI)", "account": "", "target": "colab", "scopes": ["Official CLI", "Recommended"], "status": "suggestion", "detail": "Official Colab CLI instead of browser automation"})
        if "cli-gcloud" not in all_clis:
            out.append({"id": "suggest-cli-gcloud", "kind": "suggestion", "name": "Google Cloud (gcloud CLI)", "account": "", "target": "gcloud", "scopes": ["Official CLI", "Recommended"], "status": "suggestion", "detail": "Official GCP CLI for projects & logs"})
    if has_gh_repo and "cli-gh" not in all_clis:
        out.append({"id": "suggest-cli-gh", "kind": "suggestion", "name": "GitHub (gh CLI)", "account": "", "target": "https://github.com", "scopes": ["Official CLI", "Recommended"], "status": "suggestion", "detail": "Local GitHub repos detected — gh CLI for PRs & issues"})
    if (has_browser or "cli-agy" in ok_clis) and not has_browser_mcp:
        out.append({"id": "suggest-mcp-browser", "kind": "suggestion", "name": "Chrome DevTools MCP (Standard)", "account": "", "target": "chrome-devtools-mcp", "scopes": ["Standard MCP", "Fallback"], "status": "suggestion", "detail": "Google's standard Browser MCP (--autoConnect) — only for web apps without MCP/API/CLI; controlled per goal"})
    return out[:8]


def collect_live_inventory(
    cfg: dict[str, Any] | None = None, *, store: Any | None = None,
    cmd_runner: Callable[[list[str]], tuple[int, str]] | None = None,
    cdp_probe: Callable[[str, bool], bool | None] | None = None,
    userinfo_fn: Callable[[str], str] | None = None,
    mcp_http_fn: Any = None,
) -> dict[str, Any]:
    """Discover real VM connections (MCP, CLIs, repos, browser sites, deterministic suggestions) without secrets."""
    cfg, inv_cfg, run_cmd = dict(cfg or {}), dict((cfg or {}).get("inventory") or {}), _make_cmd_runner(cmd_runner)
    items = _discover_mcp_items(inv_cfg, cfg=cfg, cdp_probe=cdp_probe, mcp_http_fn=mcp_http_fn)
    cdp_item = next((x for x in items if x.get("kind") == "mcp" and x.get("status") != "disabled" and "chrome-devtools-mcp" in str(x.get("target") or "")), None)
    cfg_cdp = _safe_loopback_cdp_url(str(inv_cfg.get("cdp_url") or ""))
    cdp_ready: bool | None = (cdp_item.get("status") == "connected") if cdp_item else ((cdp_probe or _default_cdp_probe)(cfg_cdp, False) if cfg_cdp else None)
    for cli_item in (_discover_gcloud_item(run_cmd), _discover_gh_item(run_cmd), _discover_agy_item(cfg, inv_cfg, run_cmd), _discover_colab_item(cfg, inv_cfg, run_cmd, userinfo_fn=userinfo_fn)):
        if cli_item:
            items.append(cli_item)
    items.extend(_discover_repo_items(inv_cfg, store, run_cmd))
    items.extend(_discover_browser_items(inv_cfg, store=store, cdp_ready=cdp_ready))
    items.extend(_build_suggestions(items, cfg, inv_cfg))
    return {"updated_at": _now_iso(), "items": items[:MAX_INVENTORY_ITEMS]}


def publish_inventory(store: Any, cfg: dict[str, Any] | None = None, *, cmd_runner: Callable[[list[str]], tuple[int, str]] | None = None) -> dict[str, Any]:
    inv = collect_live_inventory(cfg, store=store, cmd_runner=cmd_runner)
    store.set_doc("system/inventory", inv)
    return inv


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
            reqs.append({"category": "Stop", "item": f"Pause/E-STOP active ({blocked_sc}) — resume first"})
        else:
            avail.append("Pause/E-STOP inactive")
    except Exception:
        reqs.append({"category": "Stop", "item": "Pause/E-STOP status unreadable (fail-closed) — check SQLite"})


def _check_goal_cmd_and_heal(eff_cmd: list[str], rm: str, heal_enabled: bool, wcfg: dict[str, Any], avail: list[str], reqs: list[dict[str, str]]) -> None:
    head = eff_cmd[0] if eff_cmd else "/usr/bin/python3"
    allowed_prefs = list(wcfg.get("allowed_cmd_prefixes") or [str(CORE_DIR)])
    if is_cmd_allowed([head], allowed_prefs):
        avail.append(f"Execution allowed ({head})")
    else:
        reqs.append({"category": "Config", "item": f"Allow binary '{scrub_secret(head, 80)}' in worker.allowed_cmd_prefixes (config.json)"})
    if not eff_cmd:
        reqs.append({"category": "Script", "item": f"Create new goal script (~/octo-workspace/goals/<slug>/run.py) & schedule ({rm})"})
    elif len(eff_cmd) >= 2 and (eff_cmd[1].startswith(("/", "~", "./")) or eff_cmd[1].endswith((".py", ".sh"))):
        sp = eff_cmd[1]
        if sp.startswith("~"):
            reqs.append({"category": "Script", "item": f"Register script path '{scrub_secret(sp, 100)}' as absolute path without '~'"})
        elif pathlib.Path(sp).is_file():
            avail.append(f"Goal script exists ({scrub_secret(sp, 100)})")
        else:
            reqs.append({"category": "Script", "item": f"Create goal script '{scrub_secret(sp, 100)}' on the VM & verify 1× live"})
    if not heal_enabled:
        return
    if rm != "safe_auto":
        reqs.append({"category": "Policy", "item": "Self-heal requires retry_mode=safe_auto (blocked for no_auto_retry)"})
    elif (wcfg.get("self_heal") or {}).get("enabled") is not True:
        reqs.append({"category": "Config", "item": "Enable worker.self_heal.enabled in ~/.config/octo/config.json"})
    else:
        avail.append("Self-heal enabled globally (max 2 attempts)")


def _check_mcp_need(srv: str, cfg: dict[str, Any], inv_cfg: dict[str, Any], avail: list[str], reqs: list[dict[str, str]]) -> None:
    slug = re.sub(r"[^a-z0-9_-]+", "-", srv.strip().lower()).strip("-")
    if not slug:
        reqs.append({"category": "Access", "item": "Invalid MCP server name — please check"})
        return
    reg = parse_mcp_servers(cfg)
    if slug in reg:
        spec = reg[slug]
        if spec.disabled:
            reqs.append({"category": "Access", "item": f"MCP server '{slug}' is disabled — enable in config.json"})
            return
        st = McpAuthSource(spec).status_meta()
        if st["ready"]:
            avail.append(f"MCP server '{slug}' ready ({safe_target_url(spec.url)})")
        else:
            reqs.append({"category": "Access", "item": f"MCP server '{slug}' needs login/token ({scrub_secret(st['detail'], 80)}) — via octo_setup.py mcp-login --name {slug}"})
        return
    cli_items = {str(it.get("id") or ""): it for it in _discover_mcp_items(inv_cfg)}
    hit = cli_items.get(f"mcp-{slug}")
    if hit and hit.get("status") == "connected":
        avail.append(f"MCP server 'mcp:{slug}' configured via agent CLI ({hit.get('target')})")
    else:
        reqs.append({"category": "Access", "item": f"Set up MCP server 'mcp:{slug}' — via octo_setup.py mcp-add --name {slug} --url https://..."})


def _check_single_need(raw_n: str, nk: str, *, cfg: dict[str, Any], inv_cfg: dict[str, Any], al_doms: list[str], avail: list[str], reqs: list[dict[str, str]]) -> None:
    if nk in ("gmail", "drive", "calendar"):
        _check_mcp_need(nk, cfg, inv_cfg, avail, reqs)
    elif nk.startswith("mcp:") and raw_n[4:].strip():
        _check_mcp_need(raw_n[4:].strip(), cfg, inv_cfg, avail, reqs)
    elif nk.startswith("env:") and _ENV_NAME_RE.fullmatch(raw_n[4:].strip()):
        var = raw_n[4:].strip()
        (avail if os.environ.get(var) else reqs).append(f"Env '{var}' set" if os.environ.get(var) else {"category": "Access", "item": f"Set API key/env '{var}' on the VM"})
    elif nk.startswith("cli:") and _CLI_NAME_RE.fullmatch(raw_n[4:].strip()):
        bn = raw_n[4:].strip()
        (avail if shutil.which(bn) else reqs).append(f"CLI '{bn}' available" if shutil.which(bn) else {"category": "Access", "item": f"Install/sign in CLI '{bn}'"})
    elif nk.startswith("path:") and raw_n[5:].strip():
        pv = raw_n[5:].strip()
        (avail if pathlib.Path(pv).expanduser().exists() else reqs).append(f"Path exists ({scrub_secret(pv, 100)})" if pathlib.Path(pv).expanduser().exists() else {"category": "Access", "item": f"Provide/clone path/repo '{scrub_secret(pv, 100)}' on the VM"})
    elif nk.startswith("browser:") and raw_n[8:].strip():
        dom = raw_n[8:].strip().lower()
        ok_dom = any(dom == d or (d.startswith("*.") and (dom == d[2:] or dom.endswith(d[1:]))) for d in al_doms)
        (avail if ok_dom else reqs).append(f"Browser domain allowed ({dom})" if ok_dom else {"category": "Access", "item": f"Allow domain '{scrub_secret(dom, 80)}' in VM Chrome allowlist"})
    elif nk.startswith("external:"):
        reqs.append({"category": "Policy", "item": f"External action '{scrub_secret(raw_n[9:].strip() or 'external', 60)}' always remains a 1-click card (never auto-executed)"})
    else:
        reqs.append({"category": "Access", "item": f"Check & approve access for '{scrub_secret(raw_n, 60)}'"})


def _all_browser_domains(inv_cfg: dict[str, Any]) -> list[str]:
    doms = [d.lower() for d in read_allowlist(inv_cfg)[1]]
    for raw_s in inv_cfg.get("browser_sites") or []:
        if isinstance(raw_s, dict) and (h := (urllib.parse.urlsplit(str(raw_s.get("url") or "")).hostname or "").lower()):
            doms.append(h)
    return doms


def cmd_check_goal(
    cfg: dict[str, Any] | None, store: Any | None = None, *, goal_id: str = "", scope: str = "all",
    cmd: list[str] | None = None, retry_mode: str = "no_auto_retry", heal_enabled: bool = False, needs: list[str] | None = None,
) -> tuple[int, dict[str, Any]]:
    """Live preflight for a new or existing goal: reports what exists vs. exact A/B/C approvals needed."""
    cfg = dict(cfg or {})
    wcfg, inv_cfg = dict(cfg.get("worker") or {}), dict(cfg.get("inventory") or {})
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
            reqs.append({"category": "Status", "item": f"Goal '{goal_id}' is paused — resume to run"})
    sc = str(scope or "all").strip().lower() or "all"
    rm = "safe_auto" if str(retry_mode or "") == "safe_auto" else "no_auto_retry"
    if sc in ("mail", "gmail", "drive", "calendar"):
        need_list.insert(0, sc)
    _check_goal_stopps(store, sc, need_list, avail, reqs)
    _check_goal_cmd_and_heal([str(x).strip() for x in (cmd or []) if str(x).strip()], rm, heal_enabled, wcfg, avail, reqs)
    al_doms = _all_browser_domains(inv_cfg)
    seen_needs: set[str] = set()
    for raw_n in need_list:
        nk = "gmail" if raw_n.lower() == "mail" else raw_n.lower()
        if nk not in seen_needs:
            seen_needs.add(nk)
            _check_single_need(raw_n, nk, cfg=cfg, inv_cfg=inv_cfg, al_doms=al_doms, avail=avail, reqs=reqs)
    labeled = [{"label": chr(65 + i) if i < 26 else f"A{i - 25}", **r} for i, r in enumerate(reqs)]
    return 0, {"ok": True, "ready": not labeled, "scope": sc, "retry_mode": rm, "available": avail, "required_approvals": labeled}
