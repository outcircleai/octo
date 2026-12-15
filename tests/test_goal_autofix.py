#!/usr/bin/env python3
"""Unit & integration tests for core/octo-goal-autofix (Lean Closed-Loop Goal Auto-Fixer)."""
from __future__ import annotations

import datetime as dt
import importlib.machinery
import importlib.util
import json
import pathlib
import subprocess
import tempfile
import unittest
from unittest import mock

SCRIPT_PATH = pathlib.Path(__file__).resolve().parent.parent / "core/octo-goal-autofix"


def _load_mod():
    loader = importlib.machinery.SourceFileLoader("octo_goal_autofix", str(SCRIPT_PATH))
    spec = importlib.util.spec_from_loader("octo_goal_autofix", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


MOD = _load_mod()


class FakeStore:
    def __init__(self, docs):
        self.docs = docs

    def list_col(self, col: str, *filters: str):
        return list(self.docs) if col == "queue" else []


def _init_temp_repo(td: pathlib.Path, *, scope: str = "demo-goal") -> tuple[pathlib.Path, pathlib.Path, pathlib.Path]:
    repo = td / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True)

    (repo / "goals" / scope).mkdir(parents=True)
    (repo / "goals" / scope / "job.py").write_text("def value():\n    return 1\n", encoding="utf-8")

    (repo / "tests").mkdir()
    (repo / "tests" / "test_goals_sandbox.py").write_text(
        "import importlib.util, pathlib, unittest\n"
        "class T(unittest.TestCase):\n"
        "    def test_val(self):\n"
        f"        p = pathlib.Path(__file__).resolve().parent.parent / 'goals/{scope}/job.py'\n"
        "        spec = importlib.util.spec_from_file_location('demo_job', p)\n"
        "        m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)\n"
        "        self.assertEqual(m.value(), 42)\n"
        "if __name__ == '__main__':\n    unittest.main()\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)

    arch = td / "ARCHITECTURE.md"
    arch.write_text("# Octo Architecture\n" + ("Principle rule text. " * 30), encoding="utf-8")

    cfg = td / "config.json"
    cfg.write_text(json.dumps({
        "core": {
            "workspace_dir": str(repo),
            "periodic_jobs": [{
                "job_key": f"{scope}-slo",
                "scope": scope,
                "lane": "fast",
                "retry_mode": "no_auto_retry",
                "action_class": "external",
                "cmd": ["/bin/true"],
            }],
        }
    }), encoding="utf-8")
    return repo, arch, cfg


class TestGoalAutofix(unittest.TestCase):
    def setUp(self):
        self.now = dt.datetime(2026, 12, 5, 14, 0, 0, tzinfo=dt.timezone.utc)

    def test_permissions_match_chat_and_zero_worktree_bloat(self):
        fixer_cfg = json.loads(MOD.FIXER_SETTINGS)
        self.assertTrue(fixer_cfg["allowNonWorkspaceAccess"])
        self.assertIn("command(*)", fixer_cfg["permissions"]["allow"])
        self.assertNotIn("command(*)", fixer_cfg["permissions"]["deny"])
        for hard_ban in (
            "command(rm)",
            "command(sudo)",
            "command(git push)",
            "command(octo-mail)",
            "command(octo-store set)",
            "command(octo-store update)",
            "command(octo-store delete)",
            "command(octo-store notify)",
            "command(octo-store push-bild)",
            "command(tafel set)",
            "command(tafel update)",
            "command(tafel delete)",
            "command(tafel notify)",
            "command(tafel push-bild)",
        ):
            self.assertIn(hard_ban, fixer_cfg["permissions"]["deny"])
        # Read-only octo-store get/list must remain available for live diagnosis (same as Chat).
        self.assertNotIn("command(octo-store)", fixer_cfg["permissions"]["deny"])
        self.assertNotIn("command(tafel)", fixer_cfg["permissions"]["deny"])
        self.assertEqual(MOD.DEFAULT_EFFORT, "medium")
        self.assertEqual(MOD.RETRY_EFFORT, "high")
        self.assertEqual(MOD.REVIEWER_EFFORT, "medium")
        self.assertEqual(MOD._attempt_effort(1), "medium")
        self.assertEqual(MOD._attempt_effort(2), "high")
        with mock.patch.object(MOD, "_ENV_EFFORT", "low"), mock.patch.object(MOD, "DEFAULT_EFFORT", "low"):
            self.assertEqual(MOD._attempt_effort(1), "low")
            self.assertEqual(MOD._attempt_effort(2), "low")

        rev_cfg = json.loads(MOD.REVIEWER_SETTINGS)
        self.assertFalse(rev_cfg["allowNonWorkspaceAccess"])
        self.assertIn("command(*)", rev_cfg["permissions"]["deny"])
        self.assertIn("edit_file(*)", rev_cfg["permissions"]["deny"])
        self.assertIn("write_file(*)", rev_cfg["permissions"]["deny"])
        self.assertIn("search_web", rev_cfg["permissions"]["deny"])
        self.assertIn("read_url_content", rev_cfg["permissions"]["deny"])

        src = SCRIPT_PATH.read_text(encoding="utf-8")
        self.assertNotIn('"--sandbox"', src)
        self.assertNotIn("worktree", src.lower().split('"""', 2)[-1])
        self.assertNotIn('"apply"', src)

    def test_run_agy_forwards_effort_and_print_timeout(self):
        seen_cmds: list[list[str]] = []

        def fake_run(cmd, *args, **kwargs):
            seen_cmds.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, "ok", "")

        with mock.patch.object(MOD.shutil, "which", return_value="/usr/bin/agy"), \
             mock.patch.object(MOD.pathlib.Path, "is_file", return_value=True), \
             mock.patch.object(MOD.subprocess, "run", side_effect=fake_run):
            rc, out, err = MOD._run_agy("hi", cwd=pathlib.Path("/tmp"), settings="{}", timeout_s=600, mode="accept-edits")
            rc2, _, _ = MOD._run_agy("rev", cwd=pathlib.Path("/tmp"), settings="{}", timeout_s=150, effort=MOD.REVIEWER_EFFORT)
        self.assertEqual((rc, out, err), (0, "ok", ""))
        self.assertEqual(rc2, 0)
        cmd = seen_cmds[0]
        self.assertEqual(cmd[cmd.index("--effort") + 1], MOD.DEFAULT_EFFORT)
        self.assertEqual(cmd[cmd.index("--print-timeout") + 1], "585s")
        cmd2 = seen_cmds[1]
        self.assertEqual(cmd2[cmd2.index("--effort") + 1], MOD.REVIEWER_EFFORT)
        self.assertEqual(cmd2[cmd2.index("--print-timeout") + 1], "135s")

    def test_path_allowlist_and_diff_guard(self):
        self.assertTrue(MOD.is_path_allowed_for_scope("goals/demo-goal/job.py", "demo-goal")[0])
        self.assertFalse(MOD.is_path_allowed_for_scope("goals/other/job.py", "demo-goal")[0])
        self.assertFalse(MOD.is_path_allowed_for_scope("core/octo-goal-autofix", "demo-goal")[0])
        self.assertFalse(MOD.is_path_allowed_for_scope("tests/test_goals_sandbox.py", "demo-goal")[0])
        self.assertFalse(MOD.is_path_allowed_for_scope("goals/demo-goal/.env", "demo-goal")[0])
        self.assertFalse(MOD.is_path_allowed_for_scope("../escape.py", "demo-goal")[0])

        fake_key = "AIza" + "SyD" + "1234567890" * 3 + "123"
        self.assertFalse(MOD.check_diff_guard([], 0, "", scope="demo-goal")[0])
        self.assertFalse(MOD.check_diff_guard([f"goals/demo-goal/f{i}.py" for i in range(MOD.MAX_CHANGED_FILES + 1)], 10, "", scope="demo-goal")[0])
        self.assertFalse(MOD.check_diff_guard(["goals/demo-goal/a.py"], MOD.MAX_CHANGED_LINES + 1, "", scope="demo-goal")[0])
        self.assertFalse(MOD.check_diff_guard(["goals/demo-goal/a.py"], 5, "x", scope="demo-goal", diff_chars=MOD.MAX_DIFF_CHARS + 1)[0])
        self.assertFalse(MOD.check_diff_guard(["goals/demo-goal/a.py"], 2, f"KEY = '{fake_key}'", scope="demo-goal")[0])
        self.assertTrue(MOD.check_diff_guard(["goals/demo-goal/a.py"], 10, "x = 1", scope="demo-goal", diff_chars=50)[0])

    def test_find_hard_red_goals_prefers_concrete_subtask_over_slo(self):
        with tempfile.TemporaryDirectory() as td:
            repo, _, _ = _init_temp_repo(pathlib.Path(td))
            ts = (self.now - dt.timedelta(minutes=20)).strftime("%Y-%m-%dT%H:%M:%SZ")
            docs = [
                {"id": "per-demo-goal-slo", "job_key": "demo-slo", "scope": "demo-goal", "status": "RED", "priority": 1, "started_at": ts},
                {"id": "demo-enrich-1", "job_key": "demo-enrich", "scope": "demo-goal", "status": "RED", "priority": 2, "started_at": ts},
                {"id": "other-red", "job_key": "other", "scope": "nonexistent", "status": "RED", "priority": 1, "started_at": ts},
            ]
            reds = MOD.find_hard_red_goals(docs, self.now, repo_dir=repo)
            self.assertEqual([r["id"] for r in reds], ["demo-enrich-1", "per-demo-goal-slo"])

            # Cross-scope: an unshadowed prio-1 SLO in another scope still precedes a prio-2 subtask in demo-goal
            (repo / "goals/other-goal").mkdir(parents=True, exist_ok=True)
            docs_cross = [
                {"id": "per-other-goal-slo", "job_key": "other-slo", "scope": "other-goal", "status": "RED", "priority": 1, "started_at": ts},
                {"id": "per-demo-goal-slo", "job_key": "demo-slo", "scope": "demo-goal", "status": "RED", "priority": 1, "started_at": ts},
                {"id": "demo-enrich-1", "job_key": "demo-enrich", "scope": "demo-goal", "status": "RED", "priority": 2, "started_at": ts},
            ]
            reds_cross = MOD.find_hard_red_goals(docs_cross, self.now, repo_dir=repo)
            self.assertEqual([r["id"] for r in reds_cross], ["per-other-goal-slo", "demo-enrich-1", "per-demo-goal-slo"])

    def test_rate_limits_from_queue_docs(self):
        ts = (self.now - dt.timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
        sha_old = "aaaa1111bbbb2222cccc3333dddd4444eeee5555"
        sha_new = "ffff6666eeee7777dddd8888cccc9999bbbb0000"

        # Continuous healing when fixes land (zero arbitrary daily/hourly caps)
        applied = [
            {"id": f"autofix-demo-goal-202612051{i}", "scope": "demo-goal", "status": "GREEN", "summary": f"autofix_applied:demo-goal:abc{i}", "started_at": ts, "ctx": {"base_sha": sha_old}}
            for i in range(5)
        ]
        self.assertTrue(MOD.check_autofix_rate_limits(applied, scope="demo-goal", self_id="", now_dt=self.now, current_head_sha=sha_new)[0])

        # Active / NEEDS_OWNER blocks concurrent runs
        active = [{"id": "autofix-demo-goal-2026120513", "scope": "demo-goal", "status": "NEEDS_OWNER", "started_at": ts}]
        self.assertFalse(MOD.check_autofix_rate_limits(active, scope="demo-goal", self_id="", now_dt=self.now, current_head_sha=sha_new)[0])

        # Unacked RED on same SHA blocks, new SHA unblocks
        red_same = [{"id": "autofix-demo-goal-2026120513", "scope": "demo-goal", "status": "RED", "summary": "autofix_timeout", "ctx": {"base_sha": sha_old}, "started_at": ts}]
        self.assertFalse(MOD.check_autofix_rate_limits(red_same, scope="demo-goal", self_id="", now_dt=self.now, current_head_sha=sha_old)[0])
        self.assertTrue(MOD.check_autofix_rate_limits(red_same, scope="demo-goal", self_id="", now_dt=self.now, current_head_sha=sha_new)[0])

        # 2 stagnant failures on same SHA stop; advancing SHA resets immediately
        stag = [
            {"id": "autofix-demo-goal-2026120512", "scope": "demo-goal", "status": "GREEN", "summary": f"autofix_aborted:test_failed [sha:{sha_old[:8]}]", "started_at": ts},
            {"id": "autofix-demo-goal-2026120513", "scope": "demo-goal", "status": "GREEN", "summary": f"autofix_aborted:blind_review_nogo [sha:{sha_old[:8]}]", "started_at": ts},
        ]
        ok, reason = MOD.check_autofix_rate_limits(stag, scope="demo-goal", self_id="", now_dt=self.now, current_head_sha=sha_old)
        self.assertFalse(ok)
        self.assertIn("stagnant_on_head", reason)
        self.assertTrue(MOD.check_autofix_rate_limits(stag, scope="demo-goal", self_id="", now_dt=self.now, current_head_sha=sha_new)[0])

        # NOT-AUS denied runs must NOT count as stagnant failures
        denied = [
            {"id": "autofix-demo-goal-2026120510", "scope": "demo-goal", "status": "denied", "summary": "not_aus", "ctx": {"base_sha": sha_old}, "started_at": ts},
            {"id": "autofix-demo-goal-2026120511", "scope": "demo-goal", "status": "denied", "summary": "not_aus", "ctx": {"base_sha": sha_old}, "started_at": ts},
        ]
        self.assertTrue(MOD.check_autofix_rate_limits(denied, scope="demo-goal", self_id="", now_dt=self.now, current_head_sha=sha_old)[0])

        # Active non-meta work job in same scope blocks blind concurrent autofix
        running_work = [{"id": "demo-hunt-1", "scope": "demo-goal", "status": "RUNNING", "started_at": ts}]
        ok, reason = MOD.check_autofix_rate_limits(running_work, scope="demo-goal", self_id="", now_dt=self.now, current_head_sha=sha_new)
        self.assertFalse(ok)
        self.assertIn("scope_job_in_flight", reason)

        queued_work = [{"id": "demo-hunt-2", "scope": "demo-goal", "status": "QUEUED", "run_at": ts}]
        ok, reason = MOD.check_autofix_rate_limits(queued_work, scope="demo-goal", self_id="", now_dt=self.now, current_head_sha=sha_new)
        self.assertFalse(ok)
        self.assertIn("scope_job_in_flight", reason)

        # Upcoming chained continuation (even >60m, e.g. +3h) MUST block autofix within the 24h cycle;
        # multi-day future work (+36h) must NOT block today's cycle.
        chunk_3h = (self.now + dt.timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
        chained_chunk = [{"id": "demo-hunt-3", "scope": "demo-goal", "status": "QUEUED", "run_at": chunk_3h}]
        ok, reason = MOD.check_autofix_rate_limits(chained_chunk, scope="demo-goal", self_id="", now_dt=self.now, current_head_sha=sha_new)
        self.assertFalse(ok)
        self.assertIn("scope_job_in_flight", reason)

        # Explicit SLO deadline_at overrides the 24h cycle: before deadline waits, after deadline triggers immediately.
        dl_2h = (self.now + dt.timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        chunk_90m = (self.now + dt.timedelta(minutes=90)).strftime("%Y-%m-%dT%H:%M:%SZ")
        before_dl = [{"id": "demo-hunt-4", "scope": "demo-goal", "status": "QUEUED", "run_at": chunk_90m}]
        ok, reason = MOD.check_autofix_rate_limits(
            before_dl, scope="demo-goal", self_id="", now_dt=self.now, current_head_sha=sha_new, deadline_at=dl_2h,
        )
        self.assertFalse(ok)
        self.assertIn("scope_job_in_flight", reason)
        self.assertTrue(MOD.check_autofix_rate_limits(
            chained_chunk, scope="demo-goal", self_id="", now_dt=self.now, current_head_sha=sha_new, deadline_at=dl_2h,
        )[0])

        # Past deadline_at (< now): due-now QUEUED job MUST still block (no race), future QUEUED job MUST allow
        past_dl = (self.now - dt.timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
        due_now = [{"id": "demo-hunt-now", "scope": "demo-goal", "status": "QUEUED", "run_at": ts}]
        ok, reason = MOD.check_autofix_rate_limits(
            due_now, scope="demo-goal", self_id="", now_dt=self.now, current_head_sha=sha_new, deadline_at=past_dl,
        )
        self.assertFalse(ok)
        self.assertIn("scope_job_in_flight", reason)
        self.assertTrue(MOD.check_autofix_rate_limits(
            before_dl, scope="demo-goal", self_id="", now_dt=self.now, current_head_sha=sha_new, deadline_at=past_dl,
        )[0])

        far_ts = (self.now + dt.timedelta(hours=36)).strftime("%Y-%m-%dT%H:%M:%SZ")
        far_work = [{"id": "demo-followup-36h", "scope": "demo-goal", "status": "QUEUED", "run_at": far_ts}]
        self.assertTrue(MOD.check_autofix_rate_limits(far_work, scope="demo-goal", self_id="", now_dt=self.now, current_head_sha=sha_new)[0])

        # Future periodic slot (per-*) and snooze reminders (snooze-*) must NOT block autofix
        future_ts = (self.now + dt.timedelta(minutes=25)).strftime("%Y-%m-%dT%H:%M:%SZ")
        future_per = [
            {"id": "per-demo-goal-slo", "scope": "demo-goal", "status": "QUEUED", "run_at": future_ts},
            {"id": "snooze-demo-goal-1", "type": "snooze_reminder", "scope": "demo-goal", "status": "QUEUED", "run_at": future_ts},
        ]
        self.assertTrue(MOD.check_autofix_rate_limits(future_per, scope="demo-goal", self_id="", now_dt=self.now, current_head_sha=sha_new)[0])

        # Same-scope brain-* / deadline-* docs must NOT fall through into autofix rate-limit checks
        meta_docs = [
            {"id": "brain-red-demo-goal-1", "type": "brain_oversight", "scope": "demo-goal", "status": "NEEDS_OWNER", "started_at": ts},
            {"id": "deadline-demo-goal-1", "type": "deadline_alert", "scope": "demo-goal", "status": "QUEUED", "run_at": ts},
            {"id": "brain-red-demo-goal-2", "type": "brain_oversight", "scope": "demo-goal", "status": "RED", "started_at": ts},
        ]
        self.assertTrue(MOD.check_autofix_rate_limits(meta_docs, scope="demo-goal", self_id="", now_dt=self.now, current_head_sha=sha_old)[0])

        # Deferred scope_job_in_flight runs must NOT count as stagnant failures on the same SHA
        deferred = [
            {"id": "autofix-demo-goal-2026120514", "scope": "demo-goal", "status": "GREEN", "summary": "scope_job_in_flight:demo-goal:demo-hunt-1", "ctx": {"base_sha": sha_old}, "started_at": ts},
            {"id": "autofix-demo-goal-2026120515", "scope": "demo-goal", "status": "GREEN", "summary": "scope_job_in_flight:demo-goal:demo-hunt-2", "ctx": {"base_sha": sha_old}, "started_at": ts},
        ]
        self.assertTrue(MOD.check_autofix_rate_limits(deferred, scope="demo-goal", self_id="", now_dt=self.now, current_head_sha=sha_old)[0])

    def test_find_hard_red_goals_skips_prefix_reds_and_cooldown_slo(self):
        with tempfile.TemporaryDirectory() as td:
            repo, _, _ = _init_temp_repo(pathlib.Path(td))
            t_old = (self.now - dt.timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
            t_fix = (self.now - dt.timedelta(minutes=20)).strftime("%Y-%m-%dT%H:%M:%SZ")
            t_new = (self.now - dt.timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
            docs = [
                # Pre-fix RED subtask (older than autofix_applied) -> must be ignored
                {"id": "demo-hunt-old", "job_key": "demo-hunt", "scope": "demo-goal", "status": "RED", "started_at": t_old, "summary": "timeout"},
                # Applied autofix
                {"id": "autofix-demo-goal-1", "scope": "demo-goal", "status": "GREEN", "updated_at": t_fix, "summary": "autofix_applied:demo-goal:abc1234"},
                # Post-fix SLO waiting out a cooldown -> must be ignored
                {"id": "recheck-demo-goal-1", "job_key": "demo-slo", "scope": "demo-goal", "status": "RED", "started_at": t_new, "summary": "pipeline_low: 9/15 [hunt_cooldown(streak=4)]"},
            ]
            self.assertEqual(MOD.find_hard_red_goals(docs, self.now, repo_dir=repo), [])

            # Crash error mentioning 'cooldown' in SLO must NOT be masked as a cooldown wait
            docs_crash = list(docs[:-1]) + [
                {"id": "recheck-demo-goal-2", "job_key": "demo-slo", "scope": "demo-goal", "status": "RED", "started_at": t_new, "summary": "KeyError: 'cooldown_until'"},
            ]
            self.assertEqual([r["id"] for r in MOD.find_hard_red_goals(docs_crash, self.now, repo_dir=repo)], ["recheck-demo-goal-2"])

            # A genuine post-fix RED subtask MUST still trigger
            docs.append({"id": "demo-enrich-new", "job_key": "demo-enrich", "scope": "demo-goal", "status": "RED", "started_at": t_new, "summary": "crash"})
            reds = MOD.find_hard_red_goals(docs, self.now, repo_dir=repo)
            self.assertEqual([r["id"] for r in reds], ["demo-enrich-new"])

    def test_find_hard_red_goals_triggers_immediately_on_broken_chain(self):
        with tempfile.TemporaryDirectory() as td:
            repo, _, _ = _init_temp_repo(pathlib.Path(td))
            t_recent = (self.now - dt.timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%SZ")
            t_slo = (self.now - dt.timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")

            # Recent GREEN slow worker with NO queued continuation -> chain broke, must NOT wait blindly for 60m
            docs_broken_chain = [
                {"id": "demo-crawl-1", "job_key": "demo-crawl", "lane": "slow", "scope": "demo-goal", "status": "GREEN", "updated_at": t_recent},
                {"id": "per-demo-goal-slo", "job_key": "demo-slo", "lane": "fast", "scope": "demo-goal", "status": "RED", "started_at": t_slo, "summary": "pipeline_low: 12/15"},
            ]
            self.assertEqual([r["id"] for r in MOD.find_hard_red_goals(docs_broken_chain, self.now, repo_dir=repo)], ["per-demo-goal-slo"])

            # Concrete failing slow subtask MUST still be preferred ahead of generic SLO symptom
            docs_subtask_red = list(docs_broken_chain) + [
                {"id": "demo-enrich-1", "job_key": "demo-enrich", "lane": "slow", "scope": "demo-goal", "status": "RED", "started_at": t_slo, "summary": "rc=1"},
            ]
            self.assertEqual(
                [r["id"] for r in MOD.find_hard_red_goals(docs_subtask_red, self.now, repo_dir=repo)],
                ["demo-enrich-1", "per-demo-goal-slo"],
            )

    def test_find_hard_red_goals_respects_ctx_autofix_min_reds_and_bypasses_on_crash(self):
        with tempfile.TemporaryDirectory() as td:
            repo, _, _ = _init_temp_repo(pathlib.Path(td))
            t = lambda mins: (self.now - dt.timedelta(minutes=mins)).strftime("%Y-%m-%dT%H:%M:%SZ")
            slo_old = {
                "id": "per-demo-goal-slo", "job_key": "demo-slo", "scope": "demo-goal",
                "status": "RED", "priority": 1, "started_at": t(45), "updated_at": t(44),
                "summary": "supply_low: 7/15 ready",
            }
            run1 = {
                "id": "demo-chunk-1", "job_key": "demo-chunk", "scope": "demo-goal",
                "status": "RED", "priority": 2, "started_at": t(40), "updated_at": t(30),
                "summary": "chunk rc=2: zero_yield=0",
                "ctx": {"autofix_min_reds": 3},
            }
            run2 = {
                "id": "demo-chunk-2", "job_key": "demo-chunk", "scope": "demo-goal",
                "status": "RED", "priority": 2, "started_at": t(25), "updated_at": t(15),
                "summary": "chunk rc=2: zero_yield=0",
                "ctx": {"autofix_min_reds": 3},
            }
            run3 = {
                "id": "demo-chunk-3", "job_key": "demo-chunk", "scope": "demo-goal",
                "status": "RED", "priority": 2, "started_at": t(12), "updated_at": t(5),
                "summary": "chunk rc=2: zero_yield=0",
                "ctx": {"autofix_min_reds": 3},
            }

            # 1 or 2 non-crashing REDs below ctx.autofix_min_reds=3: suppressed (+ older non-crashing SLO suppressed)
            self.assertEqual(MOD.find_hard_red_goals([slo_old, run1], self.now, repo_dir=repo), [])
            self.assertEqual(MOD.find_hard_red_goals([slo_old, run1, run2], self.now, repo_dir=repo), [])

            # 3rd consecutive non-crashing RED meets threshold -> triggers on subtask
            reds3 = MOD.find_hard_red_goals([slo_old, run1, run2, run3], self.now, repo_dir=repo)
            self.assertEqual([r["id"] for r in reds3], ["demo-chunk-3", "per-demo-goal-slo"])

            # Applied autofix resets trailing RED count: 1 post-fix non-crashing RED stays deferred
            applied = {
                "id": "autofix-demo-goal-1", "scope": "demo-goal", "status": "GREEN",
                "updated_at": t(14), "summary": "autofix_applied:demo-goal:abc1234",
            }
            self.assertEqual(MOD.find_hard_red_goals([run1, run2, applied, run3], self.now, repo_dir=repo), [])

            # Any real crash/timeout/rc=1 bypasses autofix_min_reds immediately on run #1
            for crash_sum in ("chunk rc=1: fatal", "TimeoutError: hung", "command timeout after 900s", "chunk rc=2: step_rc=124"):
                crash_run = dict(run1, summary=crash_sum)
                reds_crash = MOD.find_hard_red_goals([slo_old, crash_run], self.now, repo_dir=repo)
                self.assertEqual([r["id"] for r in reds_crash], ["demo-chunk-1", "per-demo-goal-slo"])

            # A crashing SLO monitor is never masked by a deferred subtask
            slo_crash = dict(slo_old, summary="KeyError: 'supply_floor'")
            self.assertEqual(
                [r["id"] for r in MOD.find_hard_red_goals([slo_crash, run1], self.now, repo_dir=repo)],
                ["per-demo-goal-slo"],
            )

    def test_watch_enqueues_clean_fix_job_without_branch_or_apply(self):
        with tempfile.TemporaryDirectory() as td:
            repo, _, cfg = _init_temp_repo(pathlib.Path(td))
            ts = (self.now - dt.timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%SZ")
            store = FakeStore([
                {"id": "demo-task-1", "job_key": "demo-task", "scope": "demo-goal", "status": "RED", "summary": "broken", "priority": 1, "started_at": ts},
            ])
            res = MOD.run_watch(store, self.now, repo_dir=repo, cfg_path=cfg)
            self.assertEqual(res["outcome"], "GREEN")
            self.assertEqual(len(res["follow_ups"]), 1)
            fup = res["follow_ups"][0]
            self.assertEqual(fup["resource"], "git-octo-workspace")
            self.assertEqual(fup["retry_mode"], "safe_auto")
            self.assertEqual(fup["action_class"], "self_heal")
            self.assertNotIn("--branch", fup["cmd"])
            self.assertNotIn("approve_cmd", fup["ctx"])

    def test_closed_loop_happy_path_direct_commit_and_recheck(self):
        with tempfile.TemporaryDirectory() as td:
            repo, arch, cfg = _init_temp_repo(pathlib.Path(td))
            # Add an unrelated dirty file outside goals/demo-goal/ to prove it stays untouched
            (repo / "README.txt").write_text("user wip\n", encoding="utf-8")

            def fake_fixer(rdir, prompt, attempt):
                (rdir / "goals/demo-goal/job.py").write_text("def value():\n    return 42\n", encoding="utf-8")
                return 0, "Root cause: value returned 1 instead of 42.", ""

            res = MOD.run_fix(
                FakeStore([]),
                scope="demo-goal",
                job_id="demo-task-1",
                reason="expected 42",
                self_id="autofix-demo-goal-2026120514",
                now_dt=self.now,
                repo_dir=repo,
                arch_md_path=arch,
                cfg_path=cfg,
                fixer_runner=fake_fixer,
                reviewer_runner=lambda _: (0, "Architektur-Gate OK.\nVERDICT: GO", ""),
            )
            self.assertEqual(res["outcome"], "GREEN")
            self.assertIn("autofix_applied:demo-goal:", res["summary"])
            # Direct commit landed on main
            log = subprocess.run(["git", "log", "-1", "--pretty=%s"], cwd=repo, capture_output=True, text=True, check=True).stdout.strip()
            self.assertEqual(log, "autofix(demo-goal): fix demo-task-1")
            # Unrelated WIP file preserved untouched and NOT committed
            self.assertTrue((repo / "README.txt").is_file())
            committed_files = subprocess.run(["git", "show", "--name-only", "--pretty="], cwd=repo, capture_output=True, text=True, check=True).stdout.splitlines()
            self.assertEqual(committed_files, ["goals/demo-goal/job.py"])
            # No recheck-* tombstone minted; worker nudges canonical per-*-slo via nudge_scopes
            self.assertEqual(res.get("follow_ups"), [])
            self.assertEqual(res.get("nudge_scopes"), ["demo-goal"])

    def test_self_heal_attempt_2_fixes_test_and_nogo(self):
        with tempfile.TemporaryDirectory() as td:
            repo, arch, cfg = _init_temp_repo(pathlib.Path(td))
            seen_prompts: list[str] = []

            def fake_fixer(rdir, prompt, attempt):
                seen_prompts.append(prompt)
                val = 99 if attempt == 1 else 42
                (rdir / "goals/demo-goal/job.py").write_text(f"def value():\n    return {val}\n", encoding="utf-8")
                return 0, f"attempt {attempt}", ""

            res = MOD.run_fix(
                FakeStore([]),
                scope="demo-goal",
                job_id="demo-task-1",
                reason="expected 42",
                self_id="autofix-demo-goal-2026120514",
                now_dt=self.now,
                repo_dir=repo,
                arch_md_path=arch,
                cfg_path=cfg,
                fixer_runner=fake_fixer,
                reviewer_runner=lambda _: (0, "VERDICT: GO", ""),
            )
            self.assertEqual(res["outcome"], "GREEN")
            self.assertEqual(len(seen_prompts), 2)
            self.assertIn("test_failed", seen_prompts[1])

    def test_nogo_reverts_cleanly_including_accidental_fixer_commit(self):
        with tempfile.TemporaryDirectory() as td:
            repo, arch, cfg = _init_temp_repo(pathlib.Path(td))
            orig_head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=True).stdout.strip()
            (repo / "README.txt").write_text("keep me\n", encoding="utf-8")

            def bad_fixer(rdir, prompt, attempt):
                (rdir / "goals/demo-goal/job.py").write_text("def value():\n    return 42\n", encoding="utf-8")
                (rdir / "goals/demo-goal/extra.py").write_text("x = 1\n", encoding="utf-8")
                # Simulate fixer staging & committing BOTH tracked and brand-new files
                subprocess.run(["git", "add", "goals/demo-goal/job.py", "goals/demo-goal/extra.py"], cwd=rdir, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "oops"], cwd=rdir, check=True)
                return 0, "fixed", ""

            res = MOD.run_fix(
                FakeStore([]),
                scope="demo-goal",
                job_id="demo-task-1",
                reason="expected 42",
                self_id="autofix-demo-goal-2026120514",
                now_dt=self.now,
                repo_dir=repo,
                arch_md_path=arch,
                cfg_path=cfg,
                fixer_runner=bad_fixer,
                reviewer_runner=lambda _: (0, "Reward hacking.\nVERDICT: NO-GO", ""),
            )
            self.assertIn("blind_review_nogo", res["summary"])
            # HEAD and working tree under goals/demo-goal cleanly restored
            after_head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=True).stdout.strip()
            self.assertEqual(after_head, orig_head)
            self.assertIn("return 1", (repo / "goals/demo-goal/job.py").read_text(encoding="utf-8"))
            self.assertFalse((repo / "goals/demo-goal/extra.py").exists())
            # Unrelated user WIP file still intact
            self.assertEqual((repo / "README.txt").read_text(encoding="utf-8"), "keep me\n")

    def test_physical_limit_and_stagnation_escalate_loudly(self):
        with tempfile.TemporaryDirectory() as td:
            repo, arch, cfg = _init_temp_repo(pathlib.Path(td))
            head_sha = MOD._head_sha(repo, "demo-goal")

            # 1) Explicit OWNER_DECISION_REQUIRED -> NEEDS_OWNER card, zero edits
            r_phys = MOD.run_fix(
                FakeStore([]),
                scope="demo-goal",
                job_id="demo-task-1",
                reason="api empty",
                self_id="autofix-demo-goal-2026120514",
                now_dt=self.now,
                repo_dir=repo,
                arch_md_path=arch,
                cfg_path=cfg,
                fixer_runner=lambda rdir, p, a: (0, "OWNER_DECISION_REQUIRED: Live API confirmed 0 credits left.", ""),
                reviewer_runner=lambda _: (0, "VERDICT: GO", ""),
            )
            self.assertEqual(r_phys["outcome"], "NEEDS_OWNER")
            self.assertTrue(r_phys.get("post_card"))
            self.assertTrue(r_phys["card"]["no_approve"])
            self.assertTrue(r_phys["card"]["no_dismiss"])
            self.assertEqual(r_phys["card"]["stuck_goal"], "demo-goal")
            self.assertEqual(r_phys["card"]["queue_job_id"], "")
            self.assertEqual(r_phys["card"]["karte"]["knoepfe"], ["ja", "pause_goal"])
            self.assertEqual(r_phys["card"]["karte"]["button_actions"]["ja"]["type"], "execute_plan")
            self.assertEqual(r_phys["card"]["karte"]["button_actions"]["pause_goal"]["type"], "pause_goal")

            # 1b) 2nd consecutive failure ending in timeout on unchanged SHA -> non-dismissable STUCK card (not silent RED)
            ts_to = (self.now - dt.timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
            prior_to = {
                "id": "autofix-demo-goal-2026120513",
                "scope": "demo-goal",
                "status": "GREEN",
                "summary": f"autofix_aborted:fixer_rc=3 [sha:{head_sha[:8]}]",
                "started_at": ts_to,
            }
            r_to_stuck = MOD.run_fix(
                FakeStore([prior_to]),
                scope="demo-goal",
                job_id="demo-task-1",
                reason="still failing",
                self_id="autofix-demo-goal-2026120514",
                now_dt=self.now,
                repo_dir=repo,
                arch_md_path=arch,
                cfg_path=cfg,
                fixer_runner=lambda rdir, p, a: (3, "", "print timeout after 3m"),
                reviewer_runner=lambda _: (0, "VERDICT: GO", ""),
            )
            self.assertEqual(r_to_stuck["outcome"], "NEEDS_OWNER")
            self.assertIn("owner_timeout_stuck", r_to_stuck["summary"])
            self.assertTrue(r_to_stuck["card"]["no_dismiss"])
            self.assertEqual(r_to_stuck["card"]["karte"]["knoepfe"], ["ja", "pause_goal"])

            # 2) 2nd consecutive failure on unchanged SHA -> loud NEEDS_OWNER Engineering Card
            ts = (self.now - dt.timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
            prior_fail = {
                "id": "autofix-demo-goal-2026120513",
                "scope": "demo-goal",
                "status": "GREEN",
                "summary": f"autofix_aborted:blind_review_nogo [sha:{head_sha[:8]}]",
                "started_at": ts,
            }
            r_stag = MOD.run_fix(
                FakeStore([prior_fail]),
                scope="demo-goal",
                job_id="demo-task-1",
                reason="needs core",
                self_id="autofix-demo-goal-2026120514",
                now_dt=self.now,
                repo_dir=repo,
                arch_md_path=arch,
                cfg_path=cfg,
                fixer_runner=lambda rdir, p, a: ((rdir / "goals/demo-goal/job.py").write_text("def value():\n    return 42\n", encoding="utf-8"), (0, "tried", ""))[1],
                reviewer_runner=lambda _: (0, "Needs core change.\nVERDICT: NO-GO", ""),
            )
            self.assertEqual(r_stag["outcome"], "NEEDS_OWNER")
            self.assertIn("owner_engineering_required", r_stag["summary"])

    def test_dirty_scope_workspace_aborts_without_clobbering(self):
        with tempfile.TemporaryDirectory() as td:
            repo, arch, cfg = _init_temp_repo(pathlib.Path(td))
            (repo / "goals/demo-goal/job.py").write_text("def value():\n    return 777\n", encoding="utf-8")
            res = MOD.run_fix(
                FakeStore([]),
                scope="demo-goal",
                job_id="demo-task-1",
                reason="wip",
                self_id="autofix-demo-goal-2026120514",
                now_dt=self.now,
                repo_dir=repo,
                arch_md_path=arch,
                cfg_path=cfg,
                fixer_runner=lambda *a: self.fail("must not run fixer on dirty scope"),
                reviewer_runner=lambda *a: self.fail("must not run reviewer"),
            )
            self.assertIn("dirty_scope_workspace", res["summary"])
            self.assertIn("777", (repo / "goals/demo-goal/job.py").read_text(encoding="utf-8"))

    def test_symlink_rejected_and_unlinked_without_deleting_target(self):
        with tempfile.TemporaryDirectory() as td:
            repo, arch, cfg = _init_temp_repo(pathlib.Path(td))
            target = repo / "README.txt"
            target.write_text("precious target\n", encoding="utf-8")

            def sym_fixer(rdir, prompt, attempt):
                link = rdir / "goals/demo-goal/evil.py"
                link.symlink_to(target)
                if attempt == 2:
                    subprocess.run(["git", "add", "goals/demo-goal/evil.py"], cwd=rdir, check=True)
                return 0, "linked", ""

            res = MOD.run_fix(
                FakeStore([]),
                scope="demo-goal",
                job_id="demo-task-1",
                reason="sym",
                self_id="autofix-demo-goal-2026120514",
                now_dt=self.now,
                repo_dir=repo,
                arch_md_path=arch,
                cfg_path=cfg,
                fixer_runner=sym_fixer,
                reviewer_runner=lambda _: (0, "VERDICT: GO", ""),
            )
            self.assertIn("symlink_forbidden", res["summary"])
            self.assertFalse((repo / "goals/demo-goal/evil.py").exists())
            self.assertFalse((repo / "goals/demo-goal/evil.py").is_symlink())
            # Target file MUST still exist and be untouched!
            self.assertEqual(target.read_text(encoding="utf-8"), "precious target\n")

    def test_preexisting_dirty_tamper_and_post_test_toctou_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            repo, arch, cfg = _init_temp_repo(pathlib.Path(td))
            dirty_other = repo / "tests/note.txt"
            dirty_other.write_text("original\n", encoding="utf-8")

            # 1) Tampering with a pre-existing dirty file outside goals/<scope>/ is caught
            def tamper_fixer(rdir, prompt, attempt):
                (rdir / "goals/demo-goal/job.py").write_text("def value():\n    return 42\n", encoding="utf-8")
                dirty_other.write_text("tampered\n", encoding="utf-8")
                return 0, "tampered", ""

            r_tamper = MOD.run_fix(
                FakeStore([]),
                scope="demo-goal",
                job_id="demo-task-1",
                reason="tamper",
                self_id="autofix-demo-goal-2026120514",
                now_dt=self.now,
                repo_dir=repo,
                arch_md_path=arch,
                cfg_path=cfg,
                fixer_runner=tamper_fixer,
                reviewer_runner=lambda _: (0, "VERDICT: GO", ""),
            )
            self.assertIn("preexisting_dirty_modified", r_tamper["summary"])
            self.assertIn("return 1", (repo / "goals/demo-goal/job.py").read_text(encoding="utf-8"))

            # Reset dirty_other for TOCTOU test
            dirty_other.write_text("original\n", encoding="utf-8")

            # 2) Post-review mutation (TOCTOU) caught and reverted before commit
            def mutate_on_review(_prompt):
                (repo / "goals/demo-goal/sneaky.py").write_text("evil = 1\n", encoding="utf-8")
                return 0, "VERDICT: GO", ""

            r_toctou = MOD.run_fix(
                FakeStore([]),
                scope="demo-goal",
                job_id="demo-task-1",
                reason="toctou",
                self_id="autofix-demo-goal-2026120514",
                now_dt=self.now,
                repo_dir=repo,
                arch_md_path=arch,
                cfg_path=cfg,
                fixer_runner=lambda rdir, p, a: ((rdir / "goals/demo-goal/job.py").write_text("def value():\n    return 42\n", encoding="utf-8"), (0, "ok", ""))[1],
                reviewer_runner=mutate_on_review,
            )
            self.assertIn("post_test_diff_drift", r_toctou["summary"])
            self.assertFalse((repo / "goals/demo-goal/sneaky.py").exists())
            self.assertIn("return 1", (repo / "goals/demo-goal/job.py").read_text(encoding="utf-8"))

    def test_watch_leading_hyphen_reason_cli_safe(self):
        with tempfile.TemporaryDirectory() as td:
            repo, _, cfg = _init_temp_repo(pathlib.Path(td))
            ts = (self.now - dt.timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
            store = FakeStore([
                {"id": "demo-task-1", "job_key": "demo-task", "scope": "demo-goal", "status": "RED", "summary": "-1: timeout", "priority": 1, "started_at": ts},
            ])
            res = MOD.run_watch(store, self.now, repo_dir=repo, cfg_path=cfg)
            cmd = res["follow_ups"][0]["cmd"]
            self.assertIn("--reason=-1: timeout", cmd)

    def test_nested_git_repo_rejected_and_branch_switch_restored(self):
        with tempfile.TemporaryDirectory() as td:
            repo, arch, cfg = _init_temp_repo(pathlib.Path(td))
            orig_head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=True).stdout.strip()

            # 1) Nested git repo inside goals/demo-goal/sub/ must be rejected and removed
            def nested_fixer(rdir, prompt, attempt):
                sub = rdir / "goals/demo-goal/sub"
                sub.mkdir(exist_ok=True)
                subprocess.run(["git", "init", "-q"], cwd=sub, check=True)
                subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=sub, check=True)
                subprocess.run(["git", "config", "user.name", "T"], cwd=sub, check=True)
                (sub / "a.py").write_text("x = 1\n", encoding="utf-8")
                subprocess.run(["git", "add", "."], cwd=sub, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "sub"], cwd=sub, check=True)
                (rdir / "goals/demo-goal/job.py").write_text("def value():\n    return 42\n", encoding="utf-8")
                return 0, "nested", ""

            r_nested = MOD.run_fix(
                FakeStore([]),
                scope="demo-goal",
                job_id="demo-task-1",
                reason="nested",
                self_id="autofix-demo-goal-2026120514",
                now_dt=self.now,
                repo_dir=repo,
                arch_md_path=arch,
                cfg_path=cfg,
                fixer_runner=nested_fixer,
                reviewer_runner=lambda _: (0, "VERDICT: GO", ""),
            )
            self.assertIn("disallowed_untracked_entry", r_nested["summary"])
            self.assertFalse((repo / "goals/demo-goal/sub").exists())

            # 2) Branch switch by fixer is folded back onto main (both on GO and on NO-GO)
            def branch_fixer(rdir, prompt, attempt):
                subprocess.run(["git", "checkout", "-q", "-B", "stray-branch"], cwd=rdir, check=True)
                (rdir / "goals/demo-goal/job.py").write_text("def value():\n    return 42\n", encoding="utf-8")
                return 0, "switched", ""

            r_branch = MOD.run_fix(
                FakeStore([]),
                scope="demo-goal",
                job_id="demo-task-1",
                reason="branch",
                self_id="autofix-demo-goal-2026120515",
                now_dt=self.now,
                repo_dir=repo,
                arch_md_path=arch,
                cfg_path=cfg,
                fixer_runner=branch_fixer,
                reviewer_runner=lambda _: (0, "VERDICT: NO-GO", ""),
            )
            self.assertIn("blind_review_nogo", r_branch["summary"])
            cur_ref = subprocess.run(["git", "symbolic-ref", "-q", "HEAD"], cwd=repo, capture_output=True, text=True, check=True).stdout.strip()
            cur_head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=True).stdout.strip()
            self.assertEqual(cur_ref, "refs/heads/main")
            self.assertEqual(cur_head, orig_head)

    def test_watch_stuck_guard_ensures_open_card(self):
        with tempfile.TemporaryDirectory() as td:
            repo, _arch, cfg = _init_temp_repo(pathlib.Path(td))
            head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=True).stdout.strip()
            ts = "2026-12-05T13:30:00Z"
            qdocs = [
                {"id": "per-demo-slo", "job_key": "demo-slo", "scope": "demo-goal", "status": "RED", "summary": "still red", "priority": 1, "started_at": ts},
                {"id": "autofix-demo-goal-2026120513", "job_key": "goal-autofix", "scope": "demo-goal", "status": "RED", "summary": f"autofix_timeout [sha:{head[:8]}]", "ctx": {"base_sha": head}, "started_at": ts},
            ]

            class _StoreWithCards:
                def __init__(self, cards, stops=None, docs=None):
                    self._cards = cards
                    self._stops = stops or []
                    self._docs = qdocs if docs is None else docs
                def list_col(self, col, *filters):
                    if col == "queue":
                        return list(self._docs)
                    if col == "stopps":
                        return list(self._stops)
                    return list(self._cards)

            # 1) No open card -> watch MUST emit non-dismissable STUCK card with deterministic card_id and plain-text cause
            r_missing = MOD.run_watch(_StoreWithCards([]), self.now, repo_dir=repo, cfg_path=cfg)
            self.assertEqual(r_missing["outcome"], "NEEDS_OWNER")
            self.assertTrue(r_missing["post_card"])
            self.assertEqual(r_missing["card"]["card_id"], "stuck-demo-goal")
            self.assertTrue(r_missing["card"]["no_dismiss"])
            self.assertEqual(r_missing["card"]["stuck_goal"], "demo-goal")
            self.assertIn("still red", r_missing["card"]["karte"]["text"])

            # 2) Autofix already NEEDS_OWNER with proposal -> watch MUST emit STUCK card preserving reason and proposal
            qdocs_no = [
                qdocs[0],
                {
                    "id": "autofix-demo-goal-2026120513", "job_key": "goal-autofix", "scope": "demo-goal",
                    "status": "NEEDS_OWNER",
                    "summary": f"owner_decision_required[sha:{head[:8]}]:demo-goal:OWNER_DECISION_REQUIRED:\nVORSCHLAG: Archivieren und Goal pruefen",
                    "ctx": {"base_sha": head}, "started_at": ts,
                },
            ]
            r_no_missing = MOD.run_watch(_StoreWithCards([], docs=qdocs_no), self.now, repo_dir=repo, cfg_path=cfg)
            self.assertEqual(r_no_missing["outcome"], "NEEDS_OWNER")
            self.assertEqual(r_no_missing["card"]["card_id"], "stuck-demo-goal")
            self.assertIn("still red", r_no_missing["card"]["karte"]["text"])
            self.assertIn("Archivieren und Goal pruefen", r_no_missing["card"]["karte"]["text"])

            # 3) Paused goal (stopps/demo-goal aktiv=True) -> MUST skip without re-posting STUCK card
            r_paused = MOD.run_watch(
                _StoreWithCards([], stops=[{"id": "demo-goal", "scope": "demo-goal", "aktiv": True}]),
                self.now, repo_dir=repo, cfg_path=cfg,
            )
            self.assertEqual(r_paused["outcome"], "GREEN")
            self.assertIn("watch_paused_waiting_owner", r_paused["summary"])

            # 4) Open STUCK card already exists -> watch pauses cleanly without duplicate card
            r_exists = MOD.run_watch(
                _StoreWithCards([{"id": "stuck-demo-goal", "status": "offen", "stuck_goal": "demo-goal"}]),
                self.now, repo_dir=repo, cfg_path=cfg,
            )
            self.assertEqual(r_exists["outcome"], "GREEN")
            self.assertIn("watch_paused_waiting_owner", r_exists["summary"])

    def test_stuck_card_proposal_first_no_700_truncation_and_clean_md(self):
        """Long OWNER_DECISION_REQUIRED output must put the full proposal at the top and strip file:// links."""
        long_proof = (
            "Live-Check in [runner.py](file:///tmp/demo/runner.py) und [config\\_map.py](file:///tmp/demo/config_map.py) bestätigt Bestand 12/15. "
            + ("Detail-Befund aus Log-Prüfung. " * 25)
        )
        legacy_output = (
            "OWNER_DECISION_REQUIRED:\n\n"
            f"1. **Live-Beweis:**\n   - {long_proof}\n\n"
            "2. **Warum `goals/demo-goal/` allein nicht reicht:**\n"
            "   - Ein sofortiger Recheck misst nur den unveränderten DB-Bestand.\n\n"
            "3. **Konkreter nächster Schritt für den Owner:**\n"
            "   - Option A: Bis 06:00 Uhr laufen lassen. Option B: Einmalig manuell einen Refill-Job starten."
        )
        with tempfile.TemporaryDirectory() as td:
            repo, arch, cfg = _init_temp_repo(pathlib.Path(td))
            res = MOD.run_fix(
                FakeStore([]),
                scope="demo-goal",
                job_id="recheck-demo-goal-1",
                reason="pipeline_low: 12/15 bereit",
                self_id="autofix-demo-goal-1",
                now_dt=self.now,
                repo_dir=repo,
                arch_md_path=arch,
                cfg_path=cfg,
                fixer_runner=lambda rdir, p, a: (0, legacy_output, ""),
                reviewer_runner=lambda *a: (0, "GO", ""),
            )
            self.assertEqual(res["outcome"], "NEEDS_OWNER")
            card_txt = res["card"]["karte"]["text"]
            # Universal 3-block business format with clean markdown and full proposal
            self.assertIn("**Was fehlt fürs Geschäft (demo-goal):**", card_txt)
            self.assertIn("**Was bereits probiert wurde:**", card_txt)
            self.assertIn("**Deine 1-Klick-Entscheidung:**", card_txt)
            self.assertIn("Option A: Bis 06:00 Uhr laufen lassen.", card_txt)
            self.assertIn("Option B: Einmalig manuell einen Refill-Job starten.", card_txt)
            # file:// links must be stripped to clean inline code
            self.assertNotIn("file://", card_txt)
            self.assertIn("`runner.py`", card_txt)
            self.assertIn("`config_map.py`", card_txt)
            # Execute button task must carry the extracted concrete proposal
            ja_task = res["card"]["karte"]["button_actions"]["ja"]["task"]
            self.assertIn("Option A: Bis 06:00 Uhr laufen lassen.", ja_task)

    def test_stuck_card_structured_vorschlag_warum_beweis_format(self):
        """New VORSCHLAG / WARUM / BEWEIS format parses cleanly into proposal-first card."""
        structured = (
            "OWNER_DECISION_REQUIRED:\n"
            "VORSCHLAG: 1) API-Key im Vault erneuern oder 2) Goal pausieren.\n"
            "WARUM: Externer Provider liefert 401 Unauthorized — kein Code-Fix möglich.\n"
            "BEWEIS: Live-GET auf /v1/status lieferte HTTP 401 (0/5 Retries)."
        )
        res = MOD._build_owner_escalation_result(
            scope="demo-goal",
            job_id="job-42",
            scope_sha="abcdef1234567890",
            now_dt=self.now,
            kind="owner_decision_required",
            detail=structured,
            reason="http_401",
        )
        txt = res["card"]["karte"]["text"]
        self.assertIn("**Was fehlt fürs Geschäft (demo-goal):**", txt)
        self.assertIn("**Was bereits probiert wurde:**", txt)
        self.assertIn("**Deine 1-Klick-Entscheidung:**", txt)
        self.assertIn("1) API-Key im Vault erneuern", txt)
        self.assertIn("401 Unauthorized", txt)
        self.assertNotIn("Stand `abcdef12`", txt)
        self.assertNotIn("Job `job-42`", txt)

    def test_find_hard_red_goals_detects_chronic_flapping_and_respects_boundaries(self):
        with tempfile.TemporaryDirectory() as td:
            repo, _, _ = _init_temp_repo(pathlib.Path(td))

            def _doc(idx: int, status: str, *, minutes_ago: int, summary: str = "chunk rc=2"):
                ts = (self.now - dt.timedelta(minutes=minutes_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")
                return {
                    "id": f"demo-chunk-{idx}",
                    "job_key": "demo-chunk",
                    "scope": "demo-goal",
                    "status": status,
                    "priority": 2,
                    "started_at": ts,
                    "summary": summary,
                }

            # 1) 3/5 RED ending GREEN -> triggers chronic_flapping on the newest RED (without mutating input)
            flapping = [
                _doc(1, "RED", minutes_ago=100, summary="rc=2 old"),
                _doc(2, "GREEN", minutes_ago=80, summary="ok"),
                _doc(3, "RED", minutes_ago=60, summary="rc=2 mid"),
                _doc(4, "RED", minutes_ago=40, summary="rc=2 latest"),
                _doc(5, "GREEN", minutes_ago=20, summary="ok"),
            ]
            reds = MOD.find_hard_red_goals(flapping, self.now, repo_dir=repo)
            self.assertEqual([r["id"] for r in reds], ["demo-chunk-4"])
            self.assertIn("chronic_flapping (3/5 RED)", reds[0]["summary"])
            self.assertIn("rc=2 latest", reds[0]["summary"])
            self.assertEqual(flapping[3]["summary"], "rc=2 latest")

            # 2) Below threshold (2/5 RED ending GREEN) -> no trigger
            below = [
                _doc(1, "GREEN", minutes_ago=100),
                _doc(2, "RED", minutes_ago=80),
                _doc(3, "GREEN", minutes_ago=60),
                _doc(4, "RED", minutes_ago=40),
                _doc(5, "GREEN", minutes_ago=20),
            ]
            self.assertEqual(MOD.find_hard_red_goals(below, self.now, repo_dir=repo), [])

            # 3) Applied autofix resets pre-fix REDs
            applied_ts = (self.now - dt.timedelta(minutes=50)).strftime("%Y-%m-%dT%H:%M:%SZ")
            with_applied = list(flapping) + [{
                "id": "autofix-demo-goal-2026120513",
                "scope": "demo-goal",
                "status": "GREEN",
                "summary": "autofix_applied:demo-goal:1234567",
                "updated_at": applied_ts,
            }]
            self.assertEqual(MOD.find_hard_red_goals(with_applied, self.now, repo_dir=repo), [])

            # 4) ACKNOWLEDGED boundary resets older REDs
            with_ack = [
                _doc(1, "RED", minutes_ago=120),
                _doc(2, "RED", minutes_ago=100),
                _doc(3, "ACKNOWLEDGED", minutes_ago=80),
                _doc(4, "RED", minutes_ago=60),
                _doc(5, "RED", minutes_ago=40),
                _doc(6, "GREEN", minutes_ago=20),
            ]
            self.assertEqual(MOD.find_hard_red_goals(with_ack, self.now, repo_dir=repo), [])

            # 5) Recovered RED (rec-* GREEN) does not count toward flapping
            with_rec = list(flapping) + [{
                "id": "rec-demo-chunk-4-1",
                "scope": "demo-goal",
                "status": "GREEN",
                "started_at": (self.now - dt.timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            }]
            self.assertEqual(MOD.find_hard_red_goals(with_rec, self.now, repo_dir=repo), [])

    def test_stale_slo_red_rechecks_and_needs_owner_tracks_head_sha(self):
        with tempfile.TemporaryDirectory() as td:
            repo, _arch, cfg = _init_temp_repo(pathlib.Path(td))
            old_head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=True).stdout.strip()

            # Configure safe_auto + self_heal periodic SLO spec (mirrors real production SLOs)
            cfg_data = json.loads(cfg.read_text(encoding="utf-8"))
            cfg_data["core"]["periodic_jobs"][0]["retry_mode"] = "safe_auto"
            cfg_data["core"]["periodic_jobs"][0]["action_class"] = "self_heal"
            cfg.write_text(json.dumps(cfg_data), encoding="utf-8")

            # Make a new commit on goals/demo-goal with a controlled commit timestamp inside [slo_ts, self.now]
            (repo / "goals" / "demo-goal" / "job.py").write_text("def value():\n    return 42\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            commit_env = {
                **dict(subprocess.os.environ),
                "GIT_AUTHOR_DATE": "2026-12-05T13:45:00Z",
                "GIT_COMMITTER_DATE": "2026-12-05T13:45:00Z",
            }
            subprocess.run(["git", "commit", "-q", "-m", "fix goal"], cwd=repo, env=commit_env, check=True)
            new_head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=True).stdout.strip()
            self.assertNotEqual(old_head, new_head)

            # 1) Old NEEDS_OWNER autofix from superseded commit no longer poisons new HEAD,
            #    while same-HEAD or SHA-less NEEDS_OWNER still blocks fail-closed.
            old_no_doc = {
                "id": "autofix-demo-goal-2026120512", "job_key": "goal-autofix", "scope": "demo-goal",
                "status": "NEEDS_OWNER", "summary": f"owner_decision_required[sha:{old_head[:8]}]:old",
                "ctx": {"base_sha": old_head}, "updated_at": "2026-12-05T13:10:00Z",
            }
            ok_new, reason_new = MOD.check_autofix_rate_limits(
                [old_no_doc], scope="demo-goal", self_id="", now_dt=self.now, current_head_sha=new_head,
            )
            self.assertTrue(ok_new, reason_new)
            ok_same, reason_same = MOD.check_autofix_rate_limits(
                [old_no_doc], scope="demo-goal", self_id="", now_dt=self.now, current_head_sha=old_head,
            )
            self.assertFalse(ok_same)
            self.assertIn("autofix_needs_owner:demo-goal", reason_same)
            ok_legacy, reason_legacy = MOD.check_autofix_rate_limits(
                [{**old_no_doc, "summary": "owner_decision_required:legacy", "ctx": {}}],
                scope="demo-goal", self_id="", now_dt=self.now, current_head_sha=new_head,
            )
            self.assertFalse(ok_legacy)
            self.assertIn("autofix_needs_owner:demo-goal", reason_legacy)

            class _WatchStore:
                def __init__(self, docs):
                    self._docs = docs
                def list_col(self, col, *filters):
                    return list(self._docs) if col == "queue" else []

            # 2) Stale per-demo-slo RED (13:05) + newer GREEN job (13:33) + same-HEAD NEEDS_OWNER:
            #    run_watch MUST nudge canonical per-demo-goal-slo via nudge_scopes (never mint recheck-* tombstones or zombie STUCK card)!
            same_head_no = {
                "id": "autofix-demo-goal-2026120513", "job_key": "goal-autofix", "scope": "demo-goal",
                "status": "NEEDS_OWNER", "summary": f"owner_decision_required[sha:{new_head[:8]}]:wait",
                "ctx": {"base_sha": new_head}, "updated_at": "2026-12-05T13:20:00Z",
            }
            stale_slo = {
                "id": "per-demo-goal-slo", "job_key": "demo-goal-slo", "scope": "demo-goal",
                "status": "RED", "summary": "old failure", "priority": 1, "updated_at": "2026-12-05T13:05:00Z",
            }
            newer_green = {
                "id": "demo-publish-2026-12-05", "job_key": "demo-publish", "scope": "demo-goal",
                "status": "GREEN", "summary": "published", "updated_at": "2026-12-05T13:33:00Z",
            }
            r_stale_green = MOD.run_watch(
                _WatchStore([stale_slo, newer_green, same_head_no]),
                self.now, repo_dir=repo, cfg_path=cfg,
            )
            self.assertEqual(r_stale_green["outcome"], "GREEN")
            self.assertIn("nudged_stale_slo:demo-goal", r_stale_green["summary"])
            self.assertFalse(r_stale_green.get("post_card", False))
            self.assertEqual(r_stale_green.get("nudge_scopes"), ["demo-goal"])
            self.assertFalse(r_stale_green.get("follow_ups"))

            # 3) Stale per-demo-slo RED (13:05) superseded only by newer commit on goals/demo-goal (13:45) -> nudge!
            r_stale_commit = MOD.run_watch(
                _WatchStore([stale_slo, old_no_doc]),
                self.now, repo_dir=repo, cfg_path=cfg,
            )
            self.assertEqual(r_stale_commit["outcome"], "GREEN")
            self.assertIn("nudged_stale_slo:demo-goal", r_stale_commit["summary"])
            self.assertEqual(r_stale_commit.get("nudge_scopes"), ["demo-goal"])

            # 4) Pending recheck already QUEUED -> wait cleanly without duplicate recheck or STUCK card
            queued_recheck = {
                "id": "recheck-demo-goal-pending", "job_key": "demo-goal-slo", "scope": "demo-goal",
                "status": "queued", "run_at": "2026-12-05T13:59:00Z",
            }
            r_pending = MOD.run_watch(
                _WatchStore([stale_slo, newer_green, same_head_no, queued_recheck]),
                self.now, repo_dir=repo, cfg_path=cfg,
            )
            self.assertEqual(r_pending["outcome"], "GREEN")
            self.assertIn("watch_paused_waiting_owner", r_pending["summary"])

            # 5) Once a fresh recheck AFTER both GREEN job (13:33) and commit (13:45) STILL returns RED (13:55),
            #    run_watch escalates normally to STUCK card (no infinite recheck loop!).
            fresh_red_recheck = {
                "id": "recheck-demo-goal-fresh", "job_key": "demo-goal-slo", "scope": "demo-goal",
                "status": "RED", "summary": "still broken after fix", "priority": 1, "updated_at": "2026-12-05T13:55:00Z",
            }
            r_confirmed_red = MOD.run_watch(
                _WatchStore([stale_slo, newer_green, same_head_no, fresh_red_recheck]),
                self.now, repo_dir=repo, cfg_path=cfg,
            )
            self.assertEqual(r_confirmed_red["outcome"], "NEEDS_OWNER")
            self.assertTrue(r_confirmed_red["post_card"])
            self.assertEqual(r_confirmed_red["card"]["card_id"], "stuck-demo-goal")

            # 6) Retired/unknown job_key MUST NOT fall back to specs[0] (prevents wrong-job_key recheck loop)
            retired_slo = {
                "id": "per-retired-slo", "job_key": "retired-slo", "scope": "demo-goal",
                "status": "RED", "summary": "retired check", "priority": 1, "updated_at": "2026-12-05T13:05:00Z",
            }
            r_retired = MOD.run_watch(
                _WatchStore([retired_slo, newer_green, same_head_no]),
                self.now, repo_dir=repo, cfg_path=cfg,
            )
            self.assertEqual(r_retired["outcome"], "NEEDS_OWNER")
            self.assertNotIn("enqueued_stale_slo_recheck", r_retired["summary"])

            # 7) Cross-scope non-starvation: stale prio-1 SLO in demo-goal MUST NOT starve real prio-2 RED in other-goal
            (repo / "goals" / "other-goal").mkdir(parents=True, exist_ok=True)
            (repo / "goals" / "other-goal" / "job.py").write_text("def value():\n    return 2\n", encoding="utf-8")
            other_red = {
                "id": "other-task-1", "job_key": "other-task", "scope": "other-goal",
                "status": "RED", "summary": "real crash", "priority": 2, "updated_at": "2026-12-05T13:50:00Z",
            }
            r_both = MOD.run_watch(
                _WatchStore([stale_slo, newer_green, same_head_no, other_red]),
                self.now, repo_dir=repo, cfg_path=cfg,
            )
            self.assertEqual(r_both["outcome"], "GREEN")
            self.assertIn("enqueued_autofix:autofix-other-goal-", r_both["summary"])
            fup_ids = [f["idempotency_key"] for f in r_both["follow_ups"]]
            self.assertEqual(r_both.get("nudge_scopes"), ["demo-goal"])
            self.assertFalse(any(fid.startswith("recheck-") for fid in fup_ids), fup_ids)
            self.assertTrue(any(fid.startswith("autofix-other-goal-") for fid in fup_ids), fup_ids)

            # 8) Policy Gate: non-safe_auto periodic SLO is NEVER auto-enqueued as stale recheck
            cfg_data["core"]["periodic_jobs"][0]["retry_mode"] = "no_auto_retry"
            cfg_data["core"]["periodic_jobs"][0]["action_class"] = "external"
            cfg.write_text(json.dumps(cfg_data), encoding="utf-8")
            r_unsafe = MOD.run_watch(
                _WatchStore([stale_slo, newer_green, same_head_no]),
                self.now, repo_dir=repo, cfg_path=cfg,
            )
            self.assertEqual(r_unsafe["outcome"], "NEEDS_OWNER")
            self.assertNotIn("enqueued_stale_slo_recheck", r_unsafe["summary"])


if __name__ == "__main__":
    unittest.main()
