#!/usr/bin/env python3
"""board/app.py: Minimal, zero-Flask WSGI Board server for Octo Slim (v4-slim).

Implements ARCHITECTURE.md Principles 1, 3, 4, 5:
- Single 8-collection slim API (cards, chat, rules, activity, stopps, system/health)
- Transactional 1-click approval (`open -> executing` + `queue/card-<cid>`) with `action_version` & fail-closed NOT-AUS
- Transactional `<ACTION_PATCH>` apply verifying `base_action_version` & `octo_policy.validate_action_patch`
- Google Sign-In + signed HttpOnly cookie, uniform Same-Origin CSRF, ReadCache + strong ETag/304
"""
from __future__ import annotations

import base64, hashlib, hmac, html, http.cookies, json, mimetypes, os, pathlib, re, sys, threading, time, urllib.parse, uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable

HERE = pathlib.Path(__file__).resolve().parent
STATIC_DIR = HERE / "static"
for _cand in (HERE.parent / "core", HERE / "core"):
    if _cand.is_dir() and str(_cand) not in sys.path:
        sys.path.insert(0, str(_cand))

from octo_policy import (
    AUTO_ELIGIBLE_OPS, VALID_RULE_SCOPES, action_version, active_stopps,
    is_blind_sender_rule, is_stopped, required_scopes_for_action,
    validate_action, validate_action_patch,
)
from octo_store import StoreError, is_safe_doc_id

COOKIE_NAME = "octo_sess"
SESSION_TTL_S = 30 * 24 * 3600
MAX_BODY_BYTES = 1024 * 1024
BOOTSTRAP_TTL_S = 15.0
STOP_SCOPES = frozenset({"all", "mail", "drive", "calendar"})
STATIC_ASSETS = frozenset({"/manifest.webmanifest", "/sw.js", "/board.css", "/board.js", "/icon-192.png", "/icon-512.png"})
STATUS_TEXT = {
    200: "200 OK", 302: "302 Found", 304: "304 Not Modified", 308: "308 Permanent Redirect",
    400: "400 Bad Request", 401: "401 Unauthorized", 403: "403 Forbidden", 404: "404 Not Found",
    405: "405 Method Not Allowed", 409: "409 Conflict", 413: "413 Payload Too Large",
    423: "423 Locked", 500: "500 Internal Server Error", 503: "503 Service Unavailable",
}
LOGIN_HTML = (
    '<!doctype html><html lang="de"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
    "<title>Octo. BOARD — Login</title><style>body{margin:0;min-height:100vh;display:grid;place-items:center;background:#f5f4f0;color:#111;"
    "font:15px/1.5 system-ui,-apple-system,sans-serif}.box{background:#fff;border:2px solid #111;box-shadow:6px 6px 0 #111;padding:28px 32px;"
    "text-align:center;max-width:360px}h1{font-size:22px;font-weight:900;letter-spacing:-.03em;margin:0 0 6px}h1 span{color:#e30613}p{color:#52525b;font-size:13px;margin:0 0 18px}</style>"
    '<div class="box"><h1>Octo<span>.</span> BOARD</h1><p>Bitte mit Google anmelden.</p>%s</div></html>'
)
GOOGLE_BTN = (
    '<script src="https://accounts.google.com/gsi/client" async></script>'
    '<div id="g_id_onload" data-client_id="%s" data-callback="octoGsi" data-auto_prompt="false"></div>'
    '<div class="g_id_signin" data-type="standard" data-text="signin_with" data-shape="pill"></div>'
    '<script>function octoGsi(r){var f=document.createElement("form");f.method="POST";f.action="/auth/google";'
    'var i=document.createElement("input");i.type="hidden";i.name="credential";i.value=r.credential;f.appendChild(i);'
    "document.body.appendChild(f);f.submit();}</script>"
)
CSP_HEADER = (
    "default-src 'self'; script-src 'self' 'unsafe-inline' https://accounts.google.com/gsi/client; "
    "style-src 'self' 'unsafe-inline' https://accounts.google.com/gsi/style; font-src 'none'; "
    "frame-src https://accounts.google.com/gsi/; connect-src 'self' https://accounts.google.com/gsi/; "
    "img-src 'self' data:; frame-ancestors 'none'"
)


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sanitize_text(val: Any, max_len: int = 1000) -> str:
    if not isinstance(val, str):
        return ""
    bad = "\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069\ufeff"
    return "".join(ch for ch in val if ch in ("\n", "\t") or (ch.isprintable() and ch not in bad)).strip()[:max_len]


