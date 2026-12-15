#!/usr/bin/env python3
"""Unit tests for:
- Issue #21: karte.proof validation, require_proof_for Stage-1 gate, Cross-Model-Critic verdict parsing & fallback
- Issue #20: file:// link sanitization in octo-post-card + execute_plan dismiss button handling
- Issue #18: tail error truncation in app_toggle
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import pathlib
import sys
import tempfile
import types
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent


def _load(rel_path: str, name: str):
    p = ROOT / rel_path
    loader = importlib.machinery.SourceFileLoader(name, str(p))
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class TestCardGateProofAndCritic(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.gate = _load("core/octo-post-card", "octo_post_card_test")
        cls.worker = _load("core/octo-card-actions", "octo_card_actions_dismiss_test")

    def _sample_card(self, **extra):
        card = {
            "arm": "Ops",
            "quelle": "queue-e2e",
            "thema": "Deploy PR #42 mit grünem Testlauf",
            "status": "offen",
            "braucht": "klick",
            "karte": {
                "typ": "text",
                "text": "Alle 18 Unit-Tests bestanden; Diff ist bereit zur Freigabe.",
                "knoepfe": ["ja", "verwerfen"],
                "haengt_daran": "Startet Deploy auf Staging nach deinem Klick",
                "button_actions": {
                    "ja": {"type": "execute_plan", "arm": "Ops", "task": "Deploy Staging"},
                    "verwerfen": {"type": "dismiss"},
                },
            },
        }
        card.update(extra)
        return card

    def test_proof_not_required_by_default_backward_compatible(self):
        ok, reason = self.gate.hard_check("c-compat", self._sample_card(), require_proof_for=[])
        self.assertTrue(ok, reason)

    def test_require_proof_for_blocks_missing_proof_and_accepts_valid_proof(self):
        card = self._sample_card()
        ok, reason = self.gate.hard_check("c-need-proof", card, require_proof_for=["execute_plan"])
        self.assertFalse(ok)
        self.assertIn("Beweis-Pflicht", reason)

        # Invalid proof type must be blocked
        card["karte"]["proof"] = {"type": "invalid_type", "summary": "abc"}
        ok_bad, _ = self.gate.hard_check("c-bad-proof", card, require_proof_for=["execute_plan"])
        self.assertFalse(ok_bad)

        # Empty proof payload must be blocked
        card["karte"]["proof"] = {"type": "test_output"}
        ok_empty, _ = self.gate.hard_check("c-empty-proof", card, require_proof_for=["execute_plan"])
        self.assertFalse(ok_empty)

        # Valid proof passes
        card["karte"]["proof"] = {
            "type": "test_output",
            "command": "pytest tests/",
            "output": "18 passed in 0.4s",
            "passed": True,
        }
        ok_good, reason_good = self.gate.hard_check("c-good-proof", card, require_proof_for=["execute_plan"])
        self.assertTrue(ok_good, reason_good)

    def test_sanitize_file_links_in_normalize_card(self):
        card = self._sample_card()
        card["karte"]["text"] = "Siehe [notes.md](file:///var/tmp/notes.md) und file:///tmp/out.txt für Details."
        norm = self.gate.normalize_card(card)
        self.assertNotIn("file://", norm["karte"]["text"])
        self.assertIn("`notes.md`", norm["karte"]["text"])
        self.assertIn("`/tmp/out.txt`", norm["karte"]["text"])

    def test_parse_critic_verdict_pass_challenge_block(self):
        p = self.gate.parse_critic_verdict('{"verdict":"PASS","reason":"Belegt","issues":[]}')
        self.assertEqual(p["verdict"], "PASS")

        c = self.gate.parse_critic_verdict('```json\n{"verdict":"CHALLENGE","reason":"Diff fehlt","issues":["kein Diff"]}\n```')
        self.assertEqual(c["verdict"], "CHALLENGE")
        self.assertEqual(c["issues"], ["kein Diff"])

        b = self.gate.parse_critic_verdict('{"verdict":"BLOCK","reason":"Löscht Produktionsdaten"}')
        self.assertEqual(b["verdict"], "BLOCK")

        self.assertIsNone(self.gate.parse_critic_verdict('{"verdict":"UNKNOWN"}'))

    def test_critic_review_fallback_fail_open_and_fail_closed(self):
        card = self._sample_card()

        def broken_runner(_model, _prompt):
            return "not-json-at-all", 1

        res_open = self.gate.critic_review(
            "c-crit-1", card, critic_model="critic-x", fail_mode="fail_open", runner=broken_runner
        )
        self.assertEqual(res_open["verdict"], "SKIP")
        self.assertEqual(res_open["critic_model"], "critic-x")

        res_closed = self.gate.critic_review(
            "c-crit-2", card, critic_model="critic-x", fail_mode="fail_closed", runner=broken_runner
        )
        self.assertEqual(res_closed["verdict"], "BLOCK")

        def challenge_runner(_model, _prompt):
            return json.dumps({"verdict": "CHALLENGE", "reason": "Test-Output fehlt", "issues": ["kein pytest"]}), 0

        res_ch = self.gate.critic_review(
            "c-crit-3", card, critic_model="critic-x", producer_model="prod-y", runner=challenge_runner
        )
        self.assertEqual(res_ch["verdict"], "CHALLENGE")
        self.assertEqual(res_ch["producer_model"], "prod-y")

    def test_worker_dismiss_fallback_on_execute_plan_card_without_explicit_verwerfen_spec(self):
        card = {
            "id": "e2e-q-123",
            "arm": "Ops",
            "thema": "Alter Plan",
            "karte": {
                "button_actions": {
                    "ja": {"type": "execute_plan", "arm": "Ops", "task": "Do old thing"},
                },
            },
        }
        res = self.worker.execute_button_action(card, "verwerfen")
        self.assertEqual(res, "dismissed")

    def test_apply_draft_hook_warn_replaces_stale_line_and_survives_ai_rewrite(self):
        card = self._sample_card()
        card["karte"]["text"] = "🟢 **Human-Voice-Gate:** PASS\nOriginaler Kartentext mit Kontext."
        card["karte"]["draft"] = "Sample draft with issue."

        def warn_hook(_cid, _card):
            return {
                "ok": False,
                "verdict": "WARN",
                "issues": ["cliche:sample"],
                "warnings": [],
                "summary": "10W",
                "banner": "🔴 **Draft-Gate FAIL:** cliche:sample (10W)",
                "replace_line_re": r"(?m)^[🟢🟡🔴]\s*\*\*Human-Voice-Gate:\*\*[^\n]*\n?",
            }

        with mock.patch.object(
            self.gate,
            "ai_review",
            return_value={"verdict": "REWRITE", "reason": "kürzer", "text": "Gekürzter Kartentext."},
        ):
            verdict, _reason, final_card = self.gate.post_card(
                "c-draft-warn", card, use_ai=True, dry_run=True, draft_hook=warn_hook
            )
        self.assertEqual(verdict, "REWRITE")
        self.assertEqual(final_card["draft_gate"]["verdict"], "WARN")
        self.assertTrue(final_card["karte"]["text"].startswith("🔴 **Draft-Gate FAIL:** cliche:sample (10W)"))
        self.assertNotIn("🟢 **Human-Voice-Gate:** PASS", final_card["karte"]["text"])
        self.assertIn("Gekürzter Kartentext.", final_card["karte"]["text"])

    def test_apply_draft_hook_block_and_fail_open(self):
        card = self._sample_card()
        card["karte"]["draft"] = "Blocked draft text."

        def block_hook(_cid, _card):
            return {"ok": False, "verdict": "BLOCK", "issues": ["forbidden_phrase"]}

        verdict, reason, _ = self.gate.post_card(
            "c-draft-block", card, use_ai=False, dry_run=True, draft_hook=block_hook
        )
        self.assertEqual(verdict, "BLOCK")
        self.assertIn("forbidden_phrase", reason)

        def broken_hook(_cid, _card):
            raise RuntimeError("boom")

        v_open, _, _ = self.gate.post_card(
            "c-draft-failopen", card, use_ai=False, dry_run=True, draft_hook=broken_hook
        )
        self.assertEqual(v_open, "PASS")

    def test_chat_daemon_draft_extraction_limit_backticks_and_lint_hook(self):
        try:
            chat_mod = _load("core/octo-chat-daemon", "octo_chat_daemon_draft_test")
        except ModuleNotFoundError:
            fake_gc = types.ModuleType("google.cloud")
            fake_gc.firestore = types.SimpleNamespace(DELETE_FIELD="__DEL__", Client=object)
            fake_gc.storage = types.SimpleNamespace(Client=object)
            fake_google = types.ModuleType("google")
            fake_google.cloud = fake_gc
            with mock.patch.dict(sys.modules, {"google": fake_google, "google.cloud": fake_gc}):
                chat_mod = _load("core/octo-chat-daemon", "octo_chat_daemon_draft_test")

        # Inline code mention must NOT be swallowed
        doc_reply = "Nutze `<DRAFT>...</DRAFT>` am Ende der Antwort."
        sug, cleaned = chat_mod.extract_draft_suggestion(doc_reply, allow_draft=True)
        self.assertEqual(sug, "")
        self.assertEqual(cleaned, doc_reply)

        # Long >3500 char draft must survive intact up to 12000 chars
        long_body = "A" * 4200
        sug2, cleaned2 = chat_mod.extract_draft_suggestion(
            f"Fertig.\n<DRAFT>\n{long_body}\n</DRAFT>", allow_draft=True
        )
        self.assertEqual(len(sug2), 4200)
        self.assertEqual(cleaned2, "Fertig.")

        # Non-card chat (allow_draft=False) must not strip text
        sug3, cleaned3 = chat_mod.extract_draft_suggestion("Hi <DRAFT>keep</DRAFT>", allow_draft=False)
        self.assertEqual(sug3, "")
        self.assertEqual(cleaned3, "Hi <DRAFT>keep</DRAFT>")

        # Private hook warning is returned cleanly
        meta, note = chat_mod.lint_chat_draft_suggestion(
            "card-1",
            "Thema",
            "Draft text",
            hook_fn=lambda _cid, _c: {
                "ok": False,
                "verdict": "WARN",
                "issues": ["em_dash_spam:2"],
                "banner": "🔴 **Draft-Gate FAIL:** em_dash_spam:2",
            },
        )
        self.assertEqual(meta["verdict"], "WARN")
        self.assertIn("🔴 **Draft-Gate FAIL:** em_dash_spam:2", note)


if __name__ == "__main__":
    unittest.main()
