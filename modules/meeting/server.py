"""FastAPI + WebSocket server for Octo Live Meeting Companion."""
from __future__ import annotations

import asyncio
import base64
import json
import os
import pathlib
import re
import subprocess
import sys
import time
import urllib.request
import uuid
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, File, Query, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from google.cloud import firestore
from google.cloud.firestore_v1.base_query import FieldFilter
from pydantic import BaseModel

from architect import MeetingArchitect
from renderer import render_board_svg, render_flow_svg

ROOT = pathlib.Path(__file__).resolve().parent
WEB_INDEX = ROOT / "web" / "index.html"
VISUAL_PATH = ROOT / "big-picture-demo.png"
TOKEN_FILE = ROOT / ".live_token"
BUFFER_INTERVAL_S = max(5, int(os.environ.get("BUFFER_INTERVAL_S", "35")))
BUFFER_MIN_CHARS = 25
ACTIVE_POLL_S = 2.0     # Firestore inbox poll while a meeting is live
IDLE_POLL_S = max(5.0, float(os.environ.get("MEETING_IDLE_POLL_S", "30")))   # poll when no events (cost guard)
IDLE_AFTER_S = 600.0    # switch to idle polling after 10 min without any control/inbox event
FIRESTORE_PROJECT = os.environ.get("OCTO_PROJECT", "").strip()
BOARD_BASE_URL = os.environ.get("OCTO_BOARD_URL", "http://127.0.0.1:8790").rstrip("/")


def _load_or_create_token() -> str:
    if TOKEN_FILE.exists():
        t = TOKEN_FILE.read_text(encoding="utf-8").strip()
        if t.startswith("m-") and len(t) >= 12:
            return t
    t = "m-" + uuid.uuid4().hex[:12]
    TOKEN_FILE.write_text(t + "\n", encoding="utf-8")
    return t


LIVE_TOKEN = _load_or_create_token()
_fs_db = None


def _get_db():
    global _fs_db
    if _fs_db is None:
        _fs_db = firestore.Client(project=FIRESTORE_PROJECT) if FIRESTORE_PROJECT else firestore.Client()
    return _fs_db


def _public_url() -> str:
    return f"{BOARD_BASE_URL}/meeting/{LIVE_TOKEN}"


def _hydrate_from_firestore(token: str) -> bool:
    """Load existing meeting document from Firestore into architect.state if present."""
    try:
        snap = _get_db().document(f"meeting_live/{token}").get()
        if snap.exists:
            data = snap.to_dict() or {}
            if data.get("title"):
                architect.load_state(data)
                print(f"[meeting-bot] Hydrated {token} (v{architect.state.version}: {architect.state.title})", flush=True)
                return True
    except Exception as e:
        print(f"[meeting-bot] hydrate warn: {e}", flush=True)
    return False


