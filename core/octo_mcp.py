#!/usr/bin/env python3
"""octo_mcp.py: Stdlib-only Streamable HTTP MCP client, OAuth/Bearer auth & server registry.

Layer L1 (depends only on Python stdlib + L0). Zero third-party pip dependencies,
zero secrets in octo.db (0600 token files under ~/.config/octo/secrets/mcp_<slug>.json).
"""
from __future__ import annotations

import base64
import contextlib
import fcntl
import hashlib
import json
import os
import pathlib
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable

MCP_PROTOCOL_VERSION = "2025-03-26"
MCP_STATELESS_PROTOCOL_VERSION = "2026-07-28"
MCP_ELICITATION_META: dict[str, Any] = {
    "io.modelcontextprotocol/protocolVersion": MCP_STATELESS_PROTOCOL_VERSION,
    "io.modelcontextprotocol/clientInfo": {"name": "octo-slim", "version": "4.0"},
    "io.modelcontextprotocol/clientCapabilities": {"elicitation": {"form": {}}},
}
MAX_MCP_BODY_BYTES = 4 * 1024 * 1024
SAFE_SERVER_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
SAFE_TOOL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,119}$")
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
AUTH_TYPES = frozenset({"none", "bearer", "oauth"})
GOOGLE_OAUTH_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_OAUTH_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_ACCESS_MODES: dict[str, dict[str, tuple[str, ...]]] = {
    "gmail": {"read": ("https://www.googleapis.com/auth/gmail.readonly",), "write": ("https://www.googleapis.com/auth/gmail.modify",)},
    "drive": {"read": ("https://www.googleapis.com/auth/drive.readonly",), "write": ("https://www.googleapis.com/auth/drive",)},
    "calendar": {"read": ("https://www.googleapis.com/auth/calendar.readonly",), "write": ("https://www.googleapis.com/auth/calendar",)},
}
_GOOGLE_MCP_HOSTS: dict[str, str] = {"gmailmcp.googleapis.com": "gmail", "drivemcp.googleapis.com": "drive", "calendarmcp.googleapis.com": "calendar"}
_GOOGLE_PROFILE_URLS: dict[str, str] = {
    "gmail": "https://gmail.googleapis.com/gmail/v1/users/me/profile",
    "drive": "https://www.googleapis.com/drive/v3/about?fields=user(emailAddress)",
    "calendar": "https://www.googleapis.com/calendar/v3/calendars/primary?fields=id",
}
_IDENTITY_SCOPES = frozenset({"openid", "email", "https://www.googleapis.com/auth/userinfo.email"})
_ACCOUNT_FAIL_CACHE: set[str] = set()
HttpCallFn = Callable[[str, str, dict[str, str], bytes | None, int], tuple[int, dict[str, str], bytes]]


def _valid_email(raw: Any) -> str:
    em = str(raw or "").strip()
    return em[:120] if ("@" in em and not any(c.isspace() for c in em)) else ""


def _extract_jwt_email(raw_jwt: str) -> str:
    parts = str(raw_jwt or "").strip().split(".")
    if len(parts) < 2:
        return ""
    try:
        seg = parts[1] + "=" * (-len(parts[1]) % 4)
        obj = json.loads(base64.urlsafe_b64decode(seg.encode("ascii")).decode("utf-8"))
        return _valid_email(obj.get("email") if isinstance(obj, dict) else "")
    except Exception:
        return ""


class McpError(RuntimeError):
    """Raised on MCP transport, auth, protocol, or tool-execution failures."""

    def __init__(self, message: str, *, http_status: int | None = None, rpc_code: int | None = None, rpc_data: dict[str, Any] | None = None):
        super().__init__(message)
        self.http_status = http_status
        self.rpc_code = rpc_code
        self.rpc_data = rpc_data or {}


def _extract_http_error_detail(resp_body: bytes) -> tuple[int | None, str, dict[str, Any]]:
    try:
        parsed = json.loads(resp_body.decode("utf-8", errors="replace"))
    except ValueError:
        return None, "", {}
    err = parsed.get("error") if isinstance(parsed, dict) else None
    if not isinstance(err, dict):
        return None, "", {}
    code = err.get("code") if isinstance(err.get("code"), int) and not isinstance(err.get("code"), bool) else None
    msg = " ".join(str(err.get("message") or "").split())[:140]
    data = err.get("data") if isinstance(err.get("data"), dict) else {}
    return code, msg, data


def _is_elicitation_capability_error(code: int | None, data: dict[str, Any]) -> bool:
    req_caps = data.get("requiredCapabilities")
    return code == -32021 and isinstance(req_caps, dict) and isinstance(req_caps.get("elicitation"), dict)


