#!/usr/bin/env python3
"""board/mcp_connect.py: Layer-4 1-click MCP Connect & OAuth Callback bridge for Octo Slim Board.

Strictly adheres to ARCHITECTURE.md Principles 6 & 7:
- Layer L4: zero imports from core L1-L3 modules (`octo_mcp`, `octo_setup`, `octo_actions`, ...).
- Delegates all MCP config/secret mutations to `core/octo_setup.py` via fixed argv + stdin for secrets.
- Zero secrets stored in `octo.db`, zero secrets in argv or HTTP responses, same-origin redirects only.
"""
from __future__ import annotations

import json
import os
import pathlib
import re
import subprocess
import sys
import threading
import urllib.parse
from typing import Any, Callable

HERE = pathlib.Path(__file__).resolve().parent
SETUP_SCRIPT = HERE.parent / "core" / "octo_setup.py"
SAFE_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
SAFE_TOOL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,119}$")
VALID_PERM_ACTIONS = frozenset({"remove_auto", "block", "unblock"})
VALID_ACCESS_MODES = frozenset({"read", "write"})
SAFE_ERR_RE = re.compile(r"[^A-Za-z0-9._:-]+")
OAUTH_SECRET_JSON_RE = re.compile(r"""['"]client_secret['"]\s*:\s*['"][^\s'"]+|\bGOCSPX-[0-9A-Za-z_-]{16,}""")
FENCE_WRAP_RE = re.compile(r"```(?:json)?\s*\Z", re.IGNORECASE)
FENCE_END_RE = re.compile(r"\A\s*```")
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
RunnerFn = Callable[[list[str], str], tuple[int, dict[str, Any]]]

MCP_PRESETS: tuple[dict[str, Any], ...] = (
    {
        "id": "gmail", "name": "Gmail (Google MCP)", "url": "https://gmailmcp.googleapis.com/mcp/v1",
        "auth_type": "oauth", "scopes": ["https://www.googleapis.com/auth/gmail.modify"],
        "safe_auto_tools": [
            "search_threads", "get_thread", "get_message", "list_labels",
            "list_drafts", "get_draft", "list_filters",
        ],
        "needs_google_client": True,
    },
    {
        "id": "drive", "name": "Google Drive (MCP)", "url": "https://drivemcp.googleapis.com/mcp/v1",
        "auth_type": "oauth", "scopes": ["https://www.googleapis.com/auth/drive.readonly"],
        "safe_auto_tools": [], "needs_google_client": True,
    },
    {
        "id": "calendar", "name": "Google Calendar (MCP)", "url": "https://calendarmcp.googleapis.com/mcp/v1",
        "auth_type": "oauth", "scopes": ["https://www.googleapis.com/auth/calendar.readonly"],
        "safe_auto_tools": [], "needs_google_client": True,
    },
)


def _safe_err_code(raw: Any) -> str:
    cleaned = SAFE_ERR_RE.sub("_", str(raw or "unknown_error").strip())[:64].strip("_")
    return cleaned or "unknown_error"


def build_oauth_redirect_uri(scheme: str, host: str) -> tuple[str, str]:
    """Build & strictly validate the Board's own OAuth callback URI (HTTPS or loopback only)."""
    proto = str(scheme or "http").split(",")[0].strip().lower()
    clean_host = str(host or "").strip()
    if not clean_host or any(c in clean_host for c in ("/", "\\", "@", " ", "\r", "\n", "?", "#")):
        return "", "invalid_board_host"
    uri = f"{proto}://{clean_host}/api/mcp/oauth/callback"
    try:
        parsed = urllib.parse.urlsplit(uri)
        _ = parsed.port
    except ValueError:
        return "", "invalid_board_host"
    hostname = (parsed.hostname or "").lower()
    if not hostname or parsed.username or parsed.password:
        return "", "invalid_board_host"
    if proto == "https" or (proto == "http" and hostname in LOOPBACK_HOSTS):
        return uri, ""
    return "", "oauth_requires_localhost_or_https"


