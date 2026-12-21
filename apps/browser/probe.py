#!/usr/bin/env python3
"""apps/browser/probe.py: Optional stdlib-only CDP browser session probe & tab opener for Octo Slim.

Lives outside the core budget (ARCHITECTURE.md Principle 7) and writes live browser
session state strictly into SQLite (`system/browser_status` + `system/inventory`, Principle 1).
Zero third-party packages, zero secret/cookie values stored or printed, loopback CDP only.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import pathlib
import re
import socket
import struct
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Any, Callable

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
if str(REPO_ROOT / "core") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "core"))

from octo_preflight import publish_inventory, safe_target_url, scrub_secret  # noqa: E402
from octo_store import OctoStore  # noqa: E402

DEFAULT_CDP_URL = "http://127.0.0.1:9222"
DEFAULT_RDP_URL = "https://remotedesktop.google.com/access"
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
SAFE_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,39}$")
DEFAULT_LOGIN_PATTERNS = (
    "accounts.google.com",
    "/login",
    "/signin",
    "/sign-in",
    "/auth/",
    "servicelogin",
    "/about",
    "/trynow",
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _safe_cdp_url(raw: str) -> str:
    s = str(raw or DEFAULT_CDP_URL).strip().rstrip("/")
    try:
        p = urllib.parse.urlsplit(s)
        host = (p.hostname or "").lower()
        port = p.port or (443 if p.scheme == "https" else 80)
    except ValueError:
        return ""
    if p.scheme != "http" or host not in LOOPBACK_HOSTS or not (1 <= port <= 65535):
        return ""
    return f"http://[{host}]:{port}" if ":" in host else f"http://{host}:{port}"


def _safe_https_url(raw: str) -> str:
    s = str(raw or "").strip()
    if not s or any(c.isspace() for c in s):
        return ""
    try:
        p = urllib.parse.urlsplit(s)
    except ValueError:
        return ""
    if p.scheme.lower() != "https" or not p.hostname:
        return ""
    return s


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        return None


def _cdp_http(cdp_url: str, path: str, *, method: str = "GET", timeout: float = 3.0) -> Any:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirectHandler())
    req = urllib.request.Request(f"{cdp_url}{path}", method=method)
    with opener.open(req, timeout=timeout) as resp:
        body = resp.read().decode("utf-8", "replace")
    return json.loads(body) if body.strip().startswith(("{", "[")) else body


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(min(65536, n - len(buf)))
        if not chunk:
            raise OSError("ws_closed")
        buf.extend(chunk)
    return bytes(buf)


def _ws_read_frame(sock: socket.socket) -> tuple[int, bytes]:
    hdr = _recv_exact(sock, 2)
    opcode = hdr[0] & 0x0F
    length = hdr[1] & 0x7F
    if length == 126:
        length = struct.unpack("!H", _recv_exact(sock, 2))[0]
    elif length == 127:
        length = struct.unpack("!Q", _recv_exact(sock, 8))[0]
    if length > 8 * 1024 * 1024:
        raise OSError("ws_frame_too_large")
    return opcode, _recv_exact(sock, length)


def _ws_send_text(sock: socket.socket, text: str) -> None:
    payload = text.encode("utf-8")
    mask = os.urandom(4)
    header = bytearray([0x81])
    n = len(payload)
    if n < 126:
        header.append(0x80 | n)
    elif n < 65536:
        header.append(0x80 | 126)
        header.extend(struct.pack("!H", n))
    else:
        header.append(0x80 | 127)
        header.extend(struct.pack("!Q", n))
    header.extend(mask)
    masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    sock.sendall(bytes(header) + masked)


_ACCOUNT_EXTRACT_JS = r"""(() => {
  const emailRe = /[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}/g;
  const skipRe = /^(?:no-?reply|support|help|info|privacy|legal|abuse|security|postmaster|admin|hello|contact)@|@(?:example\.|sentry\.|w3\.org|schema\.org)|\.(?:png|jpe?g|svg|webp|gif|ico)$/i;
  const cleanEmails = (s) => [...new Set((String(s || "").match(emailRe) || []).map((e) => e.trim()))].filter((e) => e.length <= 120 && !skipRe.test(e));
  const accKw = /google[\s-]?account|google[\s-]?konto|account|konto|profil|profile|signed in|angemeldet/i;
  let fallbackAttrEmail = "";
  let accountHandle = "";
  const nodes = document.querySelectorAll("[aria-label],[title],a,button,img,[role='button']");
  const limit = Math.min(nodes.length, 400);
  for (let i = 0; i < limit; i++) {
    const el = nodes[i];
    for (const attr of ["aria-label", "title", "alt"]) {
      const v = (el.getAttribute(attr) || "").replace(/\s+/g, " ").trim();
      if (!v || v.length > 260) continue;
      if (v.includes("@")) {
        const ems = cleanEmails(v);
        if (ems.length) {
          if (accKw.test(v)) return ems[0];
          if (!fallbackAttrEmail) fallbackAttrEmail = ems[0];
        }
      }
      if (!accountHandle) {
        const mh = v.match(/^([A-Za-z0-9._-]{3,48})\s+Mein Benutzerkonto$/i);
        if (mh) accountHandle = mh[1];
      }
    }
  }
  if (fallbackAttrEmail) return fallbackAttrEmail;
  if (accountHandle) return accountHandle;
  try {
    const scSet = new Set();
    const jsonEmailRe = /(?:\\?"(?:email|user_?email|account_?email)\\?"\s*:\s*\\?")([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})/gi;
    const sn = Math.min(document.scripts.length || 0, 60);
    for (let i = 0; i < sn; i++) {
      const t = document.scripts[i].textContent || "";
      if (!t || t.length > 262144 || !t.includes("@")) continue;
      jsonEmailRe.lastIndex = 0;
      let m;
      while ((m = jsonEmailRe.exec(t)) !== null) {
        for (const em of cleanEmails(m[1])) scSet.add(em.toLowerCase());
        if (scSet.size > 1) break;
      }
      if (scSet.size > 1) break;
    }
    if (scSet.size === 1) return [...scSet][0];
  } catch (e) {}
  try {
    const lsSet = new Set();
    const n = Math.min(localStorage.length || 0, 40);
    for (let i = 0; i < n; i++) {
      const k = localStorage.key(i);
      const raw = String(localStorage.getItem(k) || "");
      if (!raw || raw.length > 32768 || !raw.includes("@")) continue;
      for (const em of cleanEmails(raw)) lsSet.add(em.toLowerCase());
      if (lsSet.size > 1) break;
    }
    if (lsSet.size === 1) return [...lsSet][0];
  } catch (e) {}
  try {
    const nav = document.querySelector("ytcp-navigation-drawer");
    const ent = document.querySelector("#entity-name");
    const ch = String((ent && ent.textContent) || (nav && (nav.entityName || (nav.model && nav.model.entityName))) || "").replace(/\s+/g, " ").trim();
    if (ch && ch.length <= 60) return ch;
  } catch (e) {}
  return "";
})()"""


def _sanitize_account(raw: Any) -> str:
    s = re.sub(r"[\r\n\t]+", " ", str(raw or "")).strip()
    if not s:
        return ""
    cleaned = scrub_secret(s, 120)
    if not cleaned or cleaned == "[REDACTED]":
        return ""
    return cleaned if ("@" in cleaned or len(cleaned) <= 60) else ""


def _ws_cdp_call(
    ws_url: str,
    method: str,
    params: dict[str, Any] | None = None,
    *,
    timeout: float = 3.0,
) -> dict[str, Any] | None:
    """Execute one CDP JSON-RPC call over a loopback WebSocket."""
    try:
        p = urllib.parse.urlsplit(str(ws_url or ""))
        host = (p.hostname or "").lower()
        port = p.port or 80
        path = p.path or "/"
    except ValueError:
        return None
    if p.scheme != "ws" or host not in LOOPBACK_HOSTS:
        return None
    host_hdr = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
    key = base64.b64encode(os.urandom(16)).decode("ascii")
    expected = base64.b64encode(
        hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()
    ).decode("ascii")
    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            sock.settimeout(timeout)
            req = (
                f"GET {path} HTTP/1.1\r\n"
                f"Host: {host_hdr}\r\n"
                f"Upgrade: websocket\r\n"
                f"Connection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {key}\r\n"
                f"Sec-WebSocket-Version: 13\r\n\r\n"
            )
            sock.sendall(req.encode("ascii"))
            resp = b""
            while b"\r\n\r\n" not in resp and len(resp) < 8192:
                chunk = sock.recv(1024)
                if not chunk:
                    break
                resp += chunk
            if expected.encode("ascii") not in resp:
                return None
            payload: dict[str, Any] = {"id": 1, "method": method}
            if params:
                payload["params"] = params
            _ws_send_text(sock, json.dumps(payload))
            for _ in range(15):
                op, raw = _ws_read_frame(sock)
                if op != 1:
                    continue
                msg = json.loads(raw.decode("utf-8", "replace"))
                if msg.get("id") == 1:
                    res = msg.get("result")
                    return res if isinstance(res, dict) else {}
    except Exception:
        return None
    return None


def cdp_get_cookie_meta(ws_url: str, *, timeout: float = 3.0) -> list[dict[str, Any]] | None:
    """Fetch ONLY cookie metadata (domain, name, expires) via loopback CDP WebSocket — never values."""
    res = _ws_cdp_call(ws_url, "Storage.getCookies", timeout=timeout)
    if res is None:
        return None
    cookies = res.get("cookies") or []
    return [
        {
            "domain": str(c.get("domain") or "").lower(),
            "name": str(c.get("name") or ""),
            "expires": float(c.get("expires") or -1),
        }
        for c in cookies
        if isinstance(c, dict) and c.get("name")
    ]


def cdp_extract_account(ws_url: str, *, timeout: float = 2.5) -> str:
    """Read-only DOM account label/email extraction from a loopback CDP page tab — zero secrets."""
    if not ws_url:
        return ""
    res = _ws_cdp_call(
        ws_url,
        "Runtime.evaluate",
        {"expression": _ACCOUNT_EXTRACT_JS, "returnByValue": True},
        timeout=timeout,
    )
    if not isinstance(res, dict):
        return ""
    val = (res.get("result") or {}).get("value") if isinstance(res.get("result"), dict) else ""
    return _sanitize_account(val)


def normalize_sites(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    inv = cfg.get("inventory") if isinstance(cfg.get("inventory"), dict) else {}
    default_cdp = _safe_cdp_url(str(inv.get("cdp_url") or DEFAULT_CDP_URL)) or DEFAULT_CDP_URL
    raw_sites = inv.get("browser_sites") if isinstance(inv.get("browser_sites"), list) else []
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in raw_sites:
        if not isinstance(item, dict):
            continue
        url = _safe_https_url(str(item.get("url") or ""))
        if not url:
            continue
        host = (urllib.parse.urlsplit(url).hostname or "").lower()
        raw_id = str(item.get("id") or host).strip().lower()
        sid = re.sub(r"[^a-z0-9._-]+", "-", raw_id).strip("-")[:40]
        if not sid or sid in seen or not SAFE_SLUG_RE.fullmatch(sid):
            continue
        seen.add(sid)
        mode = "on_demand" if str(item.get("mode") or "").strip().lower() == "on_demand" else "persistent"
        login_url = _safe_https_url(str(item.get("login_url") or "")) or url
        site_cdp = _safe_cdp_url(str(item.get("cdp_url") or "")) if item.get("cdp_url") else default_cdp
        out.append({
            "id": sid,
            "name": scrub_secret(item.get("name") or host, 80),
            "url": url,
            "login_url": login_url,
            "host": host,
            "mode": mode,
            "cdp_url": site_cdp or default_cdp,
            "profile": scrub_secret(item.get("profile") or "", 40),
            "account": scrub_secret(item.get("account") or "", 120),
            "login_url_patterns": [str(x).lower() for x in (item.get("login_url_patterns") or []) if isinstance(x, str) and x.strip()],
            "ready_url_patterns": [str(x).lower() for x in (item.get("ready_url_patterns") or []) if isinstance(x, str) and x.strip()],
            "cookie_domains": [str(x).lower() for x in (item.get("cookie_domains") or []) if isinstance(x, str) and x.strip()],
            "cookie_names": [str(x) for x in (item.get("cookie_names") or []) if isinstance(x, str) and x.strip()],
        })
    return out


def _host_matches(tab_url: str, site_host: str) -> bool:
    try:
        h = (urllib.parse.urlsplit(tab_url).hostname or "").lower()
    except ValueError:
        return False
    base = site_host.removeprefix("www.")
    return h == site_host or h == base or h.endswith("." + base)


def _is_login_url(url: str, extra_patterns: list[str]) -> bool:
    low = str(url or "").lower()
    patterns = list(DEFAULT_LOGIN_PATTERNS) + list(extra_patterns or [])
    return any(pat in low for pat in patterns)


def _has_required_cookie(site: dict[str, Any], cookies: list[dict[str, Any]] | None, now_ts: float) -> bool | None:
    doms = site.get("cookie_domains") or []
    names = site.get("cookie_names") or []
    if not doms or not names or cookies is None:
        return None
    name_set = set(names)
    for c in cookies:
        if c["name"] not in name_set:
            continue
        exp = float(c.get("expires") or -1)
        if exp > 0 and exp < now_ts:
            continue
        cd = c["domain"].lstrip(".")
        if any(cd == d.lstrip(".") or cd.endswith("." + d.lstrip(".")) for d in doms):
            return True
    return False


def _evaluate_tab_url(site: dict[str, Any], final_url: str) -> tuple[str, str]:
    if not final_url or final_url == "about:blank":
        return "needs_auth", "Page could not be loaded — check again"
    if _is_login_url(final_url, site.get("login_url_patterns") or []):
        return "needs_auth", "Login required — sign in via Open in VM Chrome"
    ready_pats = site.get("ready_url_patterns") or []
    if ready_pats and not any(pat in final_url.lower() for pat in ready_pats):
        return "needs_auth", "No active app state detected — check in VM Chrome"
    return "connected", "Active session in VM Chrome"


def _probe_single_site(
    site: dict[str, Any],
    *,
    cdp_url: str,
    open_tabs: list[dict[str, Any]],
    cookies: list[dict[str, Any]] | None,
    passive: bool,
    now_ts: float,
    checked_at: str,
    prev_account: str = "",
    account_extractor: Callable[[str], str] | None = None,
) -> dict[str, Any]:
    extract_acc = account_extractor or cdp_extract_account
    page_tabs = [t for t in open_tabs if isinstance(t, dict) and t.get("type") == "page"]
    matching = [t for t in page_tabs if _host_matches(str(t.get("url") or ""), site["host"])]
    if site["mode"] == "on_demand":
        for t in matching:
            st, det = _evaluate_tab_url(site, str(t.get("url") or ""))
            if st == "connected":
                acc = _sanitize_account(extract_acc(str(t.get("webSocketDebuggerUrl") or "")))
                return {
                    "status": "connected", "detail": "Active short-lived session in VM Chrome",
                    "account": acc, "target": safe_target_url(str(t.get("url") or site["url"])), "checked_at": checked_at,
                }
        return {
            "status": "on_demand", "detail": "Short-lived session — sign in via VM Chrome when needed",
            "account": "", "target": safe_target_url(site["url"]), "checked_at": checked_at,
        }

    cookie_ok = _has_required_cookie(site, cookies, now_ts)
    if cookie_ok is False:
        return {
            "status": "needs_auth", "detail": "Not logged in (no active browser session)",
            "account": "", "target": safe_target_url(site["url"]), "checked_at": checked_at,
        }

    if passive:
        if matching:
            st, det = _evaluate_tab_url(site, str(matching[0].get("url") or ""))
            acc = _sanitize_account(extract_acc(str(matching[0].get("webSocketDebuggerUrl") or "")) or prev_account) if st == "connected" else ""
            return {"status": st, "detail": det, "account": acc, "target": safe_target_url(site["url"]), "checked_at": checked_at}
        if cookie_ok is True:
            return {"status": "connected", "detail": "Browser session present", "account": _sanitize_account(prev_account), "target": safe_target_url(site["url"]), "checked_at": checked_at}
        return {"status": "needs_auth", "detail": "Not checked yet — click Check", "account": "", "target": safe_target_url(site["url"]), "checked_at": checked_at}

    tid = ""
    try:
        enc = urllib.parse.quote(site["url"], safe=":/?#[]@!$&()*+,;=")
        tab = _cdp_http(cdp_url, f"/json/new?{enc}", method="PUT", timeout=5.0)
        tid = str((tab or {}).get("id") or "")
        tab_ws = str((tab or {}).get("webSocketDebuggerUrl") or "")
        final_url = ""
        last_url = ""
        stable_ticks = 0
        deadline = time.monotonic() + 6.5
        while tid and time.monotonic() < deadline:
            time.sleep(0.5)
            tabs = _cdp_http(cdp_url, "/json/list", timeout=3.0)
            cur = next((t for t in (tabs if isinstance(tabs, list) else []) if t.get("id") == tid), None)
            if not cur:
                break
            if cur.get("webSocketDebuggerUrl"):
                tab_ws = str(cur.get("webSocketDebuggerUrl") or "")
            u = str(cur.get("url") or "")
            if u and u != "about:blank":
                final_url = u
                if u == last_url:
                    stable_ticks += 1
                    if stable_ticks >= 3:
                        break
                else:
                    last_url = u
                    stable_ticks = 0
        st, det = _evaluate_tab_url(site, final_url)
        acc = ""
        if st == "connected" and tab_ws:
            acc = _sanitize_account(extract_acc(tab_ws))
            for _ in range(3):
                if acc:
                    break
                time.sleep(0.8)
                acc = _sanitize_account(extract_acc(tab_ws))
        return {"status": st, "detail": det, "account": acc, "target": safe_target_url(site["url"]), "checked_at": checked_at}
    except Exception as exc:
        return {"status": "red", "detail": f"Probe error: {scrub_secret(exc, 80)}", "account": "", "target": safe_target_url(site["url"]), "checked_at": checked_at}
    finally:
        if tid:
            try:
                _cdp_http(cdp_url, f"/json/close/{tid}", timeout=2.0)
            except Exception:
                pass


def run_probe(
    cfg: dict[str, Any],
    store: OctoStore | None = None,
    *,
    site_id: str = "",
    passive: bool = False,
    publish: bool = True,
    account_extractor: Callable[[str], str] | None = None,
) -> tuple[int, dict[str, Any]]:
    inv = cfg.get("inventory") if isinstance(cfg.get("inventory"), dict) else {}
    cdp_url = _safe_cdp_url(str(inv.get("cdp_url") or DEFAULT_CDP_URL))
    if not cdp_url:
        return 1, {"ok": False, "error": "invalid_cdp_url"}
    sites = normalize_sites(cfg)
    target_sites = [s for s in sites if not site_id or s["id"] == site_id]
    if site_id and not target_sites:
        return 1, {"ok": False, "error": "browser_site_not_found"}
    checked_at = _now_iso()
    prev_doc = store.get_doc("system/browser_status") if store is not None else None
    merged_sites = dict(prev_doc.get("sites") or {}) if isinstance(prev_doc, dict) and isinstance(prev_doc.get("sites"), dict) else {}

    cdp_endpoints: list[str] = []
    for s in target_sites:
        u = str(s.get("cdp_url") or cdp_url)
        if u not in cdp_endpoints:
            cdp_endpoints.append(u)
    if not cdp_endpoints:
        cdp_endpoints = [cdp_url]

    cdp_cache: dict[str, dict[str, Any]] = {}
    browser_ver = ""
    for ep in cdp_endpoints:
        try:
            ver = _cdp_http(ep, "/json/version", timeout=2.0)
            ws_url = str((ver or {}).get("webSocketDebuggerUrl") or "") if isinstance(ver, dict) else ""
            bver = scrub_secret((ver or {}).get("Browser") or "", 60) if isinstance(ver, dict) else ""
            tabs_raw = _cdp_http(ep, "/json/list", timeout=2.5)
            cdp_cache[ep] = {
                "ok": True,
                "open_tabs": tabs_raw if isinstance(tabs_raw, list) else [],
                "cookies": cdp_get_cookie_meta(ws_url) if ws_url else None,
                "browser": bver,
            }
            if bver and not browser_ver:
                browser_ver = bver
        except Exception:
            cdp_cache[ep] = {"ok": False, "open_tabs": [], "cookies": None, "browser": ""}

    any_ready = any(c["ok"] for c in cdp_cache.values())
    all_ready = all(c["ok"] for c in cdp_cache.values())
    now_ts = time.time()
    for s in target_sites:
        ep = str(s.get("cdp_url") or cdp_url)
        ci = cdp_cache.get(ep) or {"ok": False}
        if not ci["ok"]:
            merged_sites[s["id"]] = {"status": "red", "detail": f"Chrome/CDP offline ({ep})", "account": "", "target": safe_target_url(s["url"]), "checked_at": checked_at}
            continue
        prev_s = merged_sites.get(s["id"]) if isinstance(merged_sites.get(s["id"]), dict) else {}
        prev_acc = str(prev_s.get("account") or "") if prev_s.get("status") == "connected" else ""
        merged_sites[s["id"]] = _probe_single_site(
            s, cdp_url=ep, open_tabs=ci["open_tabs"], cookies=ci["cookies"], passive=passive, now_ts=now_ts,
            checked_at=checked_at, prev_account=prev_acc, account_extractor=account_extractor,
        )
    doc = {"cdp_ready": any_ready, "cdp_url": cdp_url, "browser": browser_ver, "updated_at": checked_at, "sites": merged_sites}
    if store is not None and publish:
        store.set_doc("system/browser_status", doc)
        publish_inventory(store, cfg)
    if not any_ready:
        return 1, {"ok": False, "error": "chrome_cdp_offline", **doc}
    res: dict[str, Any] = {"ok": all_ready, **doc}
    if not all_ready:
        res["error"] = "chrome_cdp_partial_offline"
    if site_id:
        res["site"] = site_id
        res["result"] = merged_sites.get(site_id) or {}
    return (0 if all_ready else 1), res


def run_open(cfg: dict[str, Any], *, site_id: str) -> tuple[int, dict[str, Any]]:
    inv = cfg.get("inventory") if isinstance(cfg.get("inventory"), dict) else {}
    cdp_url = _safe_cdp_url(str(inv.get("cdp_url") or DEFAULT_CDP_URL))
    if not cdp_url:
        return 1, {"ok": False, "error": "invalid_cdp_url"}
    site = next((s for s in normalize_sites(cfg) if s["id"] == site_id), None)
    if not site:
        return 1, {"ok": False, "error": "browser_site_not_found"}
    cdp_url = str(site.get("cdp_url") or cdp_url)
    try:
        _cdp_http(cdp_url, "/json/version", timeout=2.0)
        tabs_raw = _cdp_http(cdp_url, "/json/list", timeout=2.5)
        open_tabs = tabs_raw if isinstance(tabs_raw, list) else []
    except Exception:
        return 1, {"ok": False, "error": "chrome_cdp_offline"}

    existing = next(
        (t for t in open_tabs if isinstance(t, dict) and t.get("type") == "page" and _host_matches(str(t.get("url") or ""), site["host"])),
        None,
    )
    try:
        if existing and existing.get("id"):
            tid = str(existing["id"])
        else:
            enc = urllib.parse.quote(site["login_url"], safe=":/?#[]@!$&()*+,;=")
            tab = _cdp_http(cdp_url, f"/json/new?{enc}", method="PUT", timeout=5.0)
            tid = str((tab or {}).get("id") or "")
        if tid:
            _cdp_http(cdp_url, f"/json/activate/{tid}", timeout=2.0)
    except Exception as exc:
        return 1, {"ok": False, "error": f"chrome_open_failed:{scrub_secret(exc, 60)}"}

    rdp = _safe_https_url(str(inv.get("remote_desktop_url") or DEFAULT_RDP_URL)) or DEFAULT_RDP_URL
    return 0, {
        "ok": True,
        "site": site["id"],
        "name": site["name"],
        "url": safe_target_url(site["login_url"]),
        "tab_id": tid,
        "remote_desktop_url": rdp,
    }


def _load_cfg(cfg_path: pathlib.Path) -> dict[str, Any]:
    try:
        raw = json.loads(cfg_path.read_text(encoding="utf-8")) if cfg_path.is_file() else {}
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="browser-probe")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_pr = sub.add_parser("probe")
    p_pr.add_argument("--site", default="")
    p_pr.add_argument("--passive", action="store_true")
    p_pr.add_argument("--publish", action="store_true")
    p_pr.add_argument("--goal-output", action="store_true")
    p_op = sub.add_parser("open")
    p_op.add_argument("--site", required=True)
    args = ap.parse_args(argv)

    cfg_path = pathlib.Path(os.environ.get("OCTO_CONFIG", "~/.config/octo/config.json")).expanduser()
    cfg = _load_cfg(cfg_path)
    if args.cmd == "open":
        rc, out = run_open(cfg, site_id=str(args.site or "").strip().lower())
        print(json.dumps(out, ensure_ascii=False))
        return rc

    store = OctoStore(config_path=str(cfg_path), db_path=cfg.get("db_path")) if args.publish else None
    rc, out = run_probe(
        cfg, store, site_id=str(args.site or "").strip().lower(),
        passive=bool(args.passive), publish=bool(args.publish),
    )
    if args.goal_output:
        if not out.get("cdp_ready") or not out.get("ok"):
            g = {"outcome": "RED", "summary": "Chrome/CDP unreachable — check browser on VM"}
        else:
            sites_m = out.get("sites") if isinstance(out.get("sites"), dict) else {}
            need = [k for k, v in sites_m.items() if isinstance(v, dict) and v.get("status") in ("needs_auth", "red")]
            ok_cnt = sum(1 for v in sites_m.values() if isinstance(v, dict) and v.get("status") == "connected")
            od_cnt = sum(1 for v in sites_m.values() if isinstance(v, dict) and v.get("status") == "on_demand")
            if need:
                g = {"outcome": "NEEDS_OWNER", "summary": f"Login required: {', '.join(sorted(need))} ({ok_cnt} ready, {od_cnt} on demand)"}
            else:
                g = {"outcome": "GREEN", "summary": f"{ok_cnt} persistent session(s) ready" + (f" · {od_cnt} on demand" if od_cnt else "")}
        print(json.dumps(g, ensure_ascii=False))
        return 0 if g["outcome"] != "RED" else 1
    print(json.dumps(out, ensure_ascii=False))
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
