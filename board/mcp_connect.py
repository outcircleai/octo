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
import secrets
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
from typing import Any, Callable

HERE = pathlib.Path(__file__).resolve().parent
SETUP_SCRIPT = HERE.parent / "core" / "octo_setup.py"
PROBE_SCRIPT = HERE.parent / "apps" / "browser" / "probe.py"
SAFE_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
SAFE_SITE_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,39}$")
SAFE_TOOL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,119}$")
VALID_PERM_ACTIONS = frozenset({"remove_auto", "block", "unblock"})
VALID_ACCESS_MODES = frozenset({"read", "write"})
SAFE_ERR_RE = re.compile(r"[^A-Za-z0-9._:-]+")
OAUTH_SECRET_JSON_RE = re.compile(r"""['"]client_secret['"]\s*:\s*['"][^\s'"]+|\bGOCSPX-[0-9A-Za-z_-]{16,}""")
FENCE_WRAP_RE = re.compile(r"```(?:json)?\s*\Z", re.IGNORECASE)
FENCE_END_RE = re.compile(r"\A\s*```")
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
CLI_LOGIN_TTL_S = 300.0
CLI_URL_RE = re.compile(r"https://[^\s\"'<>()]+")
CLI_DEVICE_CODE_RE = re.compile(r"\b([A-Z0-9]{4}-[A-Z0-9]{4})\b")
CLI_LOGIN_SPECS: dict[str, dict[str, Any]] = {
    "colab": {"argv": ["colab", "usage"], "mode": "code", "hosts": frozenset({"accounts.google.com"})},
    "gcloud": {"argv": ["gcloud", "auth", "login", "--no-launch-browser", "--force"], "mode": "code", "hosts": frozenset({"accounts.google.com"})},
    "gh": {"argv": ["gh", "auth", "login", "--hostname", "github.com", "--git-protocol", "https", "--web"], "mode": "device", "hosts": frozenset({"github.com"})},
}
CLI_KEYRING_ERR_HINTS = ("os keyring", "prompt dismissed", "nokeyringerror", "no recommended backend")
_FILE_KEYRING_SRC = """import fcntl, json, os, pathlib
from keyring.backend import KeyringBackend
from keyring.errors import PasswordDeleteError
class FileKeyring(KeyringBackend):
    priority = 1
    def _p(self): return pathlib.Path(__file__).resolve().parent / "cli_keyring.json"
    def _k(self, s, u): return json.dumps([str(s), str(u)], ensure_ascii=False)
    def _load(self):
        p = self._p()
        try:
            d = json.loads(p.read_text(encoding="utf-8")) if p.is_file() else {}
            return d if isinstance(d, dict) else {}
        except Exception: return {}
    def _mutate(self, fn):
        p, tmp = self._p(), self._p().with_suffix(".tmp")
        with os.fdopen(os.open(str(p.with_suffix(".lock")), os.O_RDWR | os.O_CREAT, 0o600), "r+") as lf:
            fcntl.flock(lf, fcntl.LOCK_EX)
            d = self._load()
            fn(d)
            with os.fdopen(os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
                json.dump(d, f, ensure_ascii=False)
            os.chmod(str(tmp), 0o600)
            os.replace(tmp, p)
    def get_password(self, service, username): return self._load().get(self._k(service, username))
    def set_password(self, service, username, password): self._mutate(lambda d: d.__setitem__(self._k(service, username), str(password)))
    def delete_password(self, service, username):
        def _del(d):
            if self._k(service, username) not in d: raise PasswordDeleteError("not found")
            del d[self._k(service, username)]
        self._mutate(_del)
"""
RunnerFn = Callable[[list[str], str], tuple[int, dict[str, Any]]]
CliSpawnerFn = Callable[[list[str], dict[str, str]], Any]

