"""Optional Octo Module: Live Meeting Companion (`enabled_modules: ["meeting"]`).

Registered by board/app.py ONLY when "meeting" is listed in ENABLED_MODULES.
Keeps the Octo Core board 100% lean when the meeting app is not enabled.
"""
import re
import time
import uuid


def _normalize_briefing(raw, max_chars=6000):
    if not raw:
        return ""
    if isinstance(raw, str):
        return raw.strip()[:max_chars]
    if isinstance(raw, dict):
        labels = [
            ("goal", "Ziel"),
            ("counterpart", "Gegenüber"),
            ("context", "Kontext"),
            ("key_points", "Kernpunkte"),
            ("guardrails", "Leitplanken"),
            ("cheat_sheet", "Spickzettel / Zahlen"),
            ("notes", "Notizen"),
        ]
        parts, seen = [], set()
        for key, lbl in labels:
            val = raw.get(key)
            if not val:
                continue
            seen.add(key)
            if isinstance(val, list):
                bullets = "\n".join(f"- {str(x).strip()}" for x in val if str(x).strip())
                if bullets:
                    parts.append(f"**{lbl}:**\n{bullets}")
            else:
                txt = str(val).strip()
                if txt:
                    parts.append(f"**{lbl}:** {txt}")
        for k, v in raw.items():
            if k in seen or not v:
                continue
            if isinstance(v, list):
                bullets = "\n".join(f"- {str(x).strip()}" for x in v if str(x).strip())
                if bullets:
                    parts.append(f"**{k}:**\n{bullets}")
            else:
                txt = str(v).strip()
                if txt:
                    parts.append(f"**{k}:** {txt}")
        return "\n\n".join(parts)[:max_chars]
    return str(raw).strip()[:max_chars]


def _normalize_missing_topics(raw):
    if not isinstance(raw, list):
        return []
    out = []
    for idx, item in enumerate(raw[:8], start=1):
        if isinstance(item, str):
            q = item.strip()
            if not q:
                continue
            out.append({
                "id": f"b-{idx}",
                "category": "Briefing",
                "question": q[:280],
                "priority": "high" if idx <= 3 else "medium",
                "status": "open",
                "answer": "",
                "source": "briefing",
            })
        elif isinstance(item, dict):
            q = str(item.get("question") or item.get("text") or "").strip()
            if not q:
                continue
            prio = str(item.get("priority") or ("high" if idx <= 3 else "medium")).lower()
            if prio not in ("high", "medium", "low"):
                prio = "medium"
            status = "resolved" if str(item.get("status") or "").lower() == "resolved" else "open"
            out.append({
                "id": str(item.get("id") or f"b-{idx}")[:32],
                "category": str(item.get("category") or "Briefing")[:40],
                "question": q[:280],
                "priority": prio,
                "status": status,
                "answer": str(item.get("answer") or "")[:300],
                "source": str(item.get("source") or "briefing")[:24],
            })
    return out


def build_preloaded_meeting_doc(tok, body=None, now=None):
    """Build a Firestore meeting_live document, backward-compatible when body is empty."""
    body = body if isinstance(body, dict) else {}
    now = now or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    briefing = _normalize_briefing(body.get("briefing"))
    topics = _normalize_missing_topics(body.get("missing_topics"))
    has_preload = bool(briefing or topics or body.get("title") or body.get("mermaid") or body.get("slides"))
    default_mermaid = 'flowchart LR\n  A["Meeting startet"] --> B["Thema & Ziele"]\n  B --> C["Live-Struktur"]\n  B --> D["Offene Fragen"]'
    mermaid_raw = str(body.get("mermaid") or "").strip()
    mermaid = mermaid_raw if mermaid_raw.startswith(("flowchart", "graph", "sequenceDiagram")) else default_mermaid
    valid_views = {"flow", "matrix", "compare", "cards", "timeline", "metrics", "onepager"}
    vt = str(body.get("view_type") or "flow").strip().lower()
    if vt not in valid_views:
        vt = "flow"
    slides = [s for s in (body.get("slides") or []) if isinstance(s, dict)][:3] if isinstance(body.get("slides"), list) else []
    view_data = body.get("view_data") if isinstance(body.get("view_data"), dict) else {}
    next_move = str(body.get("next_move") or "").strip()[:400]
    if not next_move and topics:
        next_move = topics[0]["question"]
    hook = str(body.get("hook") or "").strip()[:300]
    if "sketch_enabled" in body:
        sketch_enabled = bool(body.get("sketch_enabled"))
    else:
        # Backward compatible: empty sessions keep sketch_enabled=True; preloaded without visual default to fast coach mode
        sketch_enabled = False if (has_preload and not mermaid_raw and not slides) else True
    scope = "external" if str(body.get("access_scope") or "").lower() == "external" else "private"
    return {
        "token": tok,
        "title": str(body.get("title") or ("Vorgeladenes Meeting — Bereit" if has_preload else "Neues Meeting — Bereit"))[:140],
        "summary": str(body.get("summary") or ("Briefing geladen — bereit für Live-Spickzettel oder Notizen." if has_preload else "Hört live zu und strukturiert Thema, Zahlen, Entscheidungen & offene Fragen."))[:400],
        "briefing": briefing,
        "next_move": next_move,
        "hook": hook,
        "style": "swiss",
        "view_type": vt,
        "view_data": view_data,
        "slides": slides,
        "mermaid": mermaid,
        "missing_topics": topics,
        "decisions": [str(x)[:240] for x in (body.get("decisions") or [])[:6]] if isinstance(body.get("decisions"), list) else [],
        "paused": False,
        "forced_view": "",
        "last_screen_note": "",
        "busy": False,
        "busy_text": "",
        "access_scope": scope,
        "scope_locked": bool(body.get("scope_locked", False)),
        "sketch_enabled": sketch_enabled,
        "version": 1 if has_preload else 0,
        "updated_at": now,
    }


