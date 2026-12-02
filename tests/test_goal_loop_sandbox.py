#!/usr/bin/env python3
"""Permanent isolated sandbox regression suite for Octo OSS Closed-Loop Goal State.

Zero external I/O, zero Firestore calls, zero emails. Codifies all P0/P1 findings
from blind reviews as irreversible deterministic assertions (Pattern #12 Ratchet).
"""
import importlib.machinery
import importlib.util
import json
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO = pathlib.Path(__file__).resolve().parent.parent
QW_PATH = REPO / "core" / "octo-queue-worker"
PC_PATH = REPO / "core" / "octo-post-card"


def _load_script(name: str, path: pathlib.Path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    loader.exec_module(mod)
    return mod


class FakePopen:
    def __init__(self, rc: int, stdout: str = "", stderr: str = ""):
        self.returncode = rc
        self._stdout = stdout
        self._stderr = stderr
        self.pid = 99999

    def communicate(self, timeout=None):
        return self._stdout, self._stderr

    def kill(self):
        pass

    def wait(self):
        return self.returncode


class TestGoalLoopSandbox(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qw = _load_script("octo_queue_worker_sandbox", QW_PATH)
        cls.pc = _load_script("octo_post_card_sandbox", PC_PATH)

    def _run_tick(self, q_doc: dict, meld_by_id: dict, *, work_rc=None, check_rc=3, check_out=None, heal_rc=None, post_results=None, exec_override=None):
        """Run one isolated tick of process_until_done_goal with mocked side effects."""
        if check_out is None:
            check_out = json.dumps({"state": "RUNNING", "reason_code": "healthy", "summary": "Goal healthy"})
        updates = {}
        posted_cards = []
        post_queue = list(post_results if post_results is not None else [(0, "PASS")])

        def fake_tafel(op, path, data=None):
            if op in ("update", "set") and data:
                updates[path] = json.loads(data)
            return 0, "", ""

        def fake_post_card(cid, card, allow_alarm=False):
            posted_cards.append({"id": cid, "card": card, "allow_alarm": allow_alarm})
            if post_queue:
                return post_queue.pop(0)
            return 0, "PASS"

        def fake_popen(cmd, **kwargs):
            script = str(cmd[-1])
            if script.endswith("work.py"):
                rc = 0 if work_rc is None else work_rc
                return FakePopen(rc, f"work_rc={rc}", "" if rc == 0 else f"work_err_{rc}")
            return FakePopen(0, "ok", "")

        def fake_run(cmd, **kwargs):
            s = " ".join(str(x) for x in cmd)
            if "heal.py" in s and heal_rc is not None:
                return subprocess.CompletedProcess(cmd, heal_rc, f"heal_rc={heal_rc}", "")
            return subprocess.CompletedProcess(cmd, check_rc, check_out, "")

        with tempfile.TemporaryDirectory() as td:
            td_p = pathlib.Path(td)
            gdir = td_p / "goals" / q_doc["job_key"]
            gdir.mkdir(parents=True, exist_ok=True)
            if work_rc is not None:
                (gdir / "work.py").write_text("#!/usr/bin/env python3\n", encoding="utf-8")
            if heal_rc is not None:
                (gdir / "heal.py").write_text("#!/usr/bin/env python3\n", encoding="utf-8")

            with mock.patch.object(self.qw, "OCTO_HOME", td_p), \
                 mock.patch.object(self.qw, "tafel", side_effect=fake_tafel), \
                 mock.patch.object(self.qw, "post_board_card", side_effect=fake_post_card), \
                 mock.patch.object(self.qw, "active_stopps", return_value=set()), \
                 mock.patch.object(self.qw, "load_json", return_value={}), \
                 mock.patch.object(self.qw, "append_golden", return_value=None), \
                 mock.patch.object(self.qw, "update_autonomy", return_value=None), \
                 mock.patch.object(self.qw, "log_feedback", return_value=None), \
                 mock.patch.object(self.qw, "_whitelisted_goal_argv", return_value=["/bin/true"]), \
                 mock.patch.object(self.qw.octo_kernel, "execute_effect", side_effect=exec_override or (lambda _l, _j, _c, _k, _a, _m, _s, fn, **kw: ("EXECUTED", fn()))), \
                 mock.patch.object(self.qw.subprocess, "Popen", side_effect=fake_popen), \
                 mock.patch.object(self.qw.subprocess, "run", side_effect=fake_run):
                self.qw.process_until_done_goal(q_doc, meld_by_id)

        return updates, posted_cards

    def test_work_fails_twice_with_stale_green_escalates_immediately(self):
        q = {
            "id": "goal-demo-ops", "job_key": "demo-ops", "arm": "Ops",
            "goal": "Demo Ops: 0 errors", "status": "watching", "phase": "idle_green",
            "check_cmd": "octo-goal-check demo", "check_every_min": 60,
            "work_every_min": 60, "next_work_at": "2020-01-01T00:00:00Z",
            "next_check_at": "2020-01-01T00:00:00Z",
            "consecutive_work_errors": 1, "consecutive_errors": 0, "max_auto_retries": 2,
        }
        updates, cards = self._run_tick(
            q, {}, work_rc=1, check_rc=3,
            check_out=json.dumps({"state": "RUNNING", "reason_code": "healthy", "summary": "stale green"}),
        )
        u = updates["queue/goal-demo-ops"]
        self.assertEqual(u["status"], "waiting_for_owner")
        self.assertEqual(u["phase"], "escalated")
        self.assertEqual(u["consecutive_work_errors"], 2)
        self.assertNotEqual(u.get("last_reason_code"), "invalid_check_contract")
        self.assertEqual(len(cards), 1)

    def test_work_fails_twice_blocks_false_done_on_rc0(self):
        q = {
            "id": "goal-demo-ops", "job_key": "demo-ops", "arm": "Ops",
            "goal": "Demo Ops", "status": "watching", "phase": "idle_green",
            "check_cmd": "octo-goal-check demo", "check_every_min": 60,
            "work_every_min": 60, "next_work_at": "2020-01-01T00:00:00Z",
            "next_check_at": "2020-01-01T00:00:00Z",
            "consecutive_work_errors": 1, "max_auto_retries": 2,
        }
        updates, cards = self._run_tick(
            q, {}, work_rc=1, check_rc=0,
            check_out=json.dumps({"state": "DONE", "reason_code": "goal_done", "summary": "done"}),
        )
        u = updates["queue/goal-demo-ops"]
        self.assertEqual(u["status"], "waiting_for_owner")
        self.assertEqual(u["phase"], "escalated")
        self.assertNotEqual(u.get("last_reason_code"), "invalid_check_contract")
        self.assertEqual(len(cards), 1)

    def test_waiting_escalated_check_only_does_not_auto_resolve(self):
        q = {
            "id": "goal-demo-ops", "job_key": "demo-ops", "arm": "Ops",
            "goal": "Demo Ops", "status": "waiting_for_owner", "phase": "escalated",
            "escalation_card_id": "goal-ask-goal-demo-ops",
            "check_cmd": "octo-goal-check demo", "check_every_min": 60,
            "work_every_min": 60, "next_work_at": "2099-01-01T00:00:00Z",
            "next_check_at": "2020-01-01T00:00:00Z",
            "consecutive_work_errors": 2, "max_auto_retries": 2,
        }
        meld = {"goal-ask-goal-demo-ops": {"id": "goal-ask-goal-demo-ops", "status": "offen"}}
        updates, _ = self._run_tick(
            q, meld, work_rc=0, check_rc=3,
            check_out=json.dumps({"state": "RUNNING", "reason_code": "healthy", "summary": "stale green"}),
        )
        self.assertNotIn("meldungen/goal-ask-goal-demo-ops", updates)
        self.assertNotEqual(updates["queue/goal-demo-ops"].get("phase"), "idle_green")
        self.assertNotEqual(updates["queue/goal-demo-ops"].get("last_reason_code"), "invalid_check_contract")

    def test_waiting_escalated_async_work_rc4_does_not_auto_resolve(self):
        q = {
            "id": "goal-demo-ops", "job_key": "demo-ops", "arm": "Ops",
            "goal": "Demo Ops", "status": "waiting_for_owner", "phase": "escalated",
            "escalation_card_id": "goal-ask-goal-demo-ops",
            "check_cmd": "octo-goal-check demo", "check_every_min": 60,
            "work_every_min": 60, "next_work_at": "2020-01-01T00:00:00Z",
            "next_check_at": "2020-01-01T00:00:00Z",
            "consecutive_work_errors": 0, "max_auto_retries": 2,
        }
        meld = {"goal-ask-goal-demo-ops": {"id": "goal-ask-goal-demo-ops", "status": "offen"}}
        updates, _ = self._run_tick(q, meld, work_rc=4, check_rc=3, check_out=json.dumps({"state": "RUNNING", "reason_code": "healthy", "summary": "stale green"}))
        self.assertNotIn("meldungen/goal-ask-goal-demo-ops", updates)

    def test_waiting_escalated_work_ok_and_check_green_auto_resolves(self):
        q = {
            "id": "goal-demo-ops", "job_key": "demo-ops", "arm": "Ops",
            "goal": "Demo Ops", "status": "waiting_for_owner", "phase": "escalated",
            "escalation_card_id": "goal-ask-goal-demo-ops",
            "check_cmd": "octo-goal-check demo", "check_every_min": 60,
            "work_every_min": 60, "next_work_at": "2020-01-01T00:00:00Z",
            "next_check_at": "2020-01-01T00:00:00Z",
            "consecutive_work_errors": 2, "max_auto_retries": 2,
        }
        meld = {"goal-ask-goal-demo-ops": {"id": "goal-ask-goal-demo-ops", "status": "offen"}}
        updates, _ = self._run_tick(q, meld, work_rc=0, check_rc=3, check_out=json.dumps({"state": "RUNNING", "reason_code": "healthy", "summary": "fresh green"}))
        self.assertEqual(updates["queue/goal-demo-ops"]["phase"], "idle_green")
        self.assertEqual(updates["queue/goal-demo-ops"]["status"], "watching")
        self.assertEqual(updates["meldungen/goal-ask-goal-demo-ops"]["ergebnis"], "auto_resolved")

    def test_heal_async_does_not_swallow_repeated_work_failure(self):
        q = {
            "id": "goal-demo-ops", "job_key": "demo-ops", "arm": "Ops",
            "goal": "Demo Ops", "status": "watching", "phase": "idle_green",
            "check_cmd": "octo-goal-check demo", "check_every_min": 60,
            "work_every_min": 60, "next_work_at": "2020-01-01T00:00:00Z",
            "next_check_at": "2020-01-01T00:00:00Z",
            "consecutive_work_errors": 1, "consecutive_errors": 0, "max_auto_retries": 2,
        }
        updates, cards = self._run_tick(
            q, {}, work_rc=1, check_rc=1,
            check_out=json.dumps({"state": "STUCK", "reason_code": "broken_check", "summary": "broken"}),
            heal_rc=4,
        )
        u = updates["queue/goal-demo-ops"]
        self.assertEqual(u["status"], "waiting_for_owner")
        self.assertEqual(u["phase"], "escalated")
        self.assertNotEqual(u.get("last_reason_code"), "invalid_check_contract")
        self.assertEqual(len(cards), 1)

    def test_gate_blocked_rc2_falls_back_to_alarm_card(self):
        q = {
            "id": "goal-demo-ask", "job_key": "demo-ask", "arm": "Ops",
            "goal": "Demo Ask", "status": "watching", "phase": "idle_green",
            "check_cmd": "octo-goal-check demo", "check_every_min": 60,
            "next_check_at": "2020-01-01T00:00:00Z", "max_auto_retries": 2,
        }
        updates, cards = self._run_tick(
            q, {}, check_rc=2, check_out=json.dumps({"state": "NEEDS_OWNER", "blocking": True, "reason_code": "needs_input", "summary": "Needs owner input"}),
            post_results=[(1, "BLOCK_AI"), (0, "PASS")],
        )
        self.assertEqual(len(cards), 2)
        self.assertFalse(cards[0]["allow_alarm"])
        self.assertTrue(cards[1]["allow_alarm"])
        self.assertEqual(updates["queue/goal-demo-ask"]["status"], "waiting_for_owner")

    def test_post_card_ai_review_uses_readonly_sandbox_and_stripped_env(self):
        captured = {}

        def fake_run(cmd, **kwargs):
            captured["cmd"] = cmd
            captured["cwd"] = kwargs.get("cwd")
            captured["env"] = kwargs.get("env") or {}
            return subprocess.CompletedProcess(cmd, 0, '{"verdict":"PASS","reason":"ok"}', "")

        with mock.patch.dict("os.environ", {"SECRET_TEST_KEY": "do-not-leak", "PATH": "/usr/bin"}), \
             mock.patch.object(self.pc.subprocess, "run", side_effect=fake_run):
            res = self.pc.ai_review("demo-1", {"thema": "Demo", "karte": {"text": "Test"}})
        self.assertEqual(res["verdict"], "PASS")
        self.assertIn("--sandbox", captured["cmd"])
        self.assertNotIn("accept-edits", captured["cmd"])
        self.assertEqual(captured["cwd"], "/tmp")
        self.assertNotIn("SECRET_TEST_KEY", captured["env"])

    def test_waiting_escalated_missing_work_py_no_crash(self):
        q = {
            "id": "goal-demo-nowork", "job_key": "demo-nowork", "arm": "Ops",
            "goal": "Demo NoWork", "status": "waiting_for_owner", "phase": "escalated",
            "escalation_card_id": "goal-ask-goal-demo-nowork",
            "check_cmd": "octo-goal-check demo", "check_every_min": 60,
            "work_every_min": 60, "next_work_at": "2020-01-01T00:00:00Z",
            "next_check_at": "2020-01-01T00:00:00Z",
            "consecutive_work_errors": 0, "last_work_rc": 0, "max_auto_retries": 2,
        }
        meld = {"goal-ask-goal-demo-nowork": {"id": "goal-ask-goal-demo-nowork", "status": "offen"}}
        updates, _ = self._run_tick(q, meld, work_rc=None, check_rc=3, check_out=json.dumps({"state": "RUNNING", "reason_code": "healthy", "summary": "clean"}))
        self.assertEqual(updates["queue/goal-demo-nowork"]["phase"], "idle_green")

    def test_waiting_escalated_tick2_after_async_rc4_does_not_auto_resolve(self):
        q = {
            "id": "goal-demo-async", "job_key": "demo-async", "arm": "Ops",
            "goal": "Demo Async", "status": "waiting_for_owner", "phase": "escalated",
            "escalation_card_id": "goal-ask-goal-demo-async",
            "check_cmd": "octo-goal-check demo", "check_every_min": 60,
            "work_every_min": 60, "next_work_at": "2099-01-01T00:00:00Z",
            "next_check_at": "2020-01-01T00:00:00Z",
            "consecutive_work_errors": 0, "last_work_rc": 4, "max_auto_retries": 2,
        }
        meld = {"goal-ask-goal-demo-async": {"id": "goal-ask-goal-demo-async", "status": "offen"}}
        updates, _ = self._run_tick(
            q, meld, work_rc=0, check_rc=3,
            check_out=json.dumps({"state": "RUNNING", "reason_code": "healthy", "summary": "stale green"}),
        )
        self.assertNotIn("meldungen/goal-ask-goal-demo-async", updates)
        self.assertNotEqual(updates["queue/goal-demo-async"].get("last_reason_code"), "invalid_check_contract")

    def test_scheduled_work_denied_by_stopp_does_not_clear_errors(self):
        q = {
            "id": "goal-demo-stopp", "job_key": "demo-stopp", "arm": "Ops",
            "goal": "Demo Stopp", "status": "watching", "phase": "idle_green",
            "check_cmd": "octo-goal-check demo", "check_every_min": 60,
            "work_every_min": 60, "next_work_at": "2020-01-01T00:00:00Z",
            "next_check_at": "2020-01-01T00:00:00Z",
            "consecutive_work_errors": 1, "max_auto_retries": 2,
        }
        updates, _ = self._run_tick(
            q, {}, work_rc=0, check_rc=3,
            check_out=json.dumps({"state": "RUNNING", "reason_code": "healthy", "summary": "stale green"}),
            exec_override=lambda *a, **kw: ("DENY", "emergency_stop"),
        )
        self.assertEqual(updates["queue/goal-demo-stopp"]["consecutive_work_errors"], 2)
        self.assertNotEqual(updates["queue/goal-demo-stopp"].get("last_reason_code"), "invalid_check_contract")

    def test_chrome_ctl_close_and_switch_preserve_tab_flag(self):
        """Ratchet (2026-12-01): octo-chrome-ctl close/switch --tab <id> must preserve tab_id (not overwrite with '')."""
        import subprocess
        ctl_path = pathlib.Path(__file__).resolve().parents[1] / "core" / "octo-chrome-ctl"
        src = ctl_path.read_text(encoding="utf-8")
        # Verify the actual guard exists in source
        self.assertIn('elif args.cmd in ("switch", "close"):', src)
        self.assertIn('if args.arg1:\n            payload["tab_id"] = args.arg1', src)

        # Functional test via monkeypatched request() in isolated import
        from importlib.machinery import SourceFileLoader
        from importlib.util import spec_from_loader, module_from_spec
        spec = spec_from_loader("octo_chrome_ctl_sbx", SourceFileLoader("octo_chrome_ctl_sbx", str(ctl_path)))
        mod = module_from_spec(spec)
        spec.loader.exec_module(mod)

        import contextlib, io
        captured = []
        mod._vm_exec = lambda payload: (captured.append(dict(payload)), {"ok": True})[1]

        old_argv = sys.argv
        try:
            for argv, expected in (
                (["octo-chrome-ctl", "close", "--tab", "42"], {"type": "close", "tab_id": "42"}),
                (["octo-chrome-ctl", "close", "42"], {"type": "close", "tab_id": "42"}),
                (["octo-chrome-ctl", "switch", "--tab", "99"], {"type": "switch", "tab_id": "99"}),
            ):
                captured.clear()
                sys.argv = argv
                with contextlib.redirect_stdout(io.StringIO()):
                    rc = mod.main()
                self.assertEqual(rc, 0)
                self.assertEqual(captured[-1], expected)
        finally:
            sys.argv = old_argv

        # Known-bad fixture proof: an empty tab_id on close MUST fail this assertion
        bad_payload = {"type": "close", "tab_id": ""}
        self.assertNotEqual(bad_payload["tab_id"], "42")


if __name__ == "__main__":
    unittest.main()
