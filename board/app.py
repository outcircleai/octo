#!/usr/bin/env python3
"""Octo board on Cloud Run: page, database (Firestore) and recordings storage (Cloud Storage).

Access only through Google login (the ID token is verified, the e-mail must be in ALLOWED_EMAILS),
then a signed cookie. The page talks to Firestore through /api; Brain reads and
writes the same documents with core/octo-store.
"""
import base64
import hashlib
import hmac
import json
import os
import re
import time
import uuid
from datetime import datetime, timezone

from flask import Flask, abort, jsonify, make_response, redirect, request, send_from_directory
from google.cloud import firestore, storage

import actions
import approval_grant
import canonical
import card_grant
import exec_grant
import readcache
import yes_grant

app = Flask(__name__)
CACHE = readcache.ReadCache()   # short-lived answers for the page's polling reads; any write through this API clears it
CARDS = readcache.OpenFirst()   # the cards list: open cards read often, the whole collection seldom (see readcache.OpenFirst)
CARDS_MAX = 5000                # cards sent to the page at most (was 500 without an order: older cards would have gone missing unseen); an archive view is the next step
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
SECRET = os.environ["SESSION_SECRET"].encode()
CLIENT_ID = os.environ.get("GOOGLE_CLIENT_ID", "")
ALLOWED = {e.strip().lower() for e in re.split(r"[\s,]+", os.environ.get("ALLOWED_EMAILS", "")) if e.strip()}
BUCKET = os.environ["BUCKET"]
CANON = canonical.parse(os.environ.get("CANONICAL_URL", ""))   # official address; other hosts (the old *.run.app) are redirected there
CSP_EXTRA_IMG = " ".join(
    h for h in os.environ.get("CSP_IMG_HOSTS", "").split()
    if re.fullmatch(r"https://[a-z0-9.-]+", h)
)
def _load_stopps_cfg():
    raw = os.environ.get("STOPPS_B64", "").strip()
    if raw:
        try:
            items = json.loads(base64.b64decode(raw).decode("utf-8"))
            if isinstance(items, list):
                valid = [
                    {"name": str(x["name"]), "label": str(x["label"])}
                    for x in items
                    if isinstance(x, dict) and isinstance(x.get("name"), str) and isinstance(x.get("label"), str)
                    and re.fullmatch(r"[a-z0-9-]{1,40}", x["name"])
                ]
                if valid:
                    return valid[:6]
        except Exception:
            pass
    return [
        {"name": "all", "label": "Alle Aktionen"},
    ]
STOPPS_CFG = _load_stopps_cfg()
ENABLED_MODULES = [
    m.strip().lower()
    for m in re.split(r"[\s,]+", os.environ.get("ENABLED_MODULES", ""))
    if re.fullmatch(r"[a-z0-9-]{1,40}", m.strip().lower())
]
TTL = 30 * 24 * 3600
COOKIE = "tafel"
_ALLOWED_DG_HOSTS = {"api.deepgram.com", "api.eu.deepgram.com"}
_dg_env_host = os.environ.get("DEEPGRAM_HOST", "").strip().lower()
if _dg_env_host in _ALLOWED_DG_HOSTS:
    DG_HOST = _dg_env_host
elif os.environ.get("DEPLOY_REGION", "").strip().lower().startswith("europe-"):
    DG_HOST = "api.eu.deepgram.com"
else:
    DG_HOST = "api.deepgram.com"
db = firestore.Client()
_bucket = None


def bucket():
    global _bucket
    if _bucket is None:
        _bucket = storage.Client().bucket(BUCKET)
    return _bucket


def sign(who):
    body = f"{who}|{int(time.time()) + TTL}".encode()
    mac = hmac.new(SECRET, body, hashlib.sha256).digest()
    return base64.urlsafe_b64encode(body).decode() + "." + base64.urlsafe_b64encode(mac).decode()


def authed():
    try:
        b64body, b64mac = request.cookies.get(COOKIE, "").split(".", 1)
        body = base64.urlsafe_b64decode(b64body)
        if not hmac.compare_digest(base64.urlsafe_b64decode(b64mac), hmac.new(SECRET, body, hashlib.sha256).digest()):
            return None
        who, exp = body.decode().rsplit("|", 1)
        return who if int(exp) > time.time() and who.lower() in ALLOWED else None
    except Exception:
        return None


@app.before_request
def official_address():
    target = canonical.redirect_target(CANON, request.host, request.method, request.full_path)
    if target: return redirect(target, code=308)


@app.after_request
def harden(r):
    if request.method not in ("GET", "HEAD", "OPTIONS"): CACHE.clear(); CARDS.clear()      # the owner's own action (also a failed one) must show at once
    r.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    r.headers["X-Frame-Options"] = "DENY"
    r.headers["X-Content-Type-Options"] = "nosniff"
    r.headers["Referrer-Policy"] = "no-referrer"
    r.headers["Cache-Control"] = "no-store"
    r.headers["Content-Security-Policy"] = (
        "default-src 'self'; script-src 'self' 'unsafe-inline' https://accounts.google.com/gsi/client; "
        "style-src 'self' 'unsafe-inline' https://accounts.google.com/gsi/style; "
        "font-src 'none'; frame-src https://accounts.google.com/gsi/; "
        "connect-src 'self' https://accounts.google.com/gsi/ wss://api.deepgram.com wss://api.eu.deepgram.com wss://agent.deepgram.com; media-src 'self' blob: data:; "
        f"img-src 'self' data: blob: https://lh3.googleusercontent.com{(' ' + CSP_EXTRA_IMG) if CSP_EXTRA_IMG else ''}; frame-ancestors 'none'")
    return r


LOGIN = """<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>Octo</title><style>body{margin:0;min-height:100vh;display:grid;place-items:center;background:#eef0f3;color:#181b21;
font:15px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif}.c{background:#fff;border-radius:14px;padding:28px 32px;text-align:center;max-width:360px}
h1{font-size:20px;margin:0 0 4px}p{color:#5b6270;font-size:13px;margin:0 0 18px}
@media(prefers-color-scheme:dark){body{background:#0d0d0d;color:#f0efec}.c{background:#1a1a19}p{color:#c3c2b7}}</style>
<div class=c><h1>Octo</h1><p>Please sign in with Google.</p>%s</div>"""

