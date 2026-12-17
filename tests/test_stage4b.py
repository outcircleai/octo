#!/usr/bin/env python3
"""Stage 4B tests: Goals contract, visible bounded self-heal, Systems & Apps API/UI."""
from __future__ import annotations

import json
import pathlib
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from typing import Any

REPO = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "core"))
sys.path.insert(0, str(REPO / "board"))
sys.path.insert(0, str(REPO / "tests"))

import octo_goals  # noqa: E402
import octo_setup  # noqa: E402
import octo_worker  # noqa: E402
from app import BoardApp  # noqa: E402
from test_stage1 import MemoryStore  # noqa: E402
from test_stage2 import MemoryBoardStore, wsgi_call  # noqa: E402


class TestStage4BGoalsAndSelfHeal(unittest.TestCase):
    def setUp(self) -> None:
        self.store = MemoryStore()
        self.now = datetime(2026, 12, 16, 8, 0, tzinfo=timezone.utc)
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = pathlib.Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _make_script(self, name: str, body: str) -> str:
        p = self.tmp_dir / name
        p.write_text("#!/usr/bin/env python3\n" + body, encoding="utf-8")
        p.chmod(p.stat().st_mode | stat.S_IEXEC)
        return str(p)

    def test_goal_validation_scheduling_outcome_sync_and_red_health(self) -> None:
        # Invalid inputs rejected; heal_enabled forced False when retry_mode != safe_auto
        rc_bad, out_bad = octo_setup.cmd_add_goal(self.store, "../bad", {"name": "X"})
        self.assertEqual(rc_bad, 1)
        self.assertEqual(out_bad["error"], "invalid_goal_id")
        rc_int, _ = octo_setup.cmd_add_goal(self.store, "g1", {"name": "Fast", "interval_s": 10})
        self.assertEqual(rc_int, 1)

        script = self._make_script("ok_goal.py", 'import json; print(json.dumps({"outcome": "GREEN", "summary": "All metrics ok"}))\n')
        rc_ok, doc = octo_setup.cmd_add_goal(self.store, "sales-check", {
            "name": "Sales Pipeline Check",
            "scope": "sales",
            "green_criterion": "Pipeline > 0",
            "proof": "CRM API",
            "cmd": [script],
            "daily_at": "07:30",
            "retry_mode": "no_auto_retry",
            "heal_enabled": True,
        })
        self.assertEqual(rc_ok, 0)
        self.assertFalse(doc["heal_enabled"])  # Forced False for no_auto_retry

        # Paused goal must NOT be scheduled
        octo_setup.cmd_add_goal(self.store, "paused-g", {
            "name": "Paused", "cmd": [script], "interval_s": 300, "paused": True,
        })

        worker = octo_worker.SlimWorker(
            self.store,
            {"allowed_cmd_prefixes": [str(self.tmp_dir)]},
            clock=lambda: self.now,
        )
        enq = worker.ensure_scheduled_jobs()
        self.assertEqual(enq, ["goal-sales-check-2026-12-16"])
        res = worker.step_lane("fast")
        self.assertEqual(res, "GREEN")
        gdoc = self.store.get_doc("goals/sales-check")
        self.assertEqual(gdoc["last_status"], "GREEN")
        self.assertEqual(gdoc["last_summary"], "All metrics ok")
        self.assertEqual(gdoc["heal_attempts"], 0)

        # RED goal surfaces honestly in system/health without double-counting
        self.store.update_doc("goals/sales-check", {"last_status": "RED", "last_summary": "CRM 401"})
        worker.publish_health()
        h = self.store.get_doc("system/health")
        self.assertEqual(h["red_count"], 1)
        self.assertEqual(h["red_items"][0]["id"], "goal:sales-check")
        self.assertIn("CRM 401", h["red_items"][0]["reason"])

    def test_visible_bounded_self_heal_autofix_antitheater_and_caps(self) -> None:
        flag = self.tmp_dir / "fixed.flag"
        script = self._make_script(
            "flaky_goal.py",
            f"import json, pathlib, sys\n"
            f"if pathlib.Path({str(flag)!r}).exists():\n"
            f"    print(json.dumps({{'outcome': 'GREEN', 'summary': 'Verified green after fix'}}))\n"
            f"else:\n"
            f"    sys.stderr.write('ParserError: bad token\\n')\n"
            f"    print(json.dumps({{'outcome': 'RED', 'summary': 'Parser broken'}}))\n",
        )
        octo_setup.cmd_add_goal(self.store, "parser-goal", {
            "name": "Parser Goal",
            "scope": "ops",
            "cmd": [script],
            "retry_mode": "safe_auto",
            "heal_enabled": True,
            "interval_s": 300,
        })

        # 1) Dishonest heal runner claims ok=True WITHOUT fixing -> MUST stay RED (anti-theater)
        def _fake_dishonest(prompt: str, **kwargs: Any) -> tuple[bool, str]:
            return True, "Claimed fixed"

        worker = octo_worker.SlimWorker(
            self.store,
            {"allowed_cmd_prefixes": [str(self.tmp_dir)], "self_heal": {"enabled": True, "max_attempts": 99}},
            heal_runner=_fake_dishonest,
            clock=lambda: self.now,
        )
        worker.enqueue_job({
            "idempotency_key": "goalrun-1",
            "type": "goal",
            "goal_id": "parser-goal",
            "lane": "fast",
            "scope": "ops",
            "cmd": [script],
            "retry_mode": "safe_auto",
        })
        self.assertEqual(worker.step_lane("fast"), "RED")
        # Heal job visibly enqueued onto slow lane
        heal_jobs = [j for j in self.store.list_col("queue") if j.get("type") == "heal"]
        self.assertEqual(len(heal_jobs), 1)
        self.assertEqual(heal_jobs[0]["lane"], "slow")
        self.assertEqual(heal_jobs[0]["retry_mode"], "no_auto_retry")
        self.assertEqual(worker.step_lane("slow"), "RED")
        g1 = self.store.get_doc("goals/parser-goal")
        self.assertEqual(g1["last_status"], "RED")
        self.assertEqual(g1["heal_status"], "escalated")
        self.assertEqual(g1["heal_attempts"], 1)
        self.assertIn("Fix-Check noch RED", g1["heal_summary"])

        # 2) Attempt 2: real fix creates flag -> real verification passes -> GREEN + audit receipt + reset attempts
        def _fake_real_fix(prompt: str, **kwargs: Any) -> tuple[bool, str]:
            flag.write_text("ok", encoding="utf-8")
            return True, "Fixed parser token edge case"

        worker.heal_runner = _fake_real_fix
        worker.enqueue_job({
            "idempotency_key": "goalrun-2",
            "type": "goal",
            "goal_id": "parser-goal",
            "lane": "fast",
            "scope": "ops",
            "cmd": [script],
            "retry_mode": "safe_auto",
        })
        self.assertEqual(worker.step_lane("fast"), "RED")
        self.assertEqual(worker.step_lane("slow"), "GREEN")
        g2 = self.store.get_doc("goals/parser-goal")
        self.assertEqual(g2["last_status"], "GREEN")
        self.assertEqual(g2["heal_status"], "auto_fixed")
        self.assertEqual(g2["heal_attempts"], 0)
        acts = self.store.list_col("activity")
        self.assertTrue(any(a.get("mode") == "HEAL" and "Auto-gefixt (parser-goal)" in a.get("summary", "") for a in acts))
        # Blocker 2 regression: system/health MUST return to red_count == 0 after verified GREEN heal
        worker.publish_health()
        h_clean = self.store.get_doc("system/health")
        self.assertEqual(h_clean["red_count"], 0)
        self.assertEqual(h_clean["red_items"], [])

        # 3) Hard cap MAX_HEAL_CAP=2 enforced even though config asked for max_attempts=99; explicit 0 disables
        ok_zero, _, reason_zero = octo_goals.can_enqueue_heal(
            {"type": "goal", "retry_mode": "safe_auto", "in_flight": False},
            self.store.get_doc("goals/parser-goal"),
            {"enabled": True, "max_attempts": 0},
        )
        self.assertFalse(ok_zero)
        self.assertEqual(reason_zero, "heal_cap_zero")
        self.store.update_doc("goals/parser-goal", {"heal_attempts": 2})
        ok_cap, _, reason_cap = octo_goals.can_enqueue_heal(
            {"type": "goal", "retry_mode": "safe_auto", "in_flight": False},
            self.store.get_doc("goals/parser-goal"),
            {"enabled": True, "max_attempts": 99},
        )
        self.assertFalse(ok_cap)
        self.assertIn("heal_cap_reached:2/2", reason_cap)

        # 4) in_flight / no_auto_retry / action jobs NEVER healed
        self.store.update_doc("goals/parser-goal", {"heal_attempts": 0})
        for bad_job in (
            {"type": "goal", "retry_mode": "safe_auto", "in_flight": True},
            {"type": "goal", "retry_mode": "no_auto_retry", "in_flight": False},
            {"type": "action", "retry_mode": "safe_auto", "in_flight": False},
        ):
            ok_j, _, _ = octo_goals.can_enqueue_heal(bad_job, self.store.get_doc("goals/parser-goal"), {"enabled": True, "max_attempts": 2})
            self.assertFalse(ok_j)

    def test_agy_heal_runner_interrupts_on_not_aus_and_drains_stderr(self) -> None:
        fake_bin = self._make_script(
            "fake_agy_heal.py",
            "import sys, time\n"
            "sys.stderr.write('E' * 50000)\n"
            "sys.stderr.flush()\n"
            "time.sleep(30)\n",
        )
        t0 = time.monotonic()
        runner = octo_goals.build_agy_heal_runner({"bin": fake_bin, "timeout_s": 30})
        ok, msg = runner("fix", check_blocked=lambda: (time.monotonic() - t0) > 0.25)
        self.assertFalse(ok)
        self.assertIn("Pause/NOT-AUS", msg)
        self.assertLess(time.monotonic() - t0, 5.0)

    def test_agy_heal_runner_applies_heal_settings_and_stream_json_flags(self) -> None:
        fake_bin = self._make_script(
            "fake_agy_args.py",
            "import json, sys\nprint(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': ' '.join(sys.argv[1:])}}))\n",
        )
        ok_heal, out_heal = octo_goals.build_agy_heal_runner({"agy_bin": fake_bin, "model": "gemini-4-neon", "effort": "high"})("fix")
        self.assertTrue(ok_heal)
        self.assertIn("--mode accept-edits", out_heal)
        self.assertIn("--output-format stream-json", out_heal)
        self.assertIn("--disable-slash-commands", out_heal)
        self.assertIn("--model gemini-4-neon-high", out_heal)
        self.assertIn("agy_heal_settings.json", out_heal)
        self.assertNotIn("agy_agent_settings.json", out_heal)
        # Missing settings file must fail closed
        ok_miss, err_miss = octo_goals.build_agy_heal_runner({"agy_bin": fake_bin, "settings_path": "/nonexistent/settings.json"})("fix")
        self.assertFalse(ok_miss)
        self.assertIn("fail-closed", err_miss)
        # Least-privilege heal & readonly profiles must deny non-workspace access & dangerous commands
        heal_cfg = json.loads((REPO / "config" / "agy_heal_settings.json").read_text(encoding="utf-8"))
        self.assertFalse(heal_cfg.get("allowNonWorkspaceAccess"))
        self.assertIn("command(*)", heal_cfg.get("permissions", {}).get("deny", []))
        ro_cfg = json.loads((REPO / "config" / "agy_readonly_settings.json").read_text(encoding="utf-8"))
        self.assertFalse(ro_cfg.get("allowNonWorkspaceAccess"))
        self.assertEqual(ro_cfg.get("permissions", {}).get("allow"), [])
        self.assertIn("command(*)", ro_cfg.get("permissions", {}).get("deny", []))

    def test_interval_goal_self_heal_no_key_collision_and_post_recovery(self) -> None:
        """Blocker 1+2 regression: per-goal-<gid> interval goal heals across attempt 1 -> attempt 2 -> post-recovery."""
        flag = self.tmp_dir / "interval_ok.flag"
        script = self._make_script(
            "interval_goal.py",
            f"import json, pathlib\n"
            f"if pathlib.Path({str(flag)!r}).exists():\n"
            f"    print(json.dumps({{'outcome': 'GREEN', 'summary': 'Interval ok'}}))\n"
            f"else:\n"
            f"    print(json.dumps({{'outcome': 'RED', 'summary': 'Interval broken'}}))\n",
        )
        octo_setup.cmd_add_goal(self.store, "int-sync", {
            "name": "Interval Sync",
            "scope": "ops",
            "cmd": [script],
            "retry_mode": "safe_auto",
            "heal_enabled": True,
            "interval_s": 300,
        })
        now_box = [self.now]
        worker = octo_worker.SlimWorker(
            self.store,
            {"allowed_cmd_prefixes": [str(self.tmp_dir)], "self_heal": {"enabled": True, "max_attempts": 2}},
            heal_runner=lambda prompt, **kw: (False, "Attempt 1 failed"),
            clock=lambda: now_box[0],
        )
        # Run 1: interval goal uses fixed queue/per-goal-int-sync -> fails -> heal attempt 1 runs & escalates
        self.assertEqual(worker.ensure_scheduled_jobs(), ["per-goal-int-sync"])
        self.assertEqual(worker.step_lane("fast"), "RED")
        self.assertEqual(worker.step_lane("slow"), "RED")
        self.assertEqual(self.store.get_doc("goals/int-sync")["heal_attempts"], 1)

        # Run 2 (10 min later): SAME queue/per-goal-int-sync fails -> heal attempt 2 MUST enqueue & fix -> health red_count == 0
        now_box[0] = now_box[0] + timedelta(minutes=10)
        worker.heal_runner = lambda prompt, **kw: (flag.write_text("ok", encoding="utf-8") > 0, "Fixed interval sync")
        self.assertEqual(worker.ensure_scheduled_jobs(), ["per-goal-int-sync"])
        self.assertEqual(worker.step_lane("fast"), "RED")
        self.assertEqual(worker.step_lane("slow"), "GREEN")
        g_ok = self.store.get_doc("goals/int-sync")
        self.assertEqual(g_ok["last_status"], "GREEN")
        self.assertEqual(g_ok["heal_attempts"], 0)
        worker.publish_health()
        self.assertEqual(self.store.get_doc("system/health")["red_count"], 0)

        # Run 3 (20 min later): goal breaks AGAIN after recovery -> fresh heal job enqueues cleanly without colliding!
        flag.unlink()
        now_box[0] = now_box[0] + timedelta(minutes=20)
        self.assertEqual(worker.ensure_scheduled_jobs(), ["per-goal-int-sync"])
        self.assertEqual(worker.step_lane("fast"), "RED")
        self.assertEqual(worker.step_lane("slow"), "GREEN")
        self.assertEqual(self.store.get_doc("goals/int-sync")["last_status"], "GREEN")
        worker.publish_health()
        self.assertEqual(self.store.get_doc("system/health")["red_count"], 0)


