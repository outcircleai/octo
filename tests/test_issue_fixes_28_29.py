#!/usr/bin/env python3
"""Regression tests for Issues #28 (card-note readonly allowlist) and #29 (Inbox-Zero closed loop)."""
from __future__ import annotations

import ast
import importlib.machinery
import importlib.util
import json
import pathlib
import re
import sys
import tempfile
import unittest
from typing import Any
from unittest import mock

REPO = pathlib.Path(__file__).resolve().parents[1]


def _load(name: str, rel_path: str):
    path = REPO / rel_path
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def _extract_chat_daemon_helpers():
    src = (REPO / "core" / "octo-chat-daemon").read_text(encoding="utf-8")
    tree = ast.parse(src)
    ns: dict[str, Any] = {
        "re": re,
        "json": json,
        "sys": sys,
        "Any": Any,
        "HOME": pathlib.Path.home(),
        "now_iso": lambda: "2026-12-05T07:55:00Z",
    }
    wanted_assigns = {"_HOME_STR", "CARD_NOTE_READONLY_SETTINGS"}
    wanted_funcs = {"_finalize_card_note_outcome"}
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for tgt in node.targets:
                if isinstance(tgt, ast.Name) and tgt.id in wanted_assigns:
                    exec(compile(ast.Module(body=[node], type_ignores=[]), "<chat-daemon>", "exec"), ns)
        elif isinstance(node, ast.FunctionDef) and node.name in wanted_funcs:
            exec(compile(ast.Module(body=[node], type_ignores=[]), "<chat-daemon>", "exec"), ns)
    return ns, src


class _FakeSnap:
    def __init__(self, data: dict | None):
        self._data = data
        self.exists = data is not None

    def to_dict(self):
        return dict(self._data) if self._data is not None else None


class _FakeDocRef:
    def __init__(self, store: dict[str, dict], key: str):
        self._store = store
        self._key = key

    def get(self):
        return _FakeSnap(self._store.get(self._key))

    def set(self, data: dict):
        self._store[self._key] = dict(data)

    def update(self, patch: dict):
        cur = self._store.setdefault(self._key, {})
        cur.update(patch)


class _FakeCol:
    def __init__(self, store: dict[str, dict], name: str):
        self._store = store
        self._name = name

    def document(self, doc_id: str):
        return _FakeDocRef(self._store, f"{self._name}/{doc_id}")


class _FakeDB:
    def __init__(self, initial: dict[str, dict] | None = None):
        self.docs: dict[str, dict] = {k: dict(v) for k, v in (initial or {}).items()}

    def collection(self, name: str):
        return _FakeCol(self.docs, name)


