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

    def test_queue_worker_button_actions_snooze_check_archive(self):
        import importlib.machinery
        import importlib.util
        import json
        from unittest import mock
        loader = importlib.machinery.SourceFileLoader("octo_qw_mod", str(REPO / "core/octo-queue-worker"))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)

        self.assertEqual(mod._normalize_due_iso("2027-01-05"), "2027-01-05T07:00:00Z")
        self.assertEqual(mod._normalize_due_iso("2027-01-05T08:30Z"), "2027-01-05T08:30:00Z")

        tafel_writes = []
        def fake_tafel(*args):
            tafel_writes.append(args)
            return (0, "", "")

        with mock.patch.object(mod, "tafel", side_effect=fake_tafel), \
             mock.patch.object(mod, "archive_mail_thread", return_value="archived_thread(2)+Agent/Admin") as m_arch, \
             mock.patch.object(mod, "log_feedback"):
            # 1) snooze schedules queue/* with status=scheduled and archives mail thread
            card_snooze = {
                "id": "mail-train-abc123",
                "thread_id": "thr-1",
                "arm": "Mail",
                "thema": "Policy Update",
                "karte": {
                    "text": "Details...",
                    "button_actions": {
                        "ja": {"type": "snooze", "due": "2027-01-05", "arm": "Ops", "task": "Check API limits", "archive_mail": True},
                    },
                },
            }
            res = mod.execute_button_action(card_snooze, "ja")
            self.assertIn("snoozed->2027-01-05", res)
            self.assertIn("archived_thread(2)+Agent/Admin", res)
            m_arch.assert_called_once()
            self.assertEqual(tafel_writes[-1][0], "set")
            self.assertTrue(tafel_writes[-1][1].startswith("queue/snooze-"))
            qdoc = json.loads(tafel_writes[-1][2])
            self.assertEqual(qdoc["status"], "scheduled")
            self.assertEqual(qdoc["run_at"], "2027-01-05T07:00:00Z")

            # 2) run_check enqueues a real bus task
            card_chk = {
                "id": "e2e-xyz",
                "arm": "Ops",
                "thema": "Check Migration",
                "karte": {"button_actions": {"ja": {"type": "run_check", "arm": "Ops", "task": "Inspect REST APIs"}}},
            }
            res2 = mod.execute_button_action(card_chk, "ja")
            self.assertIn("run_check->queue->q-", res2)

            # 3) archive archives mail thread
            card_arch = {
                "id": "mail-train-def456",
                "karte": {"button_actions": {"ja": {"type": "archive", "label": "Agent/FYI"}}},
            }
            res3 = mod.execute_button_action(card_arch, "ja")
            self.assertEqual(res3, "archived_thread(2)+Agent/Admin")

            # 4) missing action returns None (backwards compatible)
            self.assertIsNone(mod.execute_button_action({"id": "legacy-1", "karte": {}}, "ja"))

    def test_chat_daemon_record_chat_learning(self):
        import importlib.machinery
        import importlib.util
        import json
        from unittest import mock
        loader = importlib.machinery.SourceFileLoader("octo_cd_mod", str(REPO / "core/octo-chat-daemon"))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)

        with tempfile.TemporaryDirectory() as td:
            tdp = pathlib.Path(td)
            mod.LEARNED_RULES_JSON = tdp / "learned_rules.json"
            mod.LEARNED_RULES_FILE = tdp / "learned_rules.md"
            mod.GOLDEN_FILE = tdp / "golden_tests.jsonl"
            mod.AUTONOMY_FILE = tdp / "autonomy.json"
            mod.JOB_MAX_STAGE = {"mail-triage": 3}
            mod.AUTONOMY_KEY_MAP = {"id_prefixes": {"mail-": "mail-triage"}}
            mod.AUTONOMY_FILE.write_text(json.dumps({"mail-triage": {"stage": 2, "streak": 3, "max_stage": 3}}), encoding="utf-8")

            fake_db = mock.MagicMock()
            msg = mod.record_chat_learning(
                fake_db,
                {"when": "Provider policy update > 30d deadline", "then": "Propose snooze 4 weeks prior", "correction": True},
                card_id="mail-train-123",
                card_thema="Policy Update",
                frage="Mach bei sowas immer Wiedervorlage",
            )
            self.assertIn("mail-triage", msg)
            rules = json.loads(mod.LEARNED_RULES_JSON.read_text(encoding="utf-8"))
            self.assertEqual(len(rules), 1)
            self.assertEqual(rules[0]["job"], "mail-triage")
            self.assertEqual(rules[0]["source"], "card_chat")
            self.assertIn("WENN:", mod.LEARNED_RULES_FILE.read_text(encoding="utf-8"))
            golden = [json.loads(ln) for ln in mod.GOLDEN_FILE.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(golden[0]["kind"], "chat_rule_learned")
            aut = json.loads(mod.AUTONOMY_FILE.read_text(encoding="utf-8"))
            self.assertEqual(aut["mail-triage"]["streak"], 0)

    def test_octo_setup_update_flow(self):
        import argparse
        import importlib.machinery
        import importlib.util
        import json
        import os
        import tempfile
        from unittest import mock

        setup_path = REPO / "core/octo-setup"
        loader = importlib.machinery.SourceFileLoader("octo_setup_upd_mod", str(setup_path))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)

        with tempfile.TemporaryDirectory() as td:
            td_p = pathlib.Path(td)
            cfg_dir = td_p / ".config/octo"
            cfg_dir.mkdir(parents=True)
            inst_cfg = cfg_dir / "myinst.json"
            inst_cfg.write_text(json.dumps({"project": "demo-proj", "core": {}}), encoding="utf-8")
            (cfg_dir / "config.json").symlink_to(inst_cfg)
            bin_dir = td_p / ".local/bin"

            calls = []
            def fake_run(cmd, *a, **kw):
                calls.append(cmd)
                if cmd[:4] == ["git", "-C", str(mod.REPO), "status"]:
                    return mock.Mock(returncode=0, stdout="", stderr="")
                if cmd[:4] == ["git", "-C", str(mod.REPO), "pull"]:
                    return mock.Mock(returncode=0, stdout="Already up to date.\n", stderr="")
                if cmd[:3] == ["systemctl", "--user", "is-active"]:
                    rc = 0 if cmd[3] == "octo-chat-daemon.service" else 3
                    return mock.Mock(returncode=rc, stdout="active\n" if rc == 0 else "inactive\n", stderr="")
                return mock.Mock(returncode=0, stdout="", stderr="")

            with mock.patch.object(mod, "CFG_DIR", cfg_dir), \
                 mock.patch.object(mod, "BIN_DIR", bin_dir), \
                 mock.patch.object(mod.subprocess, "run", side_effect=fake_run), \
                 mock.patch.object(mod.shutil, "which", return_value="/usr/bin/systemctl"), \
                 mock.patch.object(mod, "cmd_doctor", return_value=0) as m_doc, \
                 mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("OCTO_CONFIG", None)
                args = argparse.Namespace(instance="", no_deploy=False, skip_pull=False, remote="", branch="")
                rc = mod.cmd_update(args)
                self.assertEqual(rc, 0)
                m_doc.assert_called_once()
                self.assertTrue((bin_dir / "octo-setup").is_symlink())
                self.assertIn([str(mod.REPO / "board/deploy.sh"), "myinst"], calls)
                self.assertIn(["systemctl", "--user", "restart", "octo-chat-daemon.service"], calls)

            # Dirty working tree must refuse before pulling
            def dirty_run(cmd, *a, **kw):
                return mock.Mock(returncode=0, stdout=" M README.md\n", stderr="")

            with mock.patch.object(mod.subprocess, "run", side_effect=dirty_run):
                args = argparse.Namespace(instance="myinst", no_deploy=True, skip_pull=False, remote="", branch="")
                self.assertEqual(mod.cmd_update(args), 1)


if __name__ == "__main__":
    unittest.main()