def etag_of(body: bytes) -> str:
    return '"' + hashlib.sha256(body).hexdigest()[:32] + '"'


def etag_matches(header: str, etag: str) -> bool:
    return any(t.strip().removeprefix("W/") == etag for t in (header or "").split(","))


def same_origin(origin: str, proto: str, host: str) -> bool:
    if not origin or not host:
        return False
    p = (proto or "https").split(",")[0].strip().lower()
    return origin.rstrip("/").lower() == f"{p}://{host.strip().lower()}"


def _approved_queue_doc(cid: str, canonical: dict[str, Any], scope: str, now_s: str) -> dict[str, Any]:
    return {
        "idempotency_key": f"card-{cid}", "type": "action", "status": "queued", "lane": "fast",
        "priority": 0, "run_at": now_s, "scope": scope, "card_id": cid, "action": canonical,
        "retry_mode": canonical["retry_mode"], "owner_approved": True, "in_flight": False,
        "attempt": 0, "updated_at": now_s,
    }


@dataclass(frozen=True)
class Req:
    method: str
    path: str
    query: dict[str, list[str]]
    headers: dict[str, str]
    cookies: dict[str, str]
    body: bytes
    scheme: str
    host: str


class FirestoreBoardStore:
    """Cloud Run Firestore backend using server-side filters and native transactions."""

    def __init__(self, client: Any | None = None):
        from google.cloud import firestore  # type: ignore[import-untyped]
        self._fs = firestore
        self.db = client or firestore.Client(database=os.environ.get("FIRESTORE_DATABASE") or "(default)")

    def _rows(self, q: Any) -> list[dict[str, Any]]:
        return [{"id": d.id, **(d.to_dict() or {})} for d in q.stream()]

    def list_bootstrap(self) -> dict[str, Any]:
        desc = self._fs.Query.DESCENDING
        active = self._rows(self.db.collection("cards").where("status", "in", ["open", "executing"]).limit(100))
        recent = self._rows(self.db.collection("cards").order_by("updated_at", direction=desc).limit(40))
        by_id = {c["id"]: c for c in recent}
        by_id.update({c["id"]: c for c in active})
        cards = sorted(by_id.values(), key=lambda c: str(c.get("updated_at") or ""), reverse=True)[:100]
        chat = list(reversed(self._rows(self.db.collection("chat").order_by("created_at", direction=desc).limit(60))))
        rules = self._rows(self.db.collection("rules").limit(200))
        activity = self._rows(self.db.collection("activity").order_by("ts", direction=desc).limit(80))
        stopps = self._rows(self.db.collection("stopps").limit(20))
        hdoc = self.db.collection("system").document("health").get()
        return {"cards": cards, "chat": chat, "rules": rules, "activity": activity, "stopps": stopps, "health": hdoc.to_dict() if hdoc.exists else {}}

    def list_stopps(self) -> list[dict[str, Any]]:
        try:
            return self._rows(self.db.collection("stopps").limit(20))
        except Exception as exc:
            raise StoreError(f"stopps read failed: {exc}") from exc

    def get_doc(self, col: str, doc_id: str) -> dict[str, Any] | None:
        snap = self.db.collection(col).document(doc_id).get()
        return {"id": snap.id, **(snap.to_dict() or {})} if snap.exists else None

    def set_doc(self, col: str, doc_id: str, data: dict[str, Any]) -> None:
        self.db.collection(col).document(doc_id).set({k: v for k, v in data.items() if k != "id"})

    def update_doc(self, col: str, doc_id: str, patch: dict[str, Any]) -> None:
        self.db.collection(col).document(doc_id).set({k: v for k, v in patch.items() if k != "id"}, merge=True)

    def delete_doc(self, col: str, doc_id: str) -> None:
        self.db.collection(col).document(doc_id).delete()

    def approve_card_tx(
        self, cid: str, *, expected_version: str, user: str, now_s: str,
        allowed_drive_folders: set[str], stops: set[str],
    ) -> tuple[int, dict[str, Any]]:
        card_ref = self.db.collection("cards").document(cid)
        q_ref = self.db.collection("queue").document(f"card-{cid}")

        @self._fs.transactional
        def _tx(tx: Any) -> tuple[int, dict[str, Any]]:
            csnap = card_ref.get(transaction=tx)
            if not csnap.exists:
                return 404, {"error": "card_not_found"}
            card = csnap.to_dict() or {}
            if str(card.get("status") or "") != "open":
                return 409, {"error": f"card_not_open:{card.get('status')}"}
            if not expected_version or str(card.get("action_version") or "") != expected_version:
                return 409, {"error": "action_version_mismatch"}
            canonical, err = validate_action(card.get("action") or {}, allowed_drive_folders=allowed_drive_folders)
            if err or canonical is None:
                return 400, {"error": f"invalid_action:{err}"}
            if action_version(canonical) != expected_version:
                return 409, {"error": "action_version_mismatch"}
            scope = str(card.get("scope") or card.get("source") or "all").strip().lower() or "all"
            src_scope = str(card.get("source") or "").strip().lower()
            if is_stopped(stops, scope) or (src_scope and is_stopped(stops, src_scope)) or any(is_stopped(stops, sc) for sc in required_scopes_for_action(canonical)):
                return 423, {"error": "not_aus_active"}
            if q_ref.get(transaction=tx).exists:
                return 409, {"error": "queue_job_exists"}
            tx.update(card_ref, {"status": "executing", "approved_by": user, "updated_at": now_s})
            tx.create(q_ref, _approved_queue_doc(cid, canonical, scope, now_s))
            return 200, {"ok": True, "card_id": cid, "queue_id": f"card-{cid}"}

        return _tx(self.db.transaction())

    def reject_card_tx(self, cid: str, *, user: str, note: str, now_s: str) -> tuple[int, dict[str, Any]]:
        card_ref = self.db.collection("cards").document(cid)

        @self._fs.transactional
        def _tx(tx: Any) -> tuple[int, dict[str, Any]]:
            csnap = card_ref.get(transaction=tx)
            if not csnap.exists:
                return 404, {"error": "card_not_found"}
            card = csnap.to_dict() or {}
            if str(card.get("status") or "") != "open":
                return 409, {"error": f"card_not_open:{card.get('status')}"}
            tx.update(card_ref, {"status": "rejected", "rejected_by": user, "result_note": note[:240], "updated_at": now_s})
            return 200, {"ok": True, "card_id": cid}

        return _tx(self.db.transaction())

    def apply_patch_tx(self, mid: str, *, now_s: str, allowed_drive_folders: set[str]) -> tuple[int, dict[str, Any]]:
        msg_ref = self.db.collection("chat").document(mid)
        msnap = msg_ref.get()
        if not msnap.exists:
            return 404, {"error": "chat_not_found"}
        cid = str((msnap.to_dict() or {}).get("card_id") or "").strip()
        if not is_safe_doc_id(cid):
            return 400, {"error": "invalid_card_id"}
        card_ref = self.db.collection("cards").document(cid)

        @self._fs.transactional
        def _tx(tx: Any) -> tuple[int, dict[str, Any]]:
            m = msg_ref.get(transaction=tx).to_dict() or {}
            if str(m.get("card_id") or "").strip() != cid:
                return 409, {"error": "card_id_mismatch"}
            if m.get("patch_applied") is True:
                return 409, {"error": "patch_already_applied"}
            patch, base_ver = m.get("proposed_patch"), str(m.get("base_action_version") or "").strip()
            if not isinstance(patch, dict) or not base_ver:
                return 400, {"error": "no_proposed_patch"}
            csnap = card_ref.get(transaction=tx)
            if not csnap.exists:
                return 404, {"error": "card_not_found"}
            card = csnap.to_dict() or {}
            if str(card.get("status") or "") != "open":
                return 409, {"error": f"card_not_open:{card.get('status')}"}
            if str(card.get("action_version") or "") != base_ver:
                return 409, {"error": "action_version_mismatch"}
            patched, err = validate_action_patch(card.get("action") or {}, patch, allowed_drive_folders=allowed_drive_folders)
            if err or patched is None:
                return 400, {"error": f"invalid_patch:{err}"}
            new_ver = action_version(patched)
            tx.update(card_ref, {"action": patched, "action_version": new_ver, "updated_at": now_s})
            tx.update(msg_ref, {"patch_applied": True, "applied_action_version": new_ver, "updated_at": now_s})
            return 200, {"ok": True, "card_id": cid, "action_version": new_ver, "action": patched}

        return _tx(self.db.transaction())