def _publish_state_to_firestore(state: dict[str, Any], token: str | None = None) -> None:
    tok = token or LIVE_TOKEN
    try:
        payload = {
            "token": tok,
            "title": state.get("title", ""),
            "summary": state.get("summary", ""),
            "briefing": state.get("briefing", ""),
            "next_move": state.get("next_move", ""),
            "hook": state.get("hook", ""),
            "style": state.get("style", "swiss"),
            "view_type": state.get("view_type", "flow"),
            "view_data": state.get("view_data", {}),
            "slides": state.get("slides", []),
            "node_details": state.get("node_details", {}),
            "mermaid": state.get("mermaid", ""),
            "flow_svg": render_flow_svg(state),
            "missing_topics": state.get("missing_topics", []),
            "decisions": state.get("decisions", []),
            "transcript_tail": state.get("transcript_tail", [])[-12:],
            "paused": bool(state.get("paused", False)),
            "forced_view": state.get("forced_view", ""),
            "last_screen_note": state.get("last_screen_note", ""),
            "busy": bool(state.get("busy", False)),
            "busy_text": str(state.get("busy_text") or ""),
            "access_scope": state.get("access_scope", "private"),
            "scope_locked": bool(state.get("scope_locked", False)),
            "sketch_enabled": bool(state.get("sketch_enabled", True)),
            "usage": state.get("usage", {}),
            "version": int(state.get("version") or 0),
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        _get_db().document(f"meeting_live/{tok}").set(payload)
    except Exception as e:
        print(f"[meeting-bot] firestore publish warn: {e}", flush=True)


architect = MeetingArchitect()
clients: set[WebSocket] = set()
_lock = asyncio.Lock()
_buf_lock = asyncio.Lock()
_transcript_buffer: list[str] = []


async def _set_busy_and_publish(busy: bool, text: str = "") -> None:
    st = architect.set_busy(busy, text)
    await asyncio.to_thread(_publish_state_to_firestore, st)
    await broadcast({"type": "state", "data": st})


async def _flush_buffer_now(min_chars: int = BUFFER_MIN_CHARS, force: bool = False) -> bool:
    if architect.state.paused:
        return False
    async with _buf_lock:
        if not _transcript_buffer:
            return False
        delta = " ".join(_transcript_buffer).strip()
        if len(delta) < min_chars:
            return False
        _transcript_buffer.clear()

    await broadcast({"type": "status", "message": "Aktualisiere Board & offene Fragen…"})
    async with _lock:
        await _set_busy_and_publish(True, "Aktualisiere Board…")
        try:
            state = await asyncio.to_thread(architect.update_from_transcript, delta)
        finally:
            architect.set_busy(False, "")
        state = architect.state.to_dict()
    await asyncio.to_thread(_publish_state_to_firestore, state)
    await broadcast({"type": "state", "data": state})
    return True


async def _buffer_flush_loop() -> None:
    """Flush buffered live transcript delta to LLM (faster interval in lightweight coach mode)."""
    coach_interval = int(os.environ.get("MEETING_COACH_FLUSH_S", "12"))
    while True:
        is_coach = not architect.state.sketch_enabled
        await asyncio.sleep(coach_interval if is_coach else BUFFER_INTERVAL_S)
        await _flush_buffer_now(min(25, BUFFER_MIN_CHARS) if is_coach else BUFFER_MIN_CHARS)


async def _switch_active_meeting(new_token: str) -> None:
    global LIVE_TOKEN
    if not new_token or not new_token.startswith("m-"):
        return
    # Flush any pending speech into the old meeting before switching
    await _flush_buffer_now(min_chars=5)
    async with _buf_lock:
        _transcript_buffer.clear()
    async with _lock:
        LIVE_TOKEN = new_token
        TOKEN_FILE.write_text(LIVE_TOKEN + "\n", encoding="utf-8")
        loaded = await asyncio.to_thread(_hydrate_from_firestore, LIVE_TOKEN)
        if not loaded:
            architect.reset()
        st = architect.state.to_dict()
    await asyncio.to_thread(_publish_state_to_firestore, st)
    await broadcast({"type": "state", "data": st})


def _start_teams_joiner(url: str) -> None:
    if not re.match(r"^https://teams\.(?:microsoft\.com|live\.com)/(?:l/meetup-join|meet)/[^\s<>\"']+$", url or "", re.I):
        return
    subprocess.run(["systemctl", "--user", "stop", "meeting-joiner.service"], check=False)
    subprocess.run(["systemctl", "--user", "reset-failed", "meeting-joiner.service"], check=False)
    subprocess.run(
        [
            "systemd-run", "--user", "--unit=meeting-joiner",
            "--setenv=DISPLAY=:20",
            f"--working-directory={ROOT}",
            sys.executable, "-u", str(ROOT / "teams_joiner.py"), url,
        ],
        check=False,
    )
    print(f"[meeting-bot] Started meeting-joiner.service for {url[:80]}", flush=True)


def _stop_teams_joiner() -> None:
    subprocess.run(["systemctl", "--user", "stop", "meeting-joiner.service"], check=False)
    subprocess.run(["systemctl", "--user", "reset-failed", "meeting-joiner.service"], check=False)
    print("[meeting-bot] Stopped meeting-joiner.service", flush=True)


_neon_inflight: dict[str, asyncio.Future] = {}
_neon_recent: dict[str, tuple[float, str]] = {}


def _neon_dedupe_key(token: str, mode: str, task_txt: str) -> str:
    norm = re.sub(r"\s+", " ", (task_txt or "").strip().lower())[:120]
    return f"{token}:{mode}:{norm}"


async def _handle_tool_call_async(token_at_call: str, call_id: str, tname: str, args: dict[str, Any], mode: str) -> None:
    """Execute Maya tool calls concurrently so live voice answers NEVER queue behind 20s board flushes."""
    result_txt = ""
    try:
        if tname == "ask_neon":
            task_txt = str(args.get("task") or "").strip()
            dkey = _neon_dedupe_key(token_at_call, mode, task_txt)
            now_t = time.monotonic()
            # 1) Reuse very recent identical answer (12s window) or coalesce concurrent duplicate call
            cached = _neon_recent.get(dkey)
            if cached and (now_t - cached[0]) < 12.0:
                print(f"[meeting-bot] Deduplicated recent ask_neon ({call_id})", flush=True)
                result_txt = cached[1]
            elif dkey in _neon_inflight:
                print(f"[meeting-bot] Coalesced parallel ask_neon ({call_id})", flush=True)
                result_txt = await _neon_inflight[dkey]
            else:
                fut: asyncio.Future = asyncio.get_running_loop().create_future()
                _neon_inflight[dkey] = fut
                try:
                    _, route_lbl = architect._route_neon_model(task_txt)
                    await _set_busy_and_publish(True, f"{route_lbl} prüft…")
                    result_txt = await asyncio.to_thread(architect.ask_neon, task_txt, mode)
                    _neon_recent[dkey] = (time.monotonic(), result_txt)
                    if not fut.done():
                        fut.set_result(result_txt)
                except Exception as exc:
                    if not fut.done():
                        fut.set_exception(exc)
                    raise
                finally:
                    _neon_inflight.pop(dkey, None)
                    architect.set_busy(False, "")
                    await asyncio.to_thread(_publish_state_to_firestore, architect.state.to_dict(), token_at_call)
        elif tname == "update_sketch":
            instr = str(args.get("instruction") or "").strip()
            vt = str(args.get("view_type") or "").strip().lower()
            async with _buf_lock:
                buffered_extra = " ".join(_transcript_buffer).strip()
                _transcript_buffer.clear()
            combined = f"{buffered_extra}\n[SKETCH-AUFTRAG]: {instr}".strip() if instr else buffered_extra
            async with _lock:
                await _set_busy_and_publish(True, "Neon zeichnet Sketch…")
                try:
                    if vt in ("flow", "compare", "cards", "timeline", "metrics", "auto"):
                        architect.state.forced_view = "" if vt == "auto" else vt
                    if combined:
                        await asyncio.to_thread(architect.update_from_transcript, combined)
                    elif vt:
                        await asyncio.to_thread(architect.relayout_current, vt)
                finally:
                    architect.set_busy(False, "")
                st = architect.state.to_dict()
            await asyncio.to_thread(_publish_state_to_firestore, st, token_at_call)
            await broadcast({"type": "state", "data": st})
            result_txt = f"Live-Board wurde aktualisiert: {st.get('title')} (Layout {st.get('view_type')}, Stand v{st.get('version')})."
        elif tname == "create_octo_card" and mode == "private":
            thema = str(args.get("thema") or "Aufgabe aus Meeting").strip()[:80]
            text_c = str(args.get("text") or "").strip()[:2000]
            kid = f"meeting-card-{int(time.time() * 1000)}"
            payload = {
                "thema": thema,
                "arm": "Meeting",
                "status": "offen",
                "zone": "gelb",
                "erstellt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "text": text_c,
                "details": text_c,
                "aktion": ["ja", "nein"],
                "meeting_token": token_at_call,
            }
            await asyncio.to_thread(lambda: _get_db().document(f"meldungen/{kid}").set(payload))
            result_txt = f"Karte '{thema}' wurde auf 1. AKTIONEN in Octo angelegt."
        else:
            result_txt = f"Unbekanntes oder nicht erlaubtes Tool: {tname}"
    except Exception as e:
        architect.set_busy(False, "")
        result_txt = f"Tool-Fehler: {e}"
    await asyncio.to_thread(
        lambda: _get_db().document(f"meeting_live/{token_at_call}/tool_results/{call_id}").set({
            "done": True,
            "result": result_txt,
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        })
    )


async def _firestore_inbox_loop() -> None:
    """Poll Firestore control + active meeting inbox for Companion events (Handy/Laptop).

    Adaptive interval: 2 s while a meeting is active (any event in the last 10 min), 30 s when idle.
    An empty query still costs 1 read, so a 24/7 idle 2 s poll burned ~86k reads/day for nothing.
    """
    last_activity = 0.0
    while True:
        idle = (time.monotonic() - last_activity) > IDLE_AFTER_S
        await asyncio.sleep(IDLE_POLL_S if idle else ACTIVE_POLL_S)
        try:
            db = _get_db()
            # 1) Global session-switch & Teams join/leave control
            ctrl_col = db.collection("meeting_live_control")
            ctrl_docs = await asyncio.to_thread(
                lambda: list(ctrl_col.where(filter=FieldFilter("processed", "==", False)).limit(5).stream())
            )
            if ctrl_docs:
                last_activity = time.monotonic()
            for doc in sorted(ctrl_docs, key=lambda x: str((x.to_dict() or {}).get("ts") or "")):
                d = doc.to_dict() or {}
                await asyncio.to_thread(doc.reference.update, {"processed": True})
                act = d.get("action")
                if act == "load" and d.get("token"):
                    await _switch_active_meeting(str(d["token"]))
                elif act == "join_teams" and d.get("url"):
                    await asyncio.to_thread(_start_teams_joiner, str(d["url"]))
                elif act == "leave_teams":
                    await asyncio.to_thread(_stop_teams_joiner)

            # 2) Active meeting inbox
            col = db.collection(f"meeting_live/{LIVE_TOKEN}/inbox")
            docs = await asyncio.to_thread(
                lambda: list(col.where(filter=FieldFilter("processed", "==", False)).limit(15).stream())
            )
            if docs:
                last_activity = time.monotonic()
            for doc in sorted(docs, key=lambda x: str((x.to_dict() or {}).get("ts") or "")):
                d = doc.to_dict() or {}
                etype = str(d.get("type") or "")
                await asyncio.to_thread(
                    doc.reference.update,
                    {"processed": True, "image_b64": firestore.DELETE_FIELD},
                )
                if etype == "transcript" and not architect.state.paused:
                    txt = str(d.get("text") or "").strip()
                    if txt:
                        async with _buf_lock:
                            _transcript_buffer.append(txt)
                            pending = len(" ".join(_transcript_buffer))
                        await broadcast({"type": "transcript_live", "text": txt, "pending_chars": pending})
                elif etype == "usage_ping":
                    stt_s = float(d.get("stt_delta_s") or 0.0)
                    voice_s = float(d.get("voice_delta_s") or 0.0)
                    if stt_s > 0 or voice_s > 0:
                        async with _lock:
                            st = architect.record_audio_usage(stt_s, voice_s)
                        await asyncio.to_thread(_publish_state_to_firestore, st)
                elif etype == "control":
                    act = str(d.get("action") or "").lower()
                    val = str(d.get("value") or "")
                    if act == "flush":
                        await _flush_buffer_now(min_chars=3)
                    elif act == "set_sketch":
                        en = val in ("1", "true", "on", "yes")
                        async with _lock:
                            st = architect.set_sketch_enabled(en)
                        await asyncio.to_thread(_publish_state_to_firestore, st)
                        await broadcast({"type": "state", "data": st})
                        if en:
                            await _flush_buffer_now(min_chars=5)
                    elif act == "set_scope":
                        async with _lock:
                            st = architect.set_access_scope(val)
                        await asyncio.to_thread(_publish_state_to_firestore, st)
                        await broadcast({"type": "state", "data": st})
                    elif act == "pause":
                        async with _lock:
                            st = architect.set_paused(True)
                        await asyncio.to_thread(_publish_state_to_firestore, st)
                        await broadcast({"type": "state", "data": st})
                    elif act in ("resume", "weiter"):
                        async with _lock:
                            st = architect.set_paused(False)
                        await asyncio.to_thread(_publish_state_to_firestore, st)
                        await broadcast({"type": "state", "data": st})
                    elif act == "reset":
                        async with _buf_lock:
                            _transcript_buffer.clear()
                        async with _lock:
                            st = architect.reset()
                        await asyncio.to_thread(_publish_state_to_firestore, st)
                        await broadcast({"type": "state", "data": st})
                    elif act == "view":
                        async with _lock:
                            await _set_busy_and_publish(True, f"Formatiere als {val.upper()}…")
                            try:
                                await asyncio.to_thread(architect.relayout_current, val)
                            finally:
                                architect.set_busy(False, "")
                            st = architect.state.to_dict()
                        await asyncio.to_thread(_publish_state_to_firestore, st)
                        await broadcast({"type": "state", "data": st})
                    elif act == "recommend" and val:
                        async with _lock:
                            await _set_busy_and_publish(True, "Erstelle Empfehlung…")
                            try:
                                await asyncio.to_thread(architect.recommend_for_topic, val)
                            finally:
                                architect.set_busy(False, "")
                            st = architect.state.to_dict()
                        await asyncio.to_thread(_publish_state_to_firestore, st)
                        await broadcast({"type": "state", "data": st})
                    elif act == "followup":
                        async with _lock:
                            await _set_busy_and_publish(True, "Erstelle Follow-up-Karte…")
                            try:
                                card = await asyncio.to_thread(architect.generate_followup_card)
                                kid = f"meeting-followup-{int(time.time() * 1000)}"
                                payload = {
                                    "thema": card["thema"],
                                    "arm": "Meeting",
                                    "status": "offen",
                                    "zone": "gelb",
                                    "erstellt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                                    "text": card["text"],
                                    "details": card["text"],
                                    "aktion": ["ja", "nein"],
                                    "meeting_token": LIVE_TOKEN,
                                }
                                await asyncio.to_thread(lambda: _get_db().document(f"meldungen/{kid}").set(payload))
                                architect.state.decisions = ([f"Follow-up-Karte auf 1. AKTIONEN angelegt ({card['thema'][:42]})"] + architect.state.decisions)[:6]
                                architect.state.version += 1
                            finally:
                                architect.set_busy(False, "")
                            st = architect.state.to_dict()
                        await asyncio.to_thread(_publish_state_to_firestore, st)
                        await broadcast({"type": "state", "data": st})
                elif etype == "tool_call":
                    call_id = str(d.get("call_id") or doc.id)
                    tname = str(d.get("name") or "").strip()
                    args = d.get("args") if isinstance(d.get("args"), dict) else {}
                    req_mode = str(d.get("mode") or "private")
                    # HARD SERVER-SIDE SECURITY ENFORCEMENT: external meetings can NEVER access private data
                    mode = "external" if architect.state.access_scope == "external" else req_mode
                    asyncio.create_task(_handle_tool_call_async(LIVE_TOKEN, call_id, tname, args, mode))
                elif etype == "snap" and not architect.state.paused:
                    b64 = str(d.get("image_b64") or "")
                    if b64:
                        try:
                            await _set_busy_and_publish(True, "Lese Foto/Folie…")
                            raw = base64.b64decode(b64)
                            facts = await asyncio.to_thread(architect.extract_screen_facts, raw)
                            architect.set_busy(False, "")
                            if facts:
                                architect.state.last_screen_note = facts[:240]
                                async with _buf_lock:
                                    _transcript_buffer.append(f"[FOTO / FOLIE]: {facts}")
                                await _flush_buffer_now(min_chars=5)
                            else:
                                await asyncio.to_thread(_publish_state_to_firestore, architect.state.to_dict())
                        except Exception as e:
                            architect.set_busy(False, "")
                            print(f"[meeting-bot] snap decode/vision warn: {e}", flush=True)
        except Exception as e:
            print(f"[meeting-bot] inbox poll warn: {e}", flush=True)
            await asyncio.sleep(5)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    await asyncio.to_thread(_hydrate_from_firestore, LIVE_TOKEN)
    await asyncio.to_thread(_publish_state_to_firestore, architect.state.to_dict())
    task = asyncio.create_task(_buffer_flush_loop())
    inbox_task = asyncio.create_task(_firestore_inbox_loop())
    try:
        yield
    finally:
        task.cancel()
        inbox_task.cancel()


app = FastAPI(title="Octo Live Meeting Companion", lifespan=lifespan)


class TranscriptIn(BaseModel):
    text: str


class ControlIn(BaseModel):
    action: str
    value: str = ""


class NeonToolIn(BaseModel):
    name: str
    args: dict[str, Any] = {}
    mode: str = "external"


class NewSessionIn(BaseModel):
    access_scope: str = "private"
    scope_locked: bool = False
    title: str = ""
    summary: str = ""
    briefing: Any = ""
    missing_topics: list[Any] = []
    decisions: list[str] = []
    next_move: str = ""
    hook: str = ""
    sketch_enabled: bool | None = None
    mermaid: str = ""
    slides: list[dict[str, Any]] = []
    view_type: str = ""
    view_data: dict[str, Any] = {}


class UsageIn(BaseModel):
    stt_delta_s: float = 0.0
    voice_delta_s: float = 0.0


async def broadcast(payload: dict[str, Any]) -> None:
    dead: list[WebSocket] = []
    for ws in list(clients):
        try:
            await ws.send_json(payload)
        except Exception:
            dead.append(ws)
    for ws in dead:
        clients.discard(ws)


@app.get("/", response_class=HTMLResponse)
async def index() -> HTMLResponse:
    return HTMLResponse(WEB_INDEX.read_text(encoding="utf-8"))


@app.get("/api/state")
async def get_state() -> JSONResponse:
    data = architect.state.to_dict()
    data["has_visual"] = False
    data["public_url"] = _public_url()
    data["live_token"] = LIVE_TOKEN
    return JSONResponse(data)


@app.get("/api/board.svg")
async def get_board_svg() -> Response:
    svg = render_board_svg(architect.state.to_dict())
    return Response(
        content=svg,
        media_type="image/svg+xml; charset=utf-8",
        headers={"Cache-Control": "no-store"},
    )


@app.get("/api/visual")
async def get_visual():
    if VISUAL_PATH.exists():
        return FileResponse(VISUAL_PATH, media_type="image/png")
    return JSONResponse({"error": "no visual yet"}, status_code=404)


@app.post("/api/new")
async def new_meeting_session(item: NewSessionIn | None = None) -> JSONResponse:
    """Start a brand-new (optionally preloaded) meeting token without overwriting previous meetings."""
    global LIVE_TOKEN
    async with _buf_lock:
        _transcript_buffer.clear()
    async with _lock:
        LIVE_TOKEN = "m-" + uuid.uuid4().hex[:12]
        TOKEN_FILE.write_text(LIVE_TOKEN + "\n", encoding="utf-8")
        if item is not None:
            payload = item.model_dump() if hasattr(item, "model_dump") else item.dict()
            has_preload = any(payload.get(k) for k in ("title", "summary", "briefing", "missing_topics", "mermaid", "slides", "next_move", "hook")) or payload.get("sketch_enabled") is not None
            state = architect.preload(payload) if has_preload else architect.reset()
            if item.access_scope == "external":
                state = architect.set_access_scope("external", force_lock=bool(item.scope_locked))
        else:
            state = architect.reset()
    await asyncio.to_thread(_publish_state_to_firestore, state)
    await broadcast({"type": "state", "data": state})
    data = dict(state)
    data["live_token"] = LIVE_TOKEN
    data["public_url"] = _public_url()
    return JSONResponse(data)


@app.post("/api/usage")
async def push_usage(item: UsageIn) -> JSONResponse:
    async with _lock:
        st = architect.record_audio_usage(item.stt_delta_s, item.voice_delta_s)
    await asyncio.to_thread(_publish_state_to_firestore, st)
    return JSONResponse(st.get("usage") or {})


@app.post("/api/reset")
async def reset_state() -> JSONResponse:
    async with _buf_lock:
        _transcript_buffer.clear()
    async with _lock:
        state = architect.reset()
    await asyncio.to_thread(_publish_state_to_firestore, state)
    await broadcast({"type": "state", "data": state})
    return JSONResponse(state)


@app.post("/api/tool")
async def run_local_tool(item: NeonToolIn) -> JSONResponse:
    """Direct local tool endpoint for teams_joiner.py (Maya Voice Agent -> agy Gemini 4 Neon)."""
    tname = (item.name or "").strip()
    args = item.args or {}
    mode = (item.mode or "external").strip().lower()
    if tname == "ask_neon":
        task_txt = str(args.get("task") or "").strip()
        await _set_busy_and_publish(True, "Neon denkt nach…")
        try:
            res = await asyncio.to_thread(architect.ask_neon, task_txt, mode)
        finally:
            architect.set_busy(False, "")
        await asyncio.to_thread(_publish_state_to_firestore, architect.state.to_dict())
        return JSONResponse({"ok": True, "result": res})
    if tname == "update_sketch":
        instr = str(args.get("instruction") or "").strip()
        vt = str(args.get("view_type") or "").strip().lower()
        async with _lock:
            await _set_busy_and_publish(True, "Neon zeichnet Sketch…")
            try:
                if vt in ("flow", "compare", "cards", "timeline", "metrics", "auto"):
                    architect.state.forced_view = "" if vt == "auto" else vt
                if instr:
                    await asyncio.to_thread(architect.update_from_transcript, f"[SKETCH-AUFTRAG]: {instr}")
                elif vt:
                    await asyncio.to_thread(architect.relayout_current, vt)
            finally:
                architect.set_busy(False, "")
            st = architect.state.to_dict()
        await asyncio.to_thread(_publish_state_to_firestore, st)
        await broadcast({"type": "state", "data": st})
        return JSONResponse({"ok": True, "result": f"Board aktualisiert: {st.get('title')} ({st.get('view_type')}, v{st.get('version')})."})
    return JSONResponse({"ok": False, "result": f"Unbekanntes Tool: {tname}"}, status_code=400)


@app.post("/api/control")
async def control_bot(item: ControlIn) -> JSONResponse:
    act = (item.action or "").strip().lower()
    if act == "flush":
        await _flush_buffer_now(min_chars=3)
        return JSONResponse(architect.state.to_dict())
    async with _lock:
        if act == "pause":
            state = architect.set_paused(True)
        elif act in ("resume", "weiter"):
            state = architect.set_paused(False)
        elif act == "view":
            await _set_busy_and_publish(True, f"Formatiere als {item.value.upper()}…")
            try:
                state = await asyncio.to_thread(architect.relayout_current, item.value)
            finally:
                architect.set_busy(False, "")
            state = architect.state.to_dict()
        elif act == "recommend":
            await _set_busy_and_publish(True, "Erstelle Empfehlung…")
            try:
                state = await asyncio.to_thread(architect.recommend_for_topic, item.value)
            finally:
                architect.set_busy(False, "")
            state = architect.state.to_dict()
        else:
            return JSONResponse({"error": f"unknown action: {act}"}, status_code=400)
    await asyncio.to_thread(_publish_state_to_firestore, state)
    await broadcast({"type": "state", "data": state})
    return JSONResponse(state)


@app.post("/api/transcript")
async def push_transcript(item: TranscriptIn) -> JSONResponse:
    if architect.state.paused:
        return JSONResponse(architect.state.to_dict())
    async with _lock:
        await _set_busy_and_publish(True, "Aktualisiere Board…")
        try:
            state = await asyncio.to_thread(architect.update_from_transcript, item.text)
        finally:
            architect.set_busy(False, "")
        state = architect.state.to_dict()
    await asyncio.to_thread(_publish_state_to_firestore, state)
    await broadcast({"type": "state", "data": state})
    return JSONResponse(state)


@app.post("/api/buffer")
async def push_buffer(item: TranscriptIn) -> JSONResponse:
    if architect.state.paused:
        return JSONResponse({"ok": True, "paused": True, "buffered_chars": 0, "interval_s": BUFFER_INTERVAL_S})
    txt = (item.text or "").strip()
    if txt:
        async with _buf_lock:
            _transcript_buffer.append(txt)
            pending = len(" ".join(_transcript_buffer))
        await broadcast({"type": "transcript_live", "text": txt, "pending_chars": pending})
        return JSONResponse({"ok": True, "buffered_chars": pending, "interval_s": BUFFER_INTERVAL_S})
    return JSONResponse({"ok": True, "buffered_chars": 0, "interval_s": BUFFER_INTERVAL_S})


@app.post("/api/screen")
async def push_screen(file: UploadFile = File(...)) -> JSONResponse:
    if architect.state.paused:
        return JSONResponse({"ok": True, "paused": True, "extracted": ""})
    raw = await file.read()
    facts = await asyncio.to_thread(architect.extract_screen_facts, raw)
    if not facts:
        return JSONResponse({"ok": True, "extracted": ""})
    architect.state.last_screen_note = facts[:240]
    async with _buf_lock:
        _transcript_buffer.append(f"[FOLIE / SCREENSHARE]: {facts}")
        pending = len(" ".join(_transcript_buffer))
    return JSONResponse({"ok": True, "extracted": facts, "buffered_chars": pending})


@app.post("/api/dg-token")
async def dg_token() -> JSONResponse:
    key = os.environ.get("DEEPGRAM_API_KEY", "").strip()
    if not key:
        return JSONResponse({"error": "DEEPGRAM_API_KEY not set"}, status_code=503)
    req = urllib.request.Request(
        "https://api.deepgram.com/v1/auth/grant",
        data=json.dumps({"time_to_live_in_seconds": 30}).encode("utf-8"),
        headers={"Authorization": f"Token {key}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return JSONResponse({"token": data.get("access_token", "")})
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=502)


@app.post("/api/audio")
async def push_audio(file: UploadFile = File(...), buffered: bool = Query(default=True)) -> JSONResponse:
    if architect.state.paused:
        return JSONResponse({"transcript": "", "paused": True, "state": architect.state.to_dict()})
    raw = await file.read()
    suffix = pathlib.Path(file.filename or "chunk.webm").suffix or ".webm"
    text = await asyncio.to_thread(architect.transcribe_audio, raw, suffix)
    if not text:
        return JSONResponse({"transcript": "", "state": architect.state.to_dict()})
    if buffered:
        async with _buf_lock:
            _transcript_buffer.append(text)
            pending = len(" ".join(_transcript_buffer))
        return JSONResponse({"transcript": text, "buffered_chars": pending, "interval_s": BUFFER_INTERVAL_S})
    async with _lock:
        state = await asyncio.to_thread(architect.update_from_transcript, text)
    await asyncio.to_thread(_publish_state_to_firestore, state)
    await broadcast({"type": "state", "data": state})
    return JSONResponse({"transcript": text, "state": state})


@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket) -> None:
    await ws.accept()
    clients.add(ws)
    await ws.send_json({"type": "state", "data": architect.state.to_dict()})
    try:
        while True:
            await ws.receive_text()
    except WebSocketDisconnect:
        clients.discard(ws)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=8790)
