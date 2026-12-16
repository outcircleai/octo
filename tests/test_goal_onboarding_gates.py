#!/usr/bin/env python3
"""Unit tests for Anti-Green-Theater goal onboarding gates in core/octo-setup."""
import argparse
import importlib.machinery
import importlib.util
import io
import json
import pathlib
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

REPO = pathlib.Path(__file__).resolve().parents[1]


def _load_octo_setup():
    loader = importlib.machinery.SourceFileLoader("octo_setup_gates_mod", str(REPO / "core/octo-setup"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class TestGoalOnboardingGates(unittest.TestCase):
    def setUp(self):
        self.mod = _load_octo_setup()
        self.td = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.td.name)
        self.cfg_dir = self.root / "cfg"
        self.cfg_dir.mkdir(parents=True)
        self.ws_dir = self.root / "ws"
        self.ws_dir.mkdir(parents=True)
        self.bin_dir = self.root / "bin"
        self.bin_dir.mkdir(parents=True)
        self.cfg_path = self.cfg_dir / "config.json"
        self.cfg_path.write_text(
            json.dumps({"core": {"workspace_dir": str(self.ws_dir)}}, indent=2),
            encoding="utf-8",
        )

    def tearDown(self):
        self.td.cleanup()

    def _add_args(self, **overrides):
        base = dict(
            name="Weekly Blog Proof",
            arm="Growth",
            green=">=1 new post published per 7 days",
            proof="https://example.com/sitemap.xml",
            auto="Check sitemap freshness",
            click="Publish new post",
            max_stage=2,
            non_interactive=True,
            dry_run=True,
        )
        base.update(overrides)
        return argparse.Namespace(**base)

    def _act_args(self, slug="weekly-blog-proof", force=False, dry_run=False):
        return argparse.Namespace(slug=slug, force=force, dry_run=dry_run)

    def _run_add(self, args):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(self.mod, "CFG_DIR", self.cfg_dir), \
             mock.patch.object(self.mod, "BIN_DIR", self.bin_dir), \
             mock.patch.dict("os.environ", {"OCTO_CONFIG": str(self.cfg_path)}, clear=False), \
             redirect_stdout(out), redirect_stderr(err):
            rc = self.mod.cmd_add_goal(args)
        return rc, out.getvalue(), err.getvalue()

    def _run_activate(self, args, *, check_rc=0, check_stdout=None, review_result=(True, "ok")):
        if check_stdout is None:
            check_stdout = json.dumps({
                "state": "DONE",
                "blocking": False,
                "reason_code": "proof_verified",
                "summary": "Live proof verified",
            })
        real_run = self.mod.subprocess.run

        def fake_run(cmd, *a, **kw):
            if isinstance(cmd, list) and cmd:
                if str(cmd[0]).endswith("octo-goal-check"):
                    return argparse.Namespace(returncode=check_rc, stdout=check_stdout, stderr="")
                if str(cmd[0]).endswith("octo-store"):
                    return argparse.Namespace(returncode=0, stdout="{}", stderr="")
            return real_run(cmd, *a, **kw)

        out, err = io.StringIO(), io.StringIO()
        ctx_review = (
            mock.patch.object(self.mod, "_run_goal_intelligence_review", return_value=review_result)
            if review_result is not None
            else mock.MagicMock(__enter__=lambda s: None, __exit__=lambda s, *a: False)
        )
        with mock.patch.object(self.mod, "CFG_DIR", self.cfg_dir), \
             mock.patch.object(self.mod, "BIN_DIR", self.bin_dir), \
             mock.patch.object(self.mod.subprocess, "run", side_effect=fake_run), \
             ctx_review, \
             mock.patch.dict("os.environ", {"OCTO_CONFIG": str(self.cfg_path)}, clear=False), \
             redirect_stdout(out), redirect_stderr(err):
            rc = self.mod.cmd_activate_goal(args)
        return rc, out.getvalue(), err.getvalue()

    def test_add_goal_requires_green_and_proof(self):
        rc_no_green, _, err_g = self._run_add(self._add_args(green=""))
        self.assertEqual(rc_no_green, 1)
        self.assertIn("--green", err_g)

        rc_no_proof, _, err_p = self._run_add(self._add_args(proof=""))
        self.assertEqual(rc_no_proof, 1)
        self.assertIn("--proof", err_p)

        rc_todo_proof, _, err_t = self._run_add(self._add_args(proof="TODO"))
        self.assertEqual(rc_todo_proof, 1)
        self.assertIn("--proof", err_t)

    def test_add_goal_scaffolds_proof_source_and_negative_test(self):
        rc, out, err = self._run_add(self._add_args())
        self.assertEqual(rc, 0, err)
        goal_dir = self.ws_dir / "goals" / "weekly-blog-proof"
        job = (goal_dir / "job.py").read_text(encoding="utf-8")
        tst = (goal_dir / "test_job.py").read_text(encoding="utf-8")
        self.assertIn('PROOF_SOURCE = "https://example.com/sitemap.xml"', job)
        self.assertIn("NOT IMPLEMENTED YET", job)
        self.assertIn("NOT IMPLEMENTED YET", tst)
        self.assertIn("test_missing_or_stale_proof_returns_red", tst)
        self.assertIn("Negative test scaffolded", out)

    def test_activate_refuses_missing_or_placeholder_proof_source(self):
        self._run_add(self._add_args())
        goal_dir = self.ws_dir / "goals" / "weekly-blog-proof"
        (goal_dir / "job.py").write_text(
            'import json\nprint(json.dumps({"outcome":"GREEN","summary":"ok"}))\n',
            encoding="utf-8",
        )
        rc, _, err = self._run_activate(self._act_args())
        self.assertEqual(rc, 1)
        self.assertIn("PROOF_SOURCE", err)

        (goal_dir / "job.py").write_text(
            'PROOF_SOURCE = "TODO"\nimport json\nprint(json.dumps({"outcome":"GREEN","summary":"ok"}))\n',
            encoding="utf-8",
        )
        rc2, _, err2 = self._run_activate(self._act_args())
        self.assertEqual(rc2, 1)
        self.assertIn("PROOF_SOURCE", err2)

    def test_activate_refuses_missing_todo_dummy_or_failing_negative_test(self):
        self._run_add(self._add_args())
        goal_dir = self.ws_dir / "goals" / "weekly-blog-proof"
        (goal_dir / "job.py").write_text(
            'import json\nPROOF_SOURCE = "https://example.com/sitemap.xml"\n'
            'def evaluate(n=1): return {"outcome": "GREEN" if n > 0 else "RED", "summary": "ok"}\n'
            'if __name__ == "__main__": print(json.dumps(evaluate()))\n',
            encoding="utf-8",
        )

        # 1) Still TODO scaffold
        rc_todo, _, err_todo = self._run_activate(self._act_args())
        self.assertEqual(rc_todo, 1)
        self.assertIn("TODO scaffold", err_todo)

        # 2) Missing test_job.py
        (goal_dir / "test_job.py").unlink()
        rc_miss, _, err_miss = self._run_activate(self._act_args())
        self.assertEqual(rc_miss, 1)
        self.assertIn("is missing", err_miss)

        # 3) Dummy test without STUCK/RED/rc=1 assertion
        (goal_dir / "test_job.py").write_text(
            'import unittest\nclass T(unittest.TestCase):\n'
            '    def test_dummy(self): self.assertTrue(True)\n',
            encoding="utf-8",
        )
        rc_dummy, _, err_dummy = self._run_activate(self._act_args())
        self.assertEqual(rc_dummy, 1)
        self.assertIn("STUCK/RED", err_dummy)

        # 4) Failing negative test
        (goal_dir / "test_job.py").write_text(
            'import unittest\nclass T(unittest.TestCase):\n'
            '    def test_stale(self): self.assertEqual("GREEN", "RED")\n',
            encoding="utf-8",
        )
        rc_fail, _, err_fail = self._run_activate(self._act_args())
        self.assertEqual(rc_fail, 1)
        self.assertIn("failed", err_fail)

    def test_activate_succeeds_with_real_proof_and_passing_negative_test(self):
        self._run_add(self._add_args())
        goal_dir = self.ws_dir / "goals" / "weekly-blog-proof"
        (goal_dir / "job.py").write_text(
            'import json\nPROOF_SOURCE = "https://example.com/sitemap.xml"\n'
            'def evaluate(fresh_items: int = 1) -> dict:\n'
            '    return {"outcome": "GREEN" if fresh_items >= 1 else "RED", "kpi_current": fresh_items, "kpi_target": 4, "kpi_unit": "published_posts", "summary": f"{fresh_items} fresh item"}\n'
            'if __name__ == "__main__":\n'
            '    print(json.dumps(evaluate(1)))\n',
            encoding="utf-8",
        )
        (goal_dir / "test_job.py").write_text(
            'import unittest\nimport job\n'
            'class TestWeeklyBlogProof(unittest.TestCase):\n'
            '    def test_missing_or_stale_proof_returns_red(self):\n'
            '        self.assertEqual(job.evaluate(0)["outcome"], "RED")\n',
            encoding="utf-8",
        )
        rc, out, err = self._run_activate(self._act_args())
        self.assertEqual(rc, 0, err)
        self.assertIn("Verifier pre-check", out)
        self.assertIn("Goal Intelligence Gate", out)

    def test_activate_refuses_missing_kpi_contract(self):
        self._run_add(self._add_args())
        goal_dir = self.ws_dir / "goals" / "weekly-blog-proof"
        (goal_dir / "job.py").write_text(
            'import json\nPROOF_SOURCE = "https://example.com/sitemap.xml"\n'
            'def evaluate(fresh_items: int = 1) -> dict:\n'
            '    return {"outcome": "GREEN" if fresh_items >= 1 else "RED", "summary": f"{fresh_items} fresh item"}\n'
            'if __name__ == "__main__":\n'
            '    print(json.dumps(evaluate(1)))\n',
            encoding="utf-8",
        )
        (goal_dir / "test_job.py").write_text(
            'import unittest\nimport job\n'
            'class TestWeeklyBlogProof(unittest.TestCase):\n'
            '    def test_missing_or_stale_proof_returns_red(self):\n'
            '        self.assertEqual(job.evaluate(0)["outcome"], "RED")\n',
            encoding="utf-8",
        )
        rc, _, err = self._run_activate(self._act_args())
        self.assertEqual(rc, 1)
        self.assertIn("KPI contract", err)

    def test_activate_refuses_dumb_goal_on_intelligence_nogo(self):
        self._run_add(self._add_args())
        goal_dir = self.ws_dir / "goals" / "weekly-blog-proof"
        (goal_dir / "job.py").write_text(
            'import json\nPROOF_SOURCE = "https://example.com/sitemap.xml"\n'
            'def evaluate(fresh_items: int = 1) -> dict:\n'
            '    return {"outcome": "GREEN" if fresh_items >= 1 else "RED", "kpi_current": fresh_items, "kpi_target": 4, "kpi_unit": "posts", "summary": "ok"}\n'
            'if __name__ == "__main__":\n'
            '    print(json.dumps(evaluate(1)))\n',
            encoding="utf-8",
        )
        (goal_dir / "test_job.py").write_text(
            'import unittest\nimport job\n'
            'class TestWeeklyBlogProof(unittest.TestCase):\n'
            '    def test_missing_or_stale_proof_returns_red(self):\n'
            '        self.assertEqual(job.evaluate(0)["outcome"], "RED")\n',
            encoding="utf-8",
        )
        rc, _, err = self._run_activate(
            self._act_args(),
            review_result=(False, "Reasons: activity-only check while KPI stays 0"),
        )
        self.assertEqual(rc, 1)
        self.assertIn("Goal Intelligence Gate NO-GO", err)
        self.assertIn("activity-only", err)

    def test_intelligence_review_fail_closed_and_prompt_isolation(self):
        self._run_add(self._add_args())
        goal_dir = self.ws_dir / "goals" / "weekly-blog-proof"
        job_f = goal_dir / "job.py"
        tst_f = goal_dir / "test_job.py"
        # 1) Missing CLI -> fail closed
        with mock.patch.object(self.mod.shutil, "which", return_value=None), \
             mock.patch.object(self.mod, "HOME", self.root / "nohome"):
            ok, msg = self.mod._run_goal_intelligence_review("weekly-blog-proof", goal_dir, job_f, tst_f, {}, {})
        self.assertFalse(ok)
        self.assertIn("fail-closed", msg)

        # 2) Valid GO & sandboxed CLI flags verified
        fake_agy = self.bin_dir / "agy"
        fake_agy.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        fake_agy.chmod(0o755)
        captured_cmd = []

        def fake_sub(cmd, *a, **kw):
            captured_cmd.append(cmd)
            return argparse.Namespace(returncode=0, stdout='```json\n{"verdict":"GO","reasons":["real outcome KPI"]}\n```', stderr="")

        with mock.patch.object(self.mod.shutil, "which", return_value=str(fake_agy)), \
             mock.patch.object(self.mod.subprocess, "run", side_effect=fake_sub):
            ok, msg = self.mod._run_goal_intelligence_review("weekly-blog-proof", goal_dir, job_f, tst_f, {"name": "Test"}, {"outcome": "GREEN"})
        self.assertTrue(ok, msg)
        self.assertEqual(len(captured_cmd), 1)
        self.assertIn("--sandbox", captured_cmd[0])
        self.assertIn("--disable-slash-commands", captured_cmd[0])
        self.assertIn("<untrusted_goal_code>", captured_cmd[0][2])
        self.assertIn('"deny": ["*"]', " ".join(captured_cmd[0]))

        # 3) Non-JSON output -> fail closed
        with mock.patch.object(self.mod.shutil, "which", return_value=str(fake_agy)), \
             mock.patch.object(self.mod.subprocess, "run", return_value=argparse.Namespace(returncode=0, stdout="looks fine!", stderr="")):
            ok, msg = self.mod._run_goal_intelligence_review("weekly-blog-proof", goal_dir, job_f, tst_f, {}, {})
        self.assertFalse(ok)
        self.assertIn("non-JSON", msg)

    def test_activate_dry_run_skips_firestore_write(self):
        self._run_add(self._add_args())
        goal_dir = self.ws_dir / "goals" / "weekly-blog-proof"
        (goal_dir / "job.py").write_text(
            'import json\nPROOF_SOURCE = "https://example.com/sitemap.xml"\n'
            'def evaluate(fresh_items: int = 1) -> dict:\n'
            '    return {"outcome": "GREEN" if fresh_items >= 1 else "RED", "kpi_current": fresh_items, "kpi_target": 4, "kpi_unit": "posts", "summary": "ok"}\n'
            'if __name__ == "__main__":\n'
            '    print(json.dumps(evaluate(1)))\n',
            encoding="utf-8",
        )
        (goal_dir / "test_job.py").write_text(
            'import unittest\nimport job\n'
            'class TestWeeklyBlogProof(unittest.TestCase):\n'
            '    def test_missing_or_stale_proof_returns_red(self):\n'
            '        self.assertEqual(job.evaluate(0)["outcome"], "RED")\n',
            encoding="utf-8",
        )
        tafel_writes = []
        real_run = self.mod.subprocess.run

        def fake_run(cmd, *a, **kw):
            if isinstance(cmd, list) and cmd and str(cmd[0]).endswith("octo-store"):
                if len(cmd) > 1 and cmd[1] in ("set", "update"):
                    tafel_writes.append(cmd)
                return argparse.Namespace(returncode=0, stdout="{}", stderr="")
            return real_run(cmd, *a, **kw)

        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(self.mod, "CFG_DIR", self.cfg_dir), \
             mock.patch.object(self.mod, "BIN_DIR", self.bin_dir), \
             mock.patch.object(self.mod.subprocess, "run", side_effect=fake_run), \
             mock.patch.object(self.mod, "_run_goal_intelligence_review", return_value=(True, "solid")), \
             mock.patch.dict("os.environ", {"OCTO_CONFIG": str(self.cfg_path)}, clear=False), \
             redirect_stdout(out), redirect_stderr(err):
            rc = self.mod.cmd_activate_goal(self._act_args(dry_run=True))
        self.assertEqual(rc, 0, err.getvalue())
        self.assertEqual(tafel_writes, [])
        self.assertIn("dry-run", out.getvalue())

    def test_activate_force_still_overrides(self):
        self._run_add(self._add_args())
        goal_dir = self.ws_dir / "goals" / "weekly-blog-proof"
        (goal_dir / "test_job.py").unlink()
        rc, _, err = self._run_activate(self._act_args(force=True))
        self.assertEqual(rc, 0, err)

    def test_add_and_activate_goal_write_v3_goals_collection(self):
        tafel_calls = []
        fake_tafel = self.bin_dir / "octo-store"
        fake_tafel.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        fake_tafel.chmod(0o755)
        real_run = self.mod.subprocess.run

        def fake_run(cmd, *a, **kw):
            if isinstance(cmd, list) and cmd and str(cmd[0]) == str(fake_tafel):
                tafel_calls.append(cmd[1:])
                return argparse.Namespace(returncode=0, stdout="{}", stderr="")
            return real_run(cmd, *a, **kw)

        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(self.mod, "CFG_DIR", self.cfg_dir), \
             mock.patch.object(self.mod, "BIN_DIR", self.bin_dir), \
             mock.patch.object(self.mod, "TAFEL", str(fake_tafel)), \
             mock.patch.object(self.mod.subprocess, "run", side_effect=fake_run), \
             mock.patch.dict("os.environ", {"OCTO_CONFIG": str(self.cfg_path)}, clear=False), \
             redirect_stdout(out), redirect_stderr(err):
            rc_add = self.mod.cmd_add_goal(self._add_args(dry_run=False))
            rc_act = self.mod.cmd_activate_goal(self._act_args(force=True))

        self.assertEqual(rc_add, 0, err.getvalue())
        self.assertEqual(rc_act, 0, err.getvalue())
        self.assertEqual(len(tafel_calls), 2)
        self.assertEqual(tafel_calls[0][0], "set")
        self.assertEqual(tafel_calls[0][1], "goals/weekly-blog-proof")
        doc = json.loads(tafel_calls[0][2])
        self.assertEqual(doc["id"], "weekly-blog-proof")
        self.assertEqual(doc["scope"], "weekly-blog-proof")
        self.assertTrue(doc["enabled"])
        self.assertNotIn("mode", doc)

        self.assertEqual(tafel_calls[1][0], "update")
        self.assertEqual(tafel_calls[1][1], "goals/weekly-blog-proof")
        upd = json.loads(tafel_calls[1][2])
        self.assertTrue(upd["enabled"])
        self.assertEqual(upd["status"], "watching")


if __name__ == "__main__":
    unittest.main()