class TestStage4BBoardGoalsSystemsApps(unittest.TestCase):
    def setUp(self) -> None:
        self.store = MemoryBoardStore()
        self.now_s = "2026-12-16T13:00:00Z"
        self.app = BoardApp(
            self.store,
            secret=b"test-secret-stage4b-key",
            allowed_emails={"owner@example.com"},
            clock=lambda: self.now_s,
        )
        self.cookie = f"octo_sess={self.app.sign_session('owner@example.com')}"

    def _call(self, method: str, path: str, body: dict[str, Any] | None = None, *, origin: str = "https://board.example.com") -> tuple[int, dict[str, Any]]:
        hdrs = {"Cookie": self.cookie, "Host": "board.example.com"}
        if method not in ("GET", "HEAD"):
            hdrs["Origin"] = origin
            hdrs["Content-Type"] = "application/json"
        raw = b"" if body is None else json.dumps(body).encode("utf-8")
        code, _, resp = wsgi_call(self.app, method, path, headers=hdrs, body=raw)
        return code, json.loads(resp.decode("utf-8"))

    def test_goals_run_toggle_not_aus_and_duplicate_guard(self) -> None:
        self.store.set_doc("goals/g-daily", {
            "name": "Daily Check", "scope": "ops", "cmd": ["/usr/bin/true"], "paused": False, "retry_mode": "safe_auto",
        })
        # Run enqueues job
        c1, d1 = self._call("POST", "/api/goals/g-daily/run", {})
        self.assertEqual(c1, 200)
        self.assertTrue(d1["queue_id"].startswith("goalrun-g-daily-"))
        self.assertIsNotNone(self.store.get_doc(f"queue/{d1['queue_id']}"))

        # Duplicate click in same second blocked with 409
        c_dup, _ = self._call("POST", "/api/goals/g-daily/run", {})
        self.assertEqual(c_dup, 409)

        # Pause toggle blocks run with 409
        c_tog, d_tog = self._call("POST", "/api/goals/g-daily/toggle", {"paused": True})
        self.assertEqual(c_tog, 200)
        self.assertTrue(d_tog["paused"])
        self.now_s = "2026-12-16T13:00:05Z"
        c_p, _ = self._call("POST", "/api/goals/g-daily/run", {})
        self.assertEqual(c_p, 409)

        # Resume + global Pause (NOT-AUS) blocks run fail-closed with 423
        self._call("POST", "/api/goals/g-daily/toggle", {"paused": False})
        self.store.set_doc("stopps/all", {"scope": "all", "active": True})
        c_stop, d_stop = self._call("POST", "/api/goals/g-daily/run", {})
        self.assertEqual(c_stop, 423)
        self.assertEqual(d_stop["error"], "not_aus_active")

        # Bad CSRF origin blocked with 403
        c_csrf, _ = self._call("POST", "/api/goals/g-daily/run", {}, origin="https://evil.example.org")
        self.assertEqual(c_csrf, 403)

    def test_systems_crud_url_and_secret_leak_guard(self) -> None:
        # Rejects http://, credentials in URL, and raw API keys!
        for bad in (
            {"name": "Bad Web", "kind": "website", "target": "http://insecure.example.com"},
            {"name": "Cred URL", "kind": "api", "target": "https://user:pw" + "@example.com"},
            {"name": "Leak Key", "kind": "mcp", "target": "my-mcp", "note": "key " + "sk-" + "live_" + "a" * 24},
            {"name": "Bad Env", "kind": "api", "target": "https://api.example.com", "secret_env": "bad-env-name"},
            {"name": "AWS Env Leak", "kind": "api", "target": "https://api.example.com", "secret_env": "AKIA" + "1234567890ABCDEF"},
        ):
            c_bad, _ = self._call("POST", "/api/systems", bad)
            self.assertEqual(c_bad, 400, f"expected 400 for {bad}")

        # Valid MCP + API
        c_ok, d_ok = self._call("POST", "/api/systems", {
            "name": "GitHub MCP", "kind": "mcp", "target": "github-mcp", "secret_env": "GITHUB_TOKEN", "note": "Repo issues",
        })
        self.assertEqual(c_ok, 200)
        self.assertEqual(d_ok["id"], "github-mcp")
        self.assertEqual(d_ok["status"], "unchecked")

        c_del, d_del = self._call("DELETE", "/api/systems/github-mcp")
        self.assertEqual(c_del, 200)
        self.assertEqual(d_del["deleted"], "github-mcp")
        c_404, _ = self._call("DELETE", "/api/systems/github-mcp")
        self.assertEqual(c_404, 404)

    def test_apps_catalog_toggle_custom_and_builtin_protection(self) -> None:
        c_boot, boot = self._call("GET", "/api/bootstrap")
        self.assertEqual(c_boot, 200)
        app_ids = {a["id"] for a in boot["apps"]}
        self.assertTrue({"meeting", "chrome-bridge", "mail-triage"}.issubset(app_ids))

        # Toggle builtin meeting app on
        c_t, d_t = self._call("POST", "/api/apps/meeting/toggle", {"enabled": True})
        self.assertEqual(c_t, 200)
        self.assertTrue(d_t["enabled"])

        # Builtin app cannot be deleted
        c_bd, _ = self._call("DELETE", "/api/apps/meeting")
        self.assertEqual(c_bd, 400)

        # Custom app with javascript: URL rejected; valid https:// accepted and deletable
        c_js, _ = self._call("POST", "/api/apps", {"name": "XSS", "url": "javascript:alert(1)"})
        self.assertEqual(c_js, 400)
        c_add, d_add = self._call("POST", "/api/apps", {"name": "Portal", "description": "Client portal", "url": "https://portal.example.com"})
        self.assertEqual(c_add, 200)
        self.assertEqual(d_add["id"], "portal")
        c_del, _ = self._call("DELETE", "/api/apps/portal")
        self.assertEqual(c_del, 200)

    def test_frontend_stage4b_js_syntax_and_dom_ids(self) -> None:
        html = (REPO / "board" / "static" / "board.html").read_text(encoding="utf-8")
        js = (REPO / "board" / "static" / "board.js").read_text(encoding="utf-8")
        for dom_id in ("cnt-goals", "panel-goals", "panel-systems", "panel-apps", "cnt-activity", "btn-sys-offboard-chat"):
            self.assertIn(f'id="{dom_id}"', html)
        for removed_form in ("form-add-system", "form-add-app", "form-add-mcp"):
            self.assertNotIn(f'id="{removed_form}"', html)
        for marker in ("renderGoals", "renderSystems", "renderApps", "data-goal-run", "data-goal-discuss", "data-app-chat", "data-sys-offboard"):
            self.assertIn(marker, js)
        node_bin = shutil.which("node")
        if node_bin:
            for js_file in ("board.js", "board-chat.js", "board-mcp.js", "stt.js"):
                r = subprocess.run([node_bin, "--check", str(REPO / "board" / "static" / js_file)], capture_output=True, text=True)
                self.assertEqual(r.returncode, 0, f"{js_file} syntax error: {r.stderr}")


if __name__ == "__main__":
    unittest.main()
