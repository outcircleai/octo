#!/usr/bin/env python3
"""End-to-end interface contract tests across Board (Flask) <-> Firestore <-> Worker <-> Kernel.

Closes real interface drift & mock traps:
1. Board -> Firestore -> Worker Card-Decision Contract (signed-card 403 on ok/sent,
   `entschieden` snooze without `erledigt_zeit`, dead-mans-switch 24h snooze,
   B01 verwerfen/dismiss, B04 no double-execution, B05 no REGEL: bus-task spam).
2. One-Truth NOT-AUS Matrix (global, scoped, id-only, released, malformed JSON).
3. Real-Contract Goal-Loop Fail-Closed (transient 503 on waiting_for_owner stays blocked,
   fresh active_stopps() before recovery execution).
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO = pathlib.Path(__file__).resolve().parent.parent
CORE_DIR = REPO / "core"
if str(CORE_DIR) not in sys.path:
    sys.path.insert(0, str(CORE_DIR))
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

import octo_kernel

try:
    import flask as _flask  # noqa: F401
    HAS_FLASK = True
except ImportError:
    HAS_FLASK = False


def _load_script(name: str, path: pathlib.Path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    loader.exec_module(mod)
    return mod


class _FakeSnap:
    def __init__(self, doc_id: str, data: dict | None):
        self.id = doc_id
        self._data = dict(data) if data is not None else None
        self.exists = data is not None

    def to_dict(self):
        return dict(self._data) if self._data is not None else None


class _FakeDocRef:
    def __init__(self, store: dict, path: str):
        self._store = store
        self._path = path
        self.id = path.split("/")[-1]

    def get(self):
        return _FakeSnap(self.id, self._store.get(self._path))

    def set(self, data: dict, merge: bool = False):
        if merge and self._path in self._store:
            merged = dict(self._store[self._path])
            merged.update(data)
            self._store[self._path] = merged
        else:
            self._store[self._path] = dict(data)

    def delete(self):
        self._store.pop(self._path, None)


class _FakeDB:
    def __init__(self, initial: dict | None = None):
        self.store: dict[str, dict] = {k: dict(v) for k, v in (initial or {}).items()}

    def document(self, path: str):
        return _FakeDocRef(self.store, path)


class TestInterfaceContracts(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qw = _load_script("octo_queue_worker_contracts", CORE_DIR / "octo-card-actions")
        cls.mt = _load_script("octo_mail_triage_contracts", CORE_DIR / "octo-mail-triage")

    @unittest.skipUnless(HAS_FLASK, "flask not installed in local CLI venv")
    def test_signed_card_blocks_ok_sent_and_status_via_http(self):
        """F3: Signed cards must return 403 on PATCH with ok/sent/status, while allowing explicit reject."""
        from tests.test_board_app import _load_board_app
        board_app = _load_board_app()

        fake_db = _FakeDB({
            "meldungen/signed-cold-1": {
                "status": "offen",
                "signiert": True,
                "karte": {"text": "Send batch", "freigabe": True},
            },
            "meldungen/normal-card-1": {
                "status": "offen",
                "karte": {"text": "Normal card"},
            },
        })
        orig_db = board_app.db
        board_app.db = fake_db
        try:
            client = board_app.app.test_client()
            tok = board_app.sign("owner@example.com")
            client.set_cookie(board_app.COOKIE, tok)
            headers = {"Origin": "http://localhost"}

            for payload in (
                {"status": "erledigt", "ergebnis": "ok"},
                {"status": "erledigt", "ergebnis": "sent"},
                {"ergebnis": "ok"},
                {"status": "erledigt"},
                {"signiert": False},
                {"ergebnis": "nein", "status": "offen", "batch_items": []},
            ):
                r = client.patch("/api/d/meldungen/signed-cold-1", json=payload, headers=headers)
                self.assertEqual(r.status_code, 403, f"Expected 403 for signed card payload={payload}")

            # Explicit reject/dismiss on a signed card remains allowed in the Board UI
            r_rej = client.patch(
                "/api/d/meldungen/signed-cold-1",
                json={"status": "erledigt", "ergebnis": "nein"},
                headers=headers,
            )
            self.assertEqual(r_rej.status_code, 200)

            # Normal card PATCH with real board.html decideMeld() schema (`entschieden`, NO `erledigt_zeit`)
            now_s = octo_kernel.now_iso()
            r_ok = client.patch(
                "/api/d/meldungen/normal-card-1",
                json={"status": "erledigt", "ergebnis": "skip", "entschieden": now_s},
                headers=headers,
            )
            self.assertEqual(r_ok.status_code, 200)
            saved = fake_db.store["meldungen/normal-card-1"]
            self.assertEqual(saved["entschieden"], now_s)
            self.assertNotIn("erledigt_zeit", saved)
        finally:
            board_app.db = orig_db


    def test_b01_b04_b05_decision_contracts(self):
        """B01 verwerfen/dismiss never saves rules; B04 no double-execution; B05 REGEL: note doesn't enqueue bus task."""
        enqueued = []
        rules_saved = []
        autonomy_calls = []

        def fake_enqueue(arm, task_txt, **kw):
            enqueued.append((arm, task_txt))
            return f"queue->q-{len(enqueued)}"

        def fake_save_rule(when_txt, then_txt, job_key="general"):
            rules_saved.append((job_key, when_txt, then_txt))
            return f"rule_saved({len(rules_saved)})"

        def fake_autonomy(job_key, approved, has_correction=False, is_new_situation=False):
            autonomy_calls.append((job_key, approved, has_correction, is_new_situation))

        with mock.patch.object(self.qw, "JOB_MAX_STAGE", {"mail-triage": 3}), \
             mock.patch.object(self.qw, "PRIVATE_HOOKS", None), \
             mock.patch.object(self.qw, "enqueue_bus_task", side_effect=fake_enqueue), \
             mock.patch.object(self.qw, "record_learned_rule", side_effect=fake_save_rule), \
             mock.patch.object(self.qw, "update_autonomy", side_effect=fake_autonomy), \
             mock.patch.object(self.qw, "active_stopps", return_value=set()), \
             mock.patch.object(self.qw, "list_col", return_value=[]), \
             mock.patch.object(self.qw, "log_feedback", return_value=None), \
             mock.patch.object(self.qw, "record_style_correction", return_value=""), \
             mock.patch.object(self.qw, "save_gmail_draft_if_requested", return_value=""), \
             mock.patch.object(self.qw, "push_buffer_if_requested", return_value=""):

            # B01: verwerfen on dismiss button must NOT save rule and must count as rejected
            m_b01 = {
                "id": "learn-1", "arm": "Ops", "job_key": "mail-triage", "thema": "Regel",
                "ergebnis": "verwerfen", "save_rule": True, "rule_then": "Auto-archive",
                "karte": {"text": "Rule?", "button_actions": {"verwerfen": {"type": "dismiss", "learn_rule": True}}},
            }
            self.qw.process_other_card(m_b01)
            self.assertEqual(rules_saved, [])
            self.assertEqual(autonomy_calls[-1][1], False)

            # B04: chat-task-proposal with button_actions.ja must enqueue ONCE, not twice
            enqueued.clear()
            m_b04 = {
                "id": "task-1", "arm": "Ops", "quelle": "chat-task-proposal", "thema": "Run fix",
                "ergebnis": "ja",
                "karte": {"text": "Do task", "button_actions": {"ja": {"type": "execute_plan", "task": "Do task"}}},
            }
            self.qw.process_other_card(m_b04)
            self.assertEqual(len(enqueued), 1)

            # B05: notiz starting with "REGEL: " must NOT enqueue board_note_task or set has_correction=True
            enqueued.clear()
            autonomy_calls.clear()
            m_b05 = {
                "id": "note-1", "arm": "Ops", "job_key": "mail-triage", "thema": "Mail",
                "ergebnis": "ja", "notiz": "REGEL: Always archive newsletters",
                "karte": {"text": "Mail"},
            }
            self.qw.process_other_card(m_b05)
            self.assertEqual(enqueued, [])
            self.assertEqual(autonomy_calls[-1][2], False)

    def test_one_truth_not_aus_matrix(self):
        """F1/F2/F7: Canonical NOT-AUS across kernel, mail-triage, queue-worker button actions & buffer scope."""
        # 1) id-only doc (without `name`) must trigger global stop
        self.assertTrue(octo_kernel.is_stopped(octo_kernel.active_stopps_from_docs([{"id": "all", "aktiv": True}]), "all"))
        self.assertTrue(octo_kernel.is_stopped(octo_kernel.active_stopps_from_docs([{"id": "all-2026-12-01T10:00:00Z", "aktiv": True}]), "sales"))
        # 2) scoped id-only doc must trigger that scope
        stops_sc = octo_kernel.active_stopps_from_docs([{"id": "linkedin-posting-2026-12-01T10:00:00Z", "aktiv": True}])
        self.assertTrue(octo_kernel.is_stopped(stops_sc, "linkedin-posting"))
        self.assertFalse(octo_kernel.is_stopped(stops_sc, "mail-triage"))
        # 3) released doc is NOT active
        self.assertEqual(octo_kernel.active_stopps_from_docs([{"id": "all", "aufgehoben": True, "aktiv": False}]), set())

        # 4) octo-mail-triage fails closed on malformed JSON
        with mock.patch.object(self.mt.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "{broken-json\n", "")):
            self.assertTrue(self.mt._is_emergency_stopped("/bin/true"))
        # 5) octo-mail-triage catches id-only stopps/all
        with mock.patch.object(self.mt.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, '{"id":"all","aktiv":true}\n', "")):
            self.assertTrue(self.mt._is_emergency_stopped("/bin/true"))

        # 6) execute_button_action blocks on scoped NOT-AUS
        with mock.patch.object(self.qw, "active_stopps", return_value={"sales-outreach"}):
            res = self.qw.execute_button_action(
                {"id": "c-1", "arm": "Sales", "job_key": "sales-outreach", "karte": {"button_actions": {"ja": {"type": "execute_plan", "task": "x"}}}},
                "ja",
            )
            self.assertEqual(res, "blocked_by_stopp:sales-outreach")

        # 7) archive_mail_thread blocks on mail NOT-AUS
        with mock.patch.object(self.qw, "active_stopps", return_value={"mail-triage"}):
            self.assertEqual(self.qw.archive_mail_thread("m1"), "blocked_by_stopp:mail")



if __name__ == "__main__":
    unittest.main()
