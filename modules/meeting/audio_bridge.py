#!/usr/bin/env python3
"""PipeWire -> Deepgram Nova-3 Live WebSocket -> 20s-Buffer audio bridge (V2).

Captures active Teams Web Chrome playback audio from the PipeWire default sink monitor
as live 16kHz 16-bit mono PCM, gates silence locally (RMS check -> sends only KeepAlive
during silence), and streams speech in real time to Deepgram Nova-3 WebSocket.
Final transcripts are posted immediately to http://127.0.0.1:8790/api/buffer.
"""
from __future__ import annotations

import array
import asyncio
import json
import math
import os
import re
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import websockets

API_BASE = os.environ.get("MEETING_BOT_API_BASE", "http://127.0.0.1:8790").rstrip("/")
ENV_FILE = Path(os.environ.get("MEETING_ENV_FILE") or (Path.home() / ".config" / "octo" / "meeting-bot.env"))

SAMPLE_RATE = 16000
FRAME_MS = 100
FRAME_BYTES = SAMPLE_RATE * 2 * FRAME_MS // 1000  # 3200 bytes = 100ms of s16le mono
RMS_THRESHOLD = int(os.environ.get("MEETING_BOT_RMS_THRESHOLD", "180"))
SILENCE_HANGOVER_S = float(os.environ.get("MEETING_BOT_HANGOVER_S", "2.5"))
KEEPALIVE_INTERVAL_S = 8.0

DG_WS_URL = (
    "wss://api.deepgram.com/v1/listen"
    "?model=nova-3&encoding=linear16&sample_rate=16000&channels=1"
    "&language=multi&diarize=true&smart_format=true&endpointing=400&interim_results=false&mip_opt_out=true"
)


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


def _pcm_rms(chunk: bytes) -> float:
    if len(chunk) < 2:
        return 0.0
    if len(chunk) % 2:
        chunk = chunk[:-1]
    samples = array.array("h")
    samples.frombytes(chunk)
    if not samples:
        return 0.0
    total = sum(s * s for s in samples)
    return math.sqrt(total / len(samples))


def _post_buffer(text: str) -> dict:
    req = urllib.request.Request(
        f"{API_BASE}/api/buffer",
        data=json.dumps({"text": text}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def _is_bot_paused() -> bool:
    try:
        with urllib.request.urlopen(f"{API_BASE}/api/state", timeout=3) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        return bool(data.get("paused"))
    except Exception:
        return False


async def _stream_session(dg_key: str, pw_target: str) -> None:
    proc = await asyncio.create_subprocess_exec(
        "pw-record",
        f"--target={pw_target}",
        "-P",
        "stream.capture.sink=true",
        f"--rate={SAMPLE_RATE}",
        "--channels=1",
        "--format=s16",
        "-",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    assert proc.stdout is not None
    print(f"[audio_bridge] Deepgram WS live stream active (PipeWire target={pw_target}, RMS>={RMS_THRESHOLD})", flush=True)

    headers = {"Authorization": f"Token {dg_key}"}
    try:
        async with websockets.connect(DG_WS_URL, additional_headers=headers, ping_interval=20, ping_timeout=20) as ws:
            last_speech_ts = 0.0
            last_keepalive_ts = time.monotonic()
            paused_cached = False
            last_pause_check = 0.0
            header_checked = False

            async def sender() -> None:
                nonlocal last_speech_ts, last_keepalive_ts, paused_cached, last_pause_check, header_checked
                while True:
                    chunk = await proc.stdout.readexactly(FRAME_BYTES)
                    if not header_checked:
                        header_checked = True
                        if chunk.startswith(b"RIFF") and len(chunk) > 44:
                            chunk = chunk[44:]

                    now = time.monotonic()
                    if now - last_pause_check > 3.0:
                        paused_cached = await asyncio.to_thread(_is_bot_paused)
                        last_pause_check = now

                    if paused_cached:
                        if now - last_keepalive_ts >= KEEPALIVE_INTERVAL_S:
                            await ws.send(json.dumps({"type": "KeepAlive"}))
                            last_keepalive_ts = now
                        continue

                    rms = _pcm_rms(chunk)
                    if rms >= RMS_THRESHOLD:
                        last_speech_ts = now

                    if now - last_speech_ts <= SILENCE_HANGOVER_S:
                        await ws.send(chunk)
                        last_keepalive_ts = now
                    elif now - last_keepalive_ts >= KEEPALIVE_INTERVAL_S:
                        await ws.send(json.dumps({"type": "KeepAlive"}))
                        last_keepalive_ts = now

            async def receiver() -> None:
                async for raw in ws:
                    if not isinstance(raw, str):
                        continue
                    try:
                        msg = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    if msg.get("type") != "Results":
                        continue
                    if not msg.get("is_final"):
                        continue
                    alts = ((msg.get("channel") or {}).get("alternatives") or [{}])
                    txt = str((alts[0] if alts else {}).get("transcript") or "").strip()
                    if txt:
                        try:
                            res = await asyncio.to_thread(_post_buffer, txt)
                            print(f"[audio_bridge] >> {txt} ({res.get('buffered_chars', 0)}c)", flush=True)
                        except Exception as e:
                            print(f"[audio_bridge] buffer post warn: {e}", file=sys.stderr, flush=True)

            await asyncio.gather(sender(), receiver())
    finally:
        if proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=3)
            except Exception:
                proc.kill()


async def _run_ws_loop(dg_key: str) -> None:
    while True:
        pw_target = _detect_pw_target()
        try:
            await _stream_session(dg_key, pw_target)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            print(f"[audio_bridge] reconnecting in 3s ({e})", file=sys.stderr, flush=True)
            await asyncio.sleep(3)


def main() -> int:
    dg_key = _load_env_key("DEEPGRAM_API_KEY")
    if not dg_key:
        print("[audio_bridge] ERROR: DEEPGRAM_API_KEY not found in env or meeting-bot.env", file=sys.stderr, flush=True)
        return 1
    try:
        asyncio.run(_run_ws_loop(dg_key))
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