GBTN = """<script src="https://accounts.google.com/gsi/client" async></script>
<div id="g_id_onload" data-client_id="%s" data-callback="cb" data-auto_prompt="false"></div>
<div class="g_id_signin" data-type="standard" data-text="signin_with" data-shape="pill" style="display:inline-block"></div>
<script>function cb(r){var f=document.createElement("form");f.method="POST";f.action="/auth/google";
var i=document.createElement("input");i.type="hidden";i.name="credential";i.value=r.credential;f.appendChild(i);
document.body.appendChild(f);f.submit();}</script>"""


@app.route("/healthz")
@app.route("/readyz")
@app.route("/api/health")
def healthz():
    return "ok", 200


@app.route("/auth/google", methods=["POST"])
def google():
    if not CLIENT_ID:
        abort(503, "Google login not configured")
    from google.auth.transport import requests as grequests
    from google.oauth2 import id_token
    try:
        info = id_token.verify_oauth2_token(request.form.get("credential", ""), grequests.Request(), CLIENT_ID)
    except Exception:
        abort(403)
    email = (info.get("email") or "").lower()
    if not info.get("email_verified") or email not in ALLOWED:
        abort(403)
    r = make_response(redirect("/"))
    r.set_cookie(COOKIE, sign(email), max_age=TTL, httponly=True, secure=True, samesite="Lax")
    return r


@app.route("/logout")
def logout():
    r = make_response(redirect("/"))
    r.delete_cookie(COOKIE)
    return r


@app.before_request
def _csrf_same_origin():
    """Uniform same-origin CSRF protection for ALL mutating /api/* routes (simple, zero missed endpoints)."""
    # Token-authenticated Chrome Bridge poll route uses X-Octo-Ext-Token (no cookies!)
    if re.fullmatch(r"/api/ext/session/ext-[a-f0-9]{10,24}/poll", request.path or ""):
        return None
    if request.method in ("POST", "PUT", "PATCH", "DELETE") and request.path.startswith("/api/"):
        origin = request.headers.get("Origin")
        if origin:
            if not exec_grant.same_origin(origin, request.headers.get("X-Forwarded-Proto"), request.scheme, request.host):
                return jsonify(error="wrong origin"), 403
        elif request.cookies.get(COOKIE) and request.path != "/api/login":
            ref = request.headers.get("Referer", "")
            if not ref or not exec_grant.same_origin(ref.split("/", 3)[:3] and "/".join(ref.split("/", 3)[:3]), request.headers.get("X-Forwarded-Proto"), request.scheme, request.host):
                return jsonify(error="missing origin"), 403


def need_auth():
    if not authed():
        abort(make_response(jsonify(error="unauthenticated"), 401))


app.config["MAX_CONTENT_LENGTH"] = 45 * 1024 * 1024
PROTECTED = {"exec_grants", "ja_grants", "freigaben", "queue", "owner_aktionen", "browser_sessions", "connector_requests", "ext_sessions"}   # written only by signed APIs or VM worker CLI, never through the generic data API


def clean(path):
    parts = [p for p in path.split("/") if p]
    if not parts or any(p in (".", "..") or "__" in p for p in parts) or parts[0].startswith("_"):
        abort(400)
    if parts[0] in PROTECTED:
        abort(403)
    return parts


@app.route("/api/exec/grant", methods=["POST"])
def api_exec_grant():
    """Relays the owner's passkey approval (made on the owner's device) to the execution service; signs nothing itself."""
    need_auth()
    if not request.is_json: return jsonify(error="application/json required"), 415
    origin = request.headers.get("Origin")
    if not exec_grant.same_origin(origin, request.headers.get("X-Forwarded-Proto"), request.scheme, request.host): return jsonify(error="wrong origin"), 403
    body = request.get_json(force=True, silent=True) or {}
    rid = str(body.get("id") or "")
    snap = db.document("meldungen/" + rid).get() if exec_grant.ID_RE.match(rid) else None
    try:
        grant, nonce = exec_grant.create_grant(rid=rid, doc=snap.to_dict() if snap is not None and snap.exists else None, body=body,
                                               email=authed(), allowed=ALLOWED)
    except exec_grant.GrantError as e:
        return jsonify(error=e.msg), e.code
    db.document(f"exec_grants/{rid}-{nonce[:12]}").set(grant)
    db.document("meldungen/" + rid).update({"ausfuehren.status": "angefordert"})
    return jsonify(ok=True)


@app.route("/api/ja", methods=["POST"])
def api_ja():
    """Relays the owner's passkey-signed approval for a level-2 card; signs nothing itself."""
    need_auth()
    if not request.is_json: return jsonify(error="application/json required"), 415
    if not exec_grant.same_origin(request.headers.get("Origin"), request.headers.get("X-Forwarded-Proto"), request.scheme, request.host): return jsonify(error="wrong origin"), 403
    body = request.get_json(force=True, silent=True) or {}
    rid = str(body.get("id") or "")
    snap = db.document("meldungen/" + rid).get() if yes_grant.ID_RE.match(rid) else None
    try:
        grant, nonce = yes_grant.create_grant(rid=rid, doc=snap.to_dict() if snap is not None and snap.exists else None, body=body, email=authed(), allowed=ALLOWED)
    except yes_grant.GrantError as e:
        return jsonify(error=e.msg), e.code
    gid = f"{rid}-{nonce[:12]}"
    db.document("ja_grants/" + gid).set(grant)
    db.document("meldungen/" + rid).update({"status": "ja", "notiz": owner_note(body), "entschieden": grant["erstellt"], "von_brain_gelesen": False, "ja_signiert": gid})
    return jsonify(ok=True)


@app.route("/api/karte", methods=["POST"])
def api_karte():
    """Relays the owner's answer to a signed core card; signs and verifies nothing."""
    need_auth()
    if not request.is_json: return jsonify(error="application/json required"), 415
    if not exec_grant.same_origin(request.headers.get("Origin"), request.headers.get("X-Forwarded-Proto"), request.scheme, request.host): return jsonify(error="wrong origin"), 403
    body = request.get_json(force=True, silent=True) or {}
    kid = str(body.get("karte_id") or "")
    if isinstance(body, dict) and body.get("antwort") == "nein" and not owner_note(body): return jsonify(error="write your feedback first (why Nein)"), 400   # the owner's rule of 11-14
    snap = db.document("karten/" + kid).get() if card_grant.ID_RE.match(kid) else None
    try:
        grant, antwort = card_grant.create(kid, snap.to_dict() if snap is not None and snap.exists else None, body, datetime.now(timezone.utc))
    except card_grant.GrantError as e:
        return jsonify(error=e.msg), e.code
    if grant is not None:
        try: db.document("freigaben/" + antwort["freigabe_id"]).create(grant)
        except Exception: return jsonify(error="this approval exists already"), 409
    note = owner_note(body)
    if note: antwort["feedback"] = note[:2000]
    antwort["via"] = "relay"
    try: db.document("karten/" + kid).update({"antwort": antwort}, option=db.write_option(last_update_time=snap.update_time))
    except Exception: return jsonify(error="this card changed meanwhile"), 409
    return jsonify(ok=True)


