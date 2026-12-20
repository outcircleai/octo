#!/usr/bin/env python3
"""board/app.py: Minimal, zero-Flask, zero-Cloud WSGI Board server for Octo Slim (v4-slim).

Implements ARCHITECTURE.md Principles 1, 2, 3, 4, 5, 7:
- Single 9-collection local SQLite WAL API (cards, goals, chat + threads/attachments/cancel, rules, activity, stopps, system)
- Transactional 1-click approval (`open -> executing` + `queue/card-<cid>`) with `action_version` & fail-closed Pause
- Transactional `<ACTION_PATCH>` apply verifying `base_action_version` & `octo_policy.validate_action_patch`
- Local PBKDF2 owner passcode login + signed HttpOnly cookie, uniform Same-Origin CSRF, ETag/304, browser STT
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import mimetypes
import os
import pathlib
import re
import socketserver
import sys
import threading
import time
import urllib.parse
import uuid
from typing import Any, Callable
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer

HERE = pathlib.Path(__file__).resolve().parent
STATIC_DIR = HERE / "static"
for _cand in (HERE, HERE.parent / "core", HERE / "core"):
    if _cand.is_dir() and str(_cand) not in sys.path:
        sys.path.insert(0, str(_cand))

from http_utils import (
    COOKIE_NAME, CSP_HEADER, DATA_IMG_RE, LOGIN_FORM, LOGIN_HTML, MAX_ATTACHMENTS,
    MAX_ATTACHMENT_TOTAL_CHARS, MAX_BODY_BYTES, PUBLIC_PAGES, SESSION_TTL_S, STATIC_ASSETS, STATUS_TEXT,
    Req, check_csrf, cookie_attrs, decode_json_body, etag_matches, etag_of, json_response,
    now_iso, parse_wsgi_request, render_login_html, same_origin, sanitize_attachments,
    sanitize_text, security_headers,
)
from mcp_connect import McpConnectBridge
from octo_policy import (
    MCP_TARGET_RE, VALID_RULE_SCOPES, active_stopps, is_blind_sender_rule, is_stopped, is_valid_stop_scope,
)
from octo_store import StoreError, is_safe_doc_id, load_config, verify_password
from store import (
    SQLiteBoardStore, _approved_queue_doc,
    delete_goal_entry, enqueue_goal_run, list_systems_from_doc,
    make_webpush_sender, merge_apps_catalog, normalize_inventory_doc, normalize_skills_doc,
    toggle_goal_paused,
)

BOOTSTRAP_TTL_S = 15.0
VALID_EFFORTS = frozenset({"low", "medium", "high", "xhigh"})
LOGIN_FAIL_LIMIT = 10
LOGIN_FAIL_WINDOW_S = 60.0
CARD_MEDIA_TYPES: dict[str, tuple[str, int]] = {
    ".jpg": ("image/jpeg", 25 * 1024 * 1024),
    ".jpeg": ("image/jpeg", 25 * 1024 * 1024),
    ".png": ("image/png", 25 * 1024 * 1024),
    ".webp": ("image/webp", 25 * 1024 * 1024),
    ".gif": ("image/gif", 25 * 1024 * 1024),
    ".pdf": ("application/pdf", 25 * 1024 * 1024),
    ".mp4": ("video/mp4", 100 * 1024 * 1024),
}
MEDIA_FULL_READ_CAP = 25 * 1024 * 1024
MEDIA_RANGE_CHUNK = 4 * 1024 * 1024


def _parse_byte_range(hdr: str, total: int) -> tuple[int, int] | None:
    m = re.fullmatch(r"bytes=(\d*)-(\d*)", hdr.strip())
    if not m or (not m.group(1) and not m.group(2)):
        return None
    if not m.group(1):
        length = min(int(m.group(2)), MEDIA_RANGE_CHUNK, total)
        return (total - length, total - 1) if length > 0 else None
    start = int(m.group(1))
    if start >= total:
        return None
    raw_end = int(m.group(2)) if m.group(2) else (start + MEDIA_RANGE_CHUNK - 1)
    end = min(raw_end, start + MEDIA_RANGE_CHUNK - 1, total - 1)
    return (start, end) if end >= start else None


def _runs_root_dir() -> pathlib.Path:
    if raw := os.environ.get("OCTO_RUNS_ROOT", "").strip():
        return pathlib.Path(raw).expanduser().resolve()
    ws = pathlib.Path(os.environ.get("OCTO_WORKSPACE", "").strip() or (pathlib.Path.home() / "octo-workspace")).expanduser()
    return (ws / "runs").resolve()


class BoardApp:
    """Zero-Flask, zero-Cloud WSGI application for Octo Slim Board."""

    def __init__(
        self, store: Any, *, secret: bytes, owner: str = "owner", password_hash: str = "",
        allowed_emails: set[str] | None = None,
        vapid_public_key: str = "",
        push_sender: Callable[[dict[str, Any], str, str], Any] | None = None,
        clock: Callable[[], str] = now_iso, mono_clock: Callable[[], float] = time.monotonic,
        static_dir: pathlib.Path = STATIC_DIR, mcp_bridge: Any | None = None,
    ):
        if not secret:
            raise RuntimeError("SESSION_SECRET must not be empty")
        self.store, self.secret = store, secret
        self.owner = str(owner or "owner").strip().lower() or "owner"
        self.password_hash = str(password_hash or "").strip()
        self.allowed_users = {e.strip().lower() for e in (allowed_emails or set()) if e.strip()} | {self.owner}
        self.vapid_public_key = vapid_public_key.strip()
        self.push_sender = push_sender
        self.clock, self.mono_clock, self.static_dir = clock, mono_clock, static_dir
        self.mcp = mcp_bridge or McpConnectBridge()
        self.boot_id = uuid.uuid4().hex[:12]
        self._cache_lock, self._bootstrap_cache, self._login_fails = threading.Lock(), None, []

    def _clear_cache(self) -> None:
        with self._cache_lock:
            self._bootstrap_cache = None

    def sign_session(self, who: str) -> str:
        body = f"{who.lower()}|{int(time.time()) + SESSION_TTL_S}".encode("utf-8")
        mac = hmac.new(self.secret, body, hashlib.sha256).digest()
        return base64.urlsafe_b64encode(body).decode() + "." + base64.urlsafe_b64encode(mac).decode()

    def verify_session(self, token: str) -> str | None:
        try:
            b64body, b64mac = token.split(".", 1)
            body = base64.urlsafe_b64decode(b64body)
            if not hmac.compare_digest(base64.urlsafe_b64decode(b64mac), hmac.new(self.secret, body, hashlib.sha256).digest()):
                return None
            who, exp = body.decode("utf-8").rsplit("|", 1)
            return who if int(exp) > time.time() and who.lower() in self.allowed_users else None
        except Exception:
            return None

    def _parse_request(self, environ: dict[str, Any]) -> tuple[Req | None, tuple[int, dict[str, str], bytes] | None]:
        return parse_wsgi_request(environ)

    def _json(self, code: int, obj: Any, extra: dict[str, str] | None = None) -> tuple[int, dict[str, str], bytes]:
        return json_response(code, obj, extra)

    def _json_body(self, req: Req) -> dict[str, Any] | None:
        return decode_json_body(req)

    def _check_csrf(self, req: Req) -> bool:
        return check_csrf(req)

    def _cookie_attrs(self, req: Req, *, max_age: int) -> str:
        return cookie_attrs(req, max_age=max_age)

    def _render_login(self, err_msg: str = "") -> bytes:
        return render_login_html(self.password_hash, err_msg)

    def _handle(self, req: Req) -> tuple[int, dict[str, str], bytes]:
        if req.path in ("/healthz", "/readyz", "/api/health") and req.method == "GET":
            return 200, {"Content-Type": "text/plain", "X-Octo-Boot": self.boot_id}, b"ok"
        if req.path == "/auth/login" and req.method == "POST":
            return self._handle_login(req)
        if req.path == "/api/push/notify" and req.method == "POST":
            return self._handle_push_notify(req)
        if req.method == "GET" and req.path in STATIC_ASSETS:
            return self._serve_static(req.path.lstrip("/"), req.headers.get("if-none-match", ""))
        if req.method == "GET" and (page := PUBLIC_PAGES.get(req.path)):
            return self._serve_static(page, req.headers.get("if-none-match", ""))
        user = self.verify_session(req.cookies.get(COOKIE_NAME, ""))
        if req.path == "/" and req.method == "GET":
            if not user:
                return 200, {"Content-Type": "text/html; charset=utf-8"}, self._render_login()
            code, hdrs, data = self._serve_static("board.html", cacheable=False)
            hdrs["X-Octo-Page"] = "1"
            return code, hdrs, data
        if req.method in ("POST", "PUT", "PATCH", "DELETE") and (req.path.startswith("/api/") or req.path == "/logout"):
            if not self._check_csrf(req):
                return self._json(403, {"error": "csrf_origin_mismatch"})
        if not user:
            if req.method == "GET" and req.path == "/api/mcp/oauth/callback":
                return 302, {"Location": "/"}, b""
            return self._json(401, {"error": "unauthenticated"})
        if req.method == "GET" and req.path == "/api/mcp/oauth/callback":
            res = self.mcp.finish_oauth_callback(req.query)
            self._clear_cache()
            return res
        if req.path == "/logout" and req.method == "POST":
            return 200, {"Content-Type": "application/json", "Set-Cookie": f"{COOKIE_NAME}=; {self._cookie_attrs(req, max_age=0)}"}, b'{"ok":true}'
        res = self._route_api(req, user)
        if req.method not in ("GET", "HEAD", "OPTIONS") and req.path != "/api/push/subscribe" and res[0] < 400:
            self._clear_cache()
        return res

    def _require_method(self, req: Req, expected: str) -> tuple[int, dict[str, str], bytes] | None:
        return None if req.method == expected else self._json(405, {"error": "method_not_allowed"})

    def _route_api(self, req: Req, user: str) -> tuple[int, dict[str, str], bytes]:
        exact: dict[tuple[str, str], Callable[[], tuple[int, dict[str, str], bytes]]] = {
            ("GET", "/api/bootstrap"): lambda: self._handle_bootstrap(req),
            ("POST", "/api/chat"): lambda: self._handle_chat_post(req, user),
            ("POST", "/api/stopps"): lambda: self._handle_stopps(req, user),
            ("POST", "/api/push/subscribe"): lambda: self._handle_push_subscribe(req),
            ("GET", "/api/mcp/servers"): lambda: self._json(*self.mcp.list_servers()),
            ("POST", "/api/mcp/oauth-client"): lambda: self._handle_mcp_json(req, self.mcp.save_oauth_client),
            ("POST", "/api/system/update/check"): lambda: self._json(*self.mcp.check_update()),
            ("POST", "/api/system/update/apply"): lambda: self._handle_system_update_apply(),
        }
        if handler := exact.get((req.method, req.path)):
            return handler()
        return self._route_resource_api(req, user)

    def _handle_mcp_json(self, req: Req, fn: Callable[[dict[str, Any]], tuple[int, dict[str, Any]]]) -> tuple[int, dict[str, str], bytes]:
        body = self._json_body(req)
        return self._json(400, {"error": "invalid_json"}) if body is None else self._json(*fn(body))

    def _handle_system_update_apply(self) -> tuple[int, dict[str, str], bytes]:
        if (stops := self._read_stops_fail_closed()) is None:
            return self._json(503, {"error": "stopps_unreadable_fail_closed"})
        if is_stopped(stops, "all"):
            return self._json(409, {"error": "blocked_by_not_aus"})
        return self._json(*self.mcp.apply_update())

    def _route_resource_api(self, req: Req, user: str) -> tuple[int, dict[str, str], bytes]:
        if m := re.fullmatch(r"/api/cards/([^/]+)/media", req.path):
            return self._require_method(req, "GET") or self._handle_card_media(req, m.group(1))
        if m := re.fullmatch(r"/api/cards/([^/]+)/edit", req.path):
            return self._require_method(req, "POST") or self._handle_card_edit(req, m.group(1))
        if m := re.fullmatch(r"/api/cards/([^/]+)/(approve|reject|reschedule)", req.path):
            return self._require_method(req, "POST") or self._handle_card_action(req, m.group(1), m.group(2), user)
        if m := re.fullmatch(r"/api/chat/([^/]+)/apply-patch", req.path):
            return self._require_method(req, "POST") or self._handle_apply_patch(m.group(1))
        if m := re.fullmatch(r"/api/chat/([^/]+)/cancel", req.path):
            return self._require_method(req, "POST") or self._handle_chat_cancel(m.group(1))
        if m := re.fullmatch(r"/api/chat/thread/([^/]+)/archive", req.path):
            return self._require_method(req, "POST") or self._handle_thread_archive(m.group(1))
        if m := re.fullmatch(r"/api/rules/([^/]+)(?:/toggle)?", req.path):
            return self._handle_rule(req, m.group(1))
        return self._route_entity_api(req, user)

    def _route_entity_api(self, req: Req, user: str) -> tuple[int, dict[str, str], bytes]:
        if m := re.fullmatch(r"/api/goals/([^/]+)", req.path):
            return self._require_method(req, "DELETE") or self._json(*delete_goal_entry(self.store, m.group(1), now_s=self.clock()))
        if m := re.fullmatch(r"/api/goals/([^/]+)/(run|toggle)", req.path):
            return self._require_method(req, "POST") or self._handle_goal(req, m.group(1), m.group(2), user)
        return self._route_mcp_api(req)

    def _route_mcp_api(self, req: Req) -> tuple[int, dict[str, str], bytes]:
        if m := re.fullmatch(r"/api/mcp/([^/]+)/oauth/start", req.path):
            return self._require_method(req, "POST") or self._json(*self.mcp.start_oauth(m.group(1), scheme=req.scheme, host=req.host))
        if m := re.fullmatch(r"/api/mcp/([^/]+)/token", req.path):
            if err := self._require_method(req, "POST"):
                return err
            body = self._json_body(req)
            return self._json(400, {"error": "invalid_json"}) if body is None else self._json(*self.mcp.set_bearer_token(m.group(1), body))
        if m := re.fullmatch(r"/api/mcp/([^/]+)/test", req.path):
            return self._require_method(req, "POST") or self._json(*self.mcp.test_server(m.group(1)))
        if m := re.fullmatch(r"/api/mcp/([^/]+)/permissions", req.path):
            if err := self._require_method(req, "POST"):
                return err
            body = self._json_body(req)
            return self._json(400, {"error": "invalid_json"}) if body is None else self._json(*self.mcp.update_permissions(m.group(1), body))
        if m := re.fullmatch(r"/api/mcp/([^/]+)/access", req.path):
            if err := self._require_method(req, "POST"):
                return err
            body = self._json_body(req)
            return self._json(400, {"error": "invalid_json"}) if body is None else self._json(*self.mcp.set_access_mode(m.group(1), body, scheme=req.scheme, host=req.host))
        if m := re.fullmatch(r"/api/cli/([^/]+)/login/start", req.path):
            return self._require_method(req, "POST") or self._json(*self.mcp.start_cli_login(m.group(1)))
        if m := re.fullmatch(r"/api/cli/([^/]+)/login/finish", req.path):
            if err := self._require_method(req, "POST"):
                return err
            body = self._json_body(req)
            return self._json(400, {"error": "invalid_json"}) if body is None else self._json(*self.mcp.finish_cli_login(m.group(1), body))
        if m := re.fullmatch(r"/api/browser/([^/]+)/(open|probe)", req.path):
            return self._require_method(req, "POST") or self._json(*self.mcp.browser_action(m.group(1), m.group(2)))
        return self._json(404, {"error": "not_found"})

    def _handle_login(self, req: Req) -> tuple[int, dict[str, str], bytes]:
        if not self.password_hash:
            return self._json(503, {"error": "login_not_configured"})
        if not self._check_csrf(req):
            return self._json(403, {"error": "csrf_origin_mismatch"})
        now_m = self.mono_clock()
        with self._cache_lock:
            self._login_fails = [t for t in self._login_fails if now_m - t < LOGIN_FAIL_WINDOW_S]
            if len(self._login_fails) >= LOGIN_FAIL_LIMIT:
                return self._json(429, {"error": "too_many_login_attempts"})
        ctype = req.headers.get("content-type", "").lower()
        if "application/json" in ctype:
            body = self._json_body(req)
            pw = str((body or {}).get("password") or "")
        else:
            pw = (urllib.parse.parse_qs(req.body.decode("utf-8", "replace")).get("password") or [""])[0]
        if not pw or not verify_password(pw, self.password_hash):
            with self._cache_lock:
                self._login_fails.append(now_m)
            if "text/html" in req.headers.get("accept", "").lower():
                return 403, {"Content-Type": "text/html; charset=utf-8"}, self._render_login("Invalid password.")
            return self._json(403, {"error": "invalid_password"})
        cookie = f"{COOKIE_NAME}={self.sign_session(self.owner)}; {self._cookie_attrs(req, max_age=SESSION_TTL_S)}"
        return 302, {"Location": "/", "Set-Cookie": cookie}, b""

    def _handle_bootstrap(self, req: Req) -> tuple[int, dict[str, str], bytes]:
        now_m = self.mono_clock()
        fp = self.store.db_fingerprint() if hasattr(self.store, "db_fingerprint") else None
        with self._cache_lock:
            entry = self._bootstrap_cache if (self._bootstrap_cache and self._bootstrap_cache[0] > now_m and self._bootstrap_cache[3] == fp) else None
        if entry is None:
            try:
                data = self.store.list_bootstrap()
            except Exception as exc:
                return self._json(503, {"error": f"store_unavailable:{str(exc)[:120]}"})
            payload = {
                "goals": [], "systems": list_systems_from_doc(None), "apps": merge_apps_catalog(None),
                "inventory": normalize_inventory_doc(None), "skills": normalize_skills_doc(None), **data,
                "vapid_public_key": self.vapid_public_key,
            }
            raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            etag = etag_of(raw)
            now_s = self.clock()
            live_act = any(m.get("archived") is not True and str(m.get("status") or "") in ("open", "streaming") for m in payload.get("chat") or []) or any(str(c.get("status") or "") == "executing" and not (str(c.get("run_after") or "") > now_s) for c in payload.get("cards") or [])
            with self._cache_lock:
                self._bootstrap_cache = (now_m + (1.0 if live_act else BOOTSTRAP_TTL_S), raw, etag, fp)
        else:
            _, raw, etag, _ = entry
        if etag_matches(req.headers.get("if-none-match", ""), etag):
            return 304, {"ETag": etag}, b""
        return 200, {"Content-Type": "application/json; charset=utf-8", "ETag": etag}, raw

    def _read_stops_fail_closed(self) -> set[str] | None:
        try:
            return active_stopps(self.store.list_stopps())
        except Exception:
            return None

    def _check_global_stop(self) -> tuple[set[str] | None, tuple[int, dict[str, str], bytes] | None]:
        stops = self._read_stops_fail_closed()
        if stops is None:
            return None, self._json(503, {"error": "stopps_unreadable_fail_closed"})
        if is_stopped(stops, "all"):
            return None, self._json(423, {"error": "not_aus_active"})
        return stops, None

    def _resolve_card_media_file(self, cid: str) -> tuple[pathlib.Path | None, tuple[int, dict[str, str], bytes] | None]:
        if not is_safe_doc_id(cid):
            return None, self._json(400, {"error": "invalid_card_id"})
        card = self.store.get_doc("cards", cid)
        if not isinstance(card, dict):
            return None, self._json(404, {"error": "card_not_found"})
        action = card.get("action") if isinstance(card.get("action"), dict) else {}
        params = action.get("params") if isinstance(action.get("params"), dict) else {}
        args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        raw_path = str(args.get("media_path") or "").strip()
        if not raw_path or "\x00" in raw_path:
            return None, self._json(404 if not raw_path else 400, {"error": "no_media_attached" if not raw_path else "invalid_media_path"})
        try:
            p = pathlib.Path(raw_path).expanduser()
            if p.is_symlink():
                return None, self._json(403, {"error": "media_symlink_forbidden"})
            resolved = p.resolve()
            resolved.relative_to(_runs_root_dir())
        except (OSError, ValueError):
            return None, self._json(403, {"error": "media_outside_allowed_root"})
        if not resolved.is_file():
            return None, self._json(404, {"error": "media_not_found"})
        return resolved, None

    def _handle_card_media(self, req: Req, cid: str) -> tuple[int, dict[str, str], bytes]:
        resolved, err = self._resolve_card_media_file(cid)
        if err is not None or resolved is None:
            return err or self._json(404, {"error": "media_not_found"})
        spec = CARD_MEDIA_TYPES.get(resolved.suffix.lower())
        if not spec:
            return self._json(415, {"error": "media_type_not_allowed"})
        ctype, max_bytes = spec
        try:
            st = resolved.stat()
        except OSError:
            return self._json(404, {"error": "media_not_found"})
        if st.st_size <= 0 or st.st_size > max_bytes:
            return self._json(413, {"error": "media_size_invalid"})
        etag = etag_of(f"{st.st_ino}:{st.st_size}:{st.st_mtime_ns}".encode("utf-8"))
        if etag_matches(req.headers.get("if-none-match", ""), etag):
            return 304, {"ETag": etag, "Cache-Control": "private, max-age=300", "Accept-Ranges": "bytes"}, b""
        safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", resolved.name)[:120] or "attachment"
        hdrs = {
            "Content-Type": ctype, "ETag": etag, "Cache-Control": "private, max-age=300",
            "Accept-Ranges": "bytes", "Content-Disposition": f'inline; filename="{safe_name}"',
        }
        rng_hdr = req.headers.get("range", "").strip()
        if rng_hdr:
            bounds = _parse_byte_range(rng_hdr, st.st_size)
            if bounds is None:
                return 416, {"Content-Range": f"bytes */{st.st_size}", "Accept-Ranges": "bytes"}, b""
            start, end = bounds
            try:
                with resolved.open("rb") as fh:
                    fh.seek(start)
                    data = fh.read(end - start + 1)
            except OSError:
                return self._json(404, {"error": "media_not_found"})
            hdrs["Content-Range"] = f"bytes {start}-{start + len(data) - 1}/{st.st_size}"
            return 206, hdrs, data
        if st.st_size > MEDIA_FULL_READ_CAP:
            return 413, {"Accept-Ranges": "bytes", "Content-Type": "application/json; charset=utf-8"}, b'{"error":"range_required_for_large_media"}'
        try:
            return 200, hdrs, resolved.read_bytes()
        except OSError:
            return self._json(404, {"error": "media_not_found"})

    def _handle_card_edit(self, req: Req, cid: str) -> tuple[int, dict[str, str], bytes]:
        if not is_safe_doc_id(cid):
            return self._json(400, {"error": "invalid_card_id"})
        if (body := self._json_body(req)) is None:
            return self._json(400, {"error": "invalid_json"})
        expected_ver = str(body.get("action_version") or "").strip()
        if not expected_ver:
            return self._json(400, {"error": "missing_action_version"})
        raw_text = body.get("text")
        if not isinstance(raw_text, str):
            return self._json(400, {"error": "missing_text"})
        text = sanitize_text(raw_text.replace("\r\n", "\n").replace("\r", "\n"), 40000)
        title = sanitize_text(body.get("title"), 300) if isinstance(body.get("title"), str) else None
        return self._json(*self.store.edit_card_tx(cid, expected_version=expected_ver, text=text, title=title, now_s=self.clock()))

    def _handle_card_action(self, req: Req, cid: str, verb: str, user: str) -> tuple[int, dict[str, str], bytes]:
        if not is_safe_doc_id(cid) or not is_safe_doc_id(f"card-{cid}"):
            return self._json(400, {"error": "invalid_card_id"})
        if (body := self._json_body(req)) is None:
            return self._json(400, {"error": "invalid_json"})
        if verb == "reject":
            return self._json(*self.store.reject_card_tx(cid, user=user, note=sanitize_text(body.get("note", ""), 240), now_s=self.clock()))
        stops, stop_err = self._check_global_stop()
        if stop_err or stops is None:
            return stop_err or self._json(503, {"error": "stopps_unreadable_fail_closed"})
        if verb == "reschedule":
            return self._json(*self.store.reschedule_card_tx(
                cid, run_after=str(body.get("run_after") or "").strip(), now_s=self.clock(), stops=stops,
            ))
        expected_ver = str(body.get("action_version") or "").strip()
        if not expected_ver:
            return self._json(400, {"error": "missing_action_version"})
        run_after = str(body.get("run_after") or "").strip()
        kw: dict[str, Any] = {"run_after": run_after} if run_after else {}
        if body.get("replace_failed") is True:
            kw["replace_failed"] = True
        return self._json(*self.store.approve_card_tx(
            cid, expected_version=expected_ver, user=user, now_s=self.clock(), stops=stops, **kw,
        ))

    def _handle_chat_post(self, req: Req, user: str) -> tuple[int, dict[str, str], bytes]:
        if stop_err := self._check_global_stop()[1]:
            return stop_err
        if (body := self._json_body(req)) is None:
            return self._json(400, {"error": "invalid_json"})
        question = sanitize_text(body.get("question", ""), 8000)
        atts, att_err = sanitize_attachments(body.get("attachments"))
        if att_err:
            return self._json(400, {"error": att_err})
        if not question and not atts:
            return self._json(400, {"error": "empty_question"})
        card_id, thread_id = str(body.get("card_id") or "").strip(), str(body.get("thread_id") or "default").strip() or "default"
        model, effort = sanitize_text(body.get("model", ""), 64), str(body.get("effort") or "").strip().lower()
        if card_id and not is_safe_doc_id(card_id):
            return self._json(400, {"error": "invalid_card_id"})
        if not is_safe_doc_id(thread_id):
            return self._json(400, {"error": "invalid_thread_id"})
        if model and not is_safe_doc_id(model):
            return self._json(400, {"error": "invalid_model"})
        if effort and effort not in VALID_EFFORTS:
            return self._json(400, {"error": "invalid_effort"})
        ic_code, ic_res = self.mcp.intercept_chat_secrets(question) if (question and hasattr(self.mcp, "intercept_chat_secrets")) else (200, {"question": question, "oauth_client_saved": False})
        if ic_code != 200:
            return self._json(ic_code, ic_res)
        question, oauth_saved = str(ic_res.get("question", "")), bool(ic_res.get("oauth_client_saved"))
        now_s, mid = self.clock(), f"msg-{int(time.time())}-{uuid.uuid4().hex[:8]}"
        doc: dict[str, Any] = {
            "question": question, "card_id": card_id, "thread_id": thread_id,
            "status": "open", "user": user, "archived": False, "created_at": now_s, "updated_at": now_s,
            **({"model": model} if model else {}), **({"effort": effort} if effort else {}), **({"attachments": atts} if atts else {}),
        }
        self.store.set_doc("chat", mid, doc)
        return self._json(200, {"ok": True, "id": mid, **doc, **({"oauth_client_saved": True} if oauth_saved else {})})

    def _handle_chat_cancel(self, mid: str) -> tuple[int, dict[str, str], bytes]:
        if not is_safe_doc_id(mid):
            return self._json(400, {"error": "invalid_chat_id"})
        if not (msg := self.store.get_doc("chat", mid)):
            return self._json(404, {"error": "chat_not_found"})
        if str(msg.get("status") or "") not in ("open", "streaming"):
            return self._json(409, {"error": f"chat_not_active:{msg.get('status')}"})
        self.store.update_doc("chat", mid, {"cancel_requested": True, "updated_at": self.clock()})
        return self._json(200, {"ok": True, "id": mid})

    def _handle_thread_archive(self, tid: str) -> tuple[int, dict[str, str], bytes]:
        if not is_safe_doc_id(tid):
            return self._json(400, {"error": "invalid_thread_id"})
        now_s = self.clock()
        if hasattr(self.store, "archive_chat_thread"):
            return self._json(200, {"ok": True, "thread_id": tid, "archived": int(self.store.archive_chat_thread(tid, now_s=now_s))})
        count = 0
        for m in self.store.list_col("chat"):
            if m.get("archived") is not True and not str(m.get("card_id") or "").strip() and (str(m.get("thread_id") or "default") == tid):
                patch: dict[str, Any] = {"archived": True, "updated_at": now_s}
                if str(m.get("status") or "") in ("open", "streaming"):
                    patch["cancel_requested"] = True
                self.store.update_doc("chat", m["id"], patch)
                count += 1
        return self._json(200, {"ok": True, "thread_id": tid, "archived": count})

    def _handle_apply_patch(self, mid: str) -> tuple[int, dict[str, str], bytes]:
        if not is_safe_doc_id(mid):
            return self._json(400, {"error": "invalid_chat_id"})
        return self._json(*self.store.apply_patch_tx(mid, now_s=self.clock()))

    def _handle_rule(self, req: Req, rid: str) -> tuple[int, dict[str, str], bytes]:
        if not is_safe_doc_id(rid):
            return self._json(400, {"error": "invalid_rule_id"})
        if req.method == "DELETE" and req.path == f"/api/rules/{rid}":
            self.store.delete_doc("rules", rid)
            return self._json(200, {"ok": True, "rule_id": rid})
        if req.method != "POST" or not req.path.endswith("/toggle"):
            return self._json(405, {"error": "method_not_allowed"})
        if (body := self._json_body(req)) is None:
            return self._json(400, {"error": "invalid_json"})
        if not (rule := self.store.get_doc("rules", rid)):
            return self._json(404, {"error": "rule_not_found"})
        patch: dict[str, Any] = {"updated_at": self.clock()}
        if "active" in body:
            if not isinstance(body["active"], bool):
                return self._json(400, {"error": "invalid_active_bool"})
            patch["active"] = body["active"]
        if "auto" in body:
            if not isinstance(body["auto"], bool):
                return self._json(400, {"error": "invalid_auto_bool"})
            if body["auto"] is True:
                at, tgt = str(rule.get("action_type") or ""), str(rule.get("allowed_target") or "").strip()
                if at != "mcp.call" or MCP_TARGET_RE.fullmatch(tgt) is None:
                    return self._json(400, {"error": "rule_action_type_not_auto_eligible"})
                if str(rule.get("scope") or "").strip().lower() not in VALID_RULE_SCOPES:
                    return self._json(400, {"error": "invalid_rule_scope"})
                if is_blind_sender_rule(str(rule.get("text") or "")):
                    return self._json(400, {"error": "blind_sender_rule_forbidden"})
                if tgt not in self._safe_auto_targets():
                    return self._json(400, {"error": "target_not_in_safe_auto_tools"})
            patch["auto"] = body["auto"]
        self.store.update_doc("rules", rid, patch)
        return self._json(200, {"ok": True, "rule_id": rid, **patch})

    def _handle_goal(self, req: Req, gid: str, action: str, user: str) -> tuple[int, dict[str, str], bytes]:
        if action == "run":
            if (stops := self._read_stops_fail_closed()) is None:
                return self._json(503, {"error": "stopps_unreadable_fail_closed"})
            return self._json(*enqueue_goal_run(self.store, gid, stops=stops, now_s=self.clock(), user=user))
        if (body := self._json_body(req)) is None:
            return self._json(400, {"error": "invalid_json"})
        return self._json(*toggle_goal_paused(self.store, gid, body.get("paused"), now_s=self.clock()))

    def _safe_auto_targets(self) -> set[str]:
        if hasattr(self.mcp, "safe_auto_tools"):
            return set(self.mcp.safe_auto_tools())
        srvs = ((load_config(getattr(self.mcp, "config_path", None)) or {}).get("mcp") or {}).get("servers") or {}
        return {f"{k.strip().lower()}:{str(t).strip()}" for k, v in srvs.items() if isinstance(v, dict) and not v.get("disabled") for t in (v.get("safe_auto_tools") or []) if str(t).strip() and str(t).strip() not in {str(b).strip() for b in (v.get("blocked_tools") or [])}}

    def _handle_stopps(self, req: Req, user: str) -> tuple[int, dict[str, str], bytes]:
        if (body := self._json_body(req)) is None:
            return self._json(400, {"error": "invalid_json"})
        scope = str(body.get("scope") or "all").strip().lower()
        if not is_valid_stop_scope(scope):
            return self._json(400, {"error": "invalid_stop_scope"})
        if not isinstance(body.get("active"), bool):
            return self._json(400, {"error": "invalid_active_bool"})
        doc = {"scope": scope, "active": body["active"], "updated_at": self.clock(), "updated_by": user}
        self.store.set_doc("stopps", scope.replace(":", "-"), doc)
        return self._json(200, {"ok": True, **doc})

    def _handle_push_subscribe(self, req: Req) -> tuple[int, dict[str, str], bytes]:
        body = self._json_body(req)
        if body is None or not isinstance(body.get("endpoint"), str) or not body["endpoint"].startswith("https://"):
            return self._json(400, {"error": "invalid_subscription"})
        key = hashlib.sha256(body["endpoint"].encode("utf-8")).hexdigest()[:16]
        subs = dict((self.store.get_doc("system", "push_subs") or {}).get("subs") or {})
        subs[key] = {"endpoint": body["endpoint"][:1000], "keys": body.get("keys") if isinstance(body.get("keys"), dict) else {}, "updated_at": self.clock()}
        if len(subs) > 10:
            for k, _ in sorted(subs.items(), key=lambda kv: str((kv[1] or {}).get("updated_at") or ""))[:-10]:
                subs.pop(k, None)
        self.store.set_doc("system", "push_subs", {"subs": subs, "updated_at": self.clock()})
        return self._json(200, {"ok": True})

    def _handle_push_notify(self, req: Req) -> tuple[int, dict[str, str], bytes]:
        got = req.headers.get("x-octo-key", "")
        if not got or not hmac.compare_digest(got, hmac.new(self.secret, b"notify", hashlib.sha256).hexdigest()):
            return self._json(403, {"error": "invalid_notify_key"})
        body = self._json_body(req)
        if body is None:
            return self._json(400, {"error": "invalid_json"})
        title, msg = sanitize_text(body.get("title", "Octo"), 100) or "Octo", sanitize_text(body.get("body", ""), 240)
        self._clear_cache()
        sent, pruned = 0, []
        if self.push_sender:
            subs = dict((self.store.get_doc("system", "push_subs") or {}).get("subs") or {})
            for k, sub in list(subs.items()):
                if not isinstance(sub, dict):
                    continue
                try:
                    if self.push_sender(sub, title, msg) is False:
                        pruned.append(k)
                        subs.pop(k, None)
                    else:
                        sent += 1
                except Exception:
                    pass
            if pruned:
                self.store.set_doc("system", "push_subs", {"subs": subs, "updated_at": self.clock()})
        return self._json(200, {"ok": True, "sent": sent, "pruned": len(pruned)})

    def _serve_static(self, rel: str, inm: str = "", *, cacheable: bool = True) -> tuple[int, dict[str, str], bytes]:
        target = (self.static_dir / rel).resolve()
        if not str(target).startswith(str(self.static_dir.resolve()) + os.sep) or not target.is_file():
            return self._json(404, {"error": "asset_not_found"})
        ctype = "application/manifest+json" if target.suffix == ".webmanifest" else ("text/html; charset=utf-8" if target.suffix == ".html" else (mimetypes.guess_type(target.name)[0] or "application/octet-stream"))
        data = target.read_bytes()
        hdrs = {"Content-Type": ctype}
        if cacheable and target.suffix in (".css", ".js", ".png", ".webmanifest", ".html"):
            etag = etag_of(data)
            hdrs["ETag"] = etag
            hdrs["Cache-Control"] = "no-cache" if target.suffix in (".css", ".js", ".html") else "public, max-age=300"
            if inm and etag_matches(inm, etag):
                return 304, hdrs, b""
        return 200, hdrs, data

    def _security_headers(self, hdrs: dict[str, str], *, is_https: bool) -> list[tuple[str, str]]:
        return security_headers(hdrs, is_https=is_https)

    def __call__(self, environ: dict[str, Any], start_response: Callable[..., Any]) -> list[bytes]:
        req, err_resp = self._parse_request(environ)
        try:
            code, hdrs, body = err_resp if err_resp is not None else self._handle(req)  # type: ignore[arg-type]
        except StoreError as exc:
            code, hdrs, body = self._json(503, {"error": f"store_unavailable:{str(exc)[:120]}"})
        except Exception as exc:
            code, hdrs, body = self._json(500, {"error": f"internal_error:{str(exc)[:120]}"})
        is_https = bool(req and req.scheme.split(",")[0].strip().lower() == "https")
        start_response(STATUS_TEXT.get(code, f"{code} Error"), self._security_headers(hdrs, is_https=is_https))
        return [body]


def create_app(store: Any | None = None, *, config_path: str | None = None) -> BoardApp:
    cfg = load_config(config_path)
    auth_cfg = dict(cfg.get("auth") or {})
    secret = (os.environ.get("SESSION_SECRET") or str(auth_cfg.get("session_secret") or "")).strip().encode("utf-8")
    pw_hash = (os.environ.get("OCTO_PASSWORD_HASH") or str(auth_cfg.get("password_hash") or "")).strip()
    owner = (os.environ.get("OCTO_OWNER") or str(auth_cfg.get("owner") or "owner")).strip().lower() or "owner"
    allowed = {e.strip().lower() for e in re.split(r"[\s,]+", os.environ.get("ALLOWED_EMAILS", "")) if e.strip()}
    vapid_pub, vapid_priv = os.environ.get("VAPID_PUBLIC_KEY", "").strip(), os.environ.get("VAPID_PRIVATE_KEY", "").strip()
    vapid_sub = os.environ.get("VAPID_SUBJECT", "").strip() or "mailto:admin@example.invalid"
    return BoardApp(
        store or SQLiteBoardStore(config_path=config_path), secret=secret, owner=owner, password_hash=pw_hash,
        allowed_emails=allowed, vapid_public_key=vapid_pub,
        push_sender=make_webpush_sender(vapid_priv, vapid_sub) if (vapid_priv and vapid_pub) else None,
        mcp_bridge=McpConnectBridge(config_path=config_path),
    )


class _ThreadingWSGIServer(socketserver.ThreadingMixIn, WSGIServer):
    daemon_threads, allow_reuse_address = True, True


class _QuietHandler(WSGIRequestHandler):
    def log_message(self, fmt: str, *args: Any) -> None:
        return


def serve(config_path: str | None = None) -> int:
    bcfg = dict(load_config(config_path).get("board") or {})
    host, port = (os.environ.get("OCTO_HOST") or str(bcfg.get("host") or "127.0.0.1")).strip() or "127.0.0.1", int(os.environ.get("OCTO_PORT") or bcfg.get("port") or 8787)
    srv = _ThreadingWSGIServer((host, port), _QuietHandler)
    srv.set_app(create_app(config_path=config_path))
    print(f"[octo-board] listening on http://{host}:{port}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(serve())