def _default_google_verifier(credential: str, client_id: str) -> dict[str, Any]:
    from google.auth.transport import requests as grequests  # type: ignore[import-untyped]
    from google.oauth2 import id_token  # type: ignore[import-untyped]
    return dict(id_token.verify_oauth2_token(credential, grequests.Request(), client_id))


def make_webpush_sender(vapid_private_key: str, vapid_subject: str) -> Callable[[dict[str, Any], str, str], bool]:
    """Build production pywebpush sender; returns False when a subscription is dead (404/410)."""
    def _send(sub: dict[str, Any], title: str, body: str) -> bool:
        from pywebpush import WebPushException, webpush  # type: ignore[import-untyped]
        payload = json.dumps({"title": title, "body": body}, ensure_ascii=False)
        try:
            webpush(subscription_info={"endpoint": sub["endpoint"], "keys": sub.get("keys") or {}},
                    data=payload, vapid_private_key=vapid_private_key, vapid_claims={"sub": vapid_subject}, ttl=3600)
            return True
        except WebPushException as exc:
            status = getattr(getattr(exc, "response", None), "status_code", 0)
            if status in (404, 410):
                return False
            raise
    return _send


class BoardApp:
    """Zero-Flask WSGI application for Octo Slim Board."""

    def __init__(
        self, store: Any, *, secret: bytes, allowed_emails: set[str], google_client_id: str = "",
        canonical_url: str = "", allowed_drive_folders: set[str] | None = None, vapid_public_key: str = "",
        google_verifier: Callable[[str, str], dict[str, Any]] = _default_google_verifier,
        push_sender: Callable[[dict[str, Any], str, str], Any] | None = None,
        clock: Callable[[], str] = now_iso, mono_clock: Callable[[], float] = time.monotonic,
        static_dir: pathlib.Path = STATIC_DIR,
    ):
        if not secret:
            raise RuntimeError("SESSION_SECRET must not be empty")
        self.store, self.secret = store, secret
        self.allowed_emails = {e.strip().lower() for e in allowed_emails if e.strip()}
        self.google_client_id, self.canonical_url = google_client_id.strip(), canonical_url.rstrip("/")
        self.allowed_drive_folders, self.vapid_public_key = set(allowed_drive_folders or set()), vapid_public_key.strip()
        self.google_verifier, self.push_sender = google_verifier, push_sender
        self.clock, self.mono_clock, self.static_dir = clock, mono_clock, static_dir
        self._cache_lock = threading.Lock()
        self._bootstrap_cache: tuple[float, bytes, str] | None = None

    def _clear_cache(self) -> None:
        with self._cache_lock:
            self._bootstrap_cache = None

    def sign_session(self, email: str) -> str:
        body = f"{email.lower()}|{int(time.time()) + SESSION_TTL_S}".encode("utf-8")
        mac = hmac.new(self.secret, body, hashlib.sha256).digest()
        return base64.urlsafe_b64encode(body).decode() + "." + base64.urlsafe_b64encode(mac).decode()

    def verify_session(self, token: str) -> str | None:
        try:
            b64body, b64mac = token.split(".", 1)
            body = base64.urlsafe_b64decode(b64body)
            if not hmac.compare_digest(base64.urlsafe_b64decode(b64mac), hmac.new(self.secret, body, hashlib.sha256).digest()):
                return None
            who, exp = body.decode("utf-8").rsplit("|", 1)
            return who if int(exp) > time.time() and who.lower() in self.allowed_emails else None
        except Exception:
            return None

    def _parse_request(self, environ: dict[str, Any]) -> tuple[Req | None, tuple[int, dict[str, str], bytes] | None]:
        method, path = str(environ.get("REQUEST_METHOD") or "GET").upper(), str(environ.get("PATH_INFO") or "/")
        query = urllib.parse.parse_qs(str(environ.get("QUERY_STRING") or ""))
        headers = {k[5:].replace("_", "-").lower(): str(v) for k, v in environ.items() if k.startswith("HTTP_")}
        if environ.get("CONTENT_TYPE"):
            headers["content-type"] = str(environ["CONTENT_TYPE"])
        cookies: dict[str, str] = {}
        if headers.get("cookie"):
            try:
                jar = http.cookies.SimpleCookie()
                jar.load(headers["cookie"])
                cookies = {k: m.value for k, m in jar.items()}
            except http.cookies.CookieError:
                cookies = {}
        try:
            clen = int(environ.get("CONTENT_LENGTH") or 0)
        except ValueError:
            clen = 0
        if clen < 0 or clen > MAX_BODY_BYTES:
            return None, self._json(413, {"error": "payload_too_large"})
        stream = environ.get("wsgi.input")
        body = stream.read(min(clen, MAX_BODY_BYTES + 1)) if (stream and clen > 0) else b""
        if len(body) > MAX_BODY_BYTES:
            return None, self._json(413, {"error": "payload_too_large"})
        scheme = headers.get("x-forwarded-proto") or str(environ.get("wsgi.url_scheme") or "https")
        host = headers.get("host") or str(environ.get("SERVER_NAME") or "")
        return Req(method, path, query, headers, cookies, body, scheme, host), None

    def _json(self, code: int, obj: Any, extra: dict[str, str] | None = None) -> tuple[int, dict[str, str], bytes]:
        raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        return code, {"Content-Type": "application/json; charset=utf-8", **(extra or {})}, raw

    def _json_body(self, req: Req) -> dict[str, Any] | None:
        if not req.body:
            return {}
        try:
            val = json.loads(req.body.decode("utf-8"))
            return val if isinstance(val, dict) else None
        except Exception:
            return None

    def _check_csrf(self, req: Req) -> bool:
        origin = req.headers.get("origin", "")
        if origin:
            return same_origin(origin, req.scheme, req.host)
        ref = req.headers.get("referer", "")
        ref_origin = "/".join(ref.split("/", 3)[:3]) if ref.startswith(("http://", "https://")) else ""
        return bool(ref_origin and same_origin(ref_origin, req.scheme, req.host))

    def _canonical_redirect(self, req: Req) -> str | None:
        if not self.canonical_url or req.method not in ("GET", "HEAD"):
            return None
        parsed = urllib.parse.urlparse(self.canonical_url)
        if parsed.netloc and req.host.lower() != parsed.netloc.lower():
            qs = urllib.parse.urlencode(req.query, doseq=True)
            return f"{self.canonical_url}{req.path}{('?' + qs) if qs else ''}"
        return None

    def _handle(self, req: Req) -> tuple[int, dict[str, str], bytes]:
        if req.path in ("/healthz", "/readyz", "/api/health") and req.method == "GET":
            return 200, {"Content-Type": "text/plain"}, b"ok"
        if target := self._canonical_redirect(req):
            return 308, {"Location": target}, b""
        if req.path == "/auth/google" and req.method == "POST":
            return self._handle_google_login(req)
        if req.path == "/api/push/notify" and req.method == "POST":
            return self._handle_push_notify(req)
        if req.method == "GET" and req.path in STATIC_ASSETS:
            return self._serve_static(req.path.lstrip("/"))

        user = self.verify_session(req.cookies.get(COOKIE_NAME, ""))
        if req.path == "/" and req.method == "GET":
            if not user:
                btn = GOOGLE_BTN % html.escape(self.google_client_id, quote=True) if self.google_client_id else "<p>Google Login nicht konfiguriert.</p>"
                return 200, {"Content-Type": "text/html; charset=utf-8"}, (LOGIN_HTML % btn).encode("utf-8")
            code, hdrs, data = self._serve_static("board.html")
            hdrs["X-Octo-Page"] = "1"
            return code, hdrs, data

        if req.method in ("POST", "PUT", "PATCH", "DELETE") and (req.path.startswith("/api/") or req.path == "/logout"):
            if not self._check_csrf(req):
                return self._json(403, {"error": "csrf_origin_mismatch"})
        if not user:
            return self._json(401, {"error": "unauthenticated"})
        if req.path == "/logout" and req.method == "POST":
            return 200, {"Content-Type": "application/json", "Set-Cookie": f"{COOKIE_NAME}=; Max-Age=0; Path=/; HttpOnly; Secure; SameSite=Lax"}, b'{"ok":true}'

        res = self._route_api(req, user)
        if req.method not in ("GET", "HEAD", "OPTIONS") and req.path != "/api/push/subscribe" and res[0] < 400:
            self._clear_cache()
        return res

    def _route_api(self, req: Req, user: str) -> tuple[int, dict[str, str], bytes]:
        if req.path == "/api/bootstrap" and req.method == "GET":
            return self._handle_bootstrap(req)
        if req.path == "/api/chat" and req.method == "POST":
            return self._handle_chat_post(req, user)
        if req.path == "/api/stopps" and req.method == "POST":
            return self._handle_stopps(req, user)
        if req.path == "/api/push/subscribe" and req.method == "POST":
            return self._handle_push_subscribe(req)
        if m := re.fullmatch(r"/api/cards/([^/]+)/(approve|reject)", req.path):
            return self._handle_card_action(req, m.group(1), m.group(2), user) if req.method == "POST" else self._json(405, {"error": "method_not_allowed"})
        if m := re.fullmatch(r"/api/chat/([^/]+)/apply-patch", req.path):
            return self._handle_apply_patch(m.group(1)) if req.method == "POST" else self._json(405, {"error": "method_not_allowed"})
        if m := re.fullmatch(r"/api/rules/([^/]+)(?:/toggle)?", req.path):
            return self._handle_rule(req, m.group(1))
        return self._json(404, {"error": "not_found"})

    def _handle_google_login(self, req: Req) -> tuple[int, dict[str, str], bytes]:
        if not self.google_client_id:
            return self._json(503, {"error": "google_login_not_configured"})
        cred = (urllib.parse.parse_qs(req.body.decode("utf-8", "replace")).get("credential") or [""])[0]
        if not cred:
            return self._json(400, {"error": "missing_credential"})
        try:
            info = self.google_verifier(cred, self.google_client_id)
        except Exception:
            return self._json(403, {"error": "invalid_id_token"})
        email = str(info.get("email") or "").strip().lower()
        if info.get("email_verified") is not True or email not in self.allowed_emails:
            return self._json(403, {"error": "email_not_allowed"})
        cookie = f"{COOKIE_NAME}={self.sign_session(email)}; Max-Age={SESSION_TTL_S}; Path=/; HttpOnly; Secure; SameSite=Lax"
        return 302, {"Location": "/", "Set-Cookie": cookie}, b""

    def _handle_bootstrap(self, req: Req) -> tuple[int, dict[str, str], bytes]:
        now_m = self.mono_clock()
        with self._cache_lock:
            entry = self._bootstrap_cache if (self._bootstrap_cache and self._bootstrap_cache[0] > now_m) else None
        if entry is None:
            try:
                data = self.store.list_bootstrap()
            except Exception as exc:
                return self._json(503, {"error": f"store_unavailable:{str(exc)[:120]}"})
            payload = {**data, "vapid_public_key": self.vapid_public_key}
            raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            etag = etag_of(raw)
            with self._cache_lock:
                self._bootstrap_cache = (now_m + BOOTSTRAP_TTL_S, raw, etag)
        else:
            _, raw, etag = entry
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

    def _handle_card_action(self, req: Req, cid: str, verb: str, user: str) -> tuple[int, dict[str, str], bytes]:
        if not is_safe_doc_id(cid) or not is_safe_doc_id(f"card-{cid}"):
            return self._json(400, {"error": "invalid_card_id"})
        body = self._json_body(req)
        if body is None:
            return self._json(400, {"error": "invalid_json"})
        if verb == "reject":
            code, payload = self.store.reject_card_tx(cid, user=user, note=sanitize_text(body.get("note", ""), 240), now_s=self.clock())
            return self._json(code, payload)
        stops, stop_err = self._check_global_stop()
        if stop_err or stops is None:
            return stop_err or self._json(503, {"error": "stopps_unreadable_fail_closed"})
        expected_ver = str(body.get("action_version") or "").strip()
        if not expected_ver:
            return self._json(400, {"error": "missing_action_version"})
        code, payload = self.store.approve_card_tx(
            cid, expected_version=expected_ver, user=user, now_s=self.clock(),
            allowed_drive_folders=self.allowed_drive_folders, stops=stops,
        )
        return self._json(code, payload)

    def _handle_chat_post(self, req: Req, user: str) -> tuple[int, dict[str, str], bytes]:
        _, stop_err = self._check_global_stop()
        if stop_err:
            return stop_err
        body = self._json_body(req)
        if body is None:
            return self._json(400, {"error": "invalid_json"})
        question = sanitize_text(body.get("question", ""), 4000)
        if not question:
            return self._json(400, {"error": "empty_question"})
        card_id = str(body.get("card_id") or "").strip()
        if card_id and not is_safe_doc_id(card_id):
            return self._json(400, {"error": "invalid_card_id"})
        now_s, mid = self.clock(), f"msg-{int(time.time())}-{uuid.uuid4().hex[:8]}"
        doc = {"question": question, "card_id": card_id, "status": "open", "user": user, "created_at": now_s, "updated_at": now_s}
        self.store.set_doc("chat", mid, doc)
        return self._json(200, {"ok": True, "id": mid, **doc})

    def _handle_apply_patch(self, mid: str) -> tuple[int, dict[str, str], bytes]:
        if not is_safe_doc_id(mid):
            return self._json(400, {"error": "invalid_chat_id"})
        code, payload = self.store.apply_patch_tx(mid, now_s=self.clock(), allowed_drive_folders=self.allowed_drive_folders)
        return self._json(code, payload)

    def _handle_rule(self, req: Req, rid: str) -> tuple[int, dict[str, str], bytes]:
        if not is_safe_doc_id(rid):
            return self._json(400, {"error": "invalid_rule_id"})
        if req.method == "DELETE" and req.path == f"/api/rules/{rid}":
            self.store.delete_doc("rules", rid)
            return self._json(200, {"ok": True, "rule_id": rid})
        if req.method != "POST" or not req.path.endswith("/toggle"):
            return self._json(405, {"error": "method_not_allowed"})
        body = self._json_body(req)
        if body is None:
            return self._json(400, {"error": "invalid_json"})
        rule = self.store.get_doc("rules", rid)
        if not rule:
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
                if str(rule.get("action_type") or "") not in AUTO_ELIGIBLE_OPS:
                    return self._json(400, {"error": "rule_action_type_not_auto_eligible"})
                if str(rule.get("scope") or "").strip().lower() not in VALID_RULE_SCOPES:
                    return self._json(400, {"error": "invalid_rule_scope"})
                if is_blind_sender_rule(str(rule.get("text") or "")):
                    return self._json(400, {"error": "blind_sender_rule_forbidden"})
            patch["auto"] = body["auto"]
        self.store.update_doc("rules", rid, patch)
        return self._json(200, {"ok": True, "rule_id": rid, **patch})

    def _handle_stopps(self, req: Req, user: str) -> tuple[int, dict[str, str], bytes]:
        body = self._json_body(req)
        if body is None:
            return self._json(400, {"error": "invalid_json"})
        scope = str(body.get("scope") or "all").strip().lower()
        if scope not in STOP_SCOPES:
            return self._json(400, {"error": "invalid_stop_scope"})
        if not isinstance(body.get("active"), bool):
            return self._json(400, {"error": "invalid_active_bool"})
        doc = {"scope": scope, "active": body["active"], "updated_at": self.clock(), "updated_by": user}
        self.store.set_doc("stopps", scope, doc)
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
        expected = hmac.new(self.secret, b"notify", hashlib.sha256).hexdigest()
        if not got or not hmac.compare_digest(got, expected):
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

    def _serve_static(self, rel: str) -> tuple[int, dict[str, str], bytes]:
        target = (self.static_dir / rel).resolve()
        if not str(target).startswith(str(self.static_dir.resolve()) + os.sep) or not target.is_file():
            return self._json(404, {"error": "asset_not_found"})
        ctype = "application/manifest+json" if target.suffix == ".webmanifest" else (mimetypes.guess_type(target.name)[0] or "application/octet-stream")
        hdrs = {"Content-Type": ctype}
        if target.suffix in (".css", ".js", ".png", ".webmanifest"):
            hdrs["Cache-Control"] = "public, max-age=300"
        return 200, hdrs, target.read_bytes()

    def _security_headers(self, hdrs: dict[str, str]) -> list[tuple[str, str]]:
        out = {
            "Cache-Control": "no-store", **hdrs,
            "Strict-Transport-Security": "max-age=31536000; includeSubDomains",
            "X-Frame-Options": "DENY", "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer", "Content-Security-Policy": CSP_HEADER,
        }
        return list(out.items())

    def __call__(self, environ: dict[str, Any], start_response: Callable[..., Any]) -> list[bytes]:
        req, err_resp = self._parse_request(environ)
        code, hdrs, body = err_resp if err_resp is not None else self._handle(req)  # type: ignore[arg-type]
        start_response(STATUS_TEXT.get(code, f"{code} Error"), self._security_headers(hdrs))
        return [body]


