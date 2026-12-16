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

import argparse, base64, hashlib, json, os, pathlib, re, shutil, signal, subprocess, sys, tempfile, threading, time
from datetime import datetime, timezone
from typing import Any, Callable

CORE_DIR = pathlib.Path(__file__).resolve().parent
if str(CORE_DIR) not in sys.path:
    sys.path.insert(0, str(CORE_DIR))

from octo_policy import action_version, active_stopps, is_stopped, required_scopes_for_action, validate_action_patch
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


def _kill_proc_group(proc: subprocess.Popen[str], lock: threading.Lock | None = None) -> None:
    def _do() -> None:
        if proc.poll() is not None:
            return
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.killpg(proc.pid, sig)
            except ProcessLookupError:
                return
            except Exception:
                continue
            try:
                proc.wait(timeout=3 if sig == signal.SIGTERM else 1); return
            except Exception:
                pass
    if lock is not None:
        with lock:
            _do()
    else:
        _do()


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
    if not cmd or not isinstance(cmd[0], str):
        raise ValueError("chat runner cmd must be a non-empty argv list")
    def _run(prompt: str) -> str:
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)
        try:
            out, err = proc.communicate(input=prompt, timeout=timeout_s)
        except subprocess.TimeoutExpired:
            _kill_proc_group(proc); raise RuntimeError(f"chat_runner_timeout_{timeout_s}s")
        finally:
            for pipe in (proc.stdin, proc.stdout, proc.stderr):
                if pipe:
                    try:
                        pipe.close()
                    except Exception:
                        pass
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
    raw_cmd = cfg.get("cmd")
    cmd_agy = str(raw_cmd[0]).strip() if (isinstance(raw_cmd, list) and raw_cmd and pathlib.Path(str(raw_cmd[0])).name == "agy") else ""
    agy_bin = str(cfg.get("agy_bin") or cmd_agy or shutil.which("agy") or os.path.expanduser("~/.local/bin/agy"))
    readonly = cfg.get("readonly") is True
    cwd = os.path.expanduser(str(cfg.get("cwd") or (tempfile.gettempdir() if readonly else "~")))
    def_sp = str(CORE_DIR.parent / "config" / ("agy_readonly_settings.json" if readonly else "agy_agent_settings.json"))
    raw_sp = cfg.get("settings_path") if "settings_path" in cfg else def_sp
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
        if settings_path and not os.path.isfile(settings_path):
            raise RuntimeError(f"agy_settings_missing:{settings_path}")
        rmodel, reffort = resolve_agy_model(model, effort, allowed_models=allowed_models or None)
        safe_sid = "" if readonly else (str(session_id or "").strip() if is_safe_doc_id(str(session_id or "").strip()) else "")
        cmd = [
            agy_bin, "-p", prompt, "--model", rmodel, "--effort", reffort,
            *(["--sandbox"] if readonly else ["--mode", "accept-edits"]),
            "--output-format", "stream-json", "--disable-slash-commands", "--print-timeout", f"{timeout_s}s",
        ]
        if settings_path:
            cmd.extend(["--settings", settings_path])
        if safe_sid:
            cmd.extend(["--conversation", safe_sid])
        proc = subprocess.Popen(
            cmd, cwd=cwd if os.path.isdir(cwd) else None,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", bufsize=1, start_new_session=True,
        )
        done_ev, proc_lock = threading.Event(), threading.Lock()
        err_buf, err_len = [], [0]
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
                elif is_cancelled and is_cancelled():
                    abort["cancelled"] = True
                elif check_blocked and (blk := check_blocked()):
                    abort["blocked"] = blk
                else:
                    continue
                _kill_proc_group(proc, proc_lock)
                return

        t_err, t_wd = threading.Thread(target=_drain_stderr, daemon=True), threading.Thread(target=_watchdog, daemon=True)
        t_err.start(); t_wd.start()
        last_ping, final_text, result_err, out_sid = 0.0, "", "", safe_sid
        delta_chunks, msg_chunks, steps = [], [], []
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
                sub = ev.get(etype) if etype in ("result", "step_update", "error") and isinstance(ev.get(etype), dict) else None
                sid = str((sub or ev).get("conversation_id") or ev.get("conversation_id") or ev.get("session_id") or "").strip()
                if sid and is_safe_doc_id(sid):
                    out_sid = sid
                if etype == "result":
                    if sub is not None:
                        if isinstance(sub.get("response"), str) and sub["response"].strip():
                            final_text = sub["response"].strip()
                        if sub.get("error"):
                            result_err = str(sub["error"])
                        elif str(sub.get("status") or "").upper() == "ERROR":
                            result_err = result_err or "agy_result_error"
                    elif isinstance(ev.get("result"), str) and ev["result"].strip():
                        final_text = ev["result"].strip()
                elif etype == "error":
                    result_err = str((sub or ev).get("message") or (sub or ev).get("error") or "agy_error")
                elif etype in ("assistant", "message") and isinstance(ev.get("text"), str) and ev["text"]:
                    msg_chunks.append(ev["text"])
                elif etype == "step_update":
                    src = sub or ev
                    if isinstance(src.get("text_delta"), str) and src["text_delta"]:
                        delta_chunks.append(src["text_delta"])
                    lbl = _format_step_label(src)
                    changed = bool(lbl and (not steps or steps[-1] != lbl))
                    if changed:
                        steps.append(lbl)
                    if on_status and steps and (changed or (time.monotonic() - last_ping) >= 1.0):
                        on_status(" → ".join(steps[-4:])[:180])
                        last_ping = time.monotonic()
            with proc_lock:
                rc = proc.wait(timeout=5) if proc.poll() is None else int(proc.returncode or 0)
        except subprocess.TimeoutExpired:
            _kill_proc_group(proc, proc_lock)
            rc = int(proc.returncode or -9)
        finally:
            done_ev.set(); t_wd.join(timeout=1.0); _kill_proc_group(proc, proc_lock); t_err.join(timeout=1.0)
            for pipe in (proc.stdout, proc.stderr):
                if pipe:
                    try:
                        pipe.close()
                    except Exception:
                        pass

        if abort["blocked"]:
            return {"text": "", "session_id": out_sid, "cancelled": False, "blocked": str(abort["blocked"])}
        if abort["cancelled"]:
            return {"text": "", "session_id": out_sid, "cancelled": True, "blocked": None}
        if abort["timed_out"]:
            raise RuntimeError(f"agy_timeout_{timeout_s}s")
        text = (final_text or "".join(delta_chunks) or "\n".join(msg_chunks)).strip()
        err_txt = "".join(err_buf).strip()
        if result_err or rc != 0 or (not text and err_txt):
            raise RuntimeError(f"agy_failed_rc_{rc}:{(result_err or err_txt or 'empty_output').strip()[:200]}")
        return {"text": text, "session_id": out_sid, "steps": steps[-8:], "cancelled": False, "blocked": None}

    _run._supports_controls = True  # type: ignore[attr-defined]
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
        try:
            raw = base64.b64decode(m.group(2), validate=True)
        except Exception:
            continue
        fd, name = tempfile.mkstemp(prefix=f"octo-att-{mid[:24]}-{i}-", suffix=f".{m.group(1)}")
        try:
            with os.fdopen(fd, "wb") as fh:
                os.chmod(name, 0o600); fh.write(raw)
        except Exception:
            pathlib.Path(name).unlink(missing_ok=True); raise
        paths.append(pathlib.Path(name))
    return paths