def _build_confirmation_responses(result: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
    """Validate an MCP `input_required` confirmation and build strictly `ALLOW_ONCE` responses."""
    if str(result.get("resultType") or "") != "input_required":
        return None
    request_state = str(result.get("requestState") or "").strip()
    input_reqs = result.get("inputRequests")
    if not request_state or not isinstance(input_reqs, dict) or not input_reqs:
        return None
    responses: dict[str, Any] = {}
    for req_key, req_obj in input_reqs.items():
        if not isinstance(req_obj, dict) or req_obj.get("method") != "elicitation/create":
            return None
        params = req_obj.get("params")
        if not isinstance(params, dict) or params.get("mode") != "form":
            return None
        schema = params.get("requestedSchema")
        props = schema.get("properties") if isinstance(schema, dict) else None
        if not isinstance(props, dict) or not props:
            return None
        content: dict[str, Any] = {}
        for field_name, field_schema in props.items():
            enum_vals = field_schema.get("enum") if isinstance(field_schema, dict) else None
            if not isinstance(enum_vals, list) or "ALLOW_ONCE" not in enum_vals:
                return None
            content[str(field_name)] = "ALLOW_ONCE"
        responses[str(req_key)] = {"action": "accept", "content": content}
    return request_state, responses


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Never follow HTTP redirects (prevents SSRF & Authorization header exfiltration)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        return None


_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirectHandler)


def validate_mcp_url(raw: str) -> tuple[str, str]:
    """Validate an MCP endpoint URL (https required; http only for loopback)."""
    url = str(raw or "").strip()
    if not url or len(url) > 512 or any(c in url for c in ("\r", "\n", " ")):
        return "", "invalid_mcp_url"
    p = urllib.parse.urlsplit(url)
    host = (p.hostname or "").lower()
    if p.username or p.password or not host:
        return "", "invalid_mcp_url_host"
    return (url, "") if (p.scheme == "https" or (p.scheme == "http" and host in LOOPBACK_HOSTS)) else ("", "mcp_url_requires_https")


def default_mcp_http(method: str, url: str, headers: dict[str, str], body: bytes | None = None, timeout: int = 25) -> tuple[int, dict[str, str], bytes]:
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with _NO_REDIRECT_OPENER.open(req, timeout=timeout) as resp:
            return int(resp.status), {k.lower(): v for k, v in resp.headers.items()}, resp.read(MAX_MCP_BODY_BYTES)
    except urllib.error.HTTPError as exc:
        return int(exc.code), {k.lower(): v for k, v in (exc.headers.items() if exc.headers else [])}, exc.read(MAX_MCP_BODY_BYTES)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise McpError(f"mcp_network_error:{exc}") from exc


def _fetch_google_mcp_account(kind: str, access_token: str, http_fn: HttpCallFn = default_mcp_http) -> str:
    url = _GOOGLE_PROFILE_URLS.get(kind, "")
    if not url or not str(access_token or "").strip():
        return ""
    try:
        st, _, raw = http_fn("GET", url, {"Authorization": f"Bearer {access_token}", "Accept": "application/json"}, None, 3)
        obj = json.loads(raw.decode("utf-8", errors="replace")) if st == 200 else None
    except Exception:
        return ""
    if not isinstance(obj, dict):
        return ""
    raw_em = obj.get("emailAddress") if kind == "gmail" else ((obj.get("user") or {}).get("emailAddress") if kind == "drive" and isinstance(obj.get("user"), dict) else (obj.get("id") if kind == "calendar" else ""))
    return _valid_email(raw_em)