RATE = actions.Rate()


@app.route("/api/aktion", methods=["POST"])
def api_aktion():
    """The owner's actions from board views (board/actions.py)."""
    body = request.get_json(force=True, silent=True) if request.is_json and (request.content_length or 0) <= actions.MAX_BODY else None
    card = None
    if isinstance(body, dict) and body.get("aktion") == "fall" and authed() and isinstance(body.get("karte"), str) and actions.KARTE.match(body["karte"]):
        snap = db.document("meldungen/" + body["karte"]).get(); card = snap.to_dict() if snap.exists else None
    now = datetime.now(timezone.utc)
    code, answer, doc, upd = actions.handle(authed(), ALLOWED, request.headers.get("Origin"), request.headers.get("X-Forwarded-Proto"), request.scheme, request.host,
                                            request.content_length, request.is_json, body, now.timestamp(), now.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z", RATE, card)
    if code != 200: return jsonify(answer), code
    if upd is not None:
        try: db.document("meldungen/" + body["karte"]).update(upd, option=db.write_option(last_update_time=snap.update_time))
        except Exception: return jsonify(error="this card changed meanwhile"), 409
    db.document("owner_aktionen/" + doc[0]).create(doc[1])
    return jsonify(answer)


def owner_note(body):
    """The owner's feedback sent BESIDE a signature (the owner 2026-11-14): plain text, at most 1000 characters, no control or bidi characters but line breaks.
    It is stored on the card next to the result and never enters the signed payload or the grant, so it cannot change what is approved."""
    v = body.get("notiz") if isinstance(body, dict) else None
    if not isinstance(v, str): return ""
    v = "".join(ch for ch in v if ch == "\n" or (ch.isprintable() and ch not in "\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069\ufeff"))
    return v.strip()[:1000]


@app.route("/api/autonomy/promote", methods=["POST"])
def api_autonomy_promote():
    """Dedicated CSRF- and optimistic-concurrency-protected endpoint for autonomy promotion cards."""
    need_auth()
    if not request.is_json:
        return jsonify(error="application/json required"), 415
    if not exec_grant.same_origin(request.headers.get("Origin"), request.headers.get("X-Forwarded-Proto"), request.scheme, request.host):
        return jsonify(error="wrong origin"), 403
    body = request.get_json(force=True, silent=True) or {}
    rid = str(body.get("id") or "").strip()
    if not re.fullmatch(r"promo-[a-zA-Z0-9._-]{1,64}-s\d+", rid):
        return jsonify(error="invalid promotion card id"), 400
    ergebnis = str(body.get("ergebnis") or "").strip().lower()
    if ergebnis not in ("ja", "nein", "approve", "skip"):
        return jsonify(error="invalid decision"), 400
    ref = db.document("meldungen/" + rid)
    snap = ref.get()
    if not snap.exists:
        return jsonify(error="promotion card not found"), 404
    doc = snap.to_dict() or {}
    if doc.get("quelle") != "autonomy-promo" or doc.get("status") != "offen":
        return jsonify(error="not an open promotion card"), 409
    upd = {
        "status": "erledigt",
        "ergebnis": ergebnis,
        "entschieden": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "promoted_by": authed(),
        "promotion_verified": True,
    }
    note = owner_note(body)
    if note:
        upd["notiz"] = note
    try:
        ref.update(upd, option=db.write_option(last_update_time=snap.update_time))
    except Exception:
        return jsonify(error="this card changed meanwhile"), 409
    return jsonify(ok=True)


@app.route("/api/freigabe", methods=["POST"])
def api_freigabe():
    """Relays the owner's passkey-signed approval of a batch or a switch on a bridge card; signs nothing itself."""
    need_auth()
    if not request.is_json: return jsonify(error="application/json required"), 415
    if not exec_grant.same_origin(request.headers.get("Origin"), request.headers.get("X-Forwarded-Proto"), request.scheme, request.host): return jsonify(error="wrong origin"), 403
    body = request.get_json(force=True, silent=True) or {}
    rid = str(body.get("id") or "")
    snap = db.document("meldungen/" + rid).get() if approval_grant.ID_RE.match(rid) else None
    try:
        grant, nonce = approval_grant.create_grant(rid=rid, doc=snap.to_dict() if snap is not None and snap.exists else None, body=body, email=authed(), allowed=ALLOWED)
    except approval_grant.GrantError as e:
        return jsonify(error=e.msg), e.code
    gid = f"{rid}-{nonce[:12]}"
    db.document("freigaben/" + gid).set(grant)
    upd = {"status": "erledigt", "ergebnis": "approve", "entschieden": grant["erstellt"], "von_brain_gelesen": True, "freigabe_signiert": gid}
    note = owner_note(body)
    if note: upd["notiz"] = note                          # beside the grant, not in it (the collector copies it into the answer file)
    db.document("meldungen/" + rid).update(upd)
    return jsonify(ok=True)


def polled(body, etag):
    """The answer to one of the page's polling reads: the bytes, or a bodiless 304 when the page already has exactly these (it sends the ETag
    back as If-None-Match and keeps the last answer in memory; Cache-Control stays no-store, nothing is kept on the device's disk)."""
    if readcache.etag_matches(request.headers.get("If-None-Match"), etag):
        r = make_response("", 304)
    else:
        r = make_response(body); r.mimetype = "application/json"
    r.headers["ETag"] = etag
    return r


def pack(obj):
    b = app.json.dumps(obj).encode("utf-8")
    return b, readcache.etag_of(b)


def rows(q): return [{"id": d.id, "data": d.to_dict()} for d in q.stream()]


@app.route("/api/c/<path:col>")
def api_list(col):
    need_auth()
    parts = clean(col)
    if len(parts) % 2 != 1:
        abort(400)
    if parts == ["meldungen"] and not request.args:      # the page's cards list (no order, no limit): open cards fresh, the rest seldom
        c = db.collection("meldungen")
        return polled(*CARDS.body(lambda: rows(c.where("status", "==", "offen").limit(CARDS_MAX)), lambda: rows(c.limit(CARDS_MAX)),
                                  lambda docs: app.json.dumps({"docs": docs}).encode("utf-8")))
    q = db.collection("/".join(parts))
    order = request.args.get("order")
    if order:
        q = q.order_by(order, direction=firestore.Query.DESCENDING if request.args.get("dir") == "desc" else firestore.Query.ASCENDING)
    q = q.limit(min(int(request.args.get("limit", 500)), 1000))
    key = request.full_path
    hit = CACHE.get(key)
    if hit is None:
        hit = pack({"docs": rows(q)})
        CACHE.put(key, hit, readcache.ttl_for("c/" + "/".join(parts)))
    return polled(*hit)


@app.route("/api/d/<path:doc>", methods=["GET", "PUT", "PATCH", "DELETE"])
def api_doc(doc):
    need_auth()
    parts = clean(doc)
    if len(parts) % 2 != 0:
        abort(400)
    ref = db.document("/".join(parts))
    if request.method == "GET":
        key = request.full_path
        hit = CACHE.get(key)
        if hit is None:
            s = ref.get()
            hit = pack({"exists": s.exists, "data": s.to_dict() if s.exists else None})
            CACHE.put(key, hit, readcache.ttl_for("d/" + "/".join(parts)))
        return polled(*hit)
    if request.method in ("PUT", "PATCH", "DELETE"):
        origin = request.headers.get("Origin")
        if origin and not exec_grant.same_origin(origin, request.headers.get("X-Forwarded-Proto"), request.scheme, request.host):
            abort(403)
    if parts[0] in ("karten", "freigaben") or (parts[0] == "system" and len(parts) >= 2 and parts[1] in ("chat_sessions", "autonomy", "ledger")):          # not from the browser: signed core Karten, Freigaben, autonomy state and agent session IDs come from the VM CLI only.
        abort(403)
    if request.method == "DELETE":
        if parts[0] == "meldungen" and len(parts) == 2:          # Security N1 of step 2: a signed card cannot be deleted (and then re-put) either
            old = ref.get()
            od = old.to_dict() or {} if old.exists else {}
            k = od.get("karte")
            if od.get("signiert") or (isinstance(k, dict) and (k.get("freigabe") or k.get("signiert"))):
                abort(403)
        ref.delete()
        return jsonify(ok=True)
    body = request.get_json(force=True, silent=True)
    if not isinstance(body, dict):
        abort(400)
    if parts[0] == "meldungen" and len(parts) == 2:
        # Promotion verification may ONLY be written by /api/autonomy/promote (never generic PATCH/PUT).
        if "promotion_verified" in body or "promoted_by" in body:
            abort(403)
        erg_norm = str(body.get("ergebnis") or "").strip().lower()
        if request.method == "PUT" or erg_norm in ("approve", "ja", "done", "now", "queue", "draft") or "karte" in body:
            # a signed card (karte.freigabe or signiert:true) is approved only through /api/freigabe; here it cannot be approved, replaced or re-carded
            old = ref.get()
            od = old.to_dict() or {} if old.exists else {}
            k = od.get("karte")
            if od.get("signiert") or (isinstance(k, dict) and (k.get("freigabe") or k.get("signiert"))):
                abort(403)
    if request.method == "PUT":
        ref.set(body)
    else:
        ref.set(body, merge=True)
    return jsonify(ok=True)


@app.route("/api/chat/ask", methods=["POST"])
def api_chat_ask():
    """Write owner's chat message (with optional card context, model/effort, thread_id & image attachments)
    straight to Firestore `chat/`. Answered in real time by the runner-agnostic `octo-chat-daemon`."""
    need_auth()
    origin = request.headers.get("Origin")
    if origin and not exec_grant.same_origin(origin, request.headers.get("X-Forwarded-Proto"), request.scheme, request.host):
        return jsonify(error="wrong origin"), 403
    body = request.get_json(force=True, silent=True) or {}
    frage = str(body.get("frage") or "").strip()
    if not frage:
        abort(400)
    card_id = str(body.get("card_id") or "").strip()
    card_thema = str(body.get("card_thema") or "").strip()
    card_draft = str(body.get("card_draft") or "").strip()
    thread_id = str(body.get("thread_id") or "default").strip()[:64] or "default"
    model = str(body.get("model") or "").strip()[:64]
    effort = str(body.get("effort") or "").strip()[:16]
    raw_atts = body.get("attachments") if isinstance(body.get("attachments"), list) else []
    attachments = []
    for a in raw_atts[:4]:
        if isinstance(a, dict) and str(a.get("url") or "").startswith("/api/blob/"):
            attachments.append({
                "url": str(a.get("url"))[:240],
                "blob": str(a.get("blob") or a.get("url")[len("/api/blob/"):])[:240],
                "name": str(a.get("name") or "Bild")[:120],
                "contentType": str(a.get("contentType") or "image/png")[:80],
            })
    cid = "c-" + str(int(time.time() * 1000))
    now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    doc = {"frage": frage, "an": "Brain", "status": "offen", "zeit": now_iso, "thread_id": thread_id}
    if model:
        doc["model"] = model
    if effort:
        doc["effort"] = effort
    if attachments:
        doc["attachments"] = attachments
    if card_id:
        doc["card_id"] = card_id
        doc["card_thema"] = card_thema
        if card_draft:
            doc["card_draft"] = card_draft[:3000]
    db.document("chat/" + cid).set(doc)
    return jsonify(ok=True, id=cid, doc=doc)


_TRIVIAL_TITLES = {"ja", "jo", "ok", "okay", "go", "nein", "danke", "thx", "yes", "no", "passt", "weiter", "a"}


def _trim_title(text, limit=32):
    s = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(s) <= limit:
        return s
    cut = s[:limit].rsplit(" ", 1)[0].strip()
    if len(cut) < max(8, limit // 2):
        cut = s[:limit].rstrip()
    return cut.rstrip(".,;:!?-") + "…"


@app.route("/api/chat/threads")
def api_chat_threads():
    """Return all active (non-archived) chat threads across the full chat collection,
    sorted by latest activity — immune to any global message limit and synced across devices."""
    need_auth()
    key = "/api/chat/threads"
    hit = CACHE.get(key)
    if hit is not None:
        return polled(*hit)

    titles_snap = db.document("system/chat_thread_titles").get()
    custom_titles = (titles_snap.to_dict() or {}) if titles_snap.exists else {}

    by_thread = {}
    archived_msgs = []
    for s in db.collection("chat").stream():
        d = s.to_dict() or {}
        d["id"] = s.id
        ts = str(d.get("zeit") or d.get("antwort_zeit") or d.get("erstellt") or "")
        if d.get("archived"):
            archived_msgs.append((ts, d))
            continue
        tid = str(d.get("thread_id") or "default").strip() or "default"
        frage = str(d.get("frage") or "").strip()
        entry = by_thread.get(tid)
        if entry is None:
            entry = {
                "id": tid,
                "first_ts": ts,
                "last_ts": ts,
                "frages": [],
                "card_thema": "",
                "cardId": "",
                "count": 0,
                "has_user_msg": False,
                "running": False,
            }
            by_thread[tid] = entry
        entry["count"] += 1
        if frage:
            entry["has_user_msg"] = True
            entry["frages"].append((ts, frage))
        if ts and (not entry["first_ts"] or ts < entry["first_ts"]):
            entry["first_ts"] = ts
        if ts and ts > entry["last_ts"]:
            entry["last_ts"] = ts
        if tid.startswith("card_") and not entry["card_thema"] and d.get("card_thema"):
            entry["card_thema"] = str(d.get("card_thema") or "")
            entry["cardId"] = str(d.get("card_id") or "")
        if d.get("status") in ("offen", "streaming"):
            entry["running"] = True

    threads = []
    for tid, e in by_thread.items():
        # Skip ghost default thread containing only automated system receipts (no user prompt)
        if tid == "default" and not e["has_user_msg"] and not e["running"]:
            continue
        ct = str(custom_titles.get(tid) or "").strip()
        if ct:
            title = ct[:40]
        elif tid.startswith("card_") and e["card_thema"]:
            title = "📌 " + _trim_title(e["card_thema"], 30)
        elif tid == "default":
            title = "Hauptchat"
        else:
            e["frages"].sort(key=lambda pair: pair[0])
            chosen = ""
            for _, q in e["frages"]:
                norm = re.sub(r"[^a-zA-Z0-9äöüÄÖÜß ]+", "", q).strip().lower()
                if len(norm) > 5 and norm not in _TRIVIAL_TITLES:
                    chosen = q
                    break
            if not chosen and e["frages"]:
                chosen = e["frages"][0][1]
            title = _trim_title(chosen, 32) if chosen else tid[:16]
        threads.append({
            "id": tid,
            "title": title,
            "cardId": e["cardId"],
            "count": e["count"],
            "last_ts": e["last_ts"],
            "running": e["running"],
        })
    threads.sort(key=lambda x: x["last_ts"], reverse=True)

    archived_msgs.sort(key=lambda pair: pair[0], reverse=True)
    archived_preview = [
        {
            "id": m.get("id"),
            "thread_id": m.get("thread_id") or "default",
            "zeit": m.get("zeit") or m.get("antwort_zeit") or "",
            "frage": str(m.get("frage") or "")[:400],
            "antwort": str(m.get("antwort") or "")[:800],
            "arm": m.get("arm") or m.get("von") or "Brain",
        }
        for _, m in archived_msgs[:30]
    ]

    hit = pack({"threads": threads, "archived": archived_preview})
    CACHE.put(key, hit, readcache.ttl_for("c/chat"))
    return polled(*hit)


@app.route("/api/chat/thread/<tid>")
def api_chat_thread(tid):
    """Return all non-archived messages for one specific thread_id (chronological)."""
    need_auth()
    tid = str(tid or "").strip()[:64]
    if not tid or "/" in tid or ".." in tid:
        abort(400)
    key = "/api/chat/thread/" + tid
    hit = CACHE.get(key)
    if hit is not None:
        return polled(*hit)

    docs = []
    if tid == "default":
        for s in db.collection("chat").stream():
            d = s.to_dict() or {}
            if d.get("archived"):
                continue
            if (d.get("thread_id") or "default") == "default":
                d["id"] = s.id
                docs.append(d)
    else:
        q = db.collection("chat").where(filter=firestore.FieldFilter("thread_id", "==", tid))
        for s in q.stream():
            d = s.to_dict() or {}
            if d.get("archived"):
                continue
            d["id"] = s.id
            docs.append(d)

    docs.sort(key=lambda m: str(m.get("zeit") or m.get("antwort_zeit") or m.get("erstellt") or m.get("id") or ""))
    hit = pack({"thread_id": tid, "docs": docs[-250:]})
    CACHE.put(key, hit, readcache.ttl_for("c/chat"))
    return polled(*hit)


@app.route("/api/chat/thread/<tid>/archive", methods=["POST"])
def api_chat_thread_archive(tid):
    """Archive ALL messages belonging to thread_id on the server (prevents zombie threads)."""
    need_auth()
    tid = str(tid or "").strip()[:64]
    if not tid or "/" in tid or ".." in tid:
        abort(400)
    ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    count = 0
    if tid == "default":
        snaps = [
            s for s in db.collection("chat").stream()
            if not (s.to_dict() or {}).get("archived") and ((s.to_dict() or {}).get("thread_id") or "default") == "default"
        ]
    else:
        snaps = [
            s for s in db.collection("chat").where(filter=firestore.FieldFilter("thread_id", "==", tid)).stream()
            if not (s.to_dict() or {}).get("archived")
        ]
    for s in snaps:
        s.reference.set({"archived": True, "archived_at": ts}, merge=True)
        count += 1
    return jsonify(ok=True, thread_id=tid, archived=count)


@app.route("/api/chat/thread/<tid>/rename", methods=["POST"])
def api_chat_thread_rename(tid):
    """Persist custom thread title in Firestore so Handy & Laptop show the same tab name."""
    need_auth()
    tid = str(tid or "").strip()[:64]
    if not tid or "/" in tid or ".." in tid:
        abort(400)
    title = str((request.get_json(force=True, silent=True) or {}).get("title") or "").strip()[:40]
    if not title:
        abort(400)
    db.document("system/chat_thread_titles").set({tid: title}, merge=True)
    return jsonify(ok=True, thread_id=tid, title=title)


@app.route("/api/chat/flag", methods=["POST"])
def api_chat_flag():
    """Flag (or unflag) a Brain answer as 'silent error / wrong without a flag' for the honesty learning loop."""
    need_auth()
    body = request.get_json(force=True, silent=True) or {}
    cid = str(body.get("id") or "").strip()
    if not cid or "/" in cid or ".." in cid:
        abort(400)
    ref = db.document("chat/" + cid)
    if not ref.get().exists:
        abort(404)
    if body.get("clear"):
        ref.set({"silent_error_flagged": False, "silent_error": firestore.DELETE_FIELD}, merge=True)
        return jsonify(ok=True, id=cid, cleared=True)
    note = str(body.get("note") or "").strip()[:400]
    if not note:
        abort(400)
    se = {"note": note, "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    ref.set({"silent_error_flagged": True, "silent_error": se}, merge=True)
    return jsonify(ok=True, id=cid, silent_error=se)


@app.route("/api/board-config")
def api_board_config():
    need_auth()
    return jsonify(stopps=STOPPS_CFG, enabled_modules=ENABLED_MODULES)


# Optional App Modules (opt-in via enabled_modules in ~/.config/octo/<instance>.json)
if "meeting" in ENABLED_MODULES:
    import mod_meeting
    app.register_blueprint(mod_meeting.create_meeting_blueprint(db, ROOT, authed, need_auth))


# Core: Secure Ephemeral Embedded Browser Login Sessions (CDP Screencast via core/octo-browser-daemon)
@app.route("/api/browser/start", methods=["POST"])
def api_browser_start():
    need_auth()
    body = request.get_json(force=True, silent=True) or {}
    pid = str(body.get("portal_id") or "").strip().lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,40}", pid):
        return jsonify(error="invalid portal_id"), 400
    sid = "br-" + uuid.uuid4().hex[:12]
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    db.document("browser_sessions/" + sid).set({
        "portal_id": pid,
        "status": "starting",
        "created_at": now,
        "updated_at": now,
    })
    return jsonify(ok=True, session_id=sid)


@app.route("/api/browser/<sid>")
def api_browser_state(sid):
    need_auth()
    if not re.fullmatch(r"br-[a-f0-9]{10,24}", sid or ""):
        abort(404)
    since = int(request.args.get("since") or 0)
    wait_s = min(2.0, max(0.0, float(request.args.get("wait") or 0.0)))
    deadline = time.monotonic() + wait_s
    ref = db.document("browser_sessions/" + sid)
    while True:
        snap = ref.get()
        if not snap.exists:
            return jsonify(status="closed")
        d = snap.to_dict() or {}
        seq = int(d.get("frame_seq") or 0)
        if since <= 0 or seq != since or d.get("status") != "active" or time.monotonic() >= deadline:
            break
        time.sleep(0.12)
    if since > 0 and seq == since and d.get("status") == "active":
        return jsonify(status="active", unchanged=True, frame_seq=seq, logged_in_hint=bool(d.get("logged_in_hint", False)), vault_file=str(d.get("vault_file") or ""))
    return jsonify(
        status=str(d.get("status") or "active"),
        portal_id=str(d.get("portal_id") or ""),
        portal_name=str(d.get("portal_name") or d.get("portal_id") or ""),
        url=str(d.get("url") or ""),
        title=str(d.get("title") or ""),
        frame_b64=str(d.get("frame_b64") or ""),
        frame_seq=seq,
        width=int(d.get("width") or 1024),
        height=int(d.get("height") or 640),
        logged_in_hint=bool(d.get("logged_in_hint", False)),
        vault_file=str(d.get("vault_file") or ""),
        notice=str(d.get("notice") or ""),
        error=str(d.get("error") or ""),
    )


@app.route("/api/browser/<sid>/input", methods=["POST"])
def api_browser_input(sid):
    need_auth()
    if not re.fullmatch(r"br-[a-f0-9]{10,24}", sid or ""):
        abort(404)
    body = request.get_json(force=True, silent=True) or {}
    ctype = str(body.get("type") or "").strip().lower()
    if ctype not in ("click", "type", "key", "scroll", "back", "reload", "close", "upload_file", "attach_vault"):
        abort(400)
    cmd = {"type": ctype, "ts": time.strftime("%Y-%m-%dT%H:%M:%S.%fZ", time.gmtime())}
    if ctype == "click":
        cmd["x"] = int(body.get("x") or 0)
        cmd["y"] = int(body.get("y") or 0)
    elif ctype == "type":
        cmd["text"] = str(body.get("text") or "")[:300]
        cmd["enter"] = bool(body.get("enter", False))
    elif ctype == "key":
        cmd["key"] = str(body.get("key") or "")[:32]
    elif ctype == "scroll":
        cmd["dy"] = int(body.get("dy") or 0)
    elif ctype == "upload_file":
        fname = re.sub(r"[^A-Za-z0-9._-]", "_", str(body.get("filename") or "cert.pfx"))[:80]
        b64 = str(body.get("content_b64") or "").strip()
        if not b64 or len(b64) > 700_000:
            return jsonify(error="Datei zu groß (max. 500 KB)"), 413
        cmd["filename"] = fname
        cmd["content_b64"] = b64
        cmd["save_vault"] = bool(body.get("save_vault", True))
    db.collection("browser_sessions/" + sid + "/input").add(cmd)
    if ctype == "close":
        try:
            db.document("browser_sessions/" + sid).update({"status": "closing"})
        except Exception:
            pass
    return jsonify(ok=True)


@app.route("/api/connectors/add", methods=["POST"])
def api_connectors_add():
    need_auth()
    body = request.get_json(force=True, silent=True) or {}
    name = str(body.get("name") or "").strip()[:60]
    url = str(body.get("login_url") or "").strip()[:300]
    if not name or not re.match(r"^https://[a-zA-Z0-9.-]+", url):
        return jsonify(error="Bitte Name und gültige https:// Login-URL angeben"), 400
    cid = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:32] or ("portal-" + uuid.uuid4().hex[:6])
    db.collection("connector_requests").add({
        "action": "add_portal",
        "id": cid,
        "name": name,
        "login_url": url,
        "processed": False,
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    })
    return jsonify(ok=True, id=cid)


# Core: Secure activeTab-only Octo Chrome Bridge (15-min ephemeral pairing token)
@app.route("/api/ext/download")
def api_ext_download():
    need_auth()
    r = send_from_directory(ROOT, "octo-chrome-bridge.zip", as_attachment=True, download_name="octo-chrome-bridge.zip")
    return r


@app.route("/api/ext/pair", methods=["POST"])
def api_ext_pair():
    need_auth()
    sid = "ext-" + uuid.uuid4().hex[:12]
    tok = uuid.uuid4().hex + uuid.uuid4().hex[:16]
    tok_hash = hashlib.sha256(tok.encode("utf-8")).hexdigest()
    now_ts = int(time.time())
    db.document("ext_sessions/" + sid).set({
        "status": "active",
        "token_hash": tok_hash,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now_ts)),
        "expires_at": now_ts + 900,
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now_ts)),
    })
    return jsonify(ok=True, session_id=sid, pair_code=f"{sid}:{tok}", expires_in=900)