class SlimChatDaemon:
    """Interactive chat daemon processing open `chat/*` messages (readonly or agent mode)."""

    def __init__(self, store: Any, *, runner: Callable[..., Any], cfg: dict[str, Any] | None = None, clock: Callable[[], str] = now_iso):
        self.store, self.runner, self.cfg, self.clock = store, runner, dict(cfg or {}), clock
        m = str(self.cfg.get("mode") or "readonly").strip().lower()
        self.mode, self._stop = (m if m in ("readonly", "agent") else "readonly"), threading.Event()
        folders = self.cfg.get("allowed_drive_folders")
        self.allowed_drive_folders: set[str] = {str(f).strip() for f in folders if str(f).strip()} if isinstance(folders, list) else set()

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
        return self.store.get_doc(f"cards/{card_id}") if (card_id and is_safe_doc_id(card_id)) else None

    def _persona_text_and_hash(self) -> tuple[str, str]:
        txt = str(self.cfg.get("persona_text") or "").strip()
        pf_raw = str(self.cfg.get("persona_file_resolved") or "").strip()
        if pf_raw and os.path.isfile(pf_raw):
            try:
                txt = pathlib.Path(pf_raw).read_text(encoding="utf-8").replace("{{REPO_DIR}}", str(CORE_DIR.parent)).strip()[:16000]
            except OSError:
                pass
        sys_p = txt or (AGENT_SYSTEM_PROMPT if self.mode == "agent" else READONLY_SYSTEM_PROMPT)
        return sys_p, hashlib.sha256(sys_p.encode("utf-8")).hexdigest()[:12]

    def _load_thread_session(self, tid: str, persona_hash: str = "") -> str:
        if self.mode != "agent":
            return ""
        try:
            doc = self.store.get_doc("system/chat_sessions") or {}
            entry = (doc.get("sessions") or {}).get(tid)
            if isinstance(entry, dict):
                if persona_hash and str(entry.get("persona_hash") or "") != persona_hash:
                    return ""
                sid = str(entry.get("sid") or "").strip()
            else:
                if persona_hash:
                    return ""
                sid = str(entry or "").strip()
            return sid if is_safe_doc_id(sid) else ""
        except StoreError:
            return ""

    def _save_thread_session(self, tid: str, sid: str, persona_hash: str = "") -> None:
        if self.mode != "agent" or not sid or not is_safe_doc_id(sid):
            return
        try:
            sessions = dict((self.store.get_doc("system/chat_sessions") or {}).get("sessions") or {})
            sessions[tid] = {"sid": sid, "persona_hash": persona_hash} if persona_hash else sid
            self.store.set_doc("system/chat_sessions", {"sessions": sessions, "updated_at": self.clock()})
        except StoreError:
            pass

    def _clear_thread_session(self, tid: str) -> None:
        try:
            sessions = dict((self.store.get_doc("system/chat_sessions") or {}).get("sessions") or {})
            if sessions.pop(tid, None) is not None:
                self.store.set_doc("system/chat_sessions", {"sessions": sessions, "updated_at": self.clock()})
        except StoreError:
            pass

    def _recent_thread(self, card_id: str, thread_id: str, exclude_id: str) -> list[dict[str, Any]]:
        by_id: dict[str, dict[str, Any]] = {}
        try:
            filt = f"card_id={card_id}" if card_id else f"thread_id={thread_id}"
            for d in self.store.list_col("chat", filt, order_by="created_at", descending=True, limit=60):
                if d.get("id"):
                    by_id[str(d["id"])] = d
            if not card_id and thread_id == "default":
                for d in self.store.list_col("chat", order_by="created_at", descending=True, limit=60):
                    if d.get("id") and not d.get("thread_id"):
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
        self, msg: dict[str, Any], card: dict[str, Any] | None, history: list[dict[str, Any]],
        att_paths: list[pathlib.Path], has_session: bool = False, sys_prompt: str = "",
    ) -> str:
        eff_sys = sys_prompt or self._persona_text_and_hash()[0]
        parts = [] if has_session else [eff_sys]
        if isinstance(card, dict):
            card_ctx = {
                "card_id": card.get("id"), "title": card.get("title"), "summary": card.get("summary"),
                "status": card.get("status"), "card_reason": card.get("card_reason"),
                "action_version": card.get("action_version"), "action": card.get("action"),
            }
            parts.append("KARTEN-KONTEXT (nur lesend):\n" + json.dumps(card_ctx, ensure_ascii=False, indent=2))
        if history and not has_session:
            lines = [f"Nutzer: {str(h.get('question') or '')[:600]}\nOcto: {str(h.get('answer') or '')[:800]}" for h in history]
            parts.append("BISHERIGER VERLAUF:\n" + "\n".join(lines))
        if att_paths:
            parts.append("ANGEHÄNGTE BILDER (lokale Pfade zum Lesen):\n" + "\n".join(f"- {p}" for p in att_paths))
        parts.append("AKTUELLE FRAGE:\n" + str(msg.get("question") or "(siehe Bildanhang)").strip()[:8000])
        out = "\n\n".join(parts)
        return out.encode("utf-8")[:110_000].decode("utf-8", "ignore")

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
            return (self.store.get_doc(f"chat/{mid}") or {}).get("cancel_requested") is True
        except StoreError:
            return False

    def _invoke_runner(self, mid: str, prompt: str, msg: dict[str, Any], sid: str, card: dict[str, Any] | None) -> dict[str, Any]:
        if self.mode != "agent" and not getattr(self.runner, "_supports_controls", False):
            return {"text": str(self.runner(prompt) or ""), "session_id": "", "cancelled": False, "blocked": None}
        def _on_status(lbl: str) -> None:
            try:
                self.store.update_doc(f"chat/{mid}", {"stream_status": lbl[:180], "updated_at": self.clock()})
            except StoreError:
                pass
        kwargs: dict[str, Any] = {
            "model": str(msg.get("model") or self.cfg.get("default_model") or "gemini-4-neon"),
            "effort": str(msg.get("effort") or self.cfg.get("default_effort") or "medium"),
            "session_id": sid, "on_status": _on_status,
            "is_cancelled": lambda: self._is_cancel_requested(mid),
            "check_blocked": lambda: self._blocked_scopes(self._read_stops(), card),
        }
        try:
            res = self.runner(prompt, **kwargs)
        except TypeError as exc:
            if "check_blocked" not in str(exc):
                raise
            kwargs.pop("check_blocked", None)
            res = self.runner(prompt, **kwargs)
        return res if isinstance(res, dict) else {"text": str(res or ""), "session_id": sid, "cancelled": False, "blocked": None}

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
        sys_prompt, persona_hash = self._persona_text_and_hash()
        sid = self._load_thread_session(thread_id, persona_hash)
        history = self._recent_thread(card_id, thread_id, mid)
        att_paths: list[pathlib.Path] = []
        try:
            att_paths = _materialize_attachments(mid, msg.get("attachments"))
            prompt = self._build_prompt(msg, card, history, att_paths, has_session=bool(sid), sys_prompt=sys_prompt)
            try:
                res = self._invoke_runner(mid, prompt, msg, sid, card)
            except Exception as first_exc:
                err_s = str(first_exc)
                if not sid or "agy_timeout_" in err_s or "agy_settings_missing" in err_s:
                    raise
                self._clear_thread_session(thread_id)
                if self._is_cancel_requested(mid) or self._blocked_scopes(self._read_stops(), card):
                    raise
                sid = ""
                prompt = self._build_prompt(msg, card, history, att_paths, has_session=False, sys_prompt=sys_prompt)
                res = self._invoke_runner(mid, prompt, msg, "", card)
        except Exception as exc:
            self.store.update_doc(f"chat/{mid}", {"status": "error", "answer": f"Chat-Fehler: {str(exc)[:240]}", "stream_status": "", "updated_at": self.clock()})
            return "ERROR"
        finally:
            for p in att_paths:
                pathlib.Path(p).unlink(missing_ok=True)
        if res.get("blocked"):
            self.store.update_doc(f"chat/{mid}", {"status": "blocked", "answer": f"NOT-AUS aktiv ({res['blocked']}) — Chat abgebrochen.", "stream_status": "", "updated_at": self.clock()})
            return "BLOCKED"
        if res.get("cancelled"):
            self.store.update_doc(f"chat/{mid}", {"status": "cancelled", "answer": "Vom Owner abgebrochen.", "stream_status": "", "updated_at": self.clock()})
            return "CANCELLED"
        if res.get("session_id"):
            self._save_thread_session(thread_id, str(res["session_id"]), persona_hash)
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
            update["patch_rejected"] = "no_card_context"; return
        if str(card.get("status") or "") != "open":
            update["patch_rejected"] = f"card_not_open:{card.get('status')}"; return
        cur_action, base_ver = card.get("action"), str(card.get("action_version") or "").strip()
        if not isinstance(cur_action, dict) or not base_ver:
            update["patch_rejected"] = "card_missing_action" if not isinstance(cur_action, dict) else "card_missing_action_version"; return
        patched, err = validate_action_patch(cur_action, patch_obj, allowed_drive_folders=self.allowed_drive_folders)
        if err or patched is None:
            update["patch_rejected"] = str(err or "invalid_patch")
            update["answer"] = (update["answer"] + f"\n\n[Vorschlag abgelehnt: {update['patch_rejected']}]").strip()[:MAX_ANSWER_CHARS]
            return
        update.update({"proposed_patch": {"params": dict(patch_obj["params"])}, "base_action_version": base_ver, "preview_action": patched, "preview_action_version": action_version(patched), "patch_applied": False})

    def poll_once(self) -> list[str]:
        try:
            open_msgs = self.store.list_col("chat", "status=open", limit=20)
        except StoreError:
            return []
        open_msgs.sort(key=lambda d: str(d.get("created_at") or ""))
        return [self.process_message(m) for m in open_msgs]

    def recover_orphaned_streaming(self) -> int:
        n = 0
        try:
            for d in self.store.list_col("chat", "status=streaming", limit=50):
                mid = str(d.get("id") or "").strip()
                if is_safe_doc_id(mid):
                    self.store.update_doc(f"chat/{mid}", {"status": "error", "answer": "Chat-Daemon wurde während der Antwort neu gestartet — bitte erneut senden.", "stream_status": "", "updated_at": self.clock()})
                    n += 1
        except StoreError:
            pass
        return n

    def run_daemon(self) -> int:
        signal.signal(signal.SIGTERM, lambda *_: self._stop.set())
        signal.signal(signal.SIGINT, lambda *_: self._stop.set())
        self.recover_orphaned_streaming()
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
                chat_cfg["persona_file_resolved"] = str(pf)
                chat_cfg["persona_text"] = pf.read_text(encoding="utf-8").replace("{{REPO_DIR}}", str(CORE_DIR.parent))[:16000]
    mode = str(chat_cfg.get("mode") or "readonly").lower()
    if mode == "agent":
        runner: Callable[..., Any] = build_agy_runner(chat_cfg)
    else:
        raw_cmd = os.environ.get("OCTO_CHAT_CMD", "").strip()
        cmd = json.loads(raw_cmd) if raw_cmd.startswith("[") else (raw_cmd.split() if raw_cmd else list(chat_cfg.get("cmd") or []))
        if cmd and pathlib.Path(str(cmd[0])).name == "agy":
            runner = build_agy_runner({**chat_cfg, "agy_bin": str(cmd[0]), "readonly": True})
        else:
            runner = default_cli_runner(cmd, timeout_s=int(chat_cfg.get("timeout_s") or RUNNER_TIMEOUT_S))
    daemon = SlimChatDaemon(store, runner=runner, cfg=chat_cfg)
    if args.once:
        print(json.dumps({"results": daemon.poll_once()}, ensure_ascii=False))
        return 0
    return daemon.run_daemon()


if __name__ == "__main__":
    raise SystemExit(main())