def extract_slug_from_state(state: str) -> str:
    s = str(state or "").strip()
    if "." not in s:
        return ""
    slug, nonce = s.split(".", 1)
    return slug if (SAFE_SLUG_RE.fullmatch(slug) and len(nonce) >= 8) else ""


def default_setup_runner(config_path: str | None = None) -> RunnerFn:
    """Create a hardened subprocess runner for `core/octo_setup.py` (fixed path, stdin secrets)."""

    def _run(args: list[str], stdin_text: str = "") -> tuple[int, dict[str, Any]]:
        env = dict(os.environ)
        if config_path:
            env["OCTO_CONFIG"] = str(config_path)
        try:
            wait_s = 135 if (args and args[0] == "update") else 25
            proc = subprocess.run(
                [sys.executable, str(SETUP_SCRIPT), *args],
                input=stdin_text, text=True, capture_output=True, timeout=wait_s, env=env, check=False,
            )
        except subprocess.TimeoutExpired:
            return 1, {"ok": False, "error": "mcp_setup_timeout"}
        except OSError as exc:
            return 1, {"ok": False, "error": f"mcp_setup_exec_failed:{_safe_err_code(exc)}"}
        raw = (proc.stdout or "").strip()
        try:
            parsed = json.loads(raw) if raw else {}
            if not isinstance(parsed, dict):
                parsed = {"ok": False, "error": "invalid_setup_output"}
        except Exception:
            parsed = {"ok": False, "error": _safe_err_code(raw or proc.stderr or f"exit_{proc.returncode}")}
        return int(proc.returncode), parsed

    return _run


def _redirect(fragment: str) -> tuple[int, dict[str, str], bytes]:
    return 302, {"Location": f"/#{fragment}"}, b""


def _find_oauth_json_span(text: str) -> tuple[int, int, dict[str, Any], dict[str, Any]] | None:
    """Locate the first embedded Google OAuth client JSON object in free-form chat text."""
    dec = json.JSONDecoder()
    idx = 0
    while (pos := text.find("{", idx)) != -1:
        try:
            obj, end = dec.raw_decode(text, pos)
        except json.JSONDecodeError:
            idx = pos + 1
            continue
        if isinstance(obj, dict):
            node = obj.get("installed") if isinstance(obj.get("installed"), dict) else (obj.get("web") if isinstance(obj.get("web"), dict) else obj)
            if isinstance(node, dict) and str(node.get("client_id") or "").strip() and str(node.get("client_secret") or "").strip():
                return pos, end, obj, node
        idx = pos + 1
    return None


def _expand_fenced_span(text: str, start: int, end: int) -> tuple[int, int]:
    """Also consume optional surrounding ```json ... ``` fences when redacting pasted JSON."""
    if (m_pre := FENCE_WRAP_RE.search(text[:start])) and (m_post := FENCE_END_RE.match(text[end:])):
        return m_pre.start(), end + m_post.end()
    return start, end