@app.route("/api/ext/session/<sid>/poll", methods=["OPTIONS", "POST"])
def api_ext_poll(sid):
    origin = request.headers.get("Origin") or "*"
    def _cors(resp):
        resp.headers["Access-Control-Allow-Origin"] = origin
        resp.headers["Access-Control-Allow-Headers"] = "Content-Type, X-Octo-Ext-Token"
        resp.headers["Access-Control-Allow-Methods"] = "POST, OPTIONS"
        return resp
    if request.method == "OPTIONS":
        return _cors(make_response("", 204))
    if not re.fullmatch(r"ext-[a-f0-9]{10,24}", sid or ""):
        return _cors(make_response(jsonify(error="not found"), 404))
    tok = str(request.headers.get("X-Octo-Ext-Token") or "").strip()
    ref = db.document("ext_sessions/" + sid)
    snap = ref.get()
    if not snap.exists:
        return _cors(make_response(jsonify(status="closed"), 404))
    d = snap.to_dict() or {}
    if int(time.time()) > int(d.get("expires_at") or 0) or d.get("status") == "closed":
        return _cors(make_response(jsonify(status="closed"), 410))
    if not tok or not hmac.compare_digest(hashlib.sha256(tok.encode("utf-8")).hexdigest(), str(d.get("token_hash") or "")):
        return _cors(make_response(jsonify(error="unauthorized"), 401))

    body = request.get_json(force=True, silent=True) or {}
    upd = {
        "url": str(body.get("url") or d.get("url") or "")[:300],
        "host": str(body.get("host") or d.get("host") or "")[:120],
        "title": str(body.get("title") or d.get("title") or "")[:120],
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    if isinstance(body.get("result"), dict):
        upd["last_result"] = body["result"]
    ref.update(upd)

    cmds = list(ref.collection("cmds").limit(5).stream())
    cmds.sort(key=lambda s: str((s.to_dict() or {}).get("ts") or ""))
    next_cmd = None
    if cmds:
        next_cmd = cmds[0].to_dict() or {}
        cmds[0].reference.delete()
    return _cors(make_response(jsonify(status="active", cmd=next_cmd), 200))


@app.route("/api/browser/<sid>/close", methods=["POST"])
def api_browser_close(sid):
    need_auth()
    if not re.fullmatch(r"br-[a-f0-9]{10,24}", sid or ""):
        abort(404)
    try:
        db.document("browser_sessions/" + sid).update({"status": "closing"})
    except Exception:
        pass
    return jsonify(ok=True)


@app.route("/api/upload", methods=["POST"])
def api_upload():
    need_auth()
    f = request.files.get("file")
    if not f:
        abort(400)
    ext = os.path.splitext(f.filename or "")[1][:8].lower()
    audio = (f.mimetype or "").startswith(("audio/", "video/"))
    name = ("aufnahmen/" if audio else "dateien/") + time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:8] + ext
    data = f.read()
    if len(data) > 40 * 1024 * 1024:
        abort(413)
    bucket().blob(name).upload_from_string(data, content_type=f.mimetype or "application/octet-stream")
    return jsonify(id=name, url="/api/blob/" + name, sizeBytes=len(data), contentType=f.mimetype)


