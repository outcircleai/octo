#!/usr/bin/env python3
"""End-to-end interface contract tests across Board (Flask) <-> Firestore <-> Worker <-> Kernel.

Closes real interface drift & mock traps:
1. Board -> Firestore -> Worker Card-Decision Contract (signed-card 403 on ok/sent,
   `entschieden` snooze without `erledigt_zeit`, dead-mans-switch 24h snooze,
   B01 verwerfen/dismiss, B04 no double-execution, B05 no REGEL: bus-task spam).
2. One-Truth NOT-AUS Matrix (global, scoped, id-only, released, malformed JSON).
3. Real-Contract Goal-Loop Fail-Closed (transient 503 on waiting_for_owner stays blocked,
   fresh active_stopps() before heal.py).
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
        cls.qw = _load_script("octo_queue_worker_contracts", CORE_DIR / "octo-queue-worker")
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

    def test_dead_mans_switch_respects_24h_snooze_with_board_entschieden(self):
        """B10/F4: Clicking ok/ignore on a dead-mans-switch alert suppresses re-posting for 24h."""
        now_s = octo_kernel.now_iso()
        existing_cards = [{
            "id": "alert-demo-stale",
            "status": "erledigt",
            "ergebnis": "ok",
            "entschieden": now_s,
            "quelle": "dead-mans-switch",
        }]
        posted = []

        class _FakeHooks:
            @staticmethod
            def check_private_dead_mans_switch(existing, retries, load_json):
                return {"alert-demo-stale": ("Ops", "DEMO STALE", "Stale metric", None)}

        with tempfile.TemporaryDirectory() as td:
            retry_p = pathlib.Path(td) / "retries.json"
            with mock.patch.object(self.qw, "PRIVATE_HOOKS", _FakeHooks()), \
                 mock.patch.object(self.qw, "RETRY_FILE", retry_p), \
                 mock.patch.object(self.qw.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")), \
                 mock.patch.object(self.qw, "tafel", side_effect=lambda op, p, d=None: (posted.append((op, p, d)), (0, "", ""))[1]), \
                 mock.patch.object(self.qw, "log_feedback", return_value=None):
                n = self.qw.check_dead_mans_switch(existing_cards)
                # Tick 2: card has aged out of the 6h _recent_m window (existing_cards=[]),
                # persisted 24h snooze in retries.json must STILL suppress re-posting!
                n2 = self.qw.check_dead_mans_switch([])
        self.assertEqual(n, 0)
        self.assertEqual(n2, 0)
        self.assertEqual(posted, [])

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

    def test_waiting_for_owner_fail_closed_and_fresh_heal_stops(self):
        """F6/F7: Transient 503 on waiting_for_owner stays blocked; fresh active_stopps() before heal.py."""
        q_wait = {
            "id": "goal-demo", "job_key": "demo", "arm": "Ops", "goal": "Demo",
            "status": "waiting_for_owner", "phase": "needs_owner",
            "escalation_card_id": "goal-ask-goal-demo",
            "check_cmd": "octo-goal-check demo", "check_every_min": 60,
        }
        updates = {}

        def fake_tafel_503(op, path, data=None):
            if op == "get":
                return 1, "", "503 Service Unavailable"
            if op in ("update", "set") and data:
                updates[path] = json.loads(data)
            return 0, "", ""

        with mock.patch.object(self.qw, "tafel", side_effect=fake_tafel_503), \
             mock.patch.object(self.qw, "active_stopps", return_value=set()), \
             mock.patch.object(self.qw, "load_json", return_value={}), \
             mock.patch.object(self.qw, "log_feedback", return_value=None):
            ran = self.qw.process_until_done_goal(q_wait, {})
        self.assertFalse(ran)
        self.assertNotIn("queue/goal-demo", updates)

        # g_rc == 0 with empty/non-JSON output must ALSO fail closed (not treat as deleted)
        with mock.patch.object(self.qw, "tafel", return_value=(0, "", "")), \
             mock.patch.object(self.qw, "active_stopps", return_value=set()), \
             mock.patch.object(self.qw, "load_json", return_value={}), \
             mock.patch.object(self.qw, "log_feedback", return_value=None):
            ran_empty = self.qw.process_until_done_goal(q_wait, {})
        self.assertFalse(ran_empty)

        # Fresh active_stopps() before heal.py: 1st call (tick start) returns empty, 2nd call (before heal) returns {"all"}
        q_heal = {
            "id": "goal-heal", "job_key": "demo-heal", "arm": "Ops", "goal": "Demo Heal",
            "status": "watching", "phase": "idle_green",
            "check_cmd": "octo-goal-check demo", "check_every_min": 60,
            "next_check_at": "2020-01-01T00:00:00Z", "max_auto_retries": 2, "max_heals_per_day": 2,
        }
        stop_seq = [set(), {"all"}]
        heal_called = []

        def fake_run(cmd, **kw):
            s = " ".join(str(x) for x in cmd)
            if "heal.py" in s:
                heal_called.append(cmd)
                return subprocess.CompletedProcess(cmd, 0, "healed", "")
            return subprocess.CompletedProcess(cmd, 1, json.dumps({"state": "STUCK", "reason_code": "err", "summary": "broken"}), "")

        with tempfile.TemporaryDirectory() as td:
            td_p = pathlib.Path(td)
            gdir = td_p / "goals" / "demo-heal"
            gdir.mkdir(parents=True)
            (gdir / "heal.py").write_text("#!/usr/bin/env python3\n", encoding="utf-8")
            with mock.patch.object(self.qw, "OCTO_HOME", td_p), \
                 mock.patch.object(self.qw, "LEDGER", octo_kernel.EffectLedger(td_p / "ledger")), \
                 mock.patch.object(self.qw, "tafel", return_value=(0, "", "")), \
                 mock.patch.object(self.qw, "active_stopps", side_effect=lambda: stop_seq.pop(0) if stop_seq else {"all"}), \
                 mock.patch.object(self.qw, "load_json", return_value={}), \
                 mock.patch.object(self.qw, "log_feedback", return_value=None), \
                 mock.patch.object(self.qw, "_whitelisted_goal_argv", return_value=["/bin/true"]), \
                 mock.patch.object(self.qw.subprocess, "run", side_effect=fake_run):
                self.qw.process_until_done_goal(q_heal, {})
        self.assertEqual(heal_called, [])


if __name__ == "__main__":
    unittest.main()
