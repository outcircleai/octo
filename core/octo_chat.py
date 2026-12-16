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
import hashlib
import json
import os
import pathlib
import re
import signal
import sys
import tempfile
import threading
from datetime import datetime, timezone
from typing import Any, Callable

CORE_DIR = pathlib.Path(__file__).resolve().parent
if str(CORE_DIR) not in sys.path:
    sys.path.insert(0, str(CORE_DIR))

from octo_agy import (
    AGENT_TIMEOUT_S,
    DEFAULT_EFFORTS,
    DEFAULT_MODELS,
    MAX_STDERR_BYTES,
    RUNNER_TIMEOUT_S,
    WATCHDOG_INTERVAL_S,
    build_agy_runner,
    default_cli_runner,
    format_step_label as _format_step_label,
    kill_proc_group as _kill_proc_group,
    resolve_agy_model,
)
from octo_policy import action_version, active_stopps, is_stopped, required_scopes_for_action, validate_action_patch
from octo_store import OctoStore, StoreError, is_safe_doc_id

POLL_INTERVAL_S = 2.0
MAX_HISTORY_TURNS = 8
MAX_ANSWER_CHARS = 32000
ACTION_PATCH_RE = re.compile(r"<ACTION_PATCH>\s*(\{.*?\})\s*</ACTION_PATCH>", re.S)
DATA_IMG_B64_RE = re.compile(r"^data:image/(png|jpeg|webp);base64,([A-Za-z0-9+/=]+)$")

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
                os.chmod(name, 0o600)
                fh.write(raw)
        except Exception:
            pathlib.Path(name).unlink(missing_ok=True)
            raise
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

    def _run_with_session_retry(
        self,
        mid: str,
        msg: dict[str, Any],
        card: dict[str, Any] | None,
        thread_id: str,
        history: list[dict[str, Any]],
        att_paths: list[pathlib.Path],
        sid: str,
        sys_prompt: str,
    ) -> dict[str, Any]:
        prompt = self._build_prompt(msg, card, history, att_paths, has_session=bool(sid), sys_prompt=sys_prompt)
        try:
            return self._invoke_runner(mid, prompt, msg, sid, card)
        except Exception as first_exc:
            err_s = str(first_exc)
            if not sid or "agy_timeout_" in err_s or "agy_settings_missing" in err_s:
                raise
            self._clear_thread_session(thread_id)
            if self._is_cancel_requested(mid) or self._blocked_scopes(self._read_stops(), card):
                raise
            fresh = self._build_prompt(msg, card, history, att_paths, has_session=False, sys_prompt=sys_prompt)
            return self._invoke_runner(mid, fresh, msg, "", card)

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
            self.store.update_doc(
                f"chat/{mid}",
                {"status": "blocked", "answer": "Karten-Kontext nicht lesbar (fail-closed) — Chat pausiert.", "updated_at": self.clock()},
            )
            return "BLOCKED"
        if blocked := self._blocked_scopes(self._read_stops(), card):
            self.store.update_doc(
                f"chat/{mid}",
                {"status": "blocked", "answer": f"NOT-AUS aktiv ({blocked}) — Chat pausiert.", "updated_at": self.clock()},
            )
            return "BLOCKED"
        self.store.update_doc(f"chat/{mid}", {"status": "streaming", "stream_status": "🟣 Denkt nach …", "updated_at": self.clock()})
        sys_prompt, persona_hash = self._persona_text_and_hash()
        sid = self._load_thread_session(thread_id, persona_hash)
        history = self._recent_thread(card_id, thread_id, mid)
        att_paths: list[pathlib.Path] = []
        try:
            att_paths = _materialize_attachments(mid, msg.get("attachments"))
            res = self._run_with_session_retry(mid, msg, card, thread_id, history, att_paths, sid, sys_prompt)
        except Exception as exc:
            self.store.update_doc(
                f"chat/{mid}",
                {"status": "error", "answer": f"Chat-Fehler: {str(exc)[:240]}", "stream_status": "", "updated_at": self.clock()},
            )
            return "ERROR"
        finally:
            for p in att_paths:
                pathlib.Path(p).unlink(missing_ok=True)
        return self._finalize_reply(mid, thread_id, persona_hash, card, res)

    def _finalize_reply(
        self,
        mid: str,
        thread_id: str,
        persona_hash: str,
        card: dict[str, Any] | None,
        res: dict[str, Any],
    ) -> str:
        if res.get("blocked"):
            self.store.update_doc(
                f"chat/{mid}",
                {"status": "blocked", "answer": f"NOT-AUS aktiv ({res['blocked']}) — Chat abgebrochen.", "stream_status": "", "updated_at": self.clock()},
            )
            return "BLOCKED"
        if res.get("cancelled"):
            self.store.update_doc(
                f"chat/{mid}",
                {"status": "cancelled", "answer": "Vom Owner abgebrochen.", "stream_status": "", "updated_at": self.clock()},
            )
            return "CANCELLED"
        if res.get("session_id"):
            self._save_thread_session(thread_id, str(res["session_id"]), persona_hash)
        answer, patch_obj, parse_err = extract_action_patch(str(res.get("text") or ""))
        tool_steps = [str(s)[:64] for s in (res.get("steps") or []) if isinstance(s, str) and not s.startswith(("🟣", "✍️"))][-6:]
        update: dict[str, Any] = {
            "status": "done", "answer": answer or "(Keine Antwort)", "stream_status": "",
            "stream_steps": tool_steps, "updated_at": self.clock(),
        }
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
        cur_action, base_ver = card.get("action"), str(card.get("action_version") or "").strip()
        if not isinstance(cur_action, dict) or not base_ver:
            update["patch_rejected"] = "card_missing_action" if not isinstance(cur_action, dict) else "card_missing_action_version"
            return
        patched, err = validate_action_patch(cur_action, patch_obj, allowed_drive_folders=self.allowed_drive_folders)
        if err or patched is None:
            update["patch_rejected"] = str(err or "invalid_patch")
            update["answer"] = (update["answer"] + f"\n\n[Vorschlag abgelehnt: {update['patch_rejected']}]").strip()[:MAX_ANSWER_CHARS]
            return
        update.update({
            "proposed_patch": {"params": dict(patch_obj["params"])}, "base_action_version": base_ver,
            "preview_action": patched, "preview_action_version": action_version(patched), "patch_applied": False,
        })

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


