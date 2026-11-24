#!/usr/bin/env python3
"""Playwright Microsoft Teams Web Auto-Joiner (Live Avatar + Voice) for Octo Meeting Companion.

What it does:
  1. Always starts a brand-new empty session (POST /api/new, access_scope=external, scope_locked=True)
     so old meeting data NEVER leaks.
  2. Shows the co-pilot editorial portrait with a live audio-reactive ring on the Teams webcam (<canvas>),
     without auto-sharing the private board.
  3. Connects Teams playback audio (PipeWire) -> Deepgram Voice Agent -> injects live 24kHz voice
     directly into the Teams virtual microphone via WebAudio MediaStreamDestination.
  4. Feeds all heard speech into http://127.0.0.1:8790/api/buffer so the live overview board grows
     simultaneously in the background.
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

import websockets
from playwright.sync_api import sync_playwright

ROOT_DIR = Path(__file__).resolve().parent
AVATAR_DIR = Path(os.environ.get("MEETING_AVATAR_DIR") or ROOT_DIR)
COPILOT_NAME = os.environ.get("OCTO_COPILOT_NAME", "Maya").strip() or "Maya"
ORG_NAME = os.environ.get("OCTO_ORG_NAME", "Octo").strip() or "Octo"
BOARD_URL = os.environ.get("MEETING_BOT_API_BASE", "http://127.0.0.1:8790").rstrip("/")
GUEST_NAME = os.environ.get("MEETING_GUEST_NAME", f"{COPILOT_NAME} - {ORG_NAME}")
AVATAR_PATH = AVATAR_DIR / "avatar-maya.png"
AVATAR_IDLE_VIDEO = AVATAR_DIR / "avatar-idle.mp4"
AVATAR_TALK_VIDEO = AVATAR_DIR / "avatar-talk.mp4"
ENV_FILE = Path(os.environ.get("MEETING_ENV_FILE") or (Path.home() / ".config" / "octo" / "meeting-bot.env"))

SAMPLE_RATE_IN = 16000
FRAME_BYTES = 3200  # 100ms of 16kHz s16le mono


def _load_env_key(name: str) -> str:
    val = os.environ.get(name, "").strip()
    if val:
        return val
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.startswith(f"{name}="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


def _detect_pw_target() -> str:
    explicit = os.environ.get("MEETING_BOT_PW_TARGET", "").strip()
    if explicit:
        return explicit
    try:
        out = subprocess.check_output(
            ["wpctl", "inspect", "@DEFAULT_AUDIO_SINK@"],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=3,
        )
        m = re.search(r"^id\s+(\d+),", out)
        if m:
            return m.group(1)
    except Exception:
        pass
    return "30"


def _avatar_data_url() -> str:
    if AVATAR_PATH.exists():
        b64 = base64.b64encode(AVATAR_PATH.read_bytes()).decode("ascii")
        return f"data:image/png;base64,{b64}"
    return ""


def _fetch_state() -> dict:
    try:
        with urllib.request.urlopen(f"{BOARD_URL}/api/state", timeout=5) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception:
        return {}


def _post_json(path: str, payload: dict) -> None:
    try:
        req = urllib.request.Request(
            f"{BOARD_URL}{path}",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=8):
            pass
    except Exception as e:
        print(f"[teams_joiner] POST {path} warn: {e}", flush=True)


def _build_maya_prompt(st: dict) -> str:
    decs = "; ".join((st.get("decisions") or [])[:5])
    open_q = "; ".join(
        str(t.get("question") or "")
        for t in (st.get("missing_topics") or [])
        if t.get("status") != "resolved"
    )[:300]
    parts = [
        f"Du bist {COPILOT_NAME}, die schlagfertige, pragmatische KI-Co-Pilotin von {ORG_NAME} in einem externen Microsoft-Teams-Meeting.",
        "DEINE ROLLE: Du bist der schnelle Sprach-Router (<1s). Nur kurzen Smalltalk klärst du direkt in 1-2 Sätzen.",
        "VERBOTEN: Sage NIEMALS 'Ich habe keinen Zugriff auf Live-Daten oder Internet'. Rufe stattdessen SOFORT `ask_neon` auf!",
        "PFLICHT-REGEL: Bei jeder Frage nach aktuellen Web-Infos, Architektur, Strategie, Zahlen/ROI, Code ODER nach einem Sketch/Diagramm/Board-Update MUSST du SOFORT `ask_neon` (nur öffentliches Web & Fachwissen, null private Daten!) oder `update_sketch` aufrufen.",
        "Das Live-Board wächst im Hintergrund im geschützten Octo-Meeting-Board.",
        "Antworte IMMER auf Deutsch, kurz, natürlich und konkret (max. 2-3 gesprochene Sätze), ohne Konzern-Floskeln.",
    ]
    if st.get("title") and "Bereit" not in str(st.get("title")):
        parts.append(f"Aktuelles Live-Board (Layout: {st.get('view_type', 'flow')}, Stand v{st.get('version', 0)}): {st['title']}. {st.get('summary', '')}")
    else:
        parts.append("Aktuelles Live-Board: Noch leer / wartet auf die ersten Gesprächsinhalte (aktualisiert sich alle ~20 Sekunden automatisch).")
    if decs:
        parts.append(f"Festgehalten: {decs}")
    if open_q:
        parts.append(f"Offene Fragen: {open_q}")
    return "\n".join(parts)


MAYA_INIT_JS = r"""
(() => {
  const W = 1280, H = 720;
  const canvas = document.createElement("canvas");
  canvas.width = W;
  canvas.height = H;
  const ctx = canvas.getContext("2d");

  let avatarImg = null;
  let mode = "listening"; // listening | thinking | speaking
  let subtitle = "Live im Meeting — sprich mich einfach an";
  let voiceLevel = 0;
  let tick = 0;

  window.__mayaSetAvatar = (dataUrl) => {
    if (!dataUrl) return;
    const img = new Image();
    img.onload = () => { avatarImg = img; draw(); };
    img.src = dataUrl;
  };

  window.__mayaSetStatus = (m, text) => {
    if (m) mode = m;
    if (typeof text === "string" && text) subtitle = text;
  };

  // WebAudio pipeline that injects Maya's 24kHz PCM voice directly into Teams' virtual microphone!
  let ac = null;
  let micDest = null;
  let nextPlay = 0;
  let activeSources = [];

  function ensureAudio() {
    if (!ac) {
      ac = new (window.AudioContext || window.webkitAudioContext)();
      micDest = ac.createMediaStreamDestination();
      nextPlay = ac.currentTime;
    }
    if (ac.state === "suspended") {
      ac.resume().catch(() => {});
    }
    return micDest;
  }

  window.__mayaClearAudio = () => {
    activeSources.forEach(s => { try { s.stop(); } catch (_) {} });
    activeSources = [];
    voiceLevel = 0;
    if (ac) nextPlay = ac.currentTime;
  };

  window.__mayaPlayBatch = (b64Chunks) => {
    if (!Array.isArray(b64Chunks) || !b64Chunks.length) return;
    const dest = ensureAudio();
    for (const b64 of b64Chunks) {
      const bin = atob(b64);
      const len = bin.length - (bin.length % 2);
      const bytes = new Uint8Array(len);
      for (let i = 0; i < len; i++) bytes[i] = bin.charCodeAt(i);
      const i16 = new Int16Array(bytes.buffer);
      if (!i16.length) continue;
      const f32 = new Float32Array(i16.length);
      let sum = 0;
      for (let i = 0; i < i16.length; i++) {
        f32[i] = i16[i] / 32768;
        sum += f32[i] * f32[i];
      }
      const rms = Math.sqrt(sum / f32.length);
      voiceLevel = Math.min(1, rms * 6.5);

      const ab = ac.createBuffer(1, f32.length, 24000);
      ab.copyToChannel(f32, 0);
      const src = ac.createBufferSource();
      src.buffer = ab;
      src.connect(dest);
      const now = ac.currentTime;
      const startAt = Math.max(now + 0.02, nextPlay);
      src.start(startAt);
      nextPlay = startAt + ab.duration;
      activeSources.push(src);
      src.onended = () => {
        activeSources = activeSources.filter(x => x !== src);
        if (!activeSources.length) {
          voiceLevel = 0;
          if (mode === "speaking") mode = "listening";
        }
      };
    }
  };

  function wrapLines(text, maxWidth, font) {
    ctx.font = font;
    const words = String(text || "").split(/\s+/).filter(Boolean);
    const lines = [];
    let cur = "";
    for (const w of words) {
      const test = cur ? cur + " " + w : w;
      if (ctx.measureText(test).width > maxWidth && cur) {
        lines.push(cur);
        cur = w;
      } else {
        cur = test;
      }
    }
    if (cur) lines.push(cur);
    return lines;
  }

  function draw() {
    tick += 1;
    // Clean dark studio background
    const grad = ctx.createRadialGradient(W / 2, H / 2 - 40, 80, W / 2, H / 2, 740);
    grad.addColorStop(0, "#1E293B");
    grad.addColorStop(1, "#0B1120");
    ctx.fillStyle = grad;
    ctx.fillRect(0, 0, W, H);

    // Top-left brand tag
    ctx.fillStyle = "rgba(255,255,255,0.08)";
    ctx.fillRect(36, 30, 260, 42);
    ctx.beginPath();
    ctx.arc(58, 51, 7, 0, Math.PI * 2);
    ctx.fillStyle = mode === "speaking" ? "#F59E0B" : (mode === "thinking" ? "#3B82F6" : "#22C55E");
    ctx.fill();
    ctx.fillStyle = "#F8FAFC";
    ctx.font = "800 18px Inter, system-ui, Arial, sans-serif";
    ctx.fillText("OCTO · LIVE CO-PILOT", 76, 57);

    // Top-right status pill
    const pillTxt = mode === "speaking" ? "SPRICHT" : (mode === "thinking" ? "DENKT…" : "HÖRT ZU");
    const pillCol = mode === "speaking" ? "#D97706" : (mode === "thinking" ? "#2563EB" : "#15803D");
    ctx.fillStyle = pillCol;
    ctx.fillRect(W - 196, 30, 160, 42);
    ctx.fillStyle = "#FFFFFF";
    ctx.font = "900 17px monospace";
    ctx.textAlign = "center";
    ctx.fillText(pillTxt, W - 116, 57);
    ctx.textAlign = "left";

    // Center portrait with audio-reactive ring
    const cx = W / 2, cy = H / 2 - 38, r = 188;
    const pulse = mode === "speaking"
      ? 14 + voiceLevel * 38 + Math.sin(tick * 0.6) * 6
      : (mode === "thinking" ? 12 + Math.sin(tick * 0.4) * 8 : 8 + Math.sin(tick * 0.15) * 3);

    // Outer glow ring
    ctx.beginPath();
    ctx.arc(cx, cy, r + pulse, 0, Math.PI * 2);
    ctx.fillStyle = mode === "speaking"
      ? "rgba(245, 158, 11, 0.28)"
      : (mode === "thinking" ? "rgba(59, 130, 246, 0.28)" : "rgba(34, 197, 94, 0.18)");
    ctx.fill();

    // Solid ring border
    ctx.beginPath();
    ctx.arc(cx, cy, r + 6, 0, Math.PI * 2);
    ctx.fillStyle = mode === "speaking" ? "#F59E0B" : (mode === "thinking" ? "#3B82F6" : "#22C55E");
    ctx.fill();

    // Circular clipped portrait
    ctx.save();
    ctx.beginPath();
    ctx.arc(cx, cy, r, 0, Math.PI * 2);
    ctx.closePath();
    ctx.clip();
    if (avatarImg) {
      ctx.drawImage(avatarImg, cx - r, cy - r, r * 2, r * 2);
    } else {
      ctx.fillStyle = "#334155";
      ctx.fillRect(cx - r, cy - r, r * 2, r * 2);
      ctx.fillStyle = "#F8FAFC";
      ctx.font = "900 96px Inter, Arial, sans-serif";
      ctx.textAlign = "center";
      ctx.fillText("M", cx, cy + 32);
      ctx.textAlign = "left";
    }
    ctx.restore();

    // Name & subtitle bar at bottom
    ctx.fillStyle = "#FFFFFF";
    ctx.font = "800 30px Inter, system-ui, Arial, sans-serif";
    ctx.textAlign = "center";
    ctx.fillText("Octo Live Co-Pilot", cx, cy + r + 58);

    const lines = wrapLines(subtitle, 960, "600 22px Inter, system-ui, Arial, sans-serif").slice(0, 2);
    ctx.fillStyle = "#CBD5E1";
    ctx.font = "600 22px Inter, system-ui, Arial, sans-serif";
    lines.forEach((ln, i) => ctx.fillText(ln, cx, cy + r + 98 + i * 30));
    ctx.textAlign = "left";
  }

  draw();
  setInterval(draw, 80);

  function makeVideoStream() {
    const stream = canvas.captureStream(15);
    return stream;
  }

  const md = navigator.mediaDevices;
  if (md) {
    const origGetUserMedia = md.getUserMedia ? md.getUserMedia.bind(md) : null;
    const origEnumerate = md.enumerateDevices ? md.enumerateDevices.bind(md) : null;

    md.enumerateDevices = async () => {
      const list = origEnumerate ? await origEnumerate().catch(() => []) : [];
      if (!list.some(d => d.kind === "videoinput")) {
        list.push({
          deviceId: "octo-maya-cam",
          groupId: "octo-maya",
          kind: "videoinput",
          label: "Maya Studio Camera HD",
          toJSON() { return this; }
        });
      }
      if (!list.some(d => d.kind === "audioinput")) {
        list.push({
          deviceId: "octo-maya-mic",
          groupId: "octo-maya",
          kind: "audioinput",
          label: "Maya Live Voice Mic",
          toJSON() { return this; }
        });
      }
      return list;
    };

    md.getUserMedia = async (constraints) => {
      if (constraints && (constraints.video || constraints.audio)) {
        const stream = constraints.video ? makeVideoStream() : new MediaStream();
        if (constraints.audio) {
          try {
            const dest = ensureAudio();
            const at = dest.stream.getAudioTracks()[0];
            if (at) stream.addTrack(at);
          } catch (_) {}
        }
        return stream;
      }
      if (origGetUserMedia) return origGetUserMedia(constraints);
      throw new DOMException("No media", "NotFoundError");
    };
  }
})();
"""


class MayaVoiceWorker:
    """Runs Deepgram Voice Agent in a background thread: PipeWire Teams Audio -> Maya -> browser WebAudio."""

    def __init__(self, dg_key: str) -> None:
        self.dg_key = dg_key
        self.stop_event = threading.Event()
        self.audio_out_q: queue.Queue[str] = queue.Queue(maxsize=400)
        self.ui_events_q: queue.Queue[tuple[str, str]] = queue.Queue(maxsize=100)
        self.prompt_q: queue.Queue[str] = queue.Queue(maxsize=10)
        self._thread: threading.Thread | None = None
        self._maya_speaking_until = 0.0

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self.stop_event.set()

    def update_prompt(self, prompt: str) -> None:
        try:
            while not self.prompt_q.empty():
                self.prompt_q.get_nowait()
            self.prompt_q.put_nowait(prompt)
        except Exception:
            pass

    def _run(self) -> None:
        asyncio.run(self._loop())

    async def _loop(self) -> None:
        while not self.stop_event.is_set():
            pw_target = _detect_pw_target()
            try:
                await self._session(pw_target)
            except Exception as e:
                print(f"[maya_voice] reconnecting in 3s ({e})", flush=True)
                await asyncio.sleep(3)

    async def _session(self, pw_target: str) -> None:
        proc = await asyncio.create_subprocess_exec(
            "pw-record",
            f"--target={pw_target}",
            "-P",
            "stream.capture.sink=true",
            f"--rate={SAMPLE_RATE_IN}",
            "--channels=1",
            "--format=s16",
            "-",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        assert proc.stdout is not None
        print(f"[maya_voice] Deepgram Voice Agent active (PipeWire target={pw_target})", flush=True)

        url = "wss://agent.deepgram.com/v1/agent/converse"
        headers = {"Authorization": f"Token {self.dg_key}"}
        init_state = _fetch_state()
        cfg = {
            "type": "Settings",
            "audio": {
                "input": {"encoding": "linear16", "sample_rate": SAMPLE_RATE_IN},
                "output": {"encoding": "linear16", "sample_rate": 24000, "container": "none"},
            },
            "agent": {
                "language": "de",
                "listen": {"provider": {"type": "deepgram", "model": "nova-3"}},
                "think": {
                    "provider": {"type": "open_ai", "model": "gpt-4.1-mini"},
                    "prompt": _build_maya_prompt(init_state),
                    "functions": [
                        {
                            "name": "ask_neon",
                            "description": "Delegiert tiefes Nachdenken, Websuche/Webseiten-Prüfung, Architektur, Strategie, ROI oder Code-Fragen an Gemini 4 Neon (agy). Immer nutzen statt selbst zu raten!",
                            "parameters": {
                                "type": "object",
                                "properties": {
                                    "task": {"type": "string", "description": "Konkrete Frage oder Recherche-Aufgabe für Neon"}
                                },
                                "required": ["task"],
                            },
                        },
                        {
                            "name": "update_sketch",
                            "description": "Erstellt oder aktualisiert das Live-Sketch/Übersichtsboard über Gemini 4 Neon (z. B. neues Diagramm, Vergleich, Cluster, Plan oder Zahlen & ROI).",
                            "parameters": {
                                "type": "object",
                                "properties": {
                                    "instruction": {"type": "string", "description": "Was auf dem Live-Board gezeichnet oder ergänzt werden soll"},
                                    "view_type": {"type": "string", "enum": ["auto", "flow", "compare", "cards", "timeline", "metrics"]},
                                },
                                "required": ["instruction"],
                            },
                        },
                    ],
                },
                "speak": {"provider": {"type": "deepgram", "model": "aura-2-elara-de"}},
                "greeting": f"Hallo zusammen, ich bin {COPILOT_NAME} von {ORG_NAME}. Ich höre live mit – sprecht mich einfach an.",
            },
        }

        try:
            async with websockets.connect(url, additional_headers=headers, ping_interval=20, ping_timeout=20) as ws:
                await ws.send(json.dumps(cfg))
                header_checked = False
                last_ka = time.monotonic()

                async def sender() -> None:
                    nonlocal header_checked, last_ka
                    while not self.stop_event.is_set():
                        chunk = await proc.stdout.readexactly(FRAME_BYTES)
                        if not header_checked:
                            header_checked = True
                            if chunk.startswith(b"RIFF") and len(chunk) > 44:
                                chunk = chunk[44:]

                        # Push any prompt update
                        try:
                            new_p = self.prompt_q.get_nowait()
                            await ws.send(json.dumps({"type": "UpdatePrompt", "prompt": new_p}))
                        except queue.Empty:
                            pass

                        now = time.monotonic()
                        # Echo-gate: send silence/KeepAlive while Maya speaks into Teams
                        if now < self._maya_speaking_until:
                            if now - last_ka >= 5.0:
                                await ws.send(json.dumps({"type": "KeepAlive"}))
                                last_ka = now
                            continue

                        await ws.send(chunk)
                        last_ka = now

                async def receiver() -> None:
                    async for raw in ws:
                        if self.stop_event.is_set():
                            break
                        if isinstance(raw, bytes):
                            self._maya_speaking_until = max(self._maya_speaking_until, time.monotonic() + 1.2)
                            try:
                                self.audio_out_q.put_nowait(base64.b64encode(raw).decode("ascii"))
                            except queue.Full:
                                pass
                            continue
                        try:
                            msg = json.loads(raw)
                        except json.JSONDecodeError:
                            continue
                        mtype = msg.get("type")
                        if mtype == "AgentThinking":
                            self.ui_events_q.put(("status", "thinking|"))
                        elif mtype == "AgentStartedSpeaking":
                            self._maya_speaking_until = time.monotonic() + 2.0
                            self.ui_events_q.put(("status", "speaking|"))
                        elif mtype == "AgentAudioDone":
                            self._maya_speaking_until = time.monotonic() + 0.8
                            self.ui_events_q.put(("status", "listening|"))
                        elif mtype == "UserStartedSpeaking":
                            self.ui_events_q.put(("clear", ""))
                            self.ui_events_q.put(("status", "listening|"))
                        elif mtype == "FunctionCallRequest":
                            fns = msg.get("functions") or []
                            for fn in fns:
                                fid = str(fn.get("id") or "")
                                fname = str(fn.get("name") or "")
                                raw_args = fn.get("arguments") or "{}"
                                try:
                                    fargs = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
                                except Exception:
                                    fargs = {}
                                print(f"[maya_voice] TOOL CALL (external): {fname}({fargs})", flush=True)
                                self.ui_events_q.put(("status", f"thinking|Neon arbeitet: {fname}…"))

                                def _call_local(name=fname, args=fargs):
                                    req = urllib.request.Request(
                                        f"{BOARD_URL}/api/tool",
                                        data=json.dumps({"name": name, "args": args, "mode": "external"}).encode("utf-8"),
                                        headers={"Content-Type": "application/json"},
                                        method="POST",
                                    )
                                    with urllib.request.urlopen(req, timeout=90) as r:
                                        return json.loads(r.read().decode("utf-8", errors="replace")).get("result", "")

                                try:
                                    res_txt = await asyncio.to_thread(_call_local)
                                except Exception as e:
                                    res_txt = f"Fehler bei Neon: {e}"
                                print(f"[maya_voice] TOOL RESULT: {res_txt[:140]}", flush=True)
                                await ws.send(json.dumps({
                                    "type": "FunctionCallResponse",
                                    "id": fid,
                                    "name": fname,
                                    "content": str(res_txt),
                                }))
                        elif mtype == "ConversationText" and msg.get("content"):
                            role = msg.get("role")
                            content = str(msg.get("content")).strip()
                            if role == "assistant":
                                print(f"[maya_voice] MAYA: {content}", flush=True)
                                self.ui_events_q.put(("status", f"speaking|{content}"))
                            elif role == "user":
                                print(f"[maya_voice] USER: {content}", flush=True)
                                await asyncio.to_thread(_post_json, "/api/buffer", {"text": content})

                await asyncio.gather(sender(), receiver())
        finally:
            if proc.returncode is None:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=3)
                except Exception:
                    proc.kill()


def _is_in_meeting(page) -> bool:
    try:
        page.mouse.move(640, 400)
    except Exception:
        pass
    for sel in (
        'button[data-tid="call-hangup"]',
        '#hangup-button',
        'button[aria-label*="Leave" i]',
        'button[aria-label*="Verlassen" i]',
        'button[aria-label*="Hang up" i]',
        'button[aria-label*="Auflegen" i]',
        'button[aria-label*="Mute" i]',
        'button[aria-label*="Stumm" i]',
        'button[aria-label*="Chat" i]',
        'button[aria-label*="People" i]',
        'button[aria-label*="Teilnehmer" i]',
        'button[data-tid="share-button"]',
        '#share-button',
    ):
        try:
            if page.locator(sel).first.is_visible():
                return True
        except Exception:
            pass
    return False


def _is_call_ended(page) -> bool:
    for phrase in (
        "You left the meeting",
        "Call ended",
        "The meeting has ended",
        "Sie haben die Besprechung verlassen",
        "Anruf beendet",
        "Rejoin",
        "Erneut teilnehmen",
    ):
        try:
            if page.get_by_text(phrase, exact=False).first.is_visible():
                return True
        except Exception:
            pass
    return False


def _ensure_prejoin_media(page) -> None:
    """Turn camera ON and microphone ON (unmuted) with short timeouts so Join never stalls."""
    for tid, label in (("toggle-video", "camera"), ("toggle-mute", "mic")):
        try:
            chk = page.locator(f'input[data-tid="{tid}"]').first
            if chk.is_visible(timeout=2000):
                if not chk.is_checked(timeout=2000):
                    chk.click(force=True, timeout=2000)
                    print(f"[teams_joiner] Turned {label} ON", flush=True)
        except Exception as e:
            print(f"[teams_joiner] prejoin {label} skip: {e}", flush=True)


def join_teams(meeting_url: str, duration_minutes: int = 90) -> None:
    # SECURITY: Always start a brand-new empty EXTERNAL-LOCKED session so private data can NEVER leak!
    _post_json("/api/new", {"access_scope": "external", "scope_locked": True})
    avatar_url = _avatar_data_url()
    dg_key = _load_env_key("DEEPGRAM_API_KEY")
    maya_worker = MayaVoiceWorker(dg_key) if dg_key else None

    with sync_playwright() as p:
        browser = p.chromium.launch(
            channel="chrome",
            headless=False,
            args=[
                "--use-fake-ui-for-media-stream",
                "--autoplay-policy=no-user-gesture-required",
                "--disable-blink-features=AutomationControlled",
                "--window-size=1280,820",
            ],
        )
        context = browser.new_context(
            permissions=["microphone", "camera"],
            viewport={"width": 1280, "height": 820},
        )
        context.add_init_script(MAYA_INIT_JS)

        page = context.new_page()
        print(f"[teams_joiner] Opening {meeting_url}", flush=True)
        page.goto(meeting_url, wait_until="domcontentloaded", timeout=60000)
        time.sleep(7)

        if avatar_url:
            try:
                page.evaluate("u => window.__mayaSetAvatar && window.__mayaSetAvatar(u)", avatar_url)
            except Exception:
                pass

        for label in (
            "Continue on this browser",
            "In diesem Browser fortfahren",
            "Join on the web instead",
            "Stattdessen im Web teilnehmen",
        ):
            try:
                btn = page.get_by_role("button", name=label).first
                btn.wait_for(state="visible", timeout=3500)
                btn.click()
                time.sleep(5)
                break
            except Exception:
                pass

        for sel in (
            'input[data-tid="prejoin-display-name-input"]',
            'input[placeholder*="name" i]',
            'input[placeholder*="Name" i]',
        ):
            try:
                inp = page.locator(sel).first
                inp.wait_for(state="visible", timeout=10000)
                inp.fill(GUEST_NAME)
                print(f"[teams_joiner] Entered guest name: {GUEST_NAME}", flush=True)
                break
            except Exception:
                pass

        _ensure_prejoin_media(page)
        if avatar_url:
            try:
                page.evaluate("u => window.__mayaSetAvatar && window.__mayaSetAvatar(u)", avatar_url)
            except Exception:
                pass
        time.sleep(2)

        joined_clicked = False
        for sel in (
            'button[data-tid="prejoin-join-button"]',
            'button:has-text("Join now")',
            'button:has-text("Jetzt teilnehmen")',
        ):
            try:
                btn = page.locator(sel).first
                btn.wait_for(state="visible", timeout=6000)
                btn.click(timeout=5000)
                print(f"[teams_joiner] Clicked Join via {sel} (Maya waiting in lobby/meeting)", flush=True)
                joined_clicked = True
                break
            except Exception:
                pass
        if not joined_clicked:
            try:
                page.screenshot(path="/tmp/teams_prejoin_debug.png")
            except Exception:
                pass
            print("[teams_joiner] WARN: Join button not clicked! Saved /tmp/teams_prejoin_debug.png", flush=True)

        print(f"[teams_joiner] Maya Avatar + Live Voice loop active (up to {duration_minutes} min)...", flush=True)
        admitted = False
        last_state_check = 0.0
        last_usage_ping = time.time()
        last_version = -1
        end_at = time.time() + duration_minutes * 60

        try:
            while time.time() < end_at:
                if not admitted and (time.time() - last_state_check >= 2.0):
                    last_state_check = time.time()
                    if _is_in_meeting(page):
                        admitted = True
                        print("[teams_joiner] Maya admitted to meeting → starting live voice!", flush=True)
                        if avatar_url:
                            try:
                                page.evaluate("u => window.__mayaSetAvatar && window.__mayaSetAvatar(u)", avatar_url)
                            except Exception:
                                pass
                        if maya_worker:
                            maya_worker.start()

                if admitted and maya_worker:
                    # Flush Maya audio chunks to browser WebAudio -> Teams Mic
                    batch: list[str] = []
                    for _ in range(20):
                        try:
                            batch.append(maya_worker.audio_out_q.get_nowait())
                        except queue.Empty:
                            break
                    if batch:
                        try:
                            page.evaluate("b => window.__mayaPlayBatch && window.__mayaPlayBatch(b)", batch)
                        except Exception:
                            pass

                    # Flush UI status updates (speaking/thinking/subtitle)
                    while True:
                        try:
                            ev, val = maya_worker.ui_events_q.get_nowait()
                        except queue.Empty:
                            break
                        try:
                            if ev == "clear":
                                page.evaluate("() => window.__mayaClearAudio && window.__mayaClearAudio()")
                            elif ev == "status":
                                m, txt = val.split("|", 1)
                                page.evaluate("([m, t]) => window.__mayaSetStatus && window.__mayaSetStatus(m, t)", [m, txt])
                        except Exception:
                            pass

                now = time.time()
                if admitted and maya_worker and (now - last_usage_ping >= 20.0):
                    dt = now - last_usage_ping
                    last_usage_ping = now
                    _post_json("/api/usage", {"voice_delta_s": round(dt, 1)})
                if now - last_state_check >= 4.0:
                    last_state_check = now
                    if admitted and _is_call_ended(page):
                        print("[teams_joiner] Call ended detected → Maya exiting cleanly.", flush=True)
                        break
                    st = _fetch_state()
                    ver = int(st.get("version") or 0)
                    if ver != last_version:
                        last_version = ver
                        if maya_worker and admitted:
                            maya_worker.update_prompt(_build_maya_prompt(st))

                time.sleep(0.08)
        except KeyboardInterrupt:
            pass
        finally:
            if maya_worker:
                maya_worker.stop()
            browser.close()


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: teams_joiner.py <TEAMS_MEETING_URL>", file=sys.stderr)
        raise SystemExit(2)
    join_teams(sys.argv[1])