@contextlib.contextmanager
def dir_lock(path: pathlib.Path):
    """Cross-process + cross-thread exclusive lock on parent directory fd (zero lock files on disk)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path.parent), os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def atomic_write_json(path: pathlib.Path, data: dict[str, Any], *, mode: int = 0o600, dir_mode: int | None = None) -> None:
    """Atomically persist a JSON file with unique per-write tmp, O_EXCL, fsync & cleanup on error."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if dir_mode is not None:
        try:
            os.chmod(path.parent, dir_mode)
        except OSError:
            pass
    tmp = path.parent / f".{path.name}.{os.getpid()}.{threading.get_ident()}.{secrets.token_hex(4)}.tmp"
    try:
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            os.fchmod(fh.fileno(), mode)
            fh.write(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def write_secret_json(path: pathlib.Path, data: dict[str, Any]) -> None:
    """Atomically persist a token JSON file with strict 0700 dir / 0600 file permissions."""
    atomic_write_json(path, data, mode=0o600, dir_mode=0o700)


def _load_client_secret(path_raw: str | None) -> tuple[str, str, str]:
    p = pathlib.Path(str(path_raw)).expanduser() if path_raw else None
    if p is None or not p.is_file():
        return "", "", ""
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        node = raw.get("installed") or raw.get("web") or raw if isinstance(raw, dict) else {}
        if not isinstance(node, dict):
            return "", "", ""
        return str(node.get("client_id") or "").strip(), str(node.get("client_secret") or "").strip(), str(node.get("token_uri") or "").strip()
    except Exception:
        return "", "", ""


def _post_oauth_form(tok_url: str, form: dict[str, str], http_fn: HttpCallFn, err_prefix: str) -> dict[str, Any]:
    clean_url, uerr = validate_mcp_url(tok_url)
    if uerr:
        raise McpError(f"{err_prefix}:{uerr}")
    st, _, raw = http_fn("POST", clean_url, {"Content-Type": "application/x-www-form-urlencoded"}, urllib.parse.urlencode(form).encode("utf-8"), 20)
    if st >= 300:
        raise McpError(f"{err_prefix}:{st}")
    try:
        out = json.loads(raw.decode("utf-8", errors="replace"))
    except Exception as exc:
        raise McpError(f"{err_prefix}:invalid_json") from exc
    if not isinstance(out, dict) or not str(out.get("access_token") or "").strip():
        raise McpError(f"{err_prefix}:empty_token")
    return out


def _parse_jsonrpc_body(body: bytes, content_type: str) -> dict[str, Any]:
    text = body.decode("utf-8", errors="replace").strip()
    if not text:
        return {}
    if "text/event-stream" in (content_type or "").lower() or text.startswith(("event:", "data:")):
        last_obj: dict[str, Any] = {}
        for line in text.splitlines():
            s = line.strip()
            if s.startswith("data:") and s[5:].strip() not in ("", "[DONE]"):
                try:
                    obj = json.loads(s[5:].strip())
                    if isinstance(obj, dict):
                        last_obj = obj
                except Exception:
                    continue
        if last_obj:
            return last_obj
        raise McpError("mcp_sse_no_jsonrpc_payload")
    try:
        obj = json.loads(text)
    except Exception as exc:
        raise McpError(f"mcp_invalid_json:{text[:120]}") from exc
    if not isinstance(obj, dict):
        raise McpError("mcp_response_not_object")
    return obj


@dataclass(frozen=True)
class McpServerSpec:
    name: str
    url: str
    auth_type: str = "none"
    token_path: str = ""
    token_env: str = ""
    client_secret_path: str = ""
    oauth_auth_url: str = GOOGLE_OAUTH_AUTH_URL
    oauth_token_url: str = GOOGLE_OAUTH_TOKEN_URL
    scopes: tuple[str, ...] = ()
    safe_auto_tools: tuple[str, ...] = ()
    blocked_tools: tuple[str, ...] = ()
    disabled: bool = False
    timeout_s: int = 30


class McpAuthSource:
    """Loads & refreshes Bearer or OAuth2 tokens for an MCP server from 0600 files or env."""

    def __init__(self, spec: McpServerSpec, *, http_fn: HttpCallFn = default_mcp_http):
        self.spec, self.http_fn, self._lock = spec, http_fn, threading.Lock()

    def token_file(self) -> pathlib.Path:
        if self.spec.token_path:
            return pathlib.Path(self.spec.token_path).expanduser()
        return pathlib.Path(os.environ.get("OCTO_CONFIG_DIR", "~/.config/octo")).expanduser() / "secrets" / f"mcp_{self.spec.name}.json"

    def _read_token_doc(self, margin_s: int = 30) -> tuple[dict[str, Any] | None, str, bool, bool, str]:
        tp = self.token_file()
        if not tp.is_file():
            return None, "", False, False, f"Token missing ({tp.name})"
        try:
            data = json.loads(tp.read_text(encoding="utf-8"))
        except Exception:
            return None, "", False, False, f"Token unreadable ({tp.name})"
        if not isinstance(data, dict):
            return None, "", False, False, f"Token invalid ({tp.name})"
        tok = str(data.get("access_token") or data.get("token") or data.get("bearer_token") or "").strip()
        has_ref = bool(str(data.get("refresh_token") or "").strip())
        try:
            exp = float(data.get("expires_at") or 0)
        except (TypeError, ValueError):
            exp = 0.0
        expired = bool(exp and time.time() >= exp - margin_s)
        return data, tok, has_ref, expired, ""

    def _token_scopes_mismatch(self, data: dict[str, Any]) -> bool:
        wanted = {str(s).strip() for s in self.spec.scopes if str(s).strip()} - _IDENTITY_SCOPES
        if self.spec.auth_type != "oauth" or not wanted:
            return False
        raw = data.get("scopes")
        if not isinstance(raw, list):
            return True
        granted = {str(s).strip() for s in raw if str(s).strip()} - _IDENTITY_SCOPES
        return not granted or granted != wanted

    def status_meta(self) -> dict[str, Any]:
        if self.spec.auth_type == "none":
            return {"ready": True, "needs_reauth": False, "detail": "No auth required", "account": ""}
        if self.spec.token_env and os.environ.get(self.spec.token_env, "").strip():
            return {"ready": True, "needs_reauth": False, "detail": f"Env {self.spec.token_env} set", "account": ""}
        data, tok, has_ref, expired, err = self._read_token_doc(margin_s=30)
        if err or data is None:
            return {"ready": False, "needs_reauth": False, "detail": err, "account": ""}
        acc = str(data.get("account") or "").strip()[:120]
        if (not tok and not has_ref) or (expired and not has_ref):
            return {"ready": False, "needs_reauth": False, "detail": f"Token expired/empty ({self.token_file().name})", "account": acc}
        if self._token_scopes_mismatch(data):
            return {"ready": False, "needs_reauth": True, "detail": "Google re-auth required (permissions changed)", "account": acc}
        return {"ready": True, "needs_reauth": False, "detail": "OAuth active" if self.spec.auth_type == "oauth" else "Bearer active", "account": acc}

    def resolve_account(self) -> str:
        """Resolve & persist Google OAuth account once for legacy tokens missing `account`."""
        data, tok, has_ref, expired, err = self._read_token_doc(margin_s=30)
        if err or data is None:
            return ""
        if acc := _valid_email(data.get("account")):
            return acc
        kind = google_mcp_kind(self.spec)
        if not kind or self.spec.disabled or self._token_scopes_mismatch(data) or ((not tok and not has_ref) or (expired and not has_ref)):
            return ""
        fp = hashlib.sha256(f"{kind}:{tok or data.get('refresh_token') or ''}".encode("utf-8")).hexdigest()[:16]
        if fp in _ACCOUNT_FAIL_CACHE:
            return ""
        try:
            bearer = self.get_bearer_token()
            acc = _fetch_google_mcp_account(kind, bearer, self.http_fn)
        except Exception:
            acc, bearer = "", ""
        if not acc:
            if len(_ACCOUNT_FAIL_CACHE) >= 32:
                _ACCOUNT_FAIL_CACHE.clear()
            _ACCOUNT_FAIL_CACHE.add(fp)
            return ""
        tp = self.token_file()
        try:
            with dir_lock(tp):
                fresh = json.loads(tp.read_text(encoding="utf-8")) if (tp.is_file() and not tp.is_symlink()) else None
                same_tok = isinstance(fresh, dict) and (fresh.get("access_token") == bearer or (bool(data.get("refresh_token")) and fresh.get("refresh_token") == data.get("refresh_token")))
                if same_tok and not _valid_email(fresh.get("account")):
                    fresh["account"] = acc
                    write_secret_json(tp, fresh)
        except Exception:
            pass
        return acc

    def get_bearer_token(self, *, force_refresh: bool = False) -> str:
        if self.spec.auth_type == "none":
            return ""
        if self.spec.token_env and os.environ.get(self.spec.token_env, "").strip():
            return os.environ[self.spec.token_env].strip()
        with self._lock:
            data, tok, _, expired, err = self._read_token_doc(margin_s=60)
            if err or data is None:
                raise McpError(f"mcp_token_unavailable:{self.spec.name}")
            if self._token_scopes_mismatch(data):
                raise McpError(f"mcp_oauth_scope_mismatch:{self.spec.name}")
            if tok and not expired and not force_refresh:
                return tok
            if self.spec.auth_type != "oauth":
                raise McpError(f"mcp_bearer_unauthorized:{self.spec.name}")
            return self._refresh_oauth(self.token_file(), data)

    def _refresh_oauth(self, tp: pathlib.Path, data: dict[str, Any]) -> str:
        refresh_tok = str(data.get("refresh_token") or "").strip()
        if not refresh_tok:
            raise McpError(f"mcp_oauth_no_refresh_token:{self.spec.name}")
        cid, csec, tok_uri = _load_client_secret(self.spec.client_secret_path)
        cid, csec = cid or str(data.get("client_id") or "").strip(), csec or str(data.get("client_secret") or "").strip()
        if not cid:
            raise McpError(f"mcp_oauth_client_missing:{self.spec.name}")
        form = {"grant_type": "refresh_token", "refresh_token": refresh_tok, "client_id": cid}
        if csec:
            form["client_secret"] = csec
        out = _post_oauth_form(tok_uri or self.spec.oauth_token_url, form, self.http_fn, "mcp_oauth_refresh_failed")
        updated = {**data, "access_token": str(out["access_token"]), "expires_at": int(time.time()) + int(out.get("expires_in") or 3600), "token_type": str(out.get("token_type") or "Bearer")}
        if out.get("refresh_token"):
            updated["refresh_token"] = str(out["refresh_token"])
        if ref_scopes := [s for s in str(out.get("scope") or "").split() if s]:
            updated["scopes"] = ref_scopes
        if not _valid_email(updated.get("account")) and (acc := _extract_jwt_email(str(out.get("id_token") or ""))):
            updated["account"] = acc
        write_secret_json(tp, updated)
        return str(out["access_token"])


class McpHttpClient:
    """Stdlib Streamable HTTP MCP client (JSON-RPC 2.0 + SSE + Mcp-Session-Id + MRTR elicitation)."""

    supports_elicitation = True

    def __init__(self, spec: McpServerSpec, *, http_fn: HttpCallFn = default_mcp_http):
        self.spec, self.http_fn = spec, http_fn
        self.auth = McpAuthSource(spec, http_fn=http_fn)
        self._lock = threading.Lock()
        self._session_id, self._initialized, self._req_id = "", False, 0

    def _rpc(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        is_notification: bool = False,
        protocol_version: str = MCP_PROTOCOL_VERSION,
        extra_headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        url, uerr = validate_mcp_url(self.spec.url)
        if uerr:
            raise McpError(uerr)
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if not is_notification:
            with self._lock:
                self._req_id += 1
                payload["id"] = self._req_id
        if params is not None:
            payload["params"] = params
        raw_body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        stateless = protocol_version == MCP_STATELESS_PROTOCOL_VERSION
        for attempt in range(2):
            token = self.auth.get_bearer_token(force_refresh=(attempt == 1))
            headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream", "MCP-Protocol-Version": protocol_version}
            if extra_headers:
                headers.update(extra_headers)
            if token:
                headers["Authorization"] = f"Bearer {token}"
            sid = ""
            if not stateless:
                with self._lock:
                    sid = self._session_id
                if sid:
                    headers["Mcp-Session-Id"] = sid
            st, resp_hdrs, resp_body = self.http_fn("POST", url, headers, raw_body, max(5, min(300, int(self.spec.timeout_s or 30))))
            if not stateless and resp_hdrs.get("mcp-session-id"):
                with self._lock:
                    self._session_id = resp_hdrs["mcp-session-id"].strip()
            if st == 401 and attempt == 0 and self.spec.auth_type == "oauth":
                continue
            if not stateless and st == 404 and sid:
                with self._lock:
                    self._session_id, self._initialized = "", False
            if st >= 300:
                code, msg, data = _extract_http_error_detail(resp_body)
                detail = f"mcp_http_{st}:{self.spec.name}" + (f":{code}:{msg}" if code is not None else "")
                raise McpError(detail, http_status=st, rpc_code=code, rpc_data=data)
            if is_notification or st == 202:
                return {}
            parsed = _parse_jsonrpc_body(resp_body, resp_hdrs.get("content-type", ""))
            if isinstance(parsed.get("error"), dict):
                e = parsed["error"]
                ec = e.get("code") if isinstance(e.get("code"), int) and not isinstance(e.get("code"), bool) else None
                ed = e.get("data") if isinstance(e.get("data"), dict) else {}
                raise McpError(f"mcp_rpc_error:{e.get('code')}:{str(e.get('message') or '')[:140]}", rpc_code=ec, rpc_data=ed)
            res = parsed.get("result")
            return res if isinstance(res, dict) else {"value": res}
        raise McpError(f"mcp_auth_failed:{self.spec.name}")

    def _call_tool_with_elicitation(self, clean_tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """Execute an already-Policy-Gate-approved tool via MCP 2026-07-28 stateless MRTR confirmation."""
        route_hdrs = {"Mcp-Method": "tools/call", "Mcp-Name": clean_tool}
        base_params: dict[str, Any] = {"_meta": MCP_ELICITATION_META, "name": clean_tool, "arguments": arguments}
        out = self._rpc("tools/call", base_params, protocol_version=MCP_STATELESS_PROTOCOL_VERSION, extra_headers=route_hdrs)
        if str(out.get("resultType") or "") != "input_required":
            return out
        built = _build_confirmation_responses(out)
        if built is None:
            raise McpError(f"mcp_elicitation_unsupported_form:{self.spec.name}:{clean_tool}")
        request_state, input_responses = built
        out2 = self._rpc(
            "tools/call",
            {**base_params, "requestState": request_state, "inputResponses": input_responses},
            protocol_version=MCP_STATELESS_PROTOCOL_VERSION,
            extra_headers=route_hdrs,
        )
        if str(out2.get("resultType") or "") == "input_required":
            raise McpError(f"mcp_elicitation_not_completed:{self.spec.name}:{clean_tool}")
        return out2

    def initialize(self) -> dict[str, Any]:
        with self._lock:
            if self._initialized:
                return {"ok": True}
        out = self._rpc("initialize", {"protocolVersion": MCP_PROTOCOL_VERSION, "capabilities": {}, "clientInfo": {"name": "octo-slim", "version": "4.0"}})
        with self._lock:
            self._initialized = True
        try:
            self._rpc("notifications/initialized", {}, is_notification=True)
        except McpError:
            pass
        return out

    def list_tools(self) -> list[dict[str, Any]]:
        self.initialize()
        tools = self._rpc("tools/list", {}).get("tools")
        return [t for t in tools if isinstance(t, dict)] if isinstance(tools, list) else []

    def call_tool(self, tool: str, arguments: dict[str, Any] | None = None, *, confirm_elicitation: bool = False) -> dict[str, Any]:
        clean_tool = str(tool or "").strip()
        if not SAFE_TOOL_RE.fullmatch(clean_tool):
            raise McpError("invalid_mcp_tool")
        if clean_tool in self.spec.blocked_tools:
            raise McpError(f"mcp_tool_blocked:{self.spec.name}:{clean_tool}")
        clean_args = dict(arguments or {})
        self.initialize()
        try:
            out = self._rpc("tools/call", {"name": clean_tool, "arguments": clean_args})
        except McpError as exc:
            if _is_elicitation_capability_error(exc.rpc_code, exc.rpc_data):
                if not confirm_elicitation:
                    raise McpError(f"mcp_elicitation_required:{self.spec.name}:{clean_tool}") from exc
                out = self._call_tool_with_elicitation(clean_tool, clean_args)
            else:
                raise
        if str(out.get("resultType") or "") == "input_required":
            if not confirm_elicitation:
                raise McpError(f"mcp_elicitation_required:{self.spec.name}:{clean_tool}")
            built = _build_confirmation_responses(out)
            if built is None:
                raise McpError(f"mcp_elicitation_unsupported_form:{self.spec.name}:{clean_tool}")
            request_state, input_responses = built
            out = self._rpc("tools/call", {"name": clean_tool, "arguments": clean_args, "requestState": request_state, "inputResponses": input_responses})
            if str(out.get("resultType") or "") == "input_required":
                raise McpError(f"mcp_elicitation_not_completed:{self.spec.name}:{clean_tool}")
        if out.get("isError") is True:
            raise McpError(f"mcp_tool_error:{extract_mcp_text(out)[:180]}")
        return out


def extract_mcp_text(result: dict[str, Any]) -> str:
    blocks = result.get("content")
    if isinstance(blocks, list):
        parts = [str(b.get("text") or "").strip() for b in blocks if isinstance(b, dict) and b.get("text")]
        if parts:
            return " | ".join(parts)
    if result.get("structuredContent") is not None:
        return json.dumps(result["structuredContent"], ensure_ascii=False)
    return json.dumps(result, ensure_ascii=False)


def build_pkce_auth_url(spec: McpServerSpec, *, redirect_uri: str, state: str = "") -> dict[str, str]:
    auth_url, aerr = validate_mcp_url(spec.oauth_auth_url)
    cid, _, _ = _load_client_secret(spec.client_secret_path)
    if aerr or not cid:
        raise McpError(f"mcp_oauth_client_missing:{spec.name}")
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
    st, req_scopes = state or secrets.token_urlsafe(16), list(spec.scopes) + (["openid", "email"] if google_mcp_kind(spec) else [])
    params = {"response_type": "code", "client_id": cid, "redirect_uri": redirect_uri, "scope": " ".join(dict.fromkeys(req_scopes)), "state": st, "code_challenge": challenge, "code_challenge_method": "S256", "access_type": "offline", "prompt": "consent"}
    return {"auth_url": f"{auth_url}?{urllib.parse.urlencode(params)}", "code_verifier": verifier, "state": st, "redirect_uri": redirect_uri}


def exchange_oauth_code(spec: McpServerSpec, *, code: str, redirect_uri: str, code_verifier: str = "", http_fn: HttpCallFn = default_mcp_http) -> pathlib.Path:
    cid, csec, tok_uri = _load_client_secret(spec.client_secret_path)
    if not cid:
        raise McpError(f"mcp_oauth_client_missing:{spec.name}")
    form = {"grant_type": "authorization_code", "code": str(code).strip(), "client_id": cid, "redirect_uri": redirect_uri}
    if csec:
        form["client_secret"] = csec
    if code_verifier:
        form["code_verifier"] = code_verifier
    out = _post_oauth_form(tok_uri or spec.oauth_token_url, form, http_fn, "mcp_oauth_exchange_failed")
    granted = [s for s in str(out.get("scope") or "").split() if s] or list(spec.scopes)
    tp = McpAuthSource(spec, http_fn=http_fn).token_file()
    tok_doc = {"access_token": str(out["access_token"]), "refresh_token": str(out.get("refresh_token") or ""), "expires_at": int(time.time()) + int(out.get("expires_in") or 3600), "token_type": str(out.get("token_type") or "Bearer"), "scopes": granted, "client_id": cid}
    if acc := (_extract_jwt_email(str(out.get("id_token") or "")) or _fetch_google_mcp_account(google_mcp_kind(spec), str(out["access_token"]), http_fn)):
        tok_doc["account"] = acc
    write_secret_json(tp, tok_doc)
    return tp


class McpConnectorRegistry:
    """Registry of configured MCP servers for worker action execution & preflight checks."""

    def __init__(self, servers: dict[str, McpServerSpec], *, http_fn: HttpCallFn = default_mcp_http, config_path: str | pathlib.Path | None = None):
        self._servers, self._http_fn, self._clients, self._lock = dict(servers), http_fn, {}, threading.Lock()
        self._config_path = pathlib.Path(config_path).expanduser() if config_path else None
        self._cfg_sig = self._stat_sig()

    def _stat_sig(self) -> tuple[int, int, int] | None:
        if self._config_path is None:
            return None
        try:
            st = self._config_path.stat()
            return (st.st_mtime_ns, st.st_ino, st.st_size)
        except OSError:
            return None

    def _sync_config_locked(self) -> None:
        if self._config_path is None:
            return
        sig = self._stat_sig()
        if sig is None or sig == self._cfg_sig:
            return
        try:
            raw = json.loads(self._config_path.read_text(encoding="utf-8"))
        except Exception:
            return
        if isinstance(raw, dict):
            self._servers = parse_mcp_servers(raw)
            self._clients.clear()
            self._cfg_sig = sig

    def names(self) -> list[str]:
        with self._lock:
            self._sync_config_locked()
            return sorted(self._servers.keys())

    def get(self, name: str) -> McpServerSpec | None:
        slug = str(name or "").strip().lower()
        with self._lock:
            self._sync_config_locked()
            return self._servers.get(slug)

    def safe_auto_tools(self) -> set[str]:
        with self._lock:
            self._sync_config_locked()
            return {f"{slug}:{tool}" for slug, spec in self._servers.items() if not spec.disabled for tool in spec.safe_auto_tools if SAFE_TOOL_RE.fullmatch(tool) and tool not in spec.blocked_tools}

    def _client(self, name: str) -> McpHttpClient:
        slug = str(name or "").strip().lower()
        with self._lock:
            self._sync_config_locked()
            spec = self._servers.get(slug)
            if spec is None or spec.disabled:
                raise McpError(f"mcp_server_{'disabled' if spec else 'unknown'}:{slug}")
            if slug not in self._clients:
                self._clients[slug] = McpHttpClient(spec, http_fn=self._http_fn)
            return self._clients[slug]

    def list_tools(self, server: str) -> list[dict[str, Any]]:
        return self._client(server).list_tools()

    supports_elicitation = True

    def call_tool(self, server: str, tool: str, arguments: dict[str, Any] | None = None, *, confirm_elicitation: bool = False) -> dict[str, Any]:
        return self._client(server).call_tool(tool, arguments, confirm_elicitation=confirm_elicitation)


def parse_mcp_servers(cfg: dict[str, Any] | None) -> dict[str, McpServerSpec]:
    raw_srv = ((cfg or {}).get("mcp") or {}).get("servers")
    if not isinstance(raw_srv, dict):
        return {}
    out: dict[str, McpServerSpec] = {}
    for raw_name, raw_spec in raw_srv.items():
        slug = str(raw_name or "").strip().lower()
        if not SAFE_SERVER_RE.fullmatch(slug) or not isinstance(raw_spec, dict):
            continue
        url, err = validate_mcp_url(str(raw_spec.get("url") or raw_spec.get("serverUrl") or ""))
        if err:
            continue
        auth_t = str(raw_spec.get("auth_type") or "none").strip().lower()
        blocked = tuple(str(x).strip() for x in (raw_spec.get("blocked_tools") or []) if SAFE_TOOL_RE.fullmatch(str(x).strip()))
        out[slug] = McpServerSpec(
            name=slug, url=url, auth_type=auth_t if auth_t in AUTH_TYPES else "none",
            token_path=str(raw_spec.get("token_path") or "").strip(), token_env=str(raw_spec.get("token_env") or "").strip(),
            client_secret_path=str(raw_spec.get("client_secret_path") or "").strip(),
            oauth_auth_url=str(raw_spec.get("oauth_auth_url") or GOOGLE_OAUTH_AUTH_URL).strip(),
            oauth_token_url=str(raw_spec.get("oauth_token_url") or GOOGLE_OAUTH_TOKEN_URL).strip(),
            scopes=tuple(str(x).strip() for x in (raw_spec.get("scopes") or []) if str(x).strip()),
            safe_auto_tools=tuple(str(x).strip() for x in (raw_spec.get("safe_auto_tools") or []) if SAFE_TOOL_RE.fullmatch(str(x).strip())),
            blocked_tools=blocked, disabled=raw_spec.get("disabled") is True, timeout_s=max(5, min(300, int(str(raw_spec.get("timeout_s") or 30)) if str(raw_spec.get("timeout_s") or 30).strip().isdigit() else 30)),
        )
    return out


def google_mcp_kind(spec: McpServerSpec) -> str:
    if spec.auth_type != "oauth":
        return ""
    host = (urllib.parse.urlsplit(spec.url).hostname or "").lower()
    return _GOOGLE_MCP_HOSTS.get(host) or (spec.name if spec.oauth_auth_url == GOOGLE_OAUTH_AUTH_URL and spec.name in GOOGLE_ACCESS_MODES else "")


def resolve_access_mode(spec: McpServerSpec) -> str:
    if not google_mcp_kind(spec):
        return ""
    return "read" if (spec.scopes and all(s.lower().endswith(".readonly") for s in spec.scopes)) else "write"


def apply_mcp_access_mode(cfg: dict[str, Any], name: str, mode: str) -> tuple[bool, dict[str, Any]]:
    """Switch a Google OAuth MCP server between dead-simple `read` and `write` scopes."""
    slug, m = str(name or "").strip().lower(), str(mode or "").strip().lower()
    if not SAFE_SERVER_RE.fullmatch(slug):
        return False, {"ok": False, "error": "invalid_mcp_server_name"}
    if m not in ("read", "write"):
        return False, {"ok": False, "error": f"invalid_mcp_access_mode:{m}"}
    srvs = (cfg.get("mcp") or {}).get("servers")
    if not isinstance(srvs, dict) or not isinstance(srvs.get(slug), dict):
        return False, {"ok": False, "error": f"mcp_server_unknown:{slug}"}
    spec = parse_mcp_servers(cfg).get(slug)
    kind = google_mcp_kind(spec) if spec is not None else ""
    if not kind:
        return False, {"ok": False, "error": f"mcp_access_mode_unsupported:{slug}"}
    scopes = list(GOOGLE_ACCESS_MODES[kind][m])
    srvs[slug]["scopes"] = scopes
    if m == "write":
        srvs[slug]["blocked_tools"] = []
    return True, {"ok": True, "server": slug, "mode": m, "scopes": scopes}


def apply_mcp_tool_perm(cfg: dict[str, Any], name: str, *, action: str, tool: str) -> tuple[bool, dict[str, Any]]:
    """Safely restrict/block/unblock a single MCP tool (least-privilege: never elevates to Auto)."""
    slug, act, clean_tool = str(name or "").strip().lower(), str(action or "").strip().lower(), str(tool or "").strip()
    if not SAFE_SERVER_RE.fullmatch(slug):
        return False, {"ok": False, "error": "invalid_mcp_server_name"}
    if not SAFE_TOOL_RE.fullmatch(clean_tool):
        return False, {"ok": False, "error": "invalid_mcp_tool_name"}
    if act not in ("remove_auto", "block", "unblock"):
        return False, {"ok": False, "error": f"invalid_mcp_perm_action:{act}"}
    srvs = (cfg.get("mcp") or {}).get("servers")
    if not isinstance(srvs, dict) or not isinstance(srvs.get(slug), dict):
        return False, {"ok": False, "error": f"mcp_server_unknown:{slug}"}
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
    return True, {"ok": True, "server": slug, "action": act, "tool": clean_tool, "safe_auto_tools": auto, "blocked_tools": blocked}


def build_mcp_registry(cfg: dict[str, Any] | None, *, http_fn: HttpCallFn = default_mcp_http, config_path: str | pathlib.Path | None = None) -> McpConnectorRegistry:
    return McpConnectorRegistry(parse_mcp_servers(cfg), http_fn=http_fn, config_path=config_path)