def _load_chat_cfg(store: OctoStore) -> dict[str, Any]:
    chat_cfg = dict(store.cfg.get("chat") or {})
    worker_cfg = dict(store.cfg.get("worker") or {})
    if "allowed_drive_folders" not in chat_cfg and "allowed_drive_folders" in worker_cfg:
        chat_cfg["allowed_drive_folders"] = worker_cfg["allowed_drive_folders"]
    if os.environ.get("OCTO_CHAT_MODE"):
        chat_cfg["mode"] = os.environ["OCTO_CHAT_MODE"].strip().lower()
    elif not chat_cfg.get("mode") and str(chat_cfg.get("runner") or "").lower() == "agy":
        chat_cfg["mode"] = "agent"
    if not chat_cfg.get("persona_text"):
        is_agent = str(chat_cfg.get("mode") or "").lower() == "agent"
        default_pf = (CORE_DIR.parent / "config" / "brain_persona.md") if is_agent else ""
        raw_pf = chat_cfg["persona_file"] if "persona_file" in chat_cfg else default_pf
        if str(raw_pf or "").strip():
            pf = pathlib.Path(str(raw_pf)).expanduser()
            if pf.is_file():
                chat_cfg["persona_file_resolved"] = str(pf)
                chat_cfg["persona_text"] = pf.read_text(encoding="utf-8").replace("{{REPO_DIR}}", str(CORE_DIR.parent))[:16000]
    return chat_cfg


def _build_chat_runner(chat_cfg: dict[str, Any]) -> Callable[..., Any]:
    mode = str(chat_cfg.get("mode") or "readonly").lower()
    if mode == "agent":
        return build_agy_runner(chat_cfg)
    raw_cmd = os.environ.get("OCTO_CHAT_CMD", "").strip()
    cmd = json.loads(raw_cmd) if raw_cmd.startswith("[") else (raw_cmd.split() if raw_cmd else list(chat_cfg.get("cmd") or []))
    if cmd and pathlib.Path(str(cmd[0])).name == "agy":
        return build_agy_runner({**chat_cfg, "agy_bin": str(cmd[0]), "readonly": True})
    return default_cli_runner(cmd, timeout_s=int(chat_cfg.get("timeout_s") or RUNNER_TIMEOUT_S))


def main() -> int:
    ap = argparse.ArgumentParser(description="Octo Slim Brain-Chat daemon")
    ap.add_argument("--once", action="store_true")
    args = ap.parse_args()
    store = OctoStore()
    chat_cfg = _load_chat_cfg(store)
    daemon = SlimChatDaemon(store, runner=_build_chat_runner(chat_cfg), cfg=chat_cfg)
    if args.once:
        print(json.dumps({"results": daemon.poll_once()}, ensure_ascii=False))
        return 0
    return daemon.run_daemon()


if __name__ == "__main__":
    raise SystemExit(main())