@app.route("/api/dg-token", methods=["POST"])
def dg_token():
    """Short-lived Deepgram token (30 s) for live dictation; the permanent key stays on the server."""
    if not authed():
        return jsonify(error="login"), 401
    key = os.environ.get("DEEPGRAM_API_KEY", "")
    if not key:
        return jsonify(error="Dictation not set up"), 503
    import requests
    r = requests.post(f"https://{DG_HOST}/v1/auth/grant", headers={"Authorization": "Token " + key},
                      json={"ttl_seconds": 30}, timeout=10)
    if r.status_code != 200:
        return jsonify(error="Deepgram " + str(r.status_code)), 502
    return jsonify(token=r.json()["access_token"], ws_url=f"wss://{DG_HOST}/v1/listen", host=DG_HOST)


@app.route("/api/stt-diag", methods=["POST"])
def stt_diag():
    """Privacy-safe dictation drop diagnostics (logs technical metadata only — never speech text)."""
    if not authed():
        return jsonify(error="login"), 401
    body = request.get_json(force=True, silent=True) or {}
    rec = {
        "code": str(body.get("code") or "")[:40],
        "reason": str(body.get("reason") or "")[:180],
        "host": str(body.get("host") or "")[:24],
        "mime": str(body.get("mime") or "")[:48],
        "dur_s": body.get("dur_s") if isinstance(body.get("dur_s"), (int, float)) else 0,
        "chunks": int(body.get("chunks") or 0) if isinstance(body.get("chunks"), (int, float)) else 0,
        "msgs": int(body.get("msgs") or 0) if isinstance(body.get("msgs"), (int, float)) else 0,
        "attempt": int(body.get("attempt") or 0) if isinstance(body.get("attempt"), (int, float)) else 0,
        "recoverable": bool(body.get("recoverable")),
        "page": str(body.get("page") or "")[:24],
        "ua": (request.headers.get("User-Agent") or "")[:160],
    }
    import sys
    print("[octo-stt-diag] " + json.dumps(rec, ensure_ascii=False), file=sys.stderr, flush=True)
    return jsonify(ok=True)


