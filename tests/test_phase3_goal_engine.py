#!/usr/bin/env python3
"""Phase 3 tests: 4-state JSON goal contract, daily-bounded self-heal, MD escalation, and On-the-Loop promotion."""
import importlib.machinery
import importlib.util
import json
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "core"))
import octo_kernel


def _load_worker_module():
    path = REPO / "core" / "octo-queue-worker"
    loader = importlib.machinery.SourceFileLoader("octo_queue_worker_p3", str(path))
    spec = importlib.util.spec_from_loader("octo_queue_worker_p3", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class TestPhase3GoalContract(unittest.TestCase):
    def test_parse_structured_json_all_four_states(self):
        out = "Preamble info\n" + json.dumps({
            "state": "NEEDS_OWNER",
            "blocking": False,
            "reason_code": "export_stale",
            "summary": "Data export is 8d old",
            "last_progress_at": "2026-11-24T10:00:00Z",
            "owner_action": {"label": "Request export", "url": "https://example.com/export"},
        })
        res = octo_kernel.parse_goal_check_result(2, out)
        self.assertEqual(res["state"], "NEEDS_OWNER")
        self.assertFalse(res["blocking"])
        self.assertEqual(res["reason_code"], "export_stale")
        self.assertEqual(res["summary"], "Data export is 8d old")
        self.assertEqual(res["owner_action"]["url"], "https://example.com/export")
        self.assertTrue(res["structured"])

        # Default blocking for NEEDS_OWNER is True when omitted
        res_def = octo_kernel.parse_goal_check_result(2, json.dumps({"state": "NEEDS_OWNER", "summary": "Approve"}))
        self.assertTrue(res_def["blocking"])

        # DONE and RUNNING always force blocking=False
        res_done = octo_kernel.parse_goal_check_result(0, json.dumps({"state": "DONE", "blocking": True, "summary": "Done"}))
        self.assertEqual(res_done["state"], "DONE")
        self.assertFalse(res_done["blocking"])

        res_stuck = octo_kernel.parse_goal_check_result(1, json.dumps({"state": "STUCK", "reason_code": "api_500", "summary": "API 500"}))
        self.assertEqual(res_stuck["state"], "STUCK")
        self.assertEqual(res_stuck["reason_code"], "api_500")

    def test_parse_non_json_fails_closed_to_stuck(self):
        for rc, out in (
            (0, "All done"),
            (3, "Healthy"),
            (2, "Need owner"),
            (1, "Error"),
            (3, "{not-json"),
            (0, ""),
        ):
            res = octo_kernel.parse_goal_check_result(rc, out)
            self.assertEqual(res["state"], "STUCK")
            self.assertFalse(res["blocking"])
            self.assertFalse(res["structured"])
            self.assertEqual(res["reason_code"], "invalid_check_contract")

    def test_format_goal_escalation_md_structure_and_url(self):
        md = octo_kernel.format_goal_escalation_md(
            goal_txt="Keep pipeline full",
            state="STUCK",
            blocking=True,
            reason_code="sync_failed",
            summary="Sync failed twice",
            detail="Sync failed twice\nLine 2 detail\n{\"state\":\"STUCK\"}",
            last_progress_at="2026-12-02T08:00:00Z",
            heals_today=2,
            max_heals_per_day=2,
            heal_note="EXECUTED: retried",
            owner_action={"label": "Open dashboard", "url": "https://example.com/dash"},
        )
        self.assertIn("**Ziel:** Keep pipeline full", md)
        self.assertIn("🔴 **Klemmt** (`sync_failed`)", md)
        self.assertIn("**Auto-Repair:** 2/2 Auto-Repair-Versuche heute", md)
        self.assertIn("[Open dashboard](https://example.com/dash)", md)
        self.assertNotIn('{"state":"STUCK"}', md)

    def test_autonomy_clean_streak_and_autopilot_eligibility(self):
        state: dict = {}
        for i in range(4):
            entry, promo, demoted = octo_kernel.update_autonomy_state(state, "rev-job", "human_approved", max_stage=3, routine_target=5)
            self.assertFalse(promo)
            self.assertFalse(demoted)
            self.assertFalse(entry["eligible_for_autopilot"])
            self.assertEqual(entry["clean_streak"], i + 1)

        # Correction resets clean_streak to 0
        entry, _, _ = octo_kernel.update_autonomy_state(state, "rev-job", "human_corrected", max_stage=3, routine_target=5)
        self.assertEqual(entry["clean_streak"], 0)
        self.assertEqual(entry["human_corrected"], 1)
        self.assertFalse(entry["eligible_for_autopilot"])

        # 5 clean approvals with max_stage=2 stays ineligible
        for _ in range(5):
            entry, _, _ = octo_kernel.update_autonomy_state(state, "rev-job", "human_approved", max_stage=2, routine_target=5)
        self.assertFalse(entry["eligible_for_autopilot"])

        # With max_stage=3 -> eligible_for_autopilot flips True
        entry, _, _ = octo_kernel.update_autonomy_state(state, "rev-job", "human_approved", max_stage=3, routine_target=5)
        self.assertTrue(entry["eligible_for_autopilot"])

        # External/destructive stay hard-locked to CARD even if rule_autopilot
        octo_kernel.update_autonomy_state(state, "rev-job", "new_situation", max_stage=3, routine_target=5)
        self.assertEqual(octo_kernel.decide("rev-job", "external", state, {"rev-job": 3}, set(), has_explicit_rule=True).mode, "CARD")
        self.assertEqual(octo_kernel.decide("rev-job", "destructive", state, {"rev-job": 3}, set(), has_explicit_rule=True).mode, "CARD")


class TestPhase3QueueWorkerLoop(unittest.TestCase):
    def setUp(self):
        self.mod = _load_worker_module()
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = pathlib.Path(self.tmp.name)
        self.goals_dir = self.tmp_path / "goals" / "demo-goal"
        self.goals_dir.mkdir(parents=True)

    def tearDown(self):
        self.tmp.cleanup()

    def _run_goal(self, q, meld_by_id, verifier_rc, verifier_out, *, with_heal=False, heal_rc=1):
        if with_heal:
            (self.goals_dir / "heal.py").write_text(
                f"import sys; print('heal_attempt'); sys.exit({heal_rc})\n", encoding="utf-8",
            )
        tafel_calls = []
        posted_cards = []

        def fake_tafel(*args):
            tafel_calls.append(args)
            return 0, "{}", ""

        def fake_post_card(cid, obj, allow_alarm=False):
            posted_cards.append((cid, obj, allow_alarm))
            return 0, "ok"

        fake_ledger = octo_kernel.EffectLedger(self.tmp_path / "ledger")

        class FakeProc:
            returncode = verifier_rc
            stdout = verifier_out
            stderr = ""

        orig_run = self.mod.subprocess.run

        def fake_subproc_run(argv, **kwargs):
            if argv and str(argv[0]).endswith("octo-goal-check"):
                return FakeProc()
            return orig_run(argv, **kwargs)

        with mock.patch.object(self.mod, "OCTO_HOME", self.tmp_path), \
             mock.patch.object(self.mod, "AUTONOMY_FILE", self.tmp_path / "autonomy.json"), \
             mock.patch.object(self.mod, "LEDGER", fake_ledger), \
             mock.patch.object(self.mod, "active_stopps", return_value=set()), \
             mock.patch.object(self.mod, "tafel", side_effect=fake_tafel), \
             mock.patch.object(self.mod, "post_board_card", side_effect=fake_post_card), \
             mock.patch.object(self.mod, "log_feedback"), \
             mock.patch.object(self.mod, "append_golden"), \
             mock.patch.object(self.mod.subprocess, "run", side_effect=fake_subproc_run):
            ok = self.mod.process_until_done_goal(q, meld_by_id)
        return ok, tafel_calls, posted_cards

    def test_nonblocking_needs_owner_keeps_watching_and_autoresolves(self):
        q = {
            "id": "goal-demo", "status": "watching", "arm": "Sales", "job_key": "demo-goal",
            "goal": "Demo throughput goal", "check_cmd": "octo-goal-check demo-goal",
            "check_every_min": 60,
        }
        nb_out = "Export old\n" + json.dumps({
            "state": "NEEDS_OWNER", "blocking": False, "reason_code": "export_stale",
            "summary": "Export is 8d old",
            "owner_action": {"label": "Download", "url": "https://example.com/dl"},
        })
        ok, calls, cards = self._run_goal(q, {}, 2, nb_out)
        self.assertTrue(ok)
        self.assertEqual(len(cards), 1)
        self.assertIn("Hinweis (läuft weiter)", cards[0][1]["thema"])
        self.assertIn("https://example.com/dl", cards[0][1]["karte"]["text"])

        q_upd = json.loads([c[2] for c in calls if c[0] == "update" and c[1] == "queue/goal-demo"][-1])
        self.assertEqual(q_upd["status"], "watching")
        self.assertEqual(q_upd["phase"], "needs_owner_nonblocking")
        self.assertEqual(q_upd["last_reason_code"], "export_stale")

        # Second tick with same open card does NOT re-post (idempotent)
        q2 = {**q, **q_upd, "next_check_at": ""}
        ok2, calls2, cards2 = self._run_goal(q2, {"goal-ask-goal-demo": {"status": "offen"}}, 2, nb_out)
        self.assertTrue(ok2)
        self.assertEqual(len(cards2), 0)

        # Third tick returns RUNNING -> auto-resolves the open non-blocking card even after phase changed to `working`!
        q3 = {**q2, "phase": "working"}
        running_json = json.dumps({"state": "RUNNING", "reason_code": "healthy", "summary": "All green now"})
        ok3, calls3, _ = self._run_goal(q3, {"goal-ask-goal-demo": {"status": "offen"}}, 3, running_json)
        self.assertTrue(ok3)
        resolved = [c for c in calls3 if c[0] == "update" and c[1] == "meldungen/goal-ask-goal-demo"]
        self.assertEqual(len(resolved), 1)
        self.assertEqual(json.loads(resolved[0][2])["ergebnis"], "auto_resolved")

        # Aged-out/deleted card (not in meld_by_id) must NEVER be overwritten with auto_resolved
        ok4, calls4, _ = self._run_goal(q3, {}, 3, running_json)
        self.assertTrue(ok4)
        self.assertEqual([c for c in calls4 if c[0] == "update" and c[1].startswith("meldungen/")], [])

    def test_nonblocking_needs_owner_dismissed_respects_snooze_no_spam(self):
        now_s = octo_kernel.now_iso()
        q = {
            "id": "goal-demo", "status": "watching", "phase": "needs_owner_nonblocking",
            "arm": "Sales", "job_key": "demo-goal", "goal": "Demo throughput goal",
            "check_cmd": "octo-goal-check demo-goal", "check_every_min": 60,
            "last_reason_code": "export_stale", "escalation_card_id": "goal-ask-goal-demo",
        }
        nb_out = json.dumps({
            "state": "NEEDS_OWNER", "blocking": False, "reason_code": "export_stale",
            "summary": "Export is 8d old",
        })
        # Owner clicked skip -> must suppress re-posting and persist nonblocking_ack_until
        meld = {"goal-ask-goal-demo": {"status": "erledigt", "ergebnis": "skip", "erledigt_zeit": now_s}}
        ok, calls, cards = self._run_goal(q, meld, 2, nb_out)
        self.assertTrue(ok)
        self.assertEqual(len(cards), 0)
        q_upd = json.loads([c[2] for c in calls if c[0] == "update" and c[1] == "queue/goal-demo"][-1])
        self.assertEqual(q_upd["status"], "watching")
        self.assertEqual(q_upd["nonblocking_ack_reason"], "export_stale")
        self.assertTrue(q_upd["nonblocking_ack_until"] > now_s)

        # Next tick even if card aged out of meld_by_id -> still suppressed by persisted nonblocking_ack_until
        q2 = {**q, **q_upd, "next_check_at": ""}
        ok2, _, cards2 = self._run_goal(q2, {}, 2, nb_out)
        self.assertTrue(ok2)
        self.assertEqual(len(cards2), 0)

    def test_stuck_duplicate_heal_does_not_burn_daily_budget(self):
        today = octo_kernel.now_iso()[:10]
        q = {
            "id": "goal-demo", "status": "watching", "arm": "Ops", "job_key": "demo-goal",
            "goal": "Demo reliability goal", "check_cmd": "octo-goal-check demo-goal",
            "check_every_min": 60, "max_auto_retries": 2, "max_heals_per_day": 2,
            "heal_day": today, "heals_today": 0, "consecutive_errors": 0,
        }
        (self.goals_dir / "heal.py").write_text("import sys; sys.exit(0)\n", encoding="utf-8")
        calls = []

        class FakeProc:
            returncode = 1
            stdout = "ERROR: transient"
            stderr = ""

        with mock.patch.object(self.mod, "OCTO_HOME", self.tmp_path), \
             mock.patch.object(self.mod, "AUTONOMY_FILE", self.tmp_path / "autonomy.json"), \
             mock.patch.object(self.mod, "active_stopps", return_value=set()), \
             mock.patch.object(self.mod, "tafel", side_effect=lambda *a: (calls.append(a), (0, "{}", ""))[1]), \
             mock.patch.object(self.mod, "post_board_card", return_value=(0, "ok")), \
             mock.patch.object(self.mod, "log_feedback"), \
             mock.patch.object(self.mod.octo_kernel, "execute_effect", return_value=("DUPLICATE", "already_executed")), \
             mock.patch.object(self.mod.subprocess, "run", return_value=FakeProc()):
            ok = self.mod.process_until_done_goal(q, {})
        self.assertTrue(ok)
        q_upd = json.loads([c[2] for c in calls if c[0] == "update" and c[1] == "queue/goal-demo"][-1])
        self.assertEqual(q_upd["heals_today"], 0)

    def test_stuck_daily_heal_cap_escalates_with_md_card(self):
        today = octo_kernel.now_iso()[:10]
        q = {
            "id": "goal-demo", "status": "watching", "arm": "Ops", "job_key": "demo-goal",
            "goal": "Demo reliability goal", "check_cmd": "octo-goal-check demo-goal",
            "check_every_min": 60, "max_auto_retries": 2, "max_heals_per_day": 2,
            "heal_day": today, "heals_today": 2, "consecutive_errors": 0,
        }
        # Daily heal budget already exhausted (2/2) -> must escalate immediately without calling heal.py!
        ok, calls, cards = self._run_goal(q, {}, 1, "ERROR: service down", with_heal=True, heal_rc=0)
        self.assertTrue(ok)
        self.assertEqual(len(cards), 1)
        cid, card_obj, allow_alarm = cards[0]
        self.assertEqual(cid, "goal-ask-goal-demo")
        self.assertTrue(allow_alarm)
        self.assertIn("2/2", card_obj["thema"])
        self.assertIn("🔴 **Klemmt**", card_obj["karte"]["text"])
        self.assertIn("**Auto-Repair:** 2/2", card_obj["karte"]["text"])
        self.assertIn("resume_goal", json.dumps(card_obj["karte"]["button_actions"]))
        q_upd = json.loads([c[2] for c in calls if c[0] == "update" and c[1] == "queue/goal-demo"][-1])
        self.assertEqual(q_upd["status"], "waiting_for_owner")
        self.assertEqual(q_upd["phase"], "escalated")

    def test_stderr_warning_does_not_corrupt_structured_stdout_json(self):
        q = {
            "id": "goal-demo", "status": "watching", "arm": "Ops", "job_key": "demo-goal",
            "goal": "Demo reliability goal", "check_cmd": "octo-goal-check demo-goal",
            "check_every_min": 60,
        }
        calls = []

        class FakeProc:
            returncode = 3
            stdout = json.dumps({"state": "RUNNING", "reason_code": "healthy", "summary": "All systems green"}) + "\n"
            stderr = "WARNING: UserWarning: urllib3 deprecation warning\n"

        with mock.patch.object(self.mod, "OCTO_HOME", self.tmp_path), \
             mock.patch.object(self.mod, "AUTONOMY_FILE", self.tmp_path / "autonomy.json"), \
             mock.patch.object(self.mod, "active_stopps", return_value=set()), \
             mock.patch.object(self.mod, "tafel", side_effect=lambda *a: (calls.append(a), (0, "{}", ""))[1]), \
             mock.patch.object(self.mod, "post_board_card", return_value=(0, "ok")), \
             mock.patch.object(self.mod, "log_feedback"), \
             mock.patch.object(self.mod.subprocess, "run", return_value=FakeProc()):
            ok = self.mod.process_until_done_goal(q, {})
        self.assertTrue(ok)
        q_upd = json.loads([c[2] for c in calls if c[0] == "update" and c[1] == "queue/goal-demo"][-1])
        self.assertEqual(q_upd["status"], "watching")
        self.assertEqual(q_upd["last_state"], "RUNNING")
        self.assertEqual(q_upd["last_reason_code"], "healthy")


class TestOctoSetupGoalOnboarding(unittest.TestCase):
    def setUp(self):
        import importlib.machinery
        import importlib.util
        import tempfile

        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = pathlib.Path(self._tmp.name)
        setup_path = str(REPO / "core/octo-setup")
        loader = importlib.machinery.SourceFileLoader("octo_setup_mod", setup_path)
        spec = importlib.util.spec_from_loader("octo_setup_mod", loader)
        self.setup_mod = importlib.util.module_from_spec(spec)
        loader.exec_module(self.setup_mod)

        self.cfg_path = self.tmp_dir / "instance.json"
        self.ws_dir = self.tmp_dir / "workspace"
        self.ws_dir.mkdir()
        self.cfg_path.write_text(json.dumps({"core": {"workspace_dir": str(self.ws_dir)}}), encoding="utf-8")

    def tearDown(self):
        self._tmp.cleanup()

    def test_add_goal_scaffolds_4state_json_check_and_activate_gate(self):
        import os
        import subprocess
        import types

        args = types.SimpleNamespace(
            non_interactive=True,
            name="Demo Health",
            arm="Ops",
            green="0 errors",
            auto="checks",
            click="external sends",
            max_stage="3",
            dry_run=True,
        )
        with mock.patch.dict(os.environ, {"OCTO_CONFIG": str(self.cfg_path)}):
            rc = self.setup_mod.cmd_add_goal(args)
        self.assertEqual(rc, 0)

        check_py = self.ws_dir / "goals/demo-health/check.py"
        self.assertTrue(check_py.is_file())
        run_res = subprocess.run([sys.executable, str(check_py)], capture_output=True, text=True, check=False)
        self.assertEqual(run_res.returncode, 1)
        parsed = octo_kernel.parse_goal_check_result(run_res.returncode, run_res.stdout)
        self.assertTrue(parsed["structured"])
        self.assertEqual(parsed["state"], "STUCK")
        self.assertEqual(parsed["reason_code"], "not_implemented")

        # activate-goal must refuse unimplemented scaffold, legacy non-JSON, STUCK, and syntax errors
        act_args = types.SimpleNamespace(slug="demo-health", force=False)

        def _run_activate(fake_rc, fake_stdout):
            class FakeProc:
                def __init__(self, r, s):
                    self.returncode = r
                    self.stdout = s
                    self.stderr = ""

            def fake_run(cmd, **kw):
                if "octo-goal-check" in str(cmd[0]):
                    return FakeProc(fake_rc, fake_stdout)
                return FakeProc(0, "ok")

            with mock.patch.dict(os.environ, {"OCTO_CONFIG": str(self.cfg_path)}), \
                 mock.patch.object(self.setup_mod.subprocess, "run", side_effect=fake_run):
                return self.setup_mod.cmd_activate_goal(act_args)

        # 1. Unimplemented scaffold -> refused
        self.assertEqual(_run_activate(run_res.returncode, run_res.stdout), 1)

        # 2. Legacy non-JSON -> refused
        self.assertEqual(_run_activate(3, "all green legacy text"), 1)

        # 3. Structured STUCK -> refused
        self.assertEqual(_run_activate(1, json.dumps({"state": "STUCK", "reason_code": "db_down", "summary": "DB down"})), 1)

        # 4. Syntax error in check.py -> refused before even running check
        orig_src = check_py.read_text(encoding="utf-8")
        check_py.write_text("def broken(:\n", encoding="utf-8")
        self.assertEqual(_run_activate(3, json.dumps({"state": "RUNNING", "reason_code": "ok", "summary": "ok"})), 1)
        check_py.write_text(orig_src, encoding="utf-8")

        # 5. Structured RUNNING JSON -> accepted!
        self.assertEqual(_run_activate(3, json.dumps({"state": "RUNNING", "reason_code": "healthy", "summary": "All good"})), 0)


if __name__ == "__main__":
    unittest.main()
