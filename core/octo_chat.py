#!/usr/bin/env python3
"""octo_chat.py: Interactive Brain-Chat daemon for Octo Slim (agent & readonly modes).

Implements ARCHITECTURE.md Principles 1, 2, 3, 5:
- Polls Firestore `chat/*` with server-side `status=open` filter (zero unbounded scans)
- Fail-closed Pause/`NOT-AUS` check before AND during every turn (watchdog thread, throttled 2s)
- Supports explicit `readonly` mode (card review) and `agent` mode (local CLI e.g. `agy` with
  per-thread sessions in `system/chat_sessions`, model/effort routing, streaming status, cancel & images)
- Validates `<ACTION_PATCH>{...}</ACTION_PATCH>` via `octo_policy.validate_action_patch`
  and stores proposals on `chat/*` for transactional owner 1-click apply (never mutates `cards/*`)
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import pathlib
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from typing import Any, Callable

CORE_DIR = pathlib.Path(__file__).resolve().parent
if str(CORE_DIR) not in sys.path:
    sys.path.insert(0, str(CORE_DIR))

from octo_policy import (
    action_version,
    active_stopps,
    is_stopped,
    required_scopes_for_action,
    validate_action_patch,
)
from octo_store import OctoStore, StoreError, is_safe_doc_id

POLL_INTERVAL_S = 2.0
WATCHDOG_INTERVAL_S = 2.0
RUNNER_TIMEOUT_S = 90
AGENT_TIMEOUT_S = 1800
MAX_HISTORY_TURNS = 8
MAX_ANSWER_CHARS = 32000
MAX_STDERR_BYTES = 16384
ACTION_PATCH_RE = re.compile(r"<ACTION_PATCH>\s*(\{.*?\})\s*</ACTION_PATCH>", re.S)
DATA_IMG_B64_RE = re.compile(r"^data:image/(png|jpeg|webp);base64,([A-Za-z0-9+/=]+)$")

DEFAULT_MODELS = [
    {"id": "gemini-4-neon", "label": "Gemini 4 Neon (Standard)", "default_effort": "medium"},
    {"id": "claude-opus-5-5", "label": "Claude Opus 5.5", "default_effort": "high"},
    {"id": "gemini-4-hydrogen", "label": "Gemini 4 Hydrogen", "default_effort": "medium"},
    {"id": "gemini-4-carbon", "label": "⚡ Gemini 4 Carbon", "default_effort": "low"},
]
DEFAULT_EFFORTS = ["low", "medium", "high", "xhigh"]

READONLY_SYSTEM_PROMPT = (
    "Du bist Octo Brain im strikten Read-Only-Chat-Modus.\n"
    "- Du darfst KEINE externen Aktionen ausführen (kein Mail-Versand, kein Drive-Upload, kein Kalender-Schreiben).\n"
    "- Antworte kurz, konkret und ehrlich.\n"
    "- Wenn du im Karten-Chat eine konkrete Änderung an den Parametern der Karten-Aktion vorschlägst, "
    "hänge genau einen JSON-Block an: <ACTION_PATCH>{\"params\":{...}}</ACTION_PATCH>.\n"
    "- Wechsle NIEMALS den Aktionstyp (op) — nur Parameter der bestehenden Aktion dürfen angepasst werden.\n"
)

AGENT_SYSTEM_PROMPT = (
    "Du bist Octo Brain — der pragmatische Co-Pilot auf dieser VM.\n"
    "- Antworte kurz, konkret, ehrlich und sauber in Markdown (Tabellen/Code-Blöcke direkt im Chat).\n"
    "- Harte Grenzen: Niemals Secrets/Passwörter ausgeben; niemals ungefragt externe Mails/DMs senden, zahlen oder Daten löschen.\n"
    "- Bei Karten-Rückfragen: Wenn du Parameter einer offenen Karte ändern willst, hänge genau einen Block an: "
    "<ACTION_PATCH>{\"params\":{...}}</ACTION_PATCH> (ohne den op-Typ zu wechseln).\n"
)


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def extract_action_patch(raw_reply: str) -> tuple[str, dict[str, Any] | None, str | None]:
    """Extract and strip <ACTION_PATCH>{...}</ACTION_PATCH> from an LLM reply."""
    text = str(raw_reply or "")
    matches = list(ACTION_PATCH_RE.finditer(text))
    if not matches:
        return text.strip()[:MAX_ANSWER_CHARS], None, None
    cleaned = ACTION_PATCH_RE.sub("", text).strip()[:MAX_ANSWER_CHARS]
    if len(matches) > 1:
        return cleaned, None, "multiple_action_patches_forbidden"
    try:
        obj = json.loads(matches[0].group(1))
    except json.JSONDecodeError as exc:
        return cleaned, None, f"invalid_patch_json:{exc.msg}"
    if not isinstance(obj, dict):
        return cleaned, None, "patch_not_dict"
    return cleaned, obj, None


def _kill_proc_group(proc: subprocess.Popen[str]) -> None:
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(proc.pid, sig)
            proc.wait(timeout=3 if sig == signal.SIGTERM else 1)
            return
        except Exception:
            pass


def resolve_agy_model(model: str, effort: str, *, allowed_models: set[str] | None = None) -> tuple[str, str]:
    raw_m = str(model or "").strip()
    if not is_safe_doc_id(raw_m) or (allowed_models and raw_m not in allowed_models):
        raw_m = "gemini-4-neon"
    e = effort if effort in DEFAULT_EFFORTS else "medium"
    if raw_m in ("gemini-4-neon", "gemini-4-hydrogen"):
        return f"{raw_m}-{e}", e
    if raw_m in ("claude-opus-5-5", "claude-sonnet-5-5", "gemini-4-carbon"):
        ec = "high" if e == "xhigh" else e
        return f"{raw_m}-{ec}", ec
    return raw_m, e


def default_cli_runner(cmd: list[str], timeout_s: int = RUNNER_TIMEOUT_S) -> Callable[[str], str]:
    """Build a safe subprocess runner (reads prompt on stdin, returns stdout, kills pg on timeout)."""
    if not cmd or not isinstance(cmd[0], str):
        raise ValueError("chat runner cmd must be a non-empty argv list")

    def _run(prompt: str) -> str:
        proc = subprocess.Popen(
            cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, start_new_session=True,
        )
        try:
            out, err = proc.communicate(input=prompt, timeout=timeout_s)
        except subprocess.TimeoutExpired:
            _kill_proc_group(proc)
            raise RuntimeError(f"chat_runner_timeout_{timeout_s}s")
        if proc.returncode != 0:
            raise RuntimeError(f"chat_runner_failed_rc_{proc.returncode}:{(err or out).strip()[:200]}")
        return out.strip()

    return _run


def _format_step_label(src: dict[str, Any]) -> str:
    stype = str(src.get("step_type") or "").strip().lower()
    if stype in ("user_input", "system_message", "ephemeral_message", "checkpoint"):
        return ""
    tname = str(src.get("tool_name") or src.get("tool") or "").strip()
    if stype == "tool" or tname:
        params = (src.get("tool_info") or {}).get("parameters") if isinstance(src.get("tool_info"), dict) else None
        detail = ""
        if isinstance(params, dict):
            detail = str(params.get("toolSummary") or "").strip()
            if not detail and isinstance(params.get("Path"), str) and params["Path"].strip():
                detail = os.path.basename(params["Path"].strip())
        icon = "⚙️" if tname == "run_command" else ("🔎" if tname in ("read_file", "view_file", "list_dir", "grep_search", "find_by_name", "search_web") else ("✏️" if tname in ("write_file", "edit_file", "replace_file_content") else "🔧"))
        return f"{icon} {(detail or tname or 'Tool')[:56]}"
    if stype == "agent_response":
        return "✍️ Antwortet …" if src.get("text_delta") else "🟣 Denkt nach …"
    return str(src.get("summary") or stype or src.get("status") or "Arbeitet …")[:56]


def build_agy_runner(cfg: dict[str, Any]) -> Callable[..., dict[str, Any]]:
    """Build a streaming `agy` CLI runner with stderr drain, throttled watchdog (timeout/cancel/NOT-AUS)."""
    agy_bin = str(cfg.get("agy_bin") or shutil.which("agy") or os.path.expanduser("~/.local/bin/agy"))
    cwd = os.path.expanduser(str(cfg.get("cwd") or "~"))
    raw_sp = cfg.get("settings_path") if "settings_path" in cfg else str(CORE_DIR.parent / "config" / "agy_agent_settings.json")
    settings_path = os.path.expanduser(str(raw_sp or ""))
    timeout_s = max(5, int(cfg.get("timeout_s") or AGENT_TIMEOUT_S))
    watch_s = float(cfg.get("watchdog_interval_s") or WATCHDOG_INTERVAL_S)
    models_cfg = list(cfg.get("models") or DEFAULT_MODELS)
    allowed_models = {str(m.get("id") or "").strip() for m in models_cfg if isinstance(m, dict) and is_safe_doc_id(str(m.get("id") or "").strip())}

    def _run(
        prompt: str, *, model: str = "", effort: str = "", session_id: str = "",
        on_status: Callable[[str], None] | None = None,
        is_cancelled: Callable[[], bool] | None = None,
        check_blocked: Callable[[], str | None] | None = None,
    ) -> dict[str, Any]:
        rmodel, reffort = resolve_agy_model(model, effort, allowed_models=allowed_models or None)
        safe_sid = str(session_id or "").strip()
        if safe_sid and not is_safe_doc_id(safe_sid):
            safe_sid = ""
        cmd = [
            agy_bin, "-p", prompt, "--model", rmodel, "--effort", reffort,
            "--mode", "accept-edits", "--output-format", "stream-json",
            "--disable-slash-commands", "--print-timeout", f"{timeout_s}s",
        ]
        if settings_path and os.path.isfile(settings_path):
            cmd.extend(["--settings", settings_path])
        if safe_sid:
            cmd.extend(["--conversation", safe_sid])
        proc = subprocess.Popen(
            cmd, cwd=cwd if os.path.isdir(cwd) else None,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", bufsize=1, start_new_session=True,
        )
        done_ev = threading.Event()
        err_buf: list[str] = []
        err_len = [0]
        abort: dict[str, Any] = {"cancelled": False, "timed_out": False, "blocked": None}
        t0 = time.monotonic()

        def _drain_stderr() -> None:
            assert proc.stderr is not None
            try:
                for chunk in iter(lambda: proc.stderr.read(2048), ""):
                    if err_len[0] < MAX_STDERR_BYTES:
                        err_buf.append(chunk[: MAX_STDERR_BYTES - err_len[0]])
                        err_len[0] += len(err_buf[-1])
            except Exception:
                pass

        def _watchdog() -> None:
            while not done_ev.wait(watch_s):
                if proc.poll() is not None:
                    return
                if (time.monotonic() - t0) > timeout_s:
                    abort["timed_out"] = True
                    _kill_proc_group(proc)
                    return
                if is_cancelled and is_cancelled():
                    abort["cancelled"] = True
                    _kill_proc_group(proc)
                    return
                if check_blocked:
                    blk = check_blocked()
                    if blk:
                        abort["blocked"] = blk
                        _kill_proc_group(proc)
                        return

        t_err = threading.Thread(target=_drain_stderr, daemon=True)
        t_wd = threading.Thread(target=_watchdog, daemon=True)
        t_err.start()
        t_wd.start()

        last_ping, final_text, result_err, out_sid = 0.0, "", "", safe_sid
        chunks: list[str] = []
        steps: list[str] = []
        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                try:
                    ev = json.loads(line)
                except Exception:
                    continue
                if not isinstance(ev, dict):
                    continue
                etype = str(ev.get("event") or ev.get("type") or "")
                sub = ev.get(etype) if etype in ("result", "step_update") and isinstance(ev.get(etype), dict) else None
                sid = str((sub or ev).get("conversation_id") or ev.get("conversation_id") or ev.get("session_id") or "").strip()
                if sid and is_safe_doc_id(sid):
                    out_sid = sid
                if etype == "result":
                    if sub is not None:
                        if isinstance(sub.get("response"), str) and sub["response"].strip():
                            final_text = sub["response"].strip()
                        result_err = sub["error"] if isinstance(sub.get("error"), str) and sub["error"] else ("agy_result_error" if str(sub.get("status") or "").upper() == "ERROR" else result_err)
                    elif isinstance(ev.get("result"), str) and ev["result"].strip():
                        final_text = ev["result"].strip()
                elif etype in ("assistant", "message") and isinstance(ev.get("text"), str) and ev["text"]:
                    chunks.append(("\n" if chunks else "") + ev["text"])
                elif etype == "step_update":
                    src = sub or ev
                    if isinstance(src.get("text_delta"), str) and src["text_delta"]:
                        chunks.append(src["text_delta"])
                    lbl = _format_step_label(src)
                    changed = bool(lbl and (not steps or steps[-1] != lbl))
                    if changed:
                        steps.append(lbl)
                    if on_status and steps and (changed or (time.monotonic() - last_ping) >= 1.0):
                        on_status(" → ".join(steps[-4:])[:180])
                        last_ping = time.monotonic()
            try:
                rc = proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                _kill_proc_group(proc)
                rc = int(proc.returncode or -9)
        finally:
            done_ev.set()
            if proc.poll() is None:
                _kill_proc_group(proc)
            t_wd.join(timeout=1.0)
            t_err.join(timeout=1.0)
            for pipe in (proc.stdout, proc.stderr):
                try:
                    if pipe:
                        pipe.close()
                except Exception:
                    pass

        if abort["blocked"]:
            return {"text": "", "session_id": out_sid, "cancelled": False, "blocked": str(abort["blocked"])}
        if abort["cancelled"]:
            return {"text": "", "session_id": out_sid, "cancelled": True, "blocked": None}
        if abort["timed_out"]:
            raise RuntimeError(f"agy_timeout_{timeout_s}s")
        text = (final_text or "".join(chunks)).strip()
        if result_err or (rc != 0 and not final_text):
            raise RuntimeError(f"agy_failed_rc_{rc}:{(result_err or ''.join(err_buf)).strip()[:200]}")
        return {"text": text, "session_id": out_sid, "steps": steps[-8:], "cancelled": False, "blocked": None}

    return _run


def _materialize_attachments(mid: str, raw_atts: Any) -> list[pathlib.Path]:
    paths: list[pathlib.Path] = []
    if not isinstance(raw_atts, list):
        return paths
    for i, item in enumerate(raw_atts[:3]):
        if not isinstance(item, dict):
            continue
        m = DATA_IMG_B64_RE.fullmatch(str(item.get("data_url") or "").strip())
        if not m:
            continue
        ext, b64 = m.group(1), m.group(2)
        try:
            raw = base64.b64decode(b64, validate=True)
        except Exception:
            continue
        fd, name = tempfile.mkstemp(prefix=f"octo-att-{mid[:24]}-{i}-", suffix=f".{ext}")
        try:
            with os.fdopen(fd, "wb") as fh:
                os.chmod(name, 0o600)
                fh.write(raw)
        except Exception:
            try:
                os.unlink(name)
            except OSError:
                pass
            raise
        paths.append(pathlib.Path(name))
    return paths


class SlimChatDaemon:
    """Interactive chat daemon processing open `chat/*` messages (readonly or agent mode)."""

    def __init__(self, store: Any, *, runner: Callable[..., Any], cfg: dict[str, Any] | None = None, clock: Callable[[], str] = now_iso):
        self.store = store
        self.runner = runner
        self.cfg = dict(cfg or {})
        self.clock = clock
        self.mode = str(self.cfg.get("mode") or "readonly").strip().lower()
        if self.mode not in ("readonly", "agent"):
            self.mode = "readonly"
        self._stop = threading.Event()
        folders = self.cfg.get("allowed_drive_folders")
        self.allowed_drive_folders: set[str] = (
            {str(f).strip() for f in folders if str(f).strip()} if isinstance(folders, list) else set()
        )

    def publish_chat_config(self) -> None:
        try:
            self.store.update_doc("system/chat_config", {
                "mode": self.mode, "default_model": str(self.cfg.get("default_model") or "gemini-4-neon"),
                "default_effort": str(self.cfg.get("default_effort") or "medium"),
                "models": list(self.cfg.get("models") or DEFAULT_MODELS),
                "efforts": list(self.cfg.get("efforts") or DEFAULT_EFFORTS), "updated_at": self.clock(),
            })
        except StoreError:
            pass

    def _read_stops(self) -> set[str] | None:
        try:
            return active_stopps(self.store.list_col("stopps"))
        except StoreError:
            return None

    def _load_card(self, card_id: str) -> dict[str, Any] | None:
        if not card_id or not is_safe_doc_id(card_id):
            return None
        return self.store.get_doc(f"cards/{card_id}")

    def _load_thread_session(self, tid: str) -> str:
        if self.mode != "agent":
            return ""
        try:
            doc = self.store.get_doc("system/chat_sessions") or {}
            sid = str((doc.get("sessions") or {}).get(tid) or "").strip()
            return sid if is_safe_doc_id(sid) else ""
        except StoreError:
            return ""

    def _save_thread_session(self, tid: str, sid: str) -> None:
        if self.mode != "agent" or not sid or not is_safe_doc_id(sid):
            return
        try:
            doc = self.store.get_doc("system/chat_sessions") or {}
            sessions = dict(doc.get("sessions") or {})
            sessions[tid] = sid
            self.store.set_doc("system/chat_sessions", {"sessions": sessions, "updated_at": self.clock()})
        except StoreError:
            pass

    def _recent_thread(self, card_id: str, thread_id: str, exclude_id: str) -> list[dict[str, Any]]:
        by_id: dict[str, dict[str, Any]] = {}
        try:
            for d in self.store.list_col("chat", order_by="created_at", descending=True, limit=60):
                if d.get("id"):
                    by_id[str(d["id"])] = d
            if card_id:
                for d in self.store.list_col("chat", f"card_id={card_id}", limit=60):
                    if d.get("id"):
                        by_id[str(d["id"])] = d
        except StoreError:
            return []
        done = [
            d for d in by_id.values()
            if str(d.get("id") or "") != exclude_id
            and d.get("archived") is not True
            and str(d.get("status") or "") == "done"
            and str(d.get("card_id") or "") == card_id
            and (card_id or (str(d.get("thread_id") or "default") == thread_id))
        ]
        done.sort(key=lambda d: str(d.get("created_at") or ""))
        return done[-MAX_HISTORY_TURNS:]

    def _build_prompt(
        self,
        msg: dict[str, Any],
        card: dict[str, Any] | None,
        history: list[dict[str, Any]],
        att_paths: list[pathlib.Path],
        has_session: bool = False,
    ) -> str:
        persona = str(self.cfg.get("persona_text") or "").strip()
        sys_prompt = persona or (AGENT_SYSTEM_PROMPT if self.mode == "agent" else READONLY_SYSTEM_PROMPT)
        parts = [] if has_session else [sys_prompt]
        if isinstance(card, dict):
            card_ctx = {
                "card_id": card.get("id"), "title": card.get("title"), "summary": card.get("summary"),
                "status": card.get("status"), "card_reason": card.get("card_reason"),
                "action_version": card.get("action_version"), "action": card.get("action"),
            }
            parts.append("KARTEN-KONTEXT (nur lesend):\n" + json.dumps(card_ctx, ensure_ascii=False, indent=2))
        if history and not has_session:
            lines = []
            for h in history:
                lines.append(f"Nutzer: {str(h.get('question') or '')[:600]}")
                lines.append(f"Octo: {str(h.get('answer') or '')[:800]}")
            parts.append("BISHERIGER VERLAUF:\n" + "\n".join(lines))
        if att_paths:
            parts.append("ANGEHÄNGTE BILDER (lokale Pfade zum Lesen):\n" + "\n".join(f"- {p}" for p in att_paths))
        parts.append("AKTUELLE FRAGE:\n" + str(msg.get("question") or "(siehe Bildanhang)").strip()[:8000])
        return "\n\n".join(parts)

    def _blocked_scopes(self, stops: set[str] | None, card: dict[str, Any] | None) -> str | None:
        if stops is None:
            return "stopps_unreadable_fail_closed"
        if is_stopped(stops, "all"):
            return "all"
        if isinstance(card, dict):
            for field in ("scope", "source"):
                c_scope = str(card.get(field) or "").strip().lower()
                if c_scope and is_stopped(stops, c_scope):
                    return c_scope
            raw_act = card.get("action")
            if isinstance(raw_act, dict):
                for req_sc in required_scopes_for_action(raw_act):
                    if is_stopped(stops, req_sc):
                        return req_sc
        return None

    def _is_cancel_requested(self, mid: str) -> bool:
        try:
            d = self.store.get_doc(f"chat/{mid}") or {}
            return d.get("cancel_requested") is True
        except StoreError:
            return False

    def _invoke_runner(self, mid: str, prompt: str, msg: dict[str, Any], sid: str, card: dict[str, Any] | None) -> dict[str, Any]:
        if self.mode == "agent":
            def _on_status(lbl: str) -> None:
                try:
                    self.store.update_doc(f"chat/{mid}", {"stream_status": lbl[:180], "updated_at": self.clock()})
                except StoreError:
                    pass

            def _check_blocked() -> str | None:
                return self._blocked_scopes(self._read_stops(), card)

            kwargs: dict[str, Any] = {
                "model": str(msg.get("model") or self.cfg.get("default_model") or "gemini-4-neon"),
                "effort": str(msg.get("effort") or self.cfg.get("default_effort") or "medium"),
                "session_id": sid,
                "on_status": _on_status,
                "is_cancelled": lambda: self._is_cancel_requested(mid),
                "check_blocked": _check_blocked,
            }
            try:
                res = self.runner(prompt, **kwargs)
            except TypeError as exc:
                if "check_blocked" not in str(exc):
                    raise
                kwargs.pop("check_blocked", None)
                res = self.runner(prompt, **kwargs)
            if isinstance(res, dict):
                return res
            return {"text": str(res or ""), "session_id": sid, "cancelled": False, "blocked": None}
        return {"text": str(self.runner(prompt) or ""), "session_id": "", "cancelled": False, "blocked": None}

    def process_message(self, msg: dict[str, Any]) -> str:
        mid = str(msg.get("id") or "").strip()
        if not is_safe_doc_id(mid):
            return "INVALID"
        if msg.get("cancel_requested") is True:
            self.store.update_doc(f"chat/{mid}", {"status": "cancelled", "answer": "Abgebrochen.", "updated_at": self.clock()})
            return "CANCELLED"
        card_id = str(msg.get("card_id") or "").strip()
        thread_id = f"card-{card_id}" if card_id else (str(msg.get("thread_id") or "default").strip() or "default")
        try:
            card = self._load_card(card_id) if card_id else None
        except StoreError:
            self.store.update_doc(f"chat/{mid}", {"status": "blocked", "answer": "Karten-Kontext nicht lesbar (fail-closed) — Chat pausiert.", "updated_at": self.clock()})
            return "BLOCKED"
        if blocked := self._blocked_scopes(self._read_stops(), card):
            self.store.update_doc(f"chat/{mid}", {"status": "blocked", "answer": f"NOT-AUS aktiv ({blocked}) — Chat pausiert.", "updated_at": self.clock()})
            return "BLOCKED"
        self.store.update_doc(f"chat/{mid}", {"status": "streaming", "stream_status": "🟣 Denkt nach …", "updated_at": self.clock()})
        sid = self._load_thread_session(thread_id)
        history = self._recent_thread(card_id, thread_id, mid)
        att_paths: list[pathlib.Path] = []
        try:
            att_paths = _materialize_attachments(mid, msg.get("attachments"))
            prompt = self._build_prompt(msg, card, history, att_paths, has_session=bool(sid))
            res = self._invoke_runner(mid, prompt, msg, sid, card)
        except Exception as exc:
            self.store.update_doc(f"chat/{mid}", {"status": "error", "answer": f"Chat-Fehler: {str(exc)[:240]}", "stream_status": "", "updated_at": self.clock()})
            return "ERROR"
        finally:
            for p in att_paths:
                try:
                    p.unlink(missing_ok=True)
                except OSError:
                    pass
        if res.get("blocked"):
            self.store.update_doc(f"chat/{mid}", {"status": "blocked", "answer": f"NOT-AUS aktiv ({res['blocked']}) — Chat abgebrochen.", "stream_status": "", "updated_at": self.clock()})
            return "BLOCKED"
        if res.get("cancelled"):
            self.store.update_doc(f"chat/{mid}", {"status": "cancelled", "answer": "Vom Owner abgebrochen.", "stream_status": "", "updated_at": self.clock()})
            return "CANCELLED"
        if res.get("session_id"):
            self._save_thread_session(thread_id, str(res["session_id"]))
        answer, patch_obj, parse_err = extract_action_patch(str(res.get("text") or ""))
        tool_steps = [str(s)[:64] for s in (res.get("steps") or []) if isinstance(s, str) and not s.startswith(("🟣", "✍️"))][-6:]
        update: dict[str, Any] = {"status": "done", "answer": answer or "(Keine Antwort)", "stream_status": "", "stream_steps": tool_steps, "updated_at": self.clock()}
        if parse_err:
            update["patch_rejected"] = parse_err
        elif patch_obj is not None:
            self._attach_validated_patch(update, card, patch_obj)

        self.store.update_doc(f"chat/{mid}", update)
        return "DONE"

    def _attach_validated_patch(self, update: dict[str, Any], card: dict[str, Any] | None, patch_obj: dict[str, Any]) -> None:
        if not isinstance(card, dict):
            update["patch_rejected"] = "no_card_context"
            return
        if str(card.get("status") or "") != "open":
            update["patch_rejected"] = f"card_not_open:{card.get('status')}"
            return
        cur_action = card.get("action")
        if not isinstance(cur_action, dict):
            update["patch_rejected"] = "card_missing_action"
            return
        base_ver = str(card.get("action_version") or "").strip()
        if not base_ver:
            update["patch_rejected"] = "card_missing_action_version"
            return
        patched, err = validate_action_patch(cur_action, patch_obj, allowed_drive_folders=self.allowed_drive_folders)
        if err or patched is None:
            update["patch_rejected"] = str(err or "invalid_patch")
            update["answer"] = (update["answer"] + f"\n\n[Vorschlag abgelehnt: {update['patch_rejected']}]").strip()[:MAX_ANSWER_CHARS]
            return
        update["proposed_patch"] = {"params": dict(patch_obj["params"])}
        update["base_action_version"] = base_ver
        update["preview_action"] = patched
        update["preview_action_version"] = action_version(patched)
        update["patch_applied"] = False

    def poll_once(self) -> list[str]:
        try:
            open_msgs = self.store.list_col("chat", "status=open", limit=20)
        except StoreError:
            return []
        open_msgs.sort(key=lambda d: str(d.get("created_at") or ""))
        return [self.process_message(m) for m in open_msgs]

    def run_daemon(self) -> int:
        signal.signal(signal.SIGTERM, lambda *_: self._stop.set())
        signal.signal(signal.SIGINT, lambda *_: self._stop.set())
        self.publish_chat_config()
        while not self._stop.is_set():
            try:
                if not self.poll_once():
                    self._stop.wait(POLL_INTERVAL_S)
            except Exception as exc:
                print(f"[octo_chat] err: {exc}", file=sys.stderr)
                self._stop.wait(POLL_INTERVAL_S)
        return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Octo Slim Brain-Chat daemon")
    ap.add_argument("--once", action="store_true")
    args = ap.parse_args()
    store = OctoStore()
    chat_cfg = dict(store.cfg.get("chat") or {})
    worker_cfg = dict(store.cfg.get("worker") or {})
    if "allowed_drive_folders" not in chat_cfg and "allowed_drive_folders" in worker_cfg:
        chat_cfg["allowed_drive_folders"] = worker_cfg["allowed_drive_folders"]
    if os.environ.get("OCTO_CHAT_MODE"):
        chat_cfg["mode"] = os.environ["OCTO_CHAT_MODE"].strip().lower()
    elif not chat_cfg.get("mode") and str(chat_cfg.get("runner") or "").lower() == "agy":
        chat_cfg["mode"] = "agent"
    if not chat_cfg.get("persona_text"):
        raw_pf = chat_cfg["persona_file"] if "persona_file" in chat_cfg else ((CORE_DIR.parent / "config" / "brain_persona.md") if str(chat_cfg.get("mode") or "").lower() == "agent" else "")
        if str(raw_pf or "").strip():
            pf = pathlib.Path(str(raw_pf)).expanduser()
            if pf.is_file():
                chat_cfg["persona_text"] = pf.read_text(encoding="utf-8").replace("{{REPO_DIR}}", str(CORE_DIR.parent))[:16000]
    if str(chat_cfg.get("mode") or "").lower() == "agent":
        runner: Callable[..., Any] = build_agy_runner(chat_cfg)
    else:
        raw_cmd = os.environ.get("OCTO_CHAT_CMD", "").strip()
        cmd = json.loads(raw_cmd) if raw_cmd.startswith("[") else (raw_cmd.split() if raw_cmd else list(chat_cfg.get("cmd") or []))
        runner = default_cli_runner(cmd, timeout_s=int(chat_cfg.get("timeout_s") or RUNNER_TIMEOUT_S))
    daemon = SlimChatDaemon(store, runner=runner, cfg=chat_cfg)
    if args.once:
        print(json.dumps({"results": daemon.poll_once()}, ensure_ascii=False))
        return 0
    return daemon.run_daemon()


if __name__ == "__main__":
    raise SystemExit(main())