@app.route("/api/tts", methods=["POST"])
def tts():
    """Text to speech (Deepgram Aura); the key stays on the server, text is limited to 700 characters."""
    need_auth()
    key = os.environ.get("DEEPGRAM_API_KEY", "")
    text = str((request.get_json(force=True, silent=True) or {}).get("text", ""))[:700].strip()
    if not key or not text:
        abort(400)
    import requests
    r = requests.post("https://api.deepgram.com/v1/speak?model=" + os.environ.get("TTS_VOICE", "aura-2-julius-de") + "&encoding=mp3&mip_opt_out=true",
                      headers={"Authorization": "Token " + key, "Content-Type": "application/json"}, json={"text": text}, timeout=30)
    if r.status_code != 200:
        abort(502)
    resp = make_response(r.content)
    resp.headers["Content-Type"] = "audio/mpeg"
    return resp


@app.route("/api/blob/<path:name>")
def api_blob(name):
    need_auth()
    if not name.startswith(("aufnahmen/", "dateien/", "karten/")) or ".." in name:
        abort(404)
    b = bucket().blob(name)
    if not b.exists():
        abort(404)
    b.reload()
    ct = b.content_type or "application/octet-stream"
    size = b.size or 0
    rng = request.headers.get("Range", "")
    if rng.startswith("bytes=") and size > 0 and ct.startswith(("audio/", "video/")):
        m = re.match(r"bytes=(\d*)-(\d*)", rng)
        if m:
            start = int(m.group(1)) if m.group(1) else 0
            end = int(m.group(2)) if m.group(2) else size - 1
            end = min(end, size - 1)
            if start <= end < size:
                chunk = b.download_as_bytes(start=start, end=end)
                r = make_response(chunk, 206)
                r.headers["Content-Range"] = f"bytes {start}-{end}/{size}"
                r.headers["Accept-Ranges"] = "bytes"
                r.headers["Content-Length"] = str(len(chunk))
                r.headers["Content-Type"] = ct
                return r
    r = make_response(b.download_as_bytes())
    r.headers["Content-Type"] = ct
    r.headers["Accept-Ranges"] = "bytes"
    if not (ct in ("image/jpeg", "image/png", "image/webp", "image/gif", "application/pdf") or ct.startswith(("audio/", "video/"))):
        r.headers["Content-Disposition"] = "attachment"   # e.g. never serve SVG inline
    return r


