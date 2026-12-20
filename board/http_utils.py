#!/usr/bin/env python3
"""board/http_utils.py: Pure HTTP/WSGI request, response, CSRF, ETag & login HTML helpers.

Layer 4 board helper (zero core action/worker/google/chat imports).
"""
from __future__ import annotations

import hashlib
import html
import http.cookies
import json
import re
import urllib.parse
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

COOKIE_NAME = "octo_sess"
SESSION_TTL_S = 30 * 24 * 3600
MAX_BODY_BYTES = 1024 * 1024
DATA_IMG_RE = re.compile(r"^data:image/(?:png|jpeg|webp);base64,[A-Za-z0-9+/=]+$")
MAX_ATTACHMENTS = 3
MAX_ATTACHMENT_TOTAL_CHARS = 600_000

STATIC_ASSETS = frozenset({
    "/manifest.webmanifest", "/sw.js", "/board.css", "/board.js", "/board-cal.js", "/board-chat.js", "/board-mcp.js", "/stt.js",
    "/icon-192.png", "/icon-512.png",
})
PUBLIC_PAGES: dict[str, str] = {
    "/manifest": "manifest.html",
    "/manifest/": "manifest.html",
}
STATUS_TEXT = {
    200: "200 OK", 206: "206 Partial Content", 302: "302 Found", 304: "304 Not Modified",
    400: "400 Bad Request", 401: "401 Unauthorized", 403: "403 Forbidden", 404: "404 Not Found",
    405: "405 Method Not Allowed", 409: "409 Conflict", 413: "413 Payload Too Large",
    415: "415 Unsupported Media Type", 416: "416 Range Not Satisfiable",
    423: "423 Locked", 429: "429 Too Many Requests", 500: "500 Internal Server Error",
    502: "502 Bad Gateway", 503: "503 Service Unavailable",
}
LOGIN_HTML = (
    '<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
    "<title>Octo. BOARD — Login</title><style>body{margin:0;min-height:100vh;display:grid;place-items:center;background:#f5f4f0;color:#111;"
    "font:15px/1.5 system-ui,-apple-system,sans-serif}.box{background:#fff;border:2px solid #111;box-shadow:6px 6px 0 #111;padding:28px 32px;"
    "text-align:center;max-width:360px;width:90%%}h1{font-size:22px;font-weight:900;letter-spacing:-.03em;margin:0 0 6px}h1 span{color:#e30613}"
    "p{color:#52525b;font-size:13px;margin:0 0 18px}form{display:grid;gap:10px}input{padding:10px 12px;border:2px solid #111;font:inherit}"
    "button{padding:10px 14px;border:2px solid #111;background:#111;color:#fff;font:700 14px/1 system-ui;cursor:pointer}.err{color:#b91c1c;font-weight:700}</style>"
    '<div class="box"><h1>Octo<span>.</span> BOARD</h1><p>Local Owner Login.</p>%s</div></html>'
)
LOGIN_FORM = (
    '%s<form method="POST" action="/auth/login">'
    '<input type="password" name="password" placeholder="Owner Password" autocomplete="current-password" autofocus required>'
    '<button type="submit">Sign In</button></form>'
)
CSP_HEADER = (
    "default-src 'self'; script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline'; font-src 'none'; frame-src 'none'; "
    "connect-src 'self'; "
    "media-src 'self' blob: data:; img-src 'self' data: blob:; frame-ancestors 'none'"
)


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


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sanitize_text(val: Any, max_len: int = 1000) -> str:
    if not isinstance(val, str):
        return ""
    bad = "\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069\ufeff"
    return "".join(ch for ch in val if ch in ("\n", "\t") or (ch.isprintable() and ch not in bad)).strip()[:max_len]


def sanitize_attachments(raw: Any) -> tuple[list[dict[str, str]], str | None]:
    if raw is None:
        return [], None
    if not isinstance(raw, list) or len(raw) > MAX_ATTACHMENTS:
        return [], "invalid_attachments_count"
    out: list[dict[str, str]] = []
    total = 0
    for item in raw:
        if not isinstance(item, dict):
            return [], "invalid_attachment_item"
        data_url = str(item.get("data_url") or "").strip()
        if not DATA_IMG_RE.fullmatch(data_url):
            return [], "invalid_attachment_image_format"
        total += len(data_url)
        if total > MAX_ATTACHMENT_TOTAL_CHARS:
            return [], "attachments_too_large"
        name = sanitize_text(item.get("name", "image.png"), 80) or "image.png"
        out.append({"name": name, "data_url": data_url})
    return out, None