MCP_PRESETS: tuple[dict[str, Any], ...] = (
    {"id": "gmail", "name": "Gmail (Google MCP)", "url": "https://gmailmcp.googleapis.com/mcp/v1", "auth_type": "oauth",
     "scopes": ["https://www.googleapis.com/auth/gmail.modify"], "needs_google_client": True,
     "safe_auto_tools": ["search_threads", "get_thread", "get_message", "list_labels", "list_drafts", "get_draft", "list_filters"]},
    {"id": "drive", "name": "Google Drive (MCP)", "url": "https://drivemcp.googleapis.com/mcp/v1", "auth_type": "oauth",
     "scopes": ["https://www.googleapis.com/auth/drive.readonly"], "safe_auto_tools": [], "needs_google_client": True},
    {"id": "calendar", "name": "Google Calendar (MCP)", "url": "https://calendarmcp.googleapis.com/mcp/v1", "auth_type": "oauth",
     "scopes": ["https://www.googleapis.com/auth/calendar.readonly"], "safe_auto_tools": [], "needs_google_client": True},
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


def default_setup_runner(config_path: str | None = None, *, script: pathlib.Path = SETUP_SCRIPT) -> RunnerFn:
    """Create a hardened subprocess runner for fixed Octo helper scripts (stdin secrets)."""

    def _run(args: list[str], stdin_text: str = "") -> tuple[int, dict[str, Any]]:
        env = dict(os.environ)
        if config_path:
            env["OCTO_CONFIG"] = str(config_path)
        try:
            wait_s = 135 if (args and args[0] == "update") else 25
            proc = subprocess.run(
                [sys.executable, str(script), *args],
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


def _cli_search_path() -> str:
    extra = (str(pathlib.Path("~/.local/bin").expanduser()), "/snap/bin", "/usr/local/bin", "/opt/homebrew/bin")
    parts = [p for p in str(os.environ.get("PATH") or "").split(os.pathsep) if p]
    return os.pathsep.join(parts + [e for e in extra if e not in parts])


def _has_keyring_error(text: str) -> bool:
    low = (text or "").lower()
    return any(h in low for h in CLI_KEYRING_ERR_HINTS)


def _write_owner_file(path: pathlib.Path, content: str) -> bool:
    if path.is_symlink() or path.parent.is_symlink():
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(str(path.parent), 0o700)
    except OSError:
        pass
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    try:
        with os.fdopen(os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
            f.write(content)
        os.chmod(str(tmp), 0o600)
        os.replace(tmp, path)
        return True
    except OSError:
        tmp.unlink(missing_ok=True)
        return False


def _ensure_headless_keyring(secret_dir: pathlib.Path) -> bool:
    if sys.platform != "linux":
        return False
    cfg_p = pathlib.Path(os.environ.get("XDG_CONFIG_HOME") or "~/.config").expanduser() / "python_keyring" / "keyringrc.cfg"
    if cfg_p.is_symlink():
        return False
    if cfg_p.exists():
        try:
            if "octo_file_keyring.FileKeyring" not in cfg_p.read_text(encoding="utf-8", errors="ignore"):
                return False
        except OSError:
            return False
    sec = secret_dir.expanduser()
    if not _write_owner_file(sec / "octo_file_keyring.py", _FILE_KEYRING_SRC):
        return False
    return _write_owner_file(cfg_p, f"[backend]\nkeyring-path = {sec.resolve()}\ndefault-keyring = octo_file_keyring.FileKeyring\n")


def _extract_cli_auth_url(text: str, allowed_hosts: frozenset[str], *, complete_only: bool = False) -> str:
    raw = text or ""
    for m in CLI_URL_RE.finditer(raw):
        if complete_only and (m.end() >= len(raw) or not raw[m.end()].isspace()):
            continue
        cand = m.group(0).rstrip(".,;:")
        try:
            host = (urllib.parse.urlsplit(cand).hostname or "").lower()
        except ValueError:
            continue
        if host in allowed_hosts:
            return cand
    return ""


def _terminate_cli_proc(proc: Any) -> None:
    if proc is None:
        return
    try:
        if getattr(proc, "stdin", None):
            proc.stdin.close()
    except Exception:
        pass
    try:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=1.5)
            except Exception:
                proc.kill()
                proc.wait(timeout=1.0)
    except Exception:
        pass


def _terminate_cli_session(sess: dict[str, Any]) -> None:
    try:
        if (timer := sess.get("timer")) is not None:
            timer.cancel()
    except Exception:
        pass
    _terminate_cli_proc(sess.get("proc"))


def _read_cli_chunk(stream: Any) -> str:
    fileno_fn = getattr(stream, "fileno", None)
    if callable(fileno_fn):
        try:
            fd = fileno_fn()
            if isinstance(fd, int) and fd >= 0:
                raw = os.read(fd, 4096)
                return raw.decode("utf-8", "replace") if raw else ""
        except OSError:
            return ""
    if callable(getattr(stream, "read_chunk", None)):
        return str(stream.read_chunk() or "")
    return str(stream.readline() or "")


def _start_cli_reader(proc: Any, spec: dict[str, Any]) -> tuple[threading.Thread, list[str], dict[str, str], threading.Event]:
    chunks: list[str] = []
    ready = threading.Event()
    state: dict[str, str] = {"url": "", "code": ""}

    def _reader() -> None:
        sent_enter = False
        try:
            while True:
                chunk = _read_cli_chunk(proc.stdout)
                if not chunk:
                    break
                chunks.append(chunk)
                buf = "".join(chunks)
                if not state["url"]:
                    state["url"] = _extract_cli_auth_url(buf, spec["hosts"], complete_only=True)
                if spec["mode"] == "device" and not state["code"]:
                    if m_dc := CLI_DEVICE_CODE_RE.search(buf):
                        state["code"] = m_dc.group(1)
                if spec["mode"] == "device" and not sent_enter and "press enter" in buf.lower():
                    sent_enter = True
                    try:
                        proc.stdin.write("\n")
                        proc.stdin.flush()
                    except Exception:
                        pass
                if state["url"] and (spec["mode"] != "device" or state["code"]):
                    ready.set()
            if not state["url"] and chunks:
                state["url"] = _extract_cli_auth_url("".join(chunks), spec["hosts"], complete_only=False)
        except Exception:
            pass
        finally:
            ready.set()

    reader = threading.Thread(target=_reader, daemon=True)
    reader.start()
    return reader, chunks, state, ready


def _default_cli_spawner(argv: list[str], env: dict[str, str]) -> Any:
    return subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1, env=env)


class McpConnectBridge:
    """Handles authenticated Board API calls for 1-click MCP & CLI setup, OAuth callback & live test."""

    def __init__(
        self, *, config_path: str | None = None, runner: RunnerFn | None = None,
        browser_runner: RunnerFn | None = None, cli_spawner: CliSpawnerFn | None = None, cli_start_wait_s: float = 8.0,
    ):
        cfg = pathlib.Path(config_path or os.environ.get("OCTO_CONFIG", "~/.config/octo/config.json")).expanduser()
        self.config_path, self.config_dir = str(cfg), cfg.parent
        self.runner: RunnerFn = runner or default_setup_runner(str(cfg))
        self._browser_runner: RunnerFn = browser_runner or default_setup_runner(str(cfg), script=PROBE_SCRIPT)
        self._cli_spawner: CliSpawnerFn = cli_spawner or _default_cli_spawner
        self._cli_start_wait_s = max(0.2, float(cli_start_wait_s))
        self._mut_lock, self._cli_lock, self._cli_sessions = threading.Lock(), threading.Lock(), {}

    def browser_action(self, site_id: str, action: str) -> tuple[int, dict[str, Any]]:
        clean, act = str(site_id or "").strip().lower(), str(action or "").strip().lower()
        if not SAFE_SITE_RE.fullmatch(clean) or act not in ("open", "probe"):
            return 400, {"error": "invalid_browser_action"}
        argv = [act, "--site", clean] + (["--publish"] if act == "probe" else [])
        rc, out = self._browser_runner(argv, "")
        if rc == 0:
            return 200, out
        err = str(out.get("error") or "browser_action_failed")
        return (404 if err == "browser_site_not_found" else 502), out

    def _refresh_inventory(self) -> None:
        try:
            self.runner(["inventory", "--publish", "--offline"], "")
        except Exception:
            pass

    def list_servers(self) -> tuple[int, dict[str, Any]]:
        rc, out = self.runner(["mcp-list"], "")
        return (500, {"error": str(out.get("error") or "mcp_list_failed")}) if rc != 0 else (200, {**out, "presets": list(MCP_PRESETS)})

    def save_oauth_client(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        raw = body.get("json")
        if not isinstance(raw, (dict, str)):
            return 400, {"error": "missing_client_json"}
        raw_text = json.dumps(raw, ensure_ascii=False) if isinstance(raw, dict) else raw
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

    def set_access_mode(self, slug: str, body: dict[str, Any], *, scheme: str = "", host: str = "") -> tuple[int, dict[str, Any]]:
        clean, mode = str(slug or "").strip().lower(), str(body.get("mode") or "").strip().lower()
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
        return (502 if "fetch" in err or "timeout" in err else 400), out

    def apply_update(self) -> tuple[int, dict[str, Any]]:
        with self._mut_lock:
            rc, out = self.runner(["update", "--apply"], "")
            if rc == 0:
                return 200, out
            err = str(out.get("error") or "update_apply_failed")
            if err in ("working_tree_dirty", "branch_diverged_ff_only_required", "blocked_by_not_aus"):
                return 409, out
            if err == "stopps_unreadable_fail_closed":
                return 503, out
            return (502 if "fetch" in err or "timeout" in err else 500), out

    def _cleanup_cli_sessions(self, *, replace_tool: str = "") -> None:
        now = time.monotonic()
        stale: list[dict[str, Any]] = []
        with self._cli_lock:
            for sid, sess in list(self._cli_sessions.items()):
                if sess["expires_at"] <= now or (replace_tool and sess["tool"] == replace_tool):
                    stale.append(sess)
                    self._cli_sessions.pop(sid, None)
        for sess in stale:
            _terminate_cli_session(sess)

    def _spawn_cli_attempt(self, argv: list[str], spec: dict[str, Any], env: dict[str, str]) -> tuple[Any, threading.Thread, list[str], dict[str, str]]:
        proc = self._cli_spawner(argv, env)
        reader, chunks, state, ready = _start_cli_reader(proc, spec)
        ready.wait(timeout=self._cli_start_wait_s)
        return proc, reader, chunks, state

    def start_cli_login(self, tool: str) -> tuple[int, dict[str, Any]]:
        clean = str(tool or "").strip().lower()
        spec = CLI_LOGIN_SPECS.get(clean)
        if not spec:
            return 400, {"error": "unsupported_cli_tool"}
        argv = list(spec["argv"])
        search_path = _cli_search_path()
        if self._cli_spawner is _default_cli_spawner:
            exe = shutil.which(argv[0], path=search_path)
            if not exe:
                return 400, {"error": "cli_not_installed"}
            argv[0] = exe
        self._cleanup_cli_sessions(replace_tool=clean)
        env = {**os.environ, "PATH": search_path, "PYTHONUNBUFFERED": "1", "BROWSER": "/bin/true"}
        try:
            proc, reader, chunks, state = self._spawn_cli_attempt(argv, spec, env)
        except OSError as exc:
            return 500, {"error": f"cli_spawn_failed:{_safe_err_code(exc)}"}
        if clean == "colab" and _has_keyring_error("".join(chunks)) and _ensure_headless_keyring(self.config_dir / "secrets"):
            _terminate_cli_proc(proc)
            reader.join(timeout=1.0)
            try:
                proc, reader, chunks, state = self._spawn_cli_attempt(argv, spec, env)
            except OSError as exc:
                return 500, {"error": f"cli_spawn_failed:{_safe_err_code(exc)}"}
        has_prompt = bool(state["url"] and (spec["mode"] != "device" or state["code"]))
        if has_prompt and (spec["mode"] != "code" or proc.poll() is None):
            sid = secrets.token_urlsafe(16)
            timer = threading.Timer(CLI_LOGIN_TTL_S + 1.0, self._cleanup_cli_sessions)
            timer.daemon = True
            replaced: list[dict[str, Any]] = []
            with self._cli_lock:
                for old_sid, old_s in list(self._cli_sessions.items()):
                    if old_s["tool"] == clean:
                        replaced.append(old_s)
                        self._cli_sessions.pop(old_sid, None)
                self._cli_sessions[sid] = {
                    "tool": clean, "mode": spec["mode"], "proc": proc, "timer": timer,
                    "reader": reader, "lines": chunks, "expires_at": time.monotonic() + CLI_LOGIN_TTL_S,
                }
            timer.start()
            for old_s in replaced:
                _terminate_cli_session(old_s)
            return 200, {"ok": True, "tool": clean, "mode": spec["mode"], "session_id": sid, "auth_url": state["url"], "device_code": state["code"]}
        rc = proc.poll()
        if rc is None:
            _terminate_cli_proc(proc)
            reader.join(timeout=1.0)
            return 502, {"error": "cli_auth_url_not_found"}
        reader.join(timeout=1.0)
        joined = "".join(chunks).lower()
        if rc == 0 and "could not save the oauth token to the os keyring" not in joined:
            self._refresh_inventory()
            return 200, {"ok": True, "tool": clean, "already_connected": True}
        return 400, {"error": "cli_keyring_unavailable" if _has_keyring_error(joined) else "cli_start_failed"}

    def finish_cli_login(self, tool: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        clean = str(tool or "").strip().lower()
        if clean not in CLI_LOGIN_SPECS:
            return 400, {"error": "unsupported_cli_tool"}
        sid = str(body.get("session_id") or "").strip()
        if not sid:
            return 400, {"error": "missing_session_id"}
        self._cleanup_cli_sessions()
        if body.get("cancel") is True:
            with self._cli_lock:
                sess = self._cli_sessions.pop(sid, None) if (self._cli_sessions.get(sid) or {}).get("tool") == clean else None
            if sess is not None:
                _terminate_cli_session(sess)
            return 200, {"ok": True, "cancelled": True}
        with self._cli_lock:
            sess = self._cli_sessions.get(sid)
            if not sess or sess["tool"] != clean:
                return 410, {"error": "cli_login_expired"}
            if sess["mode"] == "code":
                code = str(body.get("code") or "").strip()
                if not code or len(code) > 512 or any(c in code for c in ("\r", "\n")):
                    return 400, {"error": "invalid_auth_code"}
                self._cli_sessions.pop(sid, None)
        if sess["mode"] == "code" and sess.get("timer"):
            sess["timer"].cancel()
        proc, reader, lines = sess["proc"], sess["reader"], sess["lines"]
        if sess["mode"] == "code":
            try:
                proc.stdin.write(code + "\n")
                proc.stdin.flush()
                proc.stdin.close()
            except Exception:
                _terminate_cli_proc(proc)
                return 400, {"error": "cli_stdin_closed"}
            try:
                rc = proc.wait(timeout=32)
            except Exception:
                _terminate_cli_proc(proc)
                return 502, {"error": "cli_login_timeout"}
            reader.join(timeout=2.0)
        else:
            rc = proc.poll()
            if rc is None:
                try:
                    rc = proc.wait(timeout=2.0)
                except Exception:
                    return 202, {"ok": False, "pending": True, "error": "cli_device_login_pending"}
            with self._cli_lock:
                self._cli_sessions.pop(sid, None)
            if sess.get("timer"):
                sess["timer"].cancel()
            reader.join(timeout=1.0)
        joined = "".join(lines).lower()
        if "could not save the oauth token to the os keyring" in joined:
            if clean == "colab" and _ensure_headless_keyring(self.config_dir / "secrets"):
                return 502, {"ok": False, "error": "cli_keyring_ready_retry"}
            return 502, {"ok": False, "error": "cli_keyring_unavailable"}
        if rc == 0:
            self._refresh_inventory()
            return 200, {"ok": True, "tool": clean, "connected": True}
        return 400, {"ok": False, "error": "cli_login_failed"}