class TestIssue28CardNoteReadonly(unittest.TestCase):
    def test_readonly_settings_use_valid_agy_prefix_syntax_without_trailing_star(self):
        ns, _ = _extract_chat_daemon_helpers()
        ro_cfg = json.loads(ns["CARD_NOTE_READONLY_SETTINGS"])
        allow = ro_cfg["permissions"]["allow"]
        deny = ro_cfg["permissions"]["deny"]

        # Critical bug from #28: agy rejects "command(foo *)" as literal "*" mismatch
        for entry in allow + deny:
            if entry.startswith("command(") and entry != "command(*)":
                self.assertFalse(entry.endswith(" *)"), f"Invalid trailing ' *' in agy command rule: {entry}")

        # Required read-only commands are allowed
        for cmd in (
            "command(octo-mail read)",
            "command(octo-mail search)",
            "command(octo-mail list)",
            "command(octo-mail thread)",
            "command(octo-mail labels)",
            "command(octo-store get)",
            "command(octo-store list)",
            "command(octo-calendar)",
            "command(octo-chrome-ctl status)",
            "command(octo-chrome-ctl tabs)",
            "command(octo-chrome-ctl snapshot)",
        ):
            self.assertIn(cmd, allow)

        # Raw shell utilities must NEVER be allowed (find -exec RCE / cat secret bypass)
        for raw_shell in (
            "command(ls)",
            "command(find)",
            "command(cat)",
            "command(head)",
            "command(tail)",
            "command(grep)",
            "command(rg)",
            "command(wc)",
        ):
            self.assertNotIn(raw_shell, allow)

        # Guarded side effects for is_card_note in octo-chat-daemon source
        _, src = _extract_chat_daemon_helpers()
        self.assertIn('if cid_ctx and not cid_ctx.startswith("area-") and not is_card_note:', src)
        self.assertIn('if draft_sug and c.get("card_id") and not is_card_note:', src)
        self.assertIn('if isinstance(card_sug, dict) and card_sug.get("thema") and not is_card_note:', src)

        # Write / escape commands remain strictly denied
        for cmd in (
            "command(octo-mail draft)",
            "command(octo-mail label)",
            "command(octo-mail attachments)",
            "command(octo-store set)",
            "command(octo-store update)",
            "command(octo-store delete)",
            "command(octo-calendar create)",
            "command(octo-chrome-ctl click)",
            "command(python3)",
            "command(git)",
            "command(rm)",
        ):
            self.assertIn(cmd, deny)

    def test_fire_note_persists_mail_and_card_metadata_for_closed_loop(self):
        ca = _load("ca_28_test", "core/octo-card-actions")
        written: dict[str, dict] = {}

        def _fake_tafel(cmd, path, payload=None):
            if cmd == "get" and path == "queue/q-note-abc":
                return 0, json.dumps({
                    "id": "q-note-abc",
                    "payload": {
                        "arm": "Mail",
                        "task": "Bitte 404 prüfen",
                        "card_id": "mail-train-msg42",
                        "card_thema": "Search Console 404",
                        "msg_id": "msg42",
                        "thread_id": "thr42",
                    },
                }), ""
            if cmd == "get" and path.startswith("chat/"):
                return 1, "", "404 NOT_FOUND"
            if cmd == "get" and path.startswith("meldungen/"):
                return 1, "", "404 NOT_FOUND"
            if cmd == "set":
                written[path] = json.loads(payload)
                return 0, "ok", ""
            return 1, "", "unexpected"

        with mock.patch.object(ca, "tafel", side_effect=_fake_tafel), \
             mock.patch.object(ca, "active_stopps", return_value=set()):
            res = ca.fire_queued_card("note", "q-note-abc")

        self.assertEqual(res["outcome"], "GREEN")
        chat_doc = written["chat/note-q-note-abc"]
        self.assertEqual(chat_doc["quelle"], "card-note")
        self.assertEqual(chat_doc["queue_job_id"], "q-note-abc")
        self.assertEqual(chat_doc["card_id"], "mail-train-msg42")
        self.assertEqual(chat_doc["msg_id"], "msg42")
        self.assertEqual(chat_doc["mail_thread_id"], "thr42")
        self.assertIn("Erlaubte Read-Only-Tools:", chat_doc["frage"])