def create_app(store: Any | None = None) -> BoardApp:
    secret = os.environ.get("SESSION_SECRET", "").encode("utf-8")
    allowed = {e.strip().lower() for e in re.split(r"[\s,]+", os.environ.get("ALLOWED_EMAILS", "")) if e.strip()}
    folders = {f.strip() for f in re.split(r"[\s,]+", os.environ.get("ALLOWED_DRIVE_FOLDERS", "")) if f.strip()}
    vapid_pub = os.environ.get("VAPID_PUBLIC_KEY", "").strip()
    vapid_priv = os.environ.get("VAPID_PRIVATE_KEY", "").strip()
    vapid_sub = os.environ.get("VAPID_SUBJECT", "").strip() or (f"mailto:{next(iter(sorted(allowed)))}" if allowed else "mailto:admin@example.invalid")
    sender = make_webpush_sender(vapid_priv, vapid_sub) if (vapid_priv and vapid_pub) else None
    return BoardApp(
        store or FirestoreBoardStore(), secret=secret, allowed_emails=allowed,
        google_client_id=os.environ.get("GOOGLE_CLIENT_ID", ""),
        canonical_url=os.environ.get("CANONICAL_URL", ""),
        allowed_drive_folders=folders, vapid_public_key=vapid_pub, push_sender=sender,
    )


if os.environ.get("SESSION_SECRET"):
    app = create_app()