def create_meeting_blueprint(db, root_dir, authed_fn, need_auth_fn):
    from flask import Blueprint, abort, jsonify, redirect, request, send_from_directory
    bp = Blueprint("mod_meeting", __name__)

    @bp.route("/meeting")
    @bp.route("/meeting/")
    @bp.route("/meeting/<token>")
    def meeting_live_page(token=None):
        if not authed_fn():
            return redirect("/")
        if token and not re.fullmatch(r"m-[a-f0-9]{10,24}", token):
            abort(404)
        return send_from_directory(root_dir, "meeting.html")

    @bp.route("/avatar/<path:name>")
    def avatar_asset(name):
        need_auth_fn()
        if not re.fullmatch(r"avatar-[a-z0-9_-]+\.(png|jpg|jpeg|webp|mp4|webm)", name):
            abort(404)
        return send_from_directory(root_dir, name)

    @bp.route("/mermaid.min.js")
    def mermaid_js():
        r = send_from_directory(root_dir, "mermaid.min.js")
        r.headers["Cache-Control"] = "public, max-age=86400"
        return r

    @bp.route("/api/meeting/list")
    def api_meeting_list():
        need_auth_fn()
        items = []
        for s in db.collection("meeting_live").stream():
            d = s.to_dict() or {}
            items.append({
                "token": s.id,
                "title": str(d.get("title") or "Unbenanntes Meeting"),
                "updated_at": str(d.get("updated_at") or ""),
                "version": int(d.get("version") or 0),
                "view_type": str(d.get("view_type") or "flow"),
                "access_scope": str(d.get("access_scope") or "private"),
                "cost_eur": float((d.get("usage") or {}).get("cost_eur") or 0.0),
            })
        items.sort(key=lambda x: x["updated_at"], reverse=True)
        return jsonify(items=items[:40])

    @bp.route("/api/meeting/new", methods=["POST"])
    def api_meeting_new():
        need_auth_fn()
        body = request.get_json(force=True, silent=True) or {}
        tok = "m-" + uuid.uuid4().hex[:12]
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        init_doc = build_preloaded_meeting_doc(tok, body, now=now)
        db.document("meeting_live/" + tok).set(init_doc)
        db.collection("meeting_live_control").add({"action": "load", "token": tok, "processed": False, "ts": now})
        return jsonify(ok=True, token=tok, url=f"/meeting/{tok}")

    @bp.route("/api/meeting/<token>/activate", methods=["POST"])
    def api_meeting_activate(token):
        need_auth_fn()
        if not re.fullmatch(r"m-[a-f0-9]{10,24}", token or ""):
            abort(404)
        snap = db.document("meeting_live/" + token).get()
        if not snap.exists:
            abort(404)
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        db.collection("meeting_live_control").add({"action": "load", "token": token, "processed": False, "ts": now})
        return jsonify(ok=True, token=token)

    @bp.route("/api/meeting/teams/join", methods=["POST"])
    def api_meeting_teams_join():
        need_auth_fn()
        body = request.get_json(force=True, silent=True) or {}
        url = str(body.get("url") or "").strip()
        if not re.match(r"^https://teams\.(?:microsoft\.com|live\.com)/(?:l/meetup-join|meet)/[^\s<>\"']+$", url, re.I):
            return jsonify(error="Bitte gültigen Microsoft-Teams-Link einfügen"), 400
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        db.collection("meeting_live_control").add({"action": "join_teams", "url": url[:600], "processed": False, "ts": now})
        return jsonify(ok=True)

    @bp.route("/api/meeting/teams/leave", methods=["POST"])
    def api_meeting_teams_leave():
        need_auth_fn()
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        db.collection("meeting_live_control").add({"action": "leave_teams", "processed": False, "ts": now})
        return jsonify(ok=True)

    @bp.route("/api/meeting/active")
    def api_meeting_active():
        need_auth_fn()
        docs = list(db.collection("meeting_live").stream())
        if not docs:
            abort(404)
        best = max(docs, key=lambda s: str((s.to_dict() or {}).get("updated_at") or ""))
        data = best.to_dict() or {}
        data["token"] = best.id
        return jsonify(data)

    @bp.route("/api/meeting/<token>", methods=["GET", "DELETE"])
    def api_meeting_live(token):
        need_auth_fn()
        if not re.fullmatch(r"m-[a-f0-9]{10,24}", token or ""):
            abort(404)
        ref = db.document("meeting_live/" + token)
        if request.method == "DELETE":
            for s in ref.collection("inbox").limit(500).stream():
                s.reference.delete()
            ref.delete()
            return jsonify(ok=True, deleted=token)
        snap = ref.get()
        if not snap.exists:
            abort(404)
        data = snap.to_dict() or {}
        data["token"] = token
        return jsonify(data)

    @bp.route("/api/meeting/<token>/tool", methods=["POST"])
    def api_meeting_tool_call(token):
        need_auth_fn()
        if not re.fullmatch(r"m-[a-f0-9]{10,24}", token or ""):
            abort(404)
        body = request.get_json(force=True, silent=True) or {}
        name = str(body.get("name") or "").strip()
        if name not in ("ask_neon", "update_sketch", "create_octo_card"):
            abort(400)
        call_id = "tc-" + uuid.uuid4().hex[:12]
        args = body.get("args") if isinstance(body.get("args"), dict) else {}
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        db.collection("meeting_live/" + token + "/inbox").add({
            "type": "tool_call",
            "call_id": call_id,
            "name": name,
            "args": args,
            "mode": "private",
            "processed": False,
            "ts": now,
        })
        return jsonify(ok=True, call_id=call_id)

    @bp.route("/api/meeting/<token>/tool/<call_id>")
    def api_meeting_tool_result(token, call_id):
        need_auth_fn()
        if not re.fullmatch(r"m-[a-f0-9]{10,24}", token or "") or not re.fullmatch(r"tc-[a-f0-9]{8,24}", call_id or ""):
            abort(404)
        snap = db.document(f"meeting_live/{token}/tool_results/{call_id}").get()
        if not snap.exists:
            return jsonify(done=False)
        d = snap.to_dict() or {}
        return jsonify(done=bool(d.get("done")), result=str(d.get("result") or ""))

    @bp.route("/api/meeting/<token>/inbox", methods=["POST"])
    def api_meeting_inbox(token):
        need_auth_fn()
        if not re.fullmatch(r"m-[a-f0-9]{10,24}", token or ""):
            abort(404)
        body = request.get_json(force=True, silent=True) or {}
        etype = str(body.get("type") or "").strip().lower()
        if etype not in ("transcript", "control", "snap", "usage_ping"):
            abort(400)
        doc = {
            "type": etype,
            "processed": False,
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        if etype == "usage_ping":
            doc["stt_delta_s"] = max(0.0, min(600.0, float(body.get("stt_delta_s") or 0.0)))
            doc["voice_delta_s"] = max(0.0, min(600.0, float(body.get("voice_delta_s") or 0.0)))
        elif etype == "transcript":
            txt = str(body.get("text") or "").strip()[:4000]
            if not txt:
                return jsonify(ok=True, ignored=True)
            doc["text"] = txt
        elif etype == "control":
            doc["action"] = str(body.get("action") or "").strip().lower()[:32]
            doc["value"] = str(body.get("value") or "").strip().lower()[:32]
        elif etype == "snap":
            b64 = str(body.get("image_b64") or "").strip()
            if not b64 or len(b64) > 800_000:
                abort(413 if b64 else 400)
            doc["image_b64"] = b64
        db.collection("meeting_live/" + token + "/inbox").add(doc)
        return jsonify(ok=True)

    return bp