class TestIssue29InboxZeroClosedLoop(unittest.TestCase):
    def test_finalize_card_note_marks_queue_red_and_reopens_mail_card_on_failure(self):
        ns, _ = _extract_chat_daemon_helpers()
        finalize = ns["_finalize_card_note_outcome"]
        db = _FakeDB({
            "queue/q-note-1": {"id": "q-note-1", "status": "GREEN"},
            "meldungen/mail-train-m1": {
                "id": "mail-train-m1",
                "status": "erledigt",
                "applied": True,
                "ergebnis": "notiz: check gestartet",
            },
        })
        chat_doc = {
            "quelle": "card-note",
            "queue_job_id": "q-note-1",
            "card_id": "mail-train-m1",
            "msg_id": "m1",
            "arm": "Mail",
        }
        finalize(db, "note-q-note-1", chat_doc, "", "jetski: no output produced")

        self.assertEqual(db.docs["queue/q-note-1"]["status"], "RED")
        self.assertIn("card_note_failed", db.docs["queue/q-note-1"]["summary"])
        self.assertEqual(db.docs["meldungen/mail-train-m1"]["status"], "offen")
        self.assertFalse(db.docs["meldungen/mail-train-m1"]["applied"])
        self.assertEqual(db.docs["meldungen/mail-train-m1"]["ergebnis"], "")
        self.assertNotIn("meldungen/check-note-q-note-1", db.docs)

    def test_finalize_card_note_posts_archive_followup_card_on_success_with_msg_id(self):
        ns, _ = _extract_chat_daemon_helpers()
        finalize = ns["_finalize_card_note_outcome"]
        db = _FakeDB({
            "queue/q-note-2": {"id": "q-note-2", "status": "GREEN"},
            "meldungen/mail-train-m2": {"id": "mail-train-m2", "status": "erledigt"},
        })
        chat_doc = {
            "quelle": "card-note",
            "queue_job_id": "q-note-2",
            "card_id": "mail-train-m2",
            "card_thema": "GCP Budget-Alert",
            "msg_id": "m2",
            "mail_thread_id": "t2",
            "arm": "Ops",
        }
        finalize(db, "note-q-note-2", chat_doc, "Ursache gefunden: Einmalbuchung. Kann archiviert werden.", "")

        self.assertEqual(db.docs["queue/q-note-2"]["status"], "GREEN")
        follow = db.docs.get("meldungen/check-note-q-note-2")
        self.assertIsNotNone(follow)
        self.assertEqual(follow["status"], "offen")
        self.assertEqual(follow["msg_id"], "m2")
        self.assertEqual(follow["thread_id"], "t2")
        self.assertEqual(follow["karte"]["knoepfe"], ["archivieren", "erledigt"])
        self.assertEqual(follow["karte"]["button_actions"]["archivieren"]["type"], "archive")

    def test_mail_triage_write_status_records_structured_inbox_counts(self):
        mt = _load("mt_29_test", "core/octo-mail-triage")
        with tempfile.TemporaryDirectory() as td:
            sp = pathlib.Path(td) / "status.json"
            mt.write_status(
                sp, True, "0 neue Inbox-Mails (7 gesamt in INBOX)",
                stats={"inbox_total": 7, "pending_count": 0, "skipped_replied_count": 2, "skipped_seen_count": 5},
            )
            data = json.loads(sp.read_text(encoding="utf-8"))
            self.assertTrue(data["ok"])
            self.assertEqual(data["inbox_total"], 7)
            self.assertEqual(data["pending_count"], 0)
            self.assertEqual(data["skipped_replied_count"], 2)
            self.assertEqual(data["skipped_seen_count"], 5)

    def test_process_other_card_runs_explicit_button_action_even_with_queue_job_id(self):
        ca = _load("ca_29_ba_test", "core/octo-card-actions")
        archived: list[tuple[str, str, str]] = []
        paused: list[str] = []
        tafel_calls: list[tuple[str, ...]] = []

        def fake_archive(msg_id, thread_id="", label=""):
            archived.append((msg_id, thread_id, label))
            return f"archived:{msg_id}"

        def fake_tafel(*args):
            tafel_calls.append(args)
            if args[:2] == ("get", "queue/q-note-2"):
                return (0, json.dumps({"id": "q-note-2", "status": "GREEN"}), "")
            if args[:2] == ("set", "stopps/mail-triage"):
                paused.append(args[2])
                return (0, "ok", "")
            return (0, "ok", "")

        check_card = {
            "id": "check-note-q-note-2",
            "arm": "Ops",
            "quelle": "card-note-result",
            "queue_job_id": "q-note-2",
            "msg_id": "m2",
            "thread_id": "t2",
            "ergebnis": "archivieren",
            "karte": {
                "knoepfe": ["archivieren", "erledigt"],
                "button_actions": {
                    "archivieren": {"type": "archive", "label": "Agent/Admin"},
                    "erledigt": {"type": "dismiss"},
                },
            },
        }
        stuck_card = {
            "id": "stuck-note-q-note-2",
            "arm": "mail-triage",
            "quelle": "card-note-stuck-followup",
            "queue_job_id": "q-note-2",
            "no_dismiss": True,
            "stuck_goal": "mail-triage",
            "ergebnis": "pause_goal",
            "karte": {
                "knoepfe": ["ja", "pause_goal"],
                "no_dismiss": True,
                "button_actions": {
                    "ja": {"type": "execute_plan", "arm": "mail-triage", "task": "Fix"},
                    "pause_goal": {"type": "pause_goal", "scope": "mail-triage", "arm": "mail-triage"},
                },
            },
        }
        with mock.patch.object(ca, "archive_mail_thread", side_effect=fake_archive), \
             mock.patch.object(ca, "tafel", side_effect=fake_tafel), \
             mock.patch.object(ca, "log_feedback"):
            res_arch = ca.process_other_card(check_card)
            res_pause = ca.process_other_card(stuck_card)

        self.assertEqual(archived, [("m2", "t2", "Agent/Admin")])
        self.assertIn("archived:m2", res_arch)
        self.assertNotIn("queue_outcome", res_arch)
        self.assertEqual(len(paused), 1)
        self.assertNotIn("queue_outcome", res_pause)
        self.assertFalse(any(c[:2] == ("get", "queue/q-note-2") for c in tafel_calls))


if __name__ == "__main__":
    unittest.main()
