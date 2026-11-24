"""Functional & Security unit tests for Octo Core Effect Kernel, Earned Autonomy & Goal Loop."""
import pathlib
import sys
import tempfile
import unittest

REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "core"))
import octo_kernel  # noqa: E402


class TestOctoKernel(unittest.TestCase):
    def test_policy_gate_enforces_stopps_class_limits_and_stage(self):
        state = {"my-goal": {"stage": 3, "max_stage": 3}}
        max_st = {"my-goal": 3}

        # Global emergency stop -> DENY
        dec = octo_kernel.decide("my-goal", "reversible", state, max_st, {"all"})
        self.assertEqual(dec.mode, "DENY")

        # Scoped emergency stop -> DENY
        dec = octo_kernel.decide("my-goal", "reversible", state, max_st, {"my-goal"})
        self.assertEqual(dec.mode, "DENY")

        # External & destructive are ALWAYS CARD even on Stage 3
        self.assertEqual(octo_kernel.decide("my-goal", "external", state, max_st, set()).mode, "CARD")
        self.assertEqual(octo_kernel.decide("my-goal", "destructive", state, max_st, set()).mode, "CARD")

        # Stage 3 reversible -> AUTO
        self.assertEqual(octo_kernel.decide("my-goal", "reversible", state, max_st, set()).mode, "AUTO")

        # Stage 2 reversible -> CARD
        state["my-goal"]["stage"] = 2
        self.assertEqual(octo_kernel.decide("my-goal", "reversible", state, max_st, set()).mode, "CARD")

        # Internal self_heal -> AUTO even at stage 1/max 2, but DENY on emergency stop
        state["my-goal"]["stage"] = 1
        max_st["my-goal"] = 2
        self.assertEqual(octo_kernel.decide("my-goal", "self_heal", state, max_st, set()).mode, "AUTO")
        self.assertEqual(octo_kernel.decide("my-goal", "self_heal", state, max_st, {"my-goal"}).mode, "DENY")

    def test_autonomy_separates_verifier_green_from_human_clean(self):
        state = {}
        # 20 automated verifier_green runs must NEVER increase streak or trigger promotion
        for _ in range(20):
            entry, promo, demoted = octo_kernel.update_autonomy_state(state, "custom-goal", "verifier_green", max_stage=3)
            self.assertFalse(promo)
            self.assertFalse(demoted)
        self.assertEqual(entry["verifier_green"], 20)
        self.assertEqual(entry["human_clean"], 0)
        self.assertEqual(entry["streak"], 0)

        # 5 real human_approved runs earn promotion
        promo_seen = False
        for _ in range(5):
            entry, promo, demoted = octo_kernel.update_autonomy_state(state, "custom-goal", "human_approved", max_stage=3)
            promo_seen = promo_seen or promo
        self.assertTrue(promo_seen)
        self.assertEqual(entry["human_clean"], 5)
        self.assertEqual(entry["streak"], 5)

        # Generic promotion card works for ANY goal slug and is marked signiert
        card = octo_kernel.build_promotion_card("custom-goal", entry, 3, {"auto": "Auto-archive", "click": "Never send"})
        self.assertTrue(card["signiert"])
        self.assertEqual(card["job_key"], "custom-goal")
        self.assertIn("Auto-archive", card["karte"]["text"])

        # Promotion to Stage 3, then 1 correction -> immediate demotion to Stage 2
        state["custom-goal"]["stage"] = 3
        entry, promo, demoted = octo_kernel.update_autonomy_state(state, "custom-goal", "human_corrected", max_stage=3)
        self.assertTrue(demoted)
        self.assertEqual(entry["stage"], 2)
        self.assertEqual(entry["streak"], 0)

    def test_worker_lock_prevents_concurrent_runs(self):
        with tempfile.TemporaryDirectory() as td:
            lp = pathlib.Path(td) / "worker.lock"
            with octo_kernel.WorkerLock(lp) as lock1:
                self.assertTrue(lock1.acquired)
                with octo_kernel.WorkerLock(lp) as lock2:
                    self.assertFalse(lock2.acquired)
            with octo_kernel.WorkerLock(lp) as lock3:
                self.assertTrue(lock3.acquired)

    def test_effect_ledger_idempotency_and_append_only_events(self):
        with tempfile.TemporaryDirectory() as td:
            ledger = octo_kernel.EffectLedger(pathlib.Path(td) / "ledger")
            self.assertTrue(ledger.claim_effect("card-123:draft", {"to": "a@example.com"}))
            self.assertFalse(ledger.claim_effect("card-123:draft", {"to": "a@example.com"}))
            self.assertTrue(ledger.claim_effect("card-124:draft", {"to": "b@example.com"}))
            lines = (pathlib.Path(td) / "ledger/events.jsonl").read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 2)

    def test_whitelisted_goal_argv_rejects_substrings_and_accepts_any_valid_slug(self):
        gbin = "/usr/local/bin/octo-goal-check"
        # Any valid slug works (no hardcoded inbox/legal/content/ops)
        self.assertEqual(octo_kernel.whitelisted_goal_argv("octo-goal-check my-custom-goal", [], gbin), [gbin, "my-custom-goal"])
        # Path traversal / shell injection rejected
        self.assertIsNone(octo_kernel.whitelisted_goal_argv("octo-goal-check ../evil", [], gbin))
        self.assertIsNone(octo_kernel.whitelisted_goal_argv("octo-goal-check ok; rm -rf /", [], gbin))
        # Exact argv allowlist (substring tricks rejected)
        allow = [{"argv": ["python3", "/opt/goals/a/check.py"], "optional_flags": ["--fast"]}]
        self.assertEqual(
            octo_kernel.whitelisted_goal_argv("python3 /opt/goals/a/check.py --fast", allow, gbin),
            ["python3", "/opt/goals/a/check.py", "--fast"],
        )
        self.assertIsNone(octo_kernel.whitelisted_goal_argv("python3 /opt/goals/a/check.py --evil", allow, gbin))

    def test_execute_effect_enforces_policy_and_two_phase_rollback(self):
        with tempfile.TemporaryDirectory() as td:
            ledger = octo_kernel.EffectLedger(pathlib.Path(td) / "ledger")
            state = {"g1": {"stage": 2, "max_stage": 3}}
            max_st = {"g1": 3}

            # Stage 2 reversible without owner approval -> CARD (does NOT run fn)
            ran = []
            st, _ = octo_kernel.execute_effect(ledger, "g1", "reversible", "k1", state, max_st, set(), lambda: ran.append(1))
            self.assertEqual(st, "CARD")
            self.assertEqual(ran, [])

            # Stage 3 reversible -> transient failure releases lock so retry succeeds, then duplicate blocked
            state["g1"]["stage"] = 3
            calls = {"n": 0}
            def flaky():
                calls["n"] += 1
                if calls["n"] == 1:
                    raise RuntimeError("transient timeout")
                return "ok_on_retry"

            with self.assertRaises(RuntimeError):
                octo_kernel.execute_effect(ledger, "g1", "reversible", "k2", state, max_st, set(), flaky)
            st2, res2 = octo_kernel.execute_effect(ledger, "g1", "reversible", "k2", state, max_st, set(), flaky)
            self.assertEqual((st2, res2), ("EXECUTED", "ok_on_retry"))
            st3, _ = octo_kernel.execute_effect(ledger, "g1", "reversible", "k2", state, max_st, set(), flaky)
            self.assertEqual(st3, "DUPLICATE")

    def test_octo_post_card_normalizes_missing_required_fields(self):
        import importlib.machinery
        import importlib.util
        loader = importlib.machinery.SourceFileLoader("octo_post_card_mod", str(REPO / "core/octo-post-card"))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)
        minimal = {"thema": "Test-Karte ohne Pflichtfelder", "karte": {"text": "Konkreter Inhalt mit Wirkung."}}
        verdict, _, final_card = mod.post_card("t-1", minimal, use_ai=False, dry_run=True)
        self.assertEqual(verdict, "PASS")
        self.assertEqual(final_card["status"], "offen")
        self.assertEqual(final_card["braucht"], "klick")
        self.assertTrue(final_card["erstellt"])
        self.assertEqual(final_card["karte"]["typ"], "text")
        self.assertEqual(final_card["karte"]["knoepfe"], ["ja", "nein"])

    def test_octo_setup_connect_google_and_cfg_resolution(self):
        import importlib.machinery
        import importlib.util
        import json
        import os
        import types
        from unittest import mock
        loader = importlib.machinery.SourceFileLoader("octo_setup_mod", str(REPO / "core/octo-setup"))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"OCTO_CONFIG": ""}):
            tdp = pathlib.Path(td)
            mod.CFG_DIR = tdp
            cfg_file = tdp / "privat.json"
            cfg_file.write_text(json.dumps({"core": {}}), encoding="utf-8")
            oauth_src = tdp / "client_secret.json"
            oauth_src.write_text(json.dumps({"installed": {"client_id": "cid-123", "client_secret": "csec-456"}}), encoding="utf-8")
            args = types.SimpleNamespace(oauth_json=str(oauth_src), rclone_remote="", non_interactive=True)
            rc = mod.cmd_connect_google(args)
            self.assertEqual(rc, 0)
            self.assertTrue((tdp / "google-oauth-desktop.json").is_file())
            updated = json.loads(cfg_file.read_text(encoding="utf-8"))
            self.assertEqual(updated["core"]["google_oauth_client_json"], str(tdp / "google-oauth-desktop.json"))
            # _resolve_cfg_path must ignore google-oauth-desktop.json and return privat.json
            self.assertEqual(mod._resolve_cfg_path(), cfg_file)

    def test_lease_expiry_detection(self):
        self.assertTrue(octo_kernel.is_lease_expired({"lease_until": "2020-01-01T00:00:00Z"}))
        self.assertFalse(octo_kernel.is_lease_expired({"lease_until": "2099-01-01T00:00:00Z"}))


if __name__ == "__main__":
    unittest.main()
