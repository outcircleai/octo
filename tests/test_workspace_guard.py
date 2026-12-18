"""Unit tests for core/octo_guard.py --profile workspace."""
from __future__ import annotations

import json
import pathlib
import sys
import tempfile
import unittest

CORE_DIR = pathlib.Path(__file__).resolve().parent.parent / "core"
if str(CORE_DIR) not in sys.path:
    sys.path.insert(0, str(CORE_DIR))

import octo_guard


class TestWorkspaceGuard(unittest.TestCase):
    def _mk_ws(self, tmp: str) -> pathlib.Path:
        ws = pathlib.Path(tmp)
        (ws / "goals" / "demo").mkdir(parents=True)
        (ws / "skills" / "base").mkdir(parents=True)
        (ws / "skills" / "child").mkdir(parents=True)
        (ws / "apps" / "sample").mkdir(parents=True)
        (ws / "goals" / "demo" / "run.py").write_text("print('ok')\n", encoding="utf-8")
        (ws / "skills" / "base" / "skill.json").write_text(json.dumps({"name": "base"}), encoding="utf-8")
        (ws / "skills" / "child" / "skill.json").write_text(json.dumps({"name": "child", "depends_on": ["base"]}), encoding="utf-8")
        return ws

    def test_clean_workspace_passes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = self._mk_ws(tmp)
            (ws / "skills" / "child" / "run.py").write_text("P = 'skills/base/scripts'\n", encoding="utf-8")
            findings, stats = octo_guard.check_workspace_tree(ws)
            self.assertEqual(findings, [])
            self.assertEqual(stats["profile"], "workspace")

    def test_goal_over_150_loc_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = self._mk_ws(tmp)
            (ws / "goals" / "demo" / "run.py").write_text("x = 1\n" * 151, encoding="utf-8")
            findings, _ = octo_guard.check_workspace_tree(ws)
            self.assertTrue(any("Goal LOC cap exceeded" in f for f in findings))

    def test_goal_direct_sqlite3_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = self._mk_ws(tmp)
            (ws / "goals" / "demo" / "run.py").write_text("import sqlite3\n", encoding="utf-8")
            findings, _ = octo_guard.check_workspace_tree(ws)
            self.assertTrue(any("sqlite3" in f for f in findings))

    def test_undeclared_cross_skill_ref_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = self._mk_ws(tmp)
            (ws / "skills" / "base" / "bad.py").write_text("p = 'skills/child/scripts'\n", encoding="utf-8")
            findings, _ = octo_guard.check_workspace_tree(ws)
            self.assertTrue(any("Undeclared cross-skill reference" in f for f in findings))

    def test_direct_skills_import_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = self._mk_ws(tmp)
            (ws / "skills" / "child" / "bad.py").write_text("import skills.base\n", encoding="utf-8")
            findings, _ = octo_guard.check_workspace_tree(ws)
            self.assertTrue(any("Cross-skill direct import forbidden" in f for f in findings))

    def test_skill_dependency_cycle_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = self._mk_ws(tmp)
            (ws / "skills" / "base" / "skill.json").write_text(json.dumps({"name": "base", "depends_on": ["child"]}), encoding="utf-8")
            findings, _ = octo_guard.check_workspace_tree(ws)
            self.assertTrue(any("circular" in f.lower() for f in findings))

    def test_secret_in_workspace_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = self._mk_ws(tmp)
            fake_key = "AIza" + "A" * 35
            (ws / "apps" / "sample" / "cfg.py").write_text(f"K = '{fake_key}'\n", encoding="utf-8")
            findings, _ = octo_guard.check_workspace_tree(ws)
            self.assertTrue(any("Google API key" in f for f in findings))

    def test_cli_profile_workspace(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = self._mk_ws(tmp)
            self.assertEqual(octo_guard.main(["--profile", "workspace", str(ws)]), 0)


if __name__ == "__main__":
    unittest.main()
