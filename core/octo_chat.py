#!/usr/bin/env python3
"""octo_chat.py: Low-latency, strictly read-only interactive Chat daemon for Octo Slim.

Implements ARCHITECTURE.md Principles 2, 3, 5:
- Polls Firestore `chat/*` with server-side `status=open` filter (zero unbounded scans)
- Fail-closed NOT-AUS check before every turn (global and card/action-implied scopes)
- Strictly read-only on all external systems and collections (writes ONLY to `chat/*`)
- Extracts & validates `<ACTION_PATCH>{...}</ACTION_PATCH>` via `octo_policy.validate_action_patch`
  and stores the proposal on `chat/*` for transactional owner 1-click apply (never mutates `cards/*`)
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import signal
import subprocess
import sys
import threading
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
    validate_action,
    validate_action_patch,
)
from octo_store import FirestoreStore, StoreError, is_safe_doc_id

POLL_INTERVAL_S = 2.0
RUNNER_TIMEOUT_S = 90
MAX_HISTORY_TURNS = 8
MAX_ANSWER_CHARS = 16000
ACTION_PATCH_RE = re.compile(r"<ACTION_PATCH>\s*(\{.*?\})\s*</ACTION_PATCH>", re.S)

READONLY_SYSTEM_PROMPT = (
    "Du bist Octo Brain im strikten Read-Only-Chat-Modus.\n"
    "- Du darfst KEINE externen Aktionen ausführen (kein Mail-Versand, kein Drive-Upload, kein Kalender-Schreiben).\n"
    "- Antworte kurz, konkret und ehrlich.\n"
    "- Wenn du im Karten-Chat eine konkrete Änderung an den Parametern der Karten-Aktion vorschlägst, "
    "hänge genau einen JSON-Block an: <ACTION_PATCH>{\"params\":{...}}</ACTION_PATCH>.\n"
    "- Wechsle NIEMALS den Aktionstyp (op) — nur Parameter der bestehenden Aktion dürfen angepasst werden.\n"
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
    raw_json = matches[0].group(1)
    try:
        obj = json.loads(raw_json)
    except json.JSONDecodeError as exc:
        return cleaned, None, f"invalid_patch_json:{exc.msg}"
    if not isinstance(obj, dict):
        return cleaned, None, "patch_not_dict"
    return cleaned, obj, None


def default_cli_runner(cmd: list[str], timeout_s: int = RUNNER_TIMEOUT_S) -> Callable[[str], str]:
    """Build a safe subprocess runner (reads prompt on stdin, returns stdout, kills pg on timeout)."""
    if not cmd or not isinstance(cmd[0], str):
        raise ValueError("chat runner cmd must be a non-empty argv list")

    def _run(prompt: str) -> str:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        try:
            out, err = proc.communicate(input=prompt, timeout=timeout_s)
        except subprocess.TimeoutExpired:
            for sig in (signal.SIGTERM, signal.SIGKILL):
                try:
                    os.killpg(proc.pid, sig)
                    proc.wait(timeout=3 if sig == signal.SIGTERM else 1)
                    break
                except Exception:
                    pass
            raise RuntimeError(f"chat_runner_timeout_{timeout_s}s")
        if proc.returncode != 0:
            raise RuntimeError(f"chat_runner_failed_rc_{proc.returncode}:{(err or out).strip()[:200]}")
        return out.strip()

    return _run


class SlimChatDaemon:
    """Strictly read-only chat daemon processing open `chat/*` messages."""

    def __init__(
        self,
        store: Any,
        *,
        runner: Callable[[str], str],
        cfg: dict[str, Any] | None = None,
        clock: Callable[[], str] = now_iso,
    ):
        self.store = store
        self.runner = runner
        self.cfg = dict(cfg or {})
        self.clock = clock
        self._stop = threading.Event()
        folders = self.cfg.get("allowed_drive_folders")
        self.allowed_drive_folders: set[str] = (
            {str(f).strip() for f in folders if str(f).strip()} if isinstance(folders, list) else set()
        )

    def _read_stops(self) -> set[str] | None:
        try:
            return active_stopps(self.store.list_col("stopps"))
        except StoreError:
            return None

    def _load_card(self, card_id: str) -> dict[str, Any] | None:
        if not card_id or not is_safe_doc_id(card_id):
            return None
        return self.store.get_doc(f"cards/{card_id}")

    def _recent_thread(self, card_id: str, exclude_id: str) -> list[dict[str, Any]]:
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
            and str(d.get("status") or "") == "done"
            and str(d.get("card_id") or "") == card_id
        ]
        done.sort(key=lambda d: str(d.get("created_at") or ""))
        return done[-MAX_HISTORY_TURNS:]

    def _build_prompt(self, msg: dict[str, Any], card: dict[str, Any] | None, history: list[dict[str, Any]]) -> str:
        parts = [READONLY_SYSTEM_PROMPT]
        if isinstance(card, dict):
            card_ctx = {
                "card_id": card.get("id"),
                "title": card.get("title"),
                "summary": card.get("summary"),
                "status": card.get("status"),
                "card_reason": card.get("card_reason"),
                "action_version": card.get("action_version"),
                "action": card.get("action"),
            }
            parts.append("KARTEN-KONTEXT (nur lesend):\n" + json.dumps(card_ctx, ensure_ascii=False, indent=2))
        if history:
            lines = []
            for h in history:
                lines.append(f"Nutzer: {str(h.get('question') or '')[:600]}")
                lines.append(f"Octo: {str(h.get('answer') or '')[:800]}")
            parts.append("BISHERIGER VERLAUF:\n" + "\n".join(lines))
        parts.append("AKTUELLE FRAGE:\n" + str(msg.get("question") or "").strip()[:4000])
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

    def process_message(self, msg: dict[str, Any]) -> str:
        mid = str(msg.get("id") or "").strip()
        if not is_safe_doc_id(mid):
            return "INVALID"
        card_id = str(msg.get("card_id") or "").strip()
        try:
            card = self._load_card(card_id) if card_id else None
        except StoreError:
            self.store.update_doc(
                f"chat/{mid}",
                {
                    "status": "blocked",
                    "answer": "Karten-Kontext nicht lesbar (fail-closed) — Chat pausiert.",
                    "updated_at": self.clock(),
                },
            )
            return "BLOCKED"

        stops = self._read_stops()
        if blocked := self._blocked_scopes(stops, card):
            self.store.update_doc(
                f"chat/{mid}",
                {
                    "status": "blocked",
                    "answer": f"NOT-AUS aktiv ({blocked}) — Chat pausiert.",
                    "updated_at": self.clock(),
                },
            )
            return "BLOCKED"

        self.store.update_doc(f"chat/{mid}", {"status": "streaming", "updated_at": self.clock()})
        history = self._recent_thread(card_id, mid)
        prompt = self._build_prompt(msg, card, history)

        try:
            raw_reply = str(self.runner(prompt) or "")
        except Exception as exc:
            self.store.update_doc(
                f"chat/{mid}",
                {
                    "status": "error",
                    "answer": f"Chat-Fehler: {str(exc)[:240]}",
                    "updated_at": self.clock(),
                },
            )
            return "ERROR"

        answer, patch_obj, parse_err = extract_action_patch(raw_reply)
        update: dict[str, Any] = {
            "status": "done",
            "answer": answer or "(Keine Antwort)",
            "updated_at": self.clock(),
        }

        if parse_err:
            update["patch_rejected"] = parse_err
        elif patch_obj is not None:
            self._attach_validated_patch(update, card, patch_obj)

        self.store.update_doc(f"chat/{mid}", update)
        return "DONE"

    def _attach_validated_patch(
        self,
        update: dict[str, Any],
        card: dict[str, Any] | None,
        patch_obj: dict[str, Any],
    ) -> None:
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
        patched, err = validate_action_patch(
            cur_action,
            patch_obj,
            allowed_drive_folders=self.allowed_drive_folders,
        )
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
        while not self._stop.is_set():
            try:
                results = self.poll_once()
                if not results:
                    self._stop.wait(POLL_INTERVAL_S)
            except Exception as exc:
                print(f"[octo_chat] err: {exc}", file=sys.stderr)
                self._stop.wait(POLL_INTERVAL_S)
        return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Octo Slim read-only chat daemon")
    ap.add_argument("--once", action="store_true")
    args = ap.parse_args()
    store = FirestoreStore()
    chat_cfg = dict(store.cfg.get("chat") or {})
    worker_cfg = dict(store.cfg.get("worker") or {})
    if "allowed_drive_folders" not in chat_cfg and "allowed_drive_folders" in worker_cfg:
        chat_cfg["allowed_drive_folders"] = worker_cfg["allowed_drive_folders"]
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