class McpConnectBridge:
    """Handles authenticated Board API calls for 1-click MCP setup, OAuth callback & live test."""

    def __init__(self, *, config_path: str | None = None, runner: RunnerFn | None = None):
        cfg = pathlib.Path(config_path or os.environ.get("OCTO_CONFIG", "~/.config/octo/config.json")).expanduser()
        self.config_dir = cfg.parent
        self.runner: RunnerFn = runner or default_setup_runner(str(cfg))
        self._mut_lock = threading.Lock()

    def _refresh_inventory(self) -> None:
        try:
            self.runner(["inventory", "--publish", "--offline"], "")
        except Exception:
            pass

    def list_servers(self) -> tuple[int, dict[str, Any]]:
        rc, out = self.runner(["mcp-list"], "")
        if rc != 0:
            return 500, {"error": str(out.get("error") or "mcp_list_failed")}
        return 200, {**out, "presets": list(MCP_PRESETS)}

    def save_oauth_client(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        raw = body.get("json")
        if isinstance(raw, dict):
            raw_text = json.dumps(raw, ensure_ascii=False)
        elif isinstance(raw, str):
            raw_text = raw
        else:
            return 400, {"error": "missing_client_json"}
        if not raw_text.strip() or len(raw_text.encode("utf-8")) > 32768:
            return 400, {"error": "invalid_client_json_size"}
        slot = str(body.get("slot") or "google").strip().lower()
        if not SAFE_SLUG_RE.fullmatch(slot):
            return 400, {"error": "invalid_client_slot"}
        rc, out = self.runner(["mcp-client-save", "--slot", slot, "--stdin"], raw_text)
        return (200 if rc == 0 else 400), out

    def intercept_chat_secrets(self, question: str) -> tuple[int, dict[str, Any]]:
        """Intercept pasted Google OAuth client JSON before it ever touches octo.db or the LLM."""
        text = str(question or "")
        found = _find_oauth_json_span(text)
        if found is None:
            if OAUTH_SECRET_JSON_RE.search(text):
                return 400, {"error": "oauth_json_malformed_not_stored"}
            return 200, {"question": text, "oauth_client_saved": False}
        start, end, obj, node = found
        f_start, f_end = _expand_fenced_span(text, start, end)
        rest_before, rest_after = text[:f_start].strip(), text[f_end:].strip()
        if OAUTH_SECRET_JSON_RE.search(rest_before) or OAUTH_SECRET_JSON_RE.search(rest_after):
            return 400, {"error": "multiple_oauth_secrets_not_stored"}
        s_code, out = self.save_oauth_client({"slot": "google", "json": obj})
        if s_code != 200:
            return 400, {"error": f"oauth_client_save_failed:{_safe_err_code(out.get('error'))}"}
        raw_proj = str(node.get("project_id") or "").strip()
        proj = _safe_err_code(raw_proj) if raw_proj else ""
        hint = str(out.get("client_id_hint") or "").strip()
        meta = ", ".join(p for p in (f"Projekt: {proj}" if proj else "", f"Client: {hint}" if hint else "") if p)
        badge = f"🔒 Google Agent-OAuth-JSON sicher lokal (0600) gespeichert{f' ({meta})' if meta else ''}."
        parts = [p for p in (rest_before, badge, rest_after) if p]
        if not rest_before and not rest_after:
            parts.append("Bitte richte jetzt meine gewünschten Google MCP-Verbindungen ein (z. B. Gmail, Drive, Calendar) und gib mir den 1-Klick-Login-Button.")
        return 200, {"question": "\n\n".join(parts), "oauth_client_saved": True, "client_id_hint": hint}

    def set_bearer_token(self, slug: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        clean = str(slug or "").strip().lower()
        tok = str(body.get("token") or "").strip()
        if not SAFE_SLUG_RE.fullmatch(clean):
            return 400, {"error": "invalid_mcp_server_name"}
        if not tok:
            return 400, {"error": "bearer_token_required"}
        rc, out = self.runner(["mcp-login", "--name", clean, "--token-stdin"], tok)
        if rc != 0:
            return 400, out
        rc_test, out_test = self.runner(["mcp-test", "--name", clean], "")
        self._refresh_inventory()
        return 200, {"ok": True, "server": clean, "test_ok": rc_test == 0, "test": out_test}

    def start_oauth(self, slug: str, *, scheme: str, host: str) -> tuple[int, dict[str, Any]]:
        clean = str(slug or "").strip().lower()
        if not SAFE_SLUG_RE.fullmatch(clean):
            return 400, {"error": "invalid_mcp_server_name"}
        redirect_uri, rerr = build_oauth_redirect_uri(scheme, host)
        if rerr:
            return 400, {"error": rerr}
        rc, out = self.runner(["mcp-login", "--name", clean, "--redirect-uri", redirect_uri], "")
        if rc != 0 or not out.get("auth_url"):
            return 400, {"error": str(out.get("error") or "oauth_start_failed")}
        return 200, {"ok": True, "server": clean, "auth_url": str(out["auth_url"]), "redirect_uri": redirect_uri}

    def finish_oauth_callback(self, query: dict[str, list[str]]) -> tuple[int, dict[str, str], bytes]:
        state = str((query.get("state") or [""])[0]).strip()
        slug = extract_slug_from_state(state)
        if err := str((query.get("error") or [""])[0]).strip():
            return _redirect(f"mcp=err:{slug or 'oauth'}:{_safe_err_code(err)}")
        code = str((query.get("code") or [""])[0]).strip()
        if not slug or not code:
            return _redirect("mcp=err:oauth:invalid_oauth_callback")
        payload = json.dumps({"code": code, "state": state}, ensure_ascii=False)
        rc, out = self.runner(["mcp-login", "--name", slug, "--code-stdin"], payload)
        if rc != 0:
            return _redirect(f"mcp=err:{slug}:{_safe_err_code(out.get('error'))}")
        rc_t, out_t = self.runner(["mcp-test", "--name", slug], "")
        self._refresh_inventory()
        if rc_t == 0:
            return _redirect(f"mcp=ok:{slug}:{int(out_t.get('tool_count') or 0)}")
        return _redirect(f"mcp=warn:{slug}:{_safe_err_code(out_t.get('error'))}")

    def test_server(self, slug: str) -> tuple[int, dict[str, Any]]:
        clean = str(slug or "").strip().lower()
        if not SAFE_SLUG_RE.fullmatch(clean):
            return 400, {"error": "invalid_mcp_server_name"}
        rc, out = self.runner(["mcp-test", "--name", clean], "")
        self._refresh_inventory()
        return (200 if rc == 0 else 502), out

    def update_permissions(self, slug: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        clean = str(slug or "").strip().lower()
        act = str(body.get("action") or "").strip().lower()
        tool = str(body.get("tool") or "").strip()
        if not SAFE_SLUG_RE.fullmatch(clean):
            return 400, {"error": "invalid_mcp_server_name"}
        if act not in VALID_PERM_ACTIONS:
            return 400, {"error": f"invalid_mcp_perm_action:{_safe_err_code(act)}"}
        if not SAFE_TOOL_RE.fullmatch(tool):
            return 400, {"error": "invalid_mcp_tool_name"}
        with self._mut_lock:
            rc, out = self.runner(["mcp-perms", "--name", clean, "--action", act, "--tool", tool], "")
            if rc == 0:
                self._refresh_inventory()
                return 200, out
            return 400, out

    def set_access_mode(
        self, slug: str, body: dict[str, Any], *, scheme: str = "", host: str = "",
    ) -> tuple[int, dict[str, Any]]:
        clean = str(slug or "").strip().lower()
        mode = str(body.get("mode") or "").strip().lower()
        if not SAFE_SLUG_RE.fullmatch(clean):
            return 400, {"error": "invalid_mcp_server_name"}
        if mode not in VALID_ACCESS_MODES:
            return 400, {"error": f"invalid_mcp_access_mode:{_safe_err_code(mode)}"}
        with self._mut_lock:
            rc, out = self.runner(["mcp-access", "--name", clean, "--mode", mode], "")
            if rc != 0:
                return 400, out
            self._refresh_inventory()
            res = dict(out)
            if not res.get("ready") and scheme and host:
                o_code, o_res = self.start_oauth(clean, scheme=scheme, host=host)
                if o_code == 200 and o_res.get("auth_url"):
                    res["auth_url"] = str(o_res["auth_url"])
            return 200, res

    def check_update(self) -> tuple[int, dict[str, Any]]:
        rc, out = self.runner(["update"], "")
        if rc == 0:
            return 200, out
        err = str(out.get("error") or "update_check_failed")
        code = 502 if "fetch" in err or "timeout" in err else 400
        return code, out

    def apply_update(self) -> tuple[int, dict[str, Any]]:
        with self._mut_lock:
            rc, out = self.runner(["update", "--apply"], "")
            if rc == 0:
                return 200, out
            err = str(out.get("error") or "update_apply_failed")
            if err in ("working_tree_dirty", "branch_diverged_ff_only_required", "blocked_by_not_aus"):
                code = 409
            elif err == "stopps_unreadable_fail_closed":
                code = 503
            elif "fetch" in err or "timeout" in err:
                code = 502
            else:
                code = 500
            return code, out