def etag_of(body: bytes) -> str:
    return '"' + hashlib.sha256(body).hexdigest()[:32] + '"'


def etag_matches(header: str, etag: str) -> bool:
    return any(t.strip().removeprefix("W/") == etag for t in (header or "").split(","))


def _norm_host(proto: str, host: str) -> str:
    h = host.strip().lower()
    if proto == "https" and h.endswith(":443"):
        return h[:-4]
    if proto == "http" and h.endswith(":80"):
        return h[:-3]
    return h


def same_origin(origin: str, proto: str, host: str) -> bool:
    if not origin or not host or "://" not in origin:
        return False
    p = (proto or "http").split(",")[0].strip().lower()
    op, oh = origin.rstrip("/").lower().split("://", 1)
    return op == p and _norm_host(op, oh) == _norm_host(p, host)


def json_response(code: int, obj: Any, extra: dict[str, str] | None = None) -> tuple[int, dict[str, str], bytes]:
    raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return code, {"Content-Type": "application/json; charset=utf-8", **(extra or {})}, raw


def decode_json_body(req: Req) -> dict[str, Any] | None:
    if not req.body:
        return {}
    try:
        val = json.loads(req.body.decode("utf-8"))
        return val if isinstance(val, dict) else None
    except Exception:
        return None


def parse_wsgi_request(environ: dict[str, Any]) -> tuple[Req | None, tuple[int, dict[str, str], bytes] | None]:
    method = str(environ.get("REQUEST_METHOD") or "GET").upper()
    path = str(environ.get("PATH_INFO") or "/")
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
        return None, json_response(413, {"error": "payload_too_large"})
    stream = environ.get("wsgi.input")
    body = stream.read(min(clen, MAX_BODY_BYTES + 1)) if (stream and clen > 0) else b""
    if len(body) > MAX_BODY_BYTES:
        return None, json_response(413, {"error": "payload_too_large"})
    scheme = headers.get("x-forwarded-proto") or str(environ.get("wsgi.url_scheme") or "http")
    fwd_host = headers.get("x-forwarded-host", "").split(",")[0].strip()
    host = fwd_host or headers.get("host") or str(environ.get("SERVER_NAME") or "")
    return Req(method, path, query, headers, cookies, body, scheme, host), None


def check_csrf(req: Req) -> bool:
    origin = req.headers.get("origin", "")
    if origin:
        return same_origin(origin, req.scheme, req.host)
    ref = req.headers.get("referer", "")
    ref_origin = "/".join(ref.split("/", 3)[:3]) if ref.startswith(("http://", "https://")) else ""
    return bool(ref_origin and same_origin(ref_origin, req.scheme, req.host))


def cookie_attrs(req: Req, *, max_age: int) -> str:
    sec = "; Secure" if req.scheme.split(",")[0].strip().lower() == "https" else ""
    return f"Max-Age={max_age}; Path=/; HttpOnly{sec}; SameSite=Lax"


def render_login_html(password_hash: str, err_msg: str = "") -> bytes:
    if not password_hash:
        msg = "<p class='err'>No owner password configured. Run <code>python3 core/octo_setup.py init</code>.</p>"
        return (LOGIN_HTML % msg).encode("utf-8")
    err_html = f"<p class='err'>{html.escape(err_msg)}</p>" if err_msg else ""
    return (LOGIN_HTML % (LOGIN_FORM % err_html)).encode("utf-8")


def security_headers(hdrs: dict[str, str], *, is_https: bool) -> list[tuple[str, str]]:
    out = {
        "Cache-Control": "no-store", **hdrs,
        "X-Frame-Options": "DENY", "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "same-origin", "Content-Security-Policy": CSP_HEADER,
    }
    if is_https:
        out["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    return list(out.items())
