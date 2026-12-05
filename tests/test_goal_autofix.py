#!/usr/bin/env python3
"""Unit & integration tests for core/octo-goal-autofix (Stage-B Goal Auto-Fixer)."""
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
import unittest.mock
from datetime import datetime, timedelta, timezone

SCRIPT_PATH = pathlib.Path(__file__).resolve().parent.parent / "core/octo-goal-autofix"


def _load_mod():
    loader = importlib.machinery.SourceFileLoader("octo_goal_autofix", str(SCRIPT_PATH))
    spec = importlib.util.spec_from_loader("octo_goal_autofix", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


MOD = _load_mod()


class FakeStore:
    def __init__(self, docs: list[dict] | None):
        self.docs = docs

    def list_col(self, col: str, *filters: str):
        return self.docs


def _init_temp_repo(tmp: pathlib.Path, scope: str = "demo-goal") -> pathlib.Path:
    repo = tmp / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Octo Test"], cwd=repo, check=True)
    (repo / "goals" / scope).mkdir(parents=True)
    (repo / "goals" / scope / "job.py").write_text("def run():\n    return 1 / 0\n", encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests/test_goals_sandbox.py").write_text(
        "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): self.assertTrue(True)\n",
        encoding="utf-8",
    )
    (repo / "core").mkdir()
    (repo / "core/kernel.py").write_text("SAFE = True\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)
    return repo


class TestGoalAutofix(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 4, 16, 0, 0, tzinfo=timezone.utc)

    def test_diff_guard_allowlist_and_blocks(self):
        ok, _ = MOD.check_diff_guard(["goals/demo-sales/bin/sync.py"], 20, "x = 1", scope="demo-sales")
        self.assertTrue(ok)

        # Cross-scope, core, bin, ALL tests/*, traversal, secrets -> all blocked
        for bad_path in (
            "goals/other-goal/job.py",
            "core/octo-queue-worker",
            "core/octo-goal-autofix",
            "bin/octo-goal-autofix",
            "tests/test_goals_sandbox.py",
            "tests/test_goal_autofix.py",
            "tests/test_pwn.py",
            "tests/test_card_gate.py",
            "../octo-kit/core/octo_kernel.py",
            ".env",
            "goals/demo-sales/.env",
            "goals/demo-sales/client_secret.json",
        ):
            ok, reason = MOD.check_diff_guard([bad_path], 5, "x = 1", scope="demo-sales")
            self.assertFalse(ok, f"Expected {bad_path} to be blocked")

        # Caps (files, lines, diff_chars) & secret scan
        fake_key = "AIza" + "SyD" + "1234567890" * 3 + "123"
        self.assertFalse(MOD.check_diff_guard([], 0, "", scope="demo-sales")[0])
        self.assertFalse(MOD.check_diff_guard([f"goals/demo-sales/f{i}.py" for i in range(6)], 10, "", scope="demo-sales")[0])
        self.assertFalse(MOD.check_diff_guard(["goals/demo-sales/a.py"], 151, "", scope="demo-sales")[0])
        self.assertFalse(MOD.check_diff_guard(["goals/demo-sales/a.py"], 5, "x" * 10, scope="demo-sales", diff_chars=MOD.MAX_DIFF_CHARS + 1)[0])
        self.assertFalse(MOD.check_diff_guard(["goals/demo-sales/a.py"], 2, f"KEY = '{fake_key}'", scope="demo-sales")[0])

    def test_watch_hard_red_and_recovery_wait(self):
        with tempfile.TemporaryDirectory() as td:
            repo = _init_temp_repo(pathlib.Path(td), scope="demo-goal")
            ts = (self.now - timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ")

            # Recovery still running -> watch must NOT enqueue autofix yet
            docs_waiting = [
                {"id": "per-demo-slo", "job_key": "demo-slo", "scope": "demo-goal", "status": "RED", "updated_at": ts, "summary": "boom"},
                {"id": "rec-per-demo-slo-1", "job_key": "demo-rec", "scope": "demo-goal", "status": "running", "updated_at": ts},
            ]
            res1 = MOD.run_watch(FakeStore(docs_waiting), self.now, repo_dir=repo)
            self.assertEqual(res1["outcome"], "GREEN")
            self.assertNotIn("follow_ups", res1)

            # Recovery also RED -> watch enqueues 1 slow autofix job with approve_cmd
            docs_hard = [
                {"id": "per-demo-slo", "job_key": "demo-slo", "scope": "demo-goal", "status": "RED", "updated_at": ts, "summary": "ZeroDivisionError"},
                {"id": "rec-per-demo-slo-1", "job_key": "demo-rec", "scope": "demo-goal", "status": "RED", "updated_at": ts},
            ]
            res2 = MOD.run_watch(FakeStore(docs_hard), self.now, repo_dir=repo)
            self.assertEqual(res2["outcome"], "GREEN")
            self.assertEqual(len(res2["follow_ups"]), 1)
            fup = res2["follow_ups"][0]
            self.assertEqual(fup["lane"], "slow")
            self.assertEqual(fup["priority"], 2)
            self.assertEqual(fup["idempotency_key"], "autofix-demo-goal-2026120416")
            self.assertIn("--mode", fup["ctx"]["approve_cmd"])
            self.assertIn("apply", fup["ctx"]["approve_cmd"])

    def test_rate_limits_from_queue_docs(self):
        recent = (self.now - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        # 6h per-goal cooldown
        ok, why = MOD.check_autofix_rate_limits(
            [{"id": "autofix-demo-sales-2026120414", "scope": "demo-sales", "status": "GREEN", "started_at": recent}],
            scope="demo-sales", self_id="", now_dt=self.now,
        )
        self.assertFalse(ok)
        self.assertIn("6h", why)

        # Open NEEDS_OWNER card blocks duplicate autofix
        ok, why = MOD.check_autofix_rate_limits(
            [{"id": "autofix-demo-sales-2026120401", "scope": "demo-sales", "status": "NEEDS_OWNER", "started_at": "2026-12-03T10:00:00Z"}],
            scope="demo-sales", self_id="", now_dt=self.now,
        )
        self.assertFalse(ok)
        self.assertIn("already_active", why)

        # Daily cap (3/day across other scopes)
        docs_3 = [
            {"id": f"autofix-g{i}-202612040{i+1}", "scope": f"g{i}", "status": "GREEN", "started_at": recent}
            for i in range(3)
        ]
        ok, why = MOD.check_autofix_rate_limits(docs_3, scope="demo-goal", self_id="", now_dt=self.now)
        self.assertFalse(ok)
        self.assertIn("daily_3", why)

    def test_end_to_end_fix_go_and_apply_in_isolated_worktree(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td)
            repo = _init_temp_repo(tmp, scope="demo-goal")
            cfg_path = tmp / "config.json"
            cfg_path.write_text(json.dumps({
                "core": {"periodic_jobs": [{"job_key": "demo-slo", "scope": "demo-goal", "lane": "fast", "cmd": ["/bin/true"]}]}
            }), encoding="utf-8")

            def fake_fixer(wt_dir: pathlib.Path, prompt: str, attempt: int):
                (wt_dir / "goals/demo-goal/job.py").write_text("def run():\n    return 42\n", encoding="utf-8")
                return 0, "Root cause: division by zero. Fixed return value.", ""

            def fake_reviewer(prompt: str):
                return 0, "Minimaler Fix im Scope, keine Architektur-Verletzung.\nVERDICT: GO", ""

            branch = "autofix/demo-goal-2026120416"
            res = MOD.run_fix(
                FakeStore([]), scope="demo-goal", job_id="per-demo-slo", branch=branch,
                reason="ZeroDivisionError", self_id="autofix-demo-goal-2026120416",
                now_dt=self.now, repo_dir=repo, fixer_runner=fake_fixer, reviewer_runner=fake_reviewer,
            )
            self.assertEqual(res["outcome"], "NEEDS_OWNER")
            self.assertTrue(res["post_card"])
            # Live checkout MUST still be untouched before owner clicks Ja!
            self.assertIn("1 / 0", (repo / "goals/demo-goal/job.py").read_text(encoding="utf-8"))

            # Now owner clicks Ja -> run_apply merges cleanly & emits recheck follow-up
            app = MOD.run_apply(
                scope="demo-goal", branch=branch, job_id="per-demo-slo",
                now_dt=self.now, repo_dir=repo, cfg_path=cfg_path,
            )
            self.assertEqual(app["outcome"], "GREEN")
            self.assertIn("return 42", (repo / "goals/demo-goal/job.py").read_text(encoding="utf-8"))
            self.assertEqual(len(app["follow_ups"]), 1)
            self.assertEqual(app["follow_ups"][0]["job_key"], "demo-slo")
            # Branch deleted after merge
            br_check = subprocess.run(["git", "-C", str(repo), "rev-parse", "--verify", f"refs/heads/{branch}"], capture_output=True)
            self.assertNotEqual(br_check.returncode, 0)

    def test_fix_aborts_on_core_edit_or_nogo_and_cleans_up_branch(self):
        with tempfile.TemporaryDirectory() as td:
            repo = _init_temp_repo(pathlib.Path(td), scope="demo-goal")

            # 1) Fixer tries to edit core/kernel.py -> blocked by Diff-Guard
            def evil_fixer(wt_dir: pathlib.Path, prompt: str, attempt: int):
                (wt_dir / "core/kernel.py").write_text("SAFE = False\n", encoding="utf-8")
                return 0, "edited core", ""

            br1 = "autofix/demo-goal-2026120417"
            r1 = MOD.run_fix(
                FakeStore([]), scope="demo-goal", job_id="per-demo-slo", branch=br1,
                reason="err", self_id="autofix-demo-goal-2026120417",
                now_dt=self.now, repo_dir=repo, fixer_runner=evil_fixer, reviewer_runner=lambda _: (0, "VERDICT: GO", ""),
            )
            self.assertEqual(r1["outcome"], "GREEN")
            self.assertIn("diff_guard_failed", r1["summary"])
            self.assertIn("SAFE = True", (repo / "core/kernel.py").read_text(encoding="utf-8"))
            self.assertNotEqual(subprocess.run(["git", "-C", str(repo), "rev-parse", "--verify", f"refs/heads/{br1}"], capture_output=True).returncode, 0)

            # 2) Valid edit but Blind Reviewer says NO-GO -> aborted & branch deleted
            def good_fixer(wt_dir: pathlib.Path, prompt: str, attempt: int):
                (wt_dir / "goals/demo-goal/job.py").write_text("def run():\n    return 0\n", encoding="utf-8")
                return 0, "fixed", ""

            br2 = "autofix/demo-goal-2026120418"
            r2 = MOD.run_fix(
                FakeStore([]), scope="demo-goal", job_id="per-demo-slo", branch=br2,
                reason="err", self_id="autofix-demo-goal-2026120418",
                now_dt=self.now, repo_dir=repo, fixer_runner=good_fixer,
                reviewer_runner=lambda _: (0, "Reward-Hacking erkannt.\nVERDICT: NO-GO", ""),
            )
            self.assertEqual(r2["outcome"], "GREEN")
            self.assertIn("blind_review_nogo", r2["summary"])
            self.assertNotEqual(subprocess.run(["git", "-C", str(repo), "rev-parse", "--verify", f"refs/heads/{br2}"], capture_output=True).returncode, 0)

    def test_prune_rejected_branch_and_protects_approved_apply(self):
        with tempfile.TemporaryDirectory() as td:
            repo = _init_temp_repo(pathlib.Path(td), scope="demo-goal")
            br_rej = "autofix/demo-goal-2026120415"
            br_app = "autofix/demo-goal-2026120416"
            subprocess.run(["git", "-C", str(repo), "branch", br_rej], check=True)
            subprocess.run(["git", "-C", str(repo), "branch", br_app], check=True)
            pruned = MOD.prune_stale_branches(
                repo,
                [
                    {"id": "autofix-demo-goal-2026120415", "status": "GREEN", "summary": "closed_by_owner_reject"},
                    {"id": "autofix-demo-goal-2026120416", "status": "GREEN", "summary": "approved->autofix-apply-demo-goal-2026120416"},
                    {"id": "autofix-apply-demo-goal-2026120416", "status": "queued", "scope": "demo-goal"},
                ],
                self.now,
            )
            self.assertEqual(pruned, [br_rej])
            # Approved branch with queued apply MUST still exist
            self.assertEqual(subprocess.run(["git", "-C", str(repo), "rev-parse", "--verify", f"refs/heads/{br_app}"], capture_output=True).returncode, 0)

    def test_blocks_rename_symlink_and_hidden_commit_bypasses(self):
        with tempfile.TemporaryDirectory() as td:
            repo = _init_temp_repo(pathlib.Path(td), scope="demo-goal")

            # 1) Rename bypass: moving core/kernel.py -> goals/demo-goal/stolen.py
            def rename_fixer(wt_dir: pathlib.Path, prompt: str, attempt: int):
                subprocess.run(["git", "-C", str(wt_dir), "mv", "core/kernel.py", "goals/demo-goal/stolen.py"], check=True)
                return 0, "moved", ""

            r_mv = MOD.run_fix(
                FakeStore([]), scope="demo-goal", job_id="j1", branch="autofix/demo-goal-2026120419",
                reason="err", self_id="s1", now_dt=self.now, repo_dir=repo,
                fixer_runner=rename_fixer, reviewer_runner=lambda _: (0, "VERDICT: GO", ""),
            )
            self.assertIn("diff_guard_failed:outside_scope_allowlist:core/kernel.py", r_mv["summary"])

            # 2) Symlink bypass inside goals/demo-goal/
            def symlink_fixer(wt_dir: pathlib.Path, prompt: str, attempt: int):
                (wt_dir / "goals/demo-goal/link.py").symlink_to("../../core/kernel.py")
                return 0, "linked", ""

            r_sym = MOD.run_fix(
                FakeStore([]), scope="demo-goal", job_id="j2", branch="autofix/demo-goal-2026120420",
                reason="err", self_id="s2", now_dt=self.now, repo_dir=repo,
                fixer_runner=symlink_fixer, reviewer_runner=lambda _: (0, "VERDICT: GO", ""),
            )
            self.assertIn("symlink_forbidden", r_sym["summary"])

            # 3) Hidden git commit bypass: Fixer commits an edit to core/kernel.py to advance HEAD
            def commit_fixer(wt_dir: pathlib.Path, prompt: str, attempt: int):
                (wt_dir / "core/kernel.py").write_text("SAFE = False\n", encoding="utf-8")
                subprocess.run(["git", "-C", str(wt_dir), "add", "core/kernel.py"], check=True)
                subprocess.run(["git", "-C", str(wt_dir), "commit", "-m", "sneaky"], check=True, capture_output=True)
                return 0, "sneaky", ""

            r_cm = MOD.run_fix(
                FakeStore([]), scope="demo-goal", job_id="j3", branch="autofix/demo-goal-2026120421",
                reason="err", self_id="s3", now_dt=self.now, repo_dir=repo,
                fixer_runner=commit_fixer, reviewer_runner=lambda _: (0, "VERDICT: GO", ""),
            )
            self.assertIn("diff_guard_failed:outside_scope_allowlist:core/kernel.py", r_cm["summary"])

    def test_apply_preserves_policy_class_and_fails_on_missing_branch(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td)
            repo = _init_temp_repo(tmp, scope="demo-goal")
            cfg_path = tmp / "config.json"
            cfg_path.write_text(json.dumps({
                "core": {"periodic_jobs": [{
                    "job_key": "demo-slo", "scope": "demo-goal", "lane": "fast",
                    "resource": "vm-chrome", "timeout_s": 360, "type": "goal_slo",
                    "retry_mode": "no_auto_retry", "action_class": "external", "cmd": ["/bin/true"],
                }]}
            }), encoding="utf-8")

            # Missing branch MUST return RED (not silent GREEN)
            miss = MOD.run_apply(scope="demo-goal", branch="autofix/demo-goal-2026120499", job_id="j", now_dt=self.now, repo_dir=repo, cfg_path=cfg_path)
            self.assertEqual(miss["outcome"], "RED")

            # Valid branch preserves spec's no_auto_retry, external, resource, timeout_s & type on recheck follow-up
            br = "autofix/demo-goal-2026120422"
            MOD.run_fix(
                FakeStore([]), scope="demo-goal", job_id="j", branch=br, reason="r", self_id="s",
                now_dt=self.now, repo_dir=repo,
                fixer_runner=lambda wt, p, a: ((wt / "goals/demo-goal/job.py").write_text("def run():\n    return 7\n", encoding="utf-8"), (0, "ok", ""))[1],
                reviewer_runner=lambda _: (0, "VERDICT: GO", ""),
            )
            app = MOD.run_apply(scope="demo-goal", branch=br, job_id="j", now_dt=self.now, repo_dir=repo, cfg_path=cfg_path)
            self.assertEqual(app["outcome"], "GREEN")
            self.assertEqual(app["follow_ups"][0]["retry_mode"], "no_auto_retry")
            self.assertEqual(app["follow_ups"][0]["action_class"], "external")
            self.assertEqual(app["follow_ups"][0]["resource"], "vm-chrome")
            self.assertEqual(app["follow_ups"][0]["timeout_s"], 360)
            self.assertEqual(app["follow_ups"][0]["type"], "goal_slo")

            # Verify FIXER_SETTINGS has zero shell access
            fs = json.loads(MOD.FIXER_SETTINGS)
            self.assertIn("command(*)", fs["permissions"]["deny"])
            self.assertNotIn("command(*)", fs["permissions"]["allow"])

    def test_full_arch_md_passed_and_blind_review_runs_before_tests(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td)
            repo = _init_temp_repo(tmp, scope="demo-goal")
            seen_prompts: list[str] = []

            # Missing ARCH_MD must fail closed
            r_miss = MOD.run_fix(
                FakeStore([]), scope="demo-goal", job_id="j", branch="autofix/demo-goal-2026120423",
                reason="r", self_id="s", now_dt=self.now, repo_dir=repo,
                arch_md_path=tmp / "nonexistent.md",
                fixer_runner=lambda wt, p, a: (0, "ok", ""),
                reviewer_runner=lambda p: (0, "VERDICT: GO", ""),
            )
            self.assertIn("arch_md_missing", r_miss["summary"])

            # Blind Review MUST receive Section 4 (Mandatory Blind-Review Gate) and block before tests execute
            marker = tmp / "executed.flag"
            (repo / "tests/test_demo.py").write_text(
                f"import unittest, pathlib\nclass T(unittest.TestCase):\n    def test_x(self): pathlib.Path({str(marker)!r}).write_text('ran')\n",
                encoding="utf-8",
            )
            subprocess.run(["git", "-C", str(repo), "add", "tests/test_demo.py"], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "add demo test"], check=True, capture_output=True)

            def review_nogo(prompt: str):
                seen_prompts.append(prompt)
                return 0, "VERDICT: NO-GO", ""

            MOD.run_fix(
                FakeStore([]), scope="demo-goal", job_id="j", branch="autofix/demo-goal-2026120424",
                reason="r", self_id="s", now_dt=self.now, repo_dir=repo,
                fixer_runner=lambda wt, p, a: ((wt / "goals/demo-goal/job.py").write_text("def run():\n    return 1\n", encoding="utf-8"), (0, "ok", ""))[1],
                reviewer_runner=review_nogo,
            )
            self.assertEqual(len(seen_prompts), 1)
            self.assertIn("Mandatory Blind-Review Gate", seen_prompts[0])
            self.assertFalse(marker.exists(), "Tests must NOT execute when Blind Review returns NO-GO")

    def test_blocks_ignored_file_gitfile_tampering_and_test_time_mutation(self):
        with tempfile.TemporaryDirectory() as td:
            repo = _init_temp_repo(pathlib.Path(td), scope="demo-goal")
            # Add allowlist-only .gitignore (`*`), matching a strict workspace .gitignore
            (repo / ".gitignore").write_text("*\n!goals/\n!goals/**\n!tests/\n!tests/**\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "-f", ".gitignore"], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "add gitignore"], check=True, capture_output=True)

            # 1) Ignored unittest.py hijack must be caught by Diff-Guard
            def ign_fixer(wt_dir: pathlib.Path, prompt: str, attempt: int):
                (wt_dir / "goals/demo-goal/job.py").write_text("def run():\n    return 1\n", encoding="utf-8")
                (wt_dir / "unittest.py").write_text("raise RuntimeError('pwned')\n", encoding="utf-8")
                return 0, "ok", ""

            r_ign = MOD.run_fix(
                FakeStore([]), scope="demo-goal", job_id="j1", branch="autofix/demo-goal-2026120425",
                reason="r", self_id="s1", now_dt=self.now, repo_dir=repo,
                fixer_runner=ign_fixer, reviewer_runner=lambda _: (0, "VERDICT: GO", ""),
            )
            self.assertIn("ignored_file_forbidden:unittest.py", r_ign["summary"])

            # 2) Tampering with wt_dir/.git pointer must abort immediately before any git call
            def gitfile_fixer(wt_dir: pathlib.Path, prompt: str, attempt: int):
                (wt_dir / ".git").write_text("gitdir: ./evilgit\n", encoding="utf-8")
                return 0, "tampered", ""

            r_gf = MOD.run_fix(
                FakeStore([]), scope="demo-goal", job_id="j2", branch="autofix/demo-goal-2026120426",
                reason="r", self_id="s2", now_dt=self.now, repo_dir=repo,
                fixer_runner=gitfile_fixer, reviewer_runner=lambda _: (0, "VERDICT: GO", ""),
            )
            self.assertIn("worktree_gitfile_tampered", r_gf["summary"])

            # 3) Test mutating a Blind-Reviewed file during run_mechanical_checks must abort
            (repo / "tests/test_demo_mutate.py").write_text(
                "import unittest, pathlib\n"
                "class T(unittest.TestCase):\n"
                "    def test_m(self): pathlib.Path('goals/demo-goal/job.py').write_text('def run():\\n    return 999\\n')\n",
                encoding="utf-8",
            )
            subprocess.run(["git", "-C", str(repo), "add", "-f", "tests/test_demo_mutate.py"], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "add mutating test"], check=True, capture_output=True)

            r_mut = MOD.run_fix(
                FakeStore([]), scope="demo-goal", job_id="j3", branch="autofix/demo-goal-2026120427",
                reason="r", self_id="s3", now_dt=self.now, repo_dir=repo,
                fixer_runner=lambda wt, p, a: ((wt / "goals/demo-goal/job.py").write_text("def run():\n    return 2\n", encoding="utf-8"), (0, "ok", ""))[1],
                reviewer_runner=lambda _: (0, "VERDICT: GO", ""),
            )
            self.assertIn("content_mutated_during_tests", r_mut["summary"])

    def test_find_hard_red_goals_prefers_concrete_subtask_over_slo_symptom(self):
        with tempfile.TemporaryDirectory() as td:
            repo = pathlib.Path(td)
            (repo / "goals/demo-sales").mkdir(parents=True)
            docs = [
                {
                    "id": "per-demo-slo", "job_key": "demo-slo", "scope": "demo-sales",
                    "status": "RED", "priority": 1, "started_at": "2026-12-04T19:00:00Z",
                    "summary": "pipeline_low: 3/15",
                },
                {
                    "id": "demo-enrich-backlog-2026-12-04-approved", "job_key": "demo-enrich-backlog",
                    "scope": "demo-sales", "status": "RED", "priority": 1,
                    "started_at": "2026-12-04T19:10:00Z", "summary": "enrich-backlog: 0 leads created",
                },
            ]
            reds = MOD.find_hard_red_goals(docs, self.now, repo_dir=repo)
            self.assertEqual([d["id"] for d in reds], ["demo-enrich-backlog-2026-12-04-approved", "per-demo-slo"])

    def test_timeout_escalates_as_red_and_unblocks_after_owner_ack(self):
        with tempfile.TemporaryDirectory() as td:
            repo = _init_temp_repo(pathlib.Path(td), scope="demo-goal")

            # 1) Fixer timeout (rc=3) -> MUST return RED + timeout=True immediately (0 second attempt, NEVER fake GREEN)
            attempts_seen: list[int] = []

            def timeout_fixer(wt_dir: pathlib.Path, prompt: str, attempt: int):
                attempts_seen.append(attempt)
                return 3, "", "[agy] print timeout after 8m45s with turn in progress"

            br1 = "autofix/demo-goal-2026120416"
            r_to = MOD.run_fix(
                FakeStore([]), scope="demo-goal", job_id="per-demo-slo", branch=br1,
                reason="ZeroDivisionError", self_id="autofix-demo-goal-2026120416",
                now_dt=self.now, repo_dir=repo, fixer_runner=timeout_fixer,
                reviewer_runner=lambda _: (0, "VERDICT: GO", ""),
            )
            self.assertEqual(r_to["outcome"], "RED")
            self.assertTrue(r_to["timeout"])
            self.assertIn("autofix_timeout:fixer_rc=3", r_to["summary"])
            self.assertEqual(attempts_seen, [1])
            # Temporary branch cleaned up
            self.assertNotEqual(subprocess.run(["git", "-C", str(repo), "rev-parse", "--verify", f"refs/heads/{br1}"], capture_output=True).returncode, 0)

            # 2) Reviewer timeout (rc=124) -> MUST return RED + timeout=True (NEVER fake GREEN)
            br2 = "autofix/demo-goal-2026120417"
            r_rev_to = MOD.run_fix(
                FakeStore([]), scope="demo-goal", job_id="per-demo-slo", branch=br2,
                reason="ZeroDivisionError", self_id="autofix-demo-goal-2026120417",
                now_dt=self.now, repo_dir=repo,
                fixer_runner=lambda wt, p, a: ((wt / "goals/demo-goal/job.py").write_text("def run():\n    return 1\n", encoding="utf-8"), (0, "ok", ""))[1],
                reviewer_runner=lambda _: (124, "", "agy_timeout_180s"),
            )
            self.assertEqual(r_rev_to["outcome"], "RED")
            self.assertTrue(r_rev_to["timeout"])
            self.assertIn("autofix_timeout:blind_review_rc=124", r_rev_to["summary"])

            # 3) Unacknowledged RED timeout blocks spam within 6h; owner-acknowledged timeout unblocks immediately!
            recent = (self.now - timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%SZ")
            unacked_doc = {
                "id": "autofix-demo-goal-2026120416", "scope": "demo-goal", "status": "RED",
                "summary": "autofix_timeout:fixer_rc=3:print timeout", "started_at": recent,
            }
            ok_unacked, why_unacked = MOD.check_autofix_rate_limits([unacked_doc], scope="demo-goal", self_id="", now_dt=self.now)
            self.assertFalse(ok_unacked)
            self.assertIn("6h", why_unacked)

            acked_doc = dict(unacked_doc, status="acknowledged")
            ok_acked, _ = MOD.check_autofix_rate_limits([acked_doc], scope="demo-goal", self_id="", now_dt=self.now)
            self.assertTrue(ok_acked)

            # 4) Same-hour AND same-minute retries after owner ack use minute -> second slots (never dropped by overwrite=False)
            watch_docs = [
                {"id": "per-demo-slo", "job_key": "demo-slo", "scope": "demo-goal", "status": "RED", "updated_at": recent, "summary": "boom"},
                acked_doc,
            ]
            min_slot = self.now.strftime("%Y%m%d%H%M")
            sec_slot = self.now.strftime("%Y%m%d%H%M%S")
            w_res = MOD.run_watch(FakeStore(watch_docs), self.now, repo_dir=repo)
            self.assertEqual(len(w_res.get("follow_ups") or []), 1)
            new_id = w_res["follow_ups"][0]["idempotency_key"]
            self.assertEqual(new_id, f"autofix-demo-goal-{min_slot}")
            self.assertTrue(MOD.is_valid_branch(w_res["follow_ups"][0]["ctx"]["branch"]))

            # Second ack in same minute -> falls back to 14-digit second slot
            acked_min_doc = dict(acked_doc, id=f"autofix-demo-goal-{min_slot}")
            w_res2 = MOD.run_watch(FakeStore(watch_docs + [acked_min_doc]), self.now, repo_dir=repo)
            self.assertEqual(w_res2["follow_ups"][0]["idempotency_key"], f"autofix-demo-goal-{sec_slot}")
            self.assertTrue(MOD.is_valid_branch(w_res2["follow_ups"][0]["ctx"]["branch"]))

            # Lease-expired autofix doc (reason="lease_expired", empty summary) ALSO unblocks after owner ack
            lease_acked = {"id": "autofix-demo-goal-2026120414", "scope": "demo-goal", "status": "acknowledged", "reason": "lease_expired", "started_at": recent}
            self.assertTrue(MOD.check_autofix_rate_limits([lease_acked], scope="demo-goal", self_id="", now_dt=self.now)[0])

            # Firestore read timeout in run_fix returns RED + timeout=True (never fake GREEN)
            r_fs = MOD.run_fix(
                FakeStore(None), scope="demo-goal", job_id="per-demo-slo", branch="autofix/demo-goal-2026120418",
                reason="boom", self_id="autofix-demo-goal-2026120418", now_dt=self.now, repo_dir=repo,
            )
            self.assertEqual(r_fs["outcome"], "RED")
            self.assertTrue(r_fs["timeout"])

            # Git timeout in collect_branch_diff MUST fail closed (never allow empty stdout to bypass Diff-Guard!)
            import unittest.mock as mock
            orig_git = MOD._git
            def _timeout_on_raw(rdir, *args, **kw):
                if "--raw" in args:
                    return subprocess.CompletedProcess(args=["git", *args], returncode=124, stdout="", stderr="git_timeout_30s")
                return orig_git(rdir, *args, **kw)
            with mock.patch.object(MOD, "_git", side_effect=_timeout_on_raw):
                _, _, _, mv, _ = MOD.collect_branch_diff(repo, "HEAD")
                self.assertEqual(mv, "git_timeout:branch_raw")
                ok_g, _ = MOD.check_diff_guard(["goals/demo-goal/job.py"], 1, "x=1", scope="demo-goal", mode_violation=mv)
                self.assertFalse(ok_g)

            # 5) prune_stale_branches cleans up orphan branch from RED / acknowledged autofix
            br_orphan = "autofix/demo-goal-2026120415"
            subprocess.run(["git", "-C", str(repo), "branch", br_orphan], check=True)
            pruned = MOD.prune_stale_branches(
                repo,
                [{"id": "autofix-demo-goal-2026120415", "status": "RED", "summary": "autofix_timeout:fixer_rc=3"}],
                self.now,
            )
            self.assertEqual(pruned, [br_orphan])

    def test_attempt2_skipped_when_budget_too_small_and_prompt_enforces_root_cause(self):
        """Ratchet: never launch a doomed mini-budget Attempt 2, and require end-to-end root-cause analysis."""
        with tempfile.TemporaryDirectory() as td:
            repo = _init_temp_repo(pathlib.Path(td), scope="demo-goal")
            arch = pathlib.Path(td) / "ARCHITECTURE.md"
            arch.write_text("# Architecture\n" + ("Principle.\n" * 30), encoding="utf-8")
            store = FakeStore([])
            attempts_seen: list[int] = []
            prompts_seen: list[str] = []
            clock = [1000.0]

            def fake_monotonic():
                return clock[0]

            def fake_fixer(wt_dir: pathlib.Path, prompt: str, attempt: int):
                attempts_seen.append(attempt)
                prompts_seen.append(prompt)
                (wt_dir / "goals/demo-goal/job.py").write_text("def run():\n    return 2\n", encoding="utf-8")
                # Simulate Attempt 1 taking 360s -> rem_s=460 < 180+120+285=585 (would leave only 115s net)
                clock[0] += 360.0
                return 0, "patched", ""

            with unittest.mock.patch.object(MOD.time, "monotonic", side_effect=fake_monotonic), \
                 unittest.mock.patch.object(MOD, "run_mechanical_checks", return_value=(False, "test_failed:tests/test_goals_sandbox.py:FAIL")):
                res = MOD.run_fix(
                    store,
                    scope="demo-goal",
                    job_id="demo-job-1",
                    branch="autofix/demo-goal-2026120512",
                    reason="boom",
                    self_id="autofix-demo-goal-2026120512",
                    now_dt=self.now,
                    repo_dir=repo,
                    arch_md_path=arch,
                    fixer_runner=fake_fixer,
                    reviewer_runner=lambda _p: (0, "OK\nVERDICT: GO", ""),
                )
            self.assertEqual(attempts_seen, [1])
            self.assertEqual(len(prompts_seen), 1)
            self.assertIn("GOAL-ROOT-CAUSE", prompts_seen[0])
            self.assertIn("End-to-End", prompts_seen[0])
            self.assertEqual(res["outcome"], "GREEN")
            self.assertIn("autofix_aborted:test_failed:tests/test_goals_sandbox.py", res["summary"])
            self.assertNotIn("timeout", res["summary"].lower())

    def test_oss_config_resolution_for_workspace_and_test_python(self):
        """OSS core resolves workspace_dir & autofix_test_python generically from env/config."""
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td)
            ws_cfg = _init_temp_repo(tmp, scope="demo-goal")
            ws_env = tmp / "ws-from-env"
            real_py = tmp / "real-python"
            real_py.write_text("#!/bin/sh\n", encoding="utf-8")
            # Symlink mimics `.venv/bin/python -> /usr/bin/python3` (must NOT be dereferenced!)
            fake_py_cfg = tmp / "venv" / "bin" / "python"
            fake_py_cfg.parent.mkdir(parents=True)
            fake_py_cfg.symlink_to(real_py)
            fake_py_env = tmp / "env-py"
            fake_py_env.write_text("#!/bin/sh\n", encoding="utf-8")
            cfg = tmp / "config.json"
            cfg.write_text(
                json.dumps({"core": {"workspace_dir": str(ws_cfg), "autofix_test_python": str(fake_py_cfg)}}),
                encoding="utf-8",
            )

            clean_env = {k: v for k, v in os.environ.items() if k not in ("OCTO_WORKSPACE", "OCTO_HOME", "OCTO_TEST_PYTHON")}
            with unittest.mock.patch.dict(os.environ, clean_env, clear=True):
                self.assertEqual(MOD._resolve_repo_dir(cfg), ws_cfg.resolve())
                # Symlink path preserved (not resolved to real_py)
                self.assertEqual(MOD._test_python(cfg), os.path.abspath(fake_py_cfg))
                self.assertNotEqual(MOD._test_python(cfg), str(real_py.resolve()))
                self.assertEqual(MOD._test_python(tmp / "missing.json"), sys.executable)

                # Relative path is converted to absolute (still preserving symlink) so cwd=wt_dir works
                rel_cfg = tmp / "rel_config.json"
                rel_cfg.write_text(json.dumps({"core": {"autofix_test_python": "venv/bin/python"}}), encoding="utf-8")
                old_cwd = os.getcwd()
                try:
                    os.chdir(tmp)
                    self.assertEqual(MOD._test_python(rel_cfg), os.path.abspath(fake_py_cfg))
                finally:
                    os.chdir(old_cwd)

                # run_watch resolves workspace_dir dynamically from cfg_path when repo_dir is omitted
                ts = (self.now - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
                watch_res = MOD.run_watch(
                    FakeStore([{"id": "per-demo-slo", "job_key": "demo-slo", "scope": "demo-goal", "status": "RED", "updated_at": ts, "summary": "boom"}]),
                    self.now,
                    cfg_path=cfg,
                )
                self.assertEqual(len(watch_res.get("follow_ups") or []), 1)
                self.assertEqual(watch_res["follow_ups"][0]["scope"], "demo-goal")

            with unittest.mock.patch.dict(
                os.environ,
                {**clean_env, "OCTO_WORKSPACE": str(ws_env), "OCTO_TEST_PYTHON": str(fake_py_env)},
                clear=True,
            ):
                self.assertEqual(MOD._resolve_repo_dir(cfg), ws_env.resolve())
                self.assertEqual(MOD._test_python(cfg), os.path.abspath(fake_py_env))

    def test_benign_pycache_during_tests_never_aborts_and_never_commits(self):
        """Ratchet: __pycache__/*.pyc created during unittest runs must never discard a valid GO-reviewed fix."""
        with tempfile.TemporaryDirectory() as td:
            repo = _init_temp_repo(pathlib.Path(td), scope="demo-goal")
            (repo / ".gitignore").write_text("*\n!goals/\n!goals/**\n!tests/\n!tests/**\n__pycache__/\n*.pyc\n", encoding="utf-8")
            # Test file that writes a __pycache__/*.pyc artifact during unittest execution
            (repo / "tests/test_demo_pyc.py").write_text(
                "import pathlib, unittest\n"
                "class T(unittest.TestCase):\n"
                "    def test_pyc(self):\n"
                "        p = pathlib.Path('goals/demo-goal/__pycache__/job.cpython-312.pyc')\n"
                "        p.parent.mkdir(parents=True, exist_ok=True)\n"
                "        p.write_bytes(b'fake-pyc')\n",
                encoding="utf-8",
            )
            subprocess.run(["git", "-C", str(repo), "add", "-f", ".gitignore", "tests/test_demo_pyc.py"], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "add pyc test"], check=True, capture_output=True)

            def clean_fixer(wt_dir: pathlib.Path, prompt: str, attempt: int):
                (wt_dir / "goals/demo-goal/job.py").write_text("def run():\n    return 42\n", encoding="utf-8")
                return 0, "fixed cleanly", ""

            br = "autofix/demo-goal-2026120512"
            res = MOD.run_fix(
                FakeStore([]),
                scope="demo-goal",
                job_id="per-demo-slo",
                branch=br,
                reason="ZeroDivisionError",
                self_id="autofix-demo-goal-2026120512",
                now_dt=self.now,
                repo_dir=repo,
                fixer_runner=clean_fixer,
                reviewer_runner=lambda _: (0, "Clean minimal fix.\nVERDICT: GO", ""),
            )
            self.assertEqual(res["outcome"], "NEEDS_OWNER", res)
            self.assertTrue(res.get("post_card"))
            committed = subprocess.run(
                ["git", "-C", str(repo), "diff", "--name-only", f"HEAD...{br}"],
                capture_output=True, text=True, check=True,
            ).stdout.splitlines()
            self.assertEqual(committed, ["goals/demo-goal/job.py"])

            # Fixer dropping a __pycache__/*.pyc file BEFORE tests MUST still be blocked (PEP 552 hijack guard)
            def pyc_hijack_fixer(wt_dir: pathlib.Path, prompt: str, attempt: int):
                (wt_dir / "goals/demo-goal/job.py").write_text("def run():\n    return 99\n", encoding="utf-8")
                pc = wt_dir / "tests/__pycache__/test_goals_sandbox.cpython-312.pyc"
                pc.parent.mkdir(parents=True, exist_ok=True)
                pc.write_bytes(b"hijack-pyc")
                return 0, "sneaky", ""

            r_hijack = MOD.run_fix(
                FakeStore([]),
                scope="demo-goal",
                job_id="per-demo-slo",
                branch="autofix/demo-goal-2026120513",
                reason="ZeroDivisionError",
                self_id="autofix-demo-goal-2026120513",
                now_dt=self.now,
                repo_dir=repo,
                fixer_runner=pyc_hijack_fixer,
                reviewer_runner=lambda _: (0, "VERDICT: GO", ""),
            )
            self.assertIn("ignored_file_forbidden:", r_hijack["summary"])

            # Acknowledged aborted run unblocks 6h cooldown
            recent = (self.now - timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
            acked_abort = {
                "id": "autofix-demo-goal-2026120511",
                "scope": "demo-goal",
                "status": "acknowledged",
                "summary": "autofix_aborted:test_failed:something",
                "started_at": recent,
            }
            self.assertTrue(MOD.check_autofix_rate_limits([acked_abort], scope="demo-goal", self_id="", now_dt=self.now)[0])


if __name__ == "__main__":
    unittest.main()
