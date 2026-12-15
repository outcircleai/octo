"""Tests for noise-filtered, diff-windowed style learning in core/octo-card-actions."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import pathlib
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent


def _load_card_actions():
    p = REPO_ROOT / "core" / "octo-card-actions"
    spec = importlib.util.spec_from_loader(
        "octo_card_actions_style_test",
        importlib.machinery.SourceFileLoader("octo_card_actions_style_test", str(p)),
    )
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


class TestStyleLearning(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.oca = _load_card_actions()

    def test_typo_only_and_operational_notes_are_filtered(self):
        ai = (
            "In this run, deterministic Python checks read raw solver outputs outside the model loop "
            "and fail hard when bounds are violated. Honestly, I do not have a formal recovery loop yet."
        )
        typo_only = ai.replace("Honestly", "Hhonestly") + "..."
        self.assertFalse(self.oca._is_meaningful_style_edit(ai, typo_only))
        self.assertFalse(self.oca._is_useful_style_note("Live via browser posted", "ja"))
        self.assertTrue(self.oca._is_useful_style_note("REGEL: Never use em-dashes in posts", "ja"))

    def test_late_edit_extracts_changed_window_instead_of_identical_prefix(self):
        prefix = "Opening context line that stayed untouched across the draft. " * 9
        ai = prefix + "3. System = a few separate roles sharing plain files and tickets."
        final = prefix + "3. System = one thin control layer on top with an explicit kill switch."
        self.assertTrue(self.oca._is_meaningful_style_edit(ai, final))
        avoid_snip, target_snip = self.oca._extract_diff_window(ai, final, max_chars=260)
        self.assertNotEqual(avoid_snip, target_snip)
        self.assertIn("sharing plain files", avoid_snip)
        self.assertIn("thin control layer", target_snip)

    def test_record_style_correction_skips_noise_and_renders_signal(self):
        with tempfile.TemporaryDirectory() as td:
            td_p = pathlib.Path(td)
            self.oca.STYLE_MEMORY_FILE = td_p / "style_memory.jsonl"
            self.oca.STYLE_GUIDE_FILE = td_p / "style_guide_learned.md"

            # 1. Operational status note without edit -> ignored
            res_noise = self.oca.record_style_correction({
                "id": "c-noise",
                "quelle": "social",
                "ergebnis": "ja",
                "notiz": "Live via Chrome posted",
                "karte": {"draft": "Same text here."},
                "text_neu": "Same text here.",
            })
            self.assertEqual(res_noise, "")
            self.assertFalse(self.oca.STYLE_MEMORY_FILE.exists())

            # 2. Meaningful rewrite -> recorded and rendered with diff window
            prefix = "Unchanged lead paragraph with concrete build logs and numbers. " * 8
            res_real = self.oca.record_style_correction({
                "id": "c-real",
                "quelle": "linkedin",
                "ergebnis": "ja",
                "karte": {"draft": prefix + "We leveraged a seamless paradigm shift for teams."},
                "text_neu": prefix + "I cut the extra handoffs and kept one short queue.",
            })
            self.assertEqual(res_real, "style_learned")
            guide = self.oca.STYLE_GUIDE_FILE.read_text(encoding="utf-8")
            self.assertIn("seamless paradigm shift", guide)
            self.assertIn("kept one short queue", guide)
            rows = [json.loads(l) for l in self.oca.STYLE_MEMORY_FILE.read_text(encoding="utf-8").splitlines() if l.strip()]
            self.assertEqual(len(rows), 1)


if __name__ == "__main__":
    unittest.main()