# ---- PWA and push notifications ----
NOTIFY_KEY = hmac.new(SECRET, b"notify", hashlib.sha256).hexdigest()


def vapid():
    """VAPID key (generated once, stored in Firestore at _secret/vapid; not readable through /api)."""
    ref = db.document("_secret/vapid")
    s = ref.get()
    if s.exists:
        return s.to_dict()
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    k = ec.generate_private_key(ec.SECP256R1())
    priv = base64.urlsafe_b64encode(k.private_numbers().private_value.to_bytes(32, "big")).decode().rstrip("=")
    pub = base64.urlsafe_b64encode(k.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)).decode().rstrip("=")
    d = {"private": priv, "public": pub}
    ref.set(d)
    return d


@app.route("/api/push/key")
def push_key():
    need_auth()
    return jsonify(key=vapid()["public"])


@app.route("/api/push/subscribe", methods=["POST"])
def push_subscribe():
    need_auth()
    sub = request.get_json(force=True, silent=True)
    if not isinstance(sub, dict) or not str(sub.get("endpoint", "")).startswith("https://"):
        abort(400)
    db.document("push/" + hashlib.sha1(sub["endpoint"].encode()).hexdigest()).set({"sub": sub, "zeit": time.time()})
    return jsonify(ok=True)


@app.route("/api/push/notify", methods=["POST"])
def push_notify():
    """Notification to all signed-in devices. Access: cookie or header X-Octo-Key (for Brain)."""
    if not authed() and not hmac.compare_digest(request.headers.get("X-Octo-Key", ""), NOTIFY_KEY):
        return jsonify(error="login"), 401
    body = request.get_json(force=True, silent=True) or {}
    payload = json.dumps({"title": str(body.get("title", "Octo"))[:80], "body": str(body.get("body", ""))[:300], "tag": body.get("tag", "octo")})
    from pywebpush import WebPushException, webpush
    v = vapid()
    n = gone = 0
    for d in db.collection("push").stream():
        try:
            webpush(d.to_dict()["sub"], payload, vapid_private_key=v["private"], vapid_claims={"sub": "mailto:" + (next(iter(ALLOWED), "") or "octo@example.com")})
            n += 1
        except WebPushException as e:
            if e.response is not None and e.response.status_code in (404, 410):
                d.reference.delete(); gone += 1
        except Exception:
            pass
    return jsonify(gesendet=n, entfernt=gone)


@app.route("/sw.js")
def sw():
    r = send_from_directory(ROOT, "sw.js")
    r.headers["Content-Type"] = "application/javascript"
    r.headers["Service-Worker-Allowed"] = "/"
    return r


@app.route("/manifest.webmanifest")
def manifest():
    r = send_from_directory(ROOT, "manifest.webmanifest")
    r.headers["Content-Type"] = "application/manifest+json"
    return r


@app.route("/icon-<int:n>.png")
def icon(n):
    return send_from_directory(ROOT, "icon-%d.png" % (192 if n < 300 else 512))


@app.route("/")
def index():
    if not authed():
        return LOGIN % (GBTN % CLIENT_ID if CLIENT_ID else "<p>Google login is not set up yet.</p>")
    target = "board.html" if os.path.isfile(os.path.join(ROOT, "board.html")) else "index.html"
    r = send_from_directory(ROOT, target)
    r.headers["X-Octo-Page"] = "1"
    return r


@app.route("/classic")
def classic():
    if not authed():
        return LOGIN % (GBTN % CLIENT_ID if CLIENT_ID else "<p>Google login is not set up yet.</p>")
    r = send_from_directory(ROOT, "index.html")
    r.headers["X-Octo-Page"] = "1"
    return r


@app.route("/review/<slug>")
def review_page(slug):
    if not authed():
        return LOGIN % (GBTN % CLIENT_ID if CLIENT_ID else "<p>Google login is not set up yet.</p>")
    if not slug or not all(c.isalnum() or c in "-_" for c in slug):
        abort(404)
    rev_dir = os.path.join(os.path.dirname(ROOT), "private_reviews")
    if not os.path.isfile(os.path.join(rev_dir, f"{slug}.html")):
        abort(404)
    r = send_from_directory(rev_dir, f"{slug}.html")
    r.headers["X-Robots-Tag"] = "noindex, nofollow"
    return r


@app.route("/architecture")
def architecture():
    if not authed():
        return LOGIN % (GBTN % CLIENT_ID if CLIENT_ID else "<p>Google login is not set up yet.</p>")
    r = send_from_directory(ROOT, "architecture.html")
    r.headers["X-Octo-Page"] = "1"
    return r


@app.route("/shim.js")
def shim():
    return send_from_directory(ROOT, "shim.js")


@app.route("/stt.js")
def stt_js():
    r = send_from_directory(ROOT, "stt.js")
    r.headers["Content-Type"] = "application/javascript"
    return r


if __name__ == "__main__":
    app.run(port=int(os.environ.get("PORT", 8080)))
