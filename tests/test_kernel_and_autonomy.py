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

        # External & destructive are ALWAYS CARD even with an explicit rule
        self.assertEqual(octo_kernel.decide("my-goal", "external", state, max_st, set(), has_explicit_rule=True).mode, "CARD")
        self.assertEqual(octo_kernel.decide("my-goal", "destructive", state, max_st, set(), has_explicit_rule=True).mode, "CARD")

        # Reversible without explicit rule -> CARD (no artificial Stage 3 bypass)
        self.assertEqual(octo_kernel.decide("my-goal", "reversible", state, max_st, set(), has_explicit_rule=False).mode, "CARD")

        # Reversible WITH explicit owner rule -> AUTO from click #1
        self.assertEqual(octo_kernel.decide("my-goal", "reversible", state, max_st, set(), has_explicit_rule=True).mode, "AUTO")

        # Internal self_heal -> AUTO, but DENY on emergency stop
        self.assertEqual(octo_kernel.decide("my-goal", "self_heal", state, max_st, set()).mode, "AUTO")
        self.assertEqual(octo_kernel.decide("my-goal", "self_heal", state, max_st, {"my-goal"}).mode, "DENY")

    def test_autonomy_separates_verifier_green_from_human_clean(self):
        state = {}
        # 20 automated verifier_green runs NEVER emit fake promo/demote and keep mode one_click
        for _ in range(20):
            entry, promo, demoted = octo_kernel.update_autonomy_state(state, "custom-goal", "verifier_green")
            self.assertFalse(promo)
            self.assertFalse(demoted)
        self.assertEqual(entry["verifier_green"], 20)
        self.assertEqual(entry["human_clean"], 0)
        self.assertEqual(entry["mode"], "one_click")
        self.assertNotIn("streak", entry)
        self.assertNotIn("stage", entry)

        # Human approvals increment human_clean without fake 5/5 stage promotion cards
        for _ in range(5):
            entry, promo, demoted = octo_kernel.update_autonomy_state(state, "custom-goal", "human_approved")
            self.assertFalse(promo)
            self.assertFalse(demoted)
        self.assertEqual(entry["human_clean"], 5)
        self.assertEqual(entry["mode"], "one_click")

        # Saving an explicit owner rule switches mode immediately to rule_autopilot (click #1)
        entry, promo, demoted = octo_kernel.update_autonomy_state(state, "custom-goal", "new_situation")
        self.assertFalse(promo)
        self.assertFalse(demoted)
        self.assertEqual(entry["learned_rules"], 1)
        self.assertEqual(entry["mode"], "rule_autopilot")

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

            # Reversible WITH explicit rule -> transient failure releases lock so retry succeeds, then duplicate blocked
            calls = {"n": 0}
            def flaky():
                calls["n"] += 1
                if calls["n"] == 1:
                    raise RuntimeError("transient timeout")
                return "ok_on_retry"

            with self.assertRaises(RuntimeError):
                octo_kernel.execute_effect(ledger, "g1", "reversible", "k2", state, max_st, set(), flaky, has_explicit_rule=True)
            st2, res2 = octo_kernel.execute_effect(ledger, "g1", "reversible", "k2", state, max_st, set(), flaky, has_explicit_rule=True)
            self.assertEqual((st2, res2), ("EXECUTED", "ok_on_retry"))
            st3, _ = octo_kernel.execute_effect(ledger, "g1", "reversible", "k2", state, max_st, set(), flaky, has_explicit_rule=True)
            self.assertEqual(st3, "DUPLICATE")

    def test_octo_post_card_normalizes_missing_required_fields(self):
        import importlib.machinery
        import importlib.util
        from unittest import mock
        loader = importlib.machinery.SourceFileLoader("octo_post_card_mod", str(REPO / "core/octo-post-card"))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)
        minimal = {"thema": "Test-Karte ohne Pflichtfelder", "karte": {"text": "Konkreter Inhalt mit Wirkung."}}
        with tempfile.TemporaryDirectory() as td, mock.patch.object(mod, "GATE_LOG", pathlib.Path(td) / "card_gate.log"):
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
        fake_google = mock.MagicMock()
        with mock.patch.dict(sys.modules, {
            "google": fake_google,
            "google.cloud": fake_google,
            "google.cloud.firestore": fake_google,
            "google.cloud.storage": fake_google,
        }):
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
            fake_db.collection.return_value.document.return_value.get.return_value = mock.Mock(exists=False)
            msg = mod.record_chat_learning(
                fake_db,
                {"when": "Provider policy update > 30d deadline", "then": "Propose snooze 4 weeks prior", "correction": True},
                card_id="mail-train-123",
                card_thema="Policy Update",
                frage="Mach bei sowas immer Wiedervorlage",
            )
            self.assertIn("mail-triage", msg)
            self.assertIn("1-Klick-Karte", msg)
            # Prompt-injection protection: <LEARN> MUST NOT silently mutate learned_rules.json or autonomy.json!
            self.assertFalse(mod.LEARNED_RULES_JSON.exists())
            self.assertFalse(mod.LEARNED_RULES_FILE.exists())
            aut = json.loads(mod.AUTONOMY_FILE.read_text(encoding="utf-8"))
            self.assertEqual(aut["mail-triage"]["streak"], 3)
            # Must have proposed a 1-click `learn_rule` card in `meldungen`
            fake_db.collection.assert_called_with("meldungen")
            card_set_call = fake_db.collection.return_value.document.return_value.set
            self.assertEqual(card_set_call.call_count, 1)
            proposed_card = card_set_call.call_args[0][0]
            self.assertEqual(proposed_card["status"], "offen")
            self.assertEqual(proposed_card["quelle"], "chat-learn-proposal")
            ja_act = proposed_card["karte"]["button_actions"]["ja"]
            self.assertEqual(ja_act["type"], "learn_rule")
            self.assertEqual(ja_act["job"], "mail-triage")
            self.assertIn("Provider policy update", ja_act["when"])
            self.assertIn("Propose snooze", ja_act["then"])
            golden = [json.loads(ln) for ln in mod.GOLDEN_FILE.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(golden[0]["kind"], "chat_rule_proposed")

            # Dismissed/decided rule proposal MUST NOT be resurrected on repeat <LEARN>
            fake_db.collection.return_value.document.return_value.get.return_value = mock.Mock(
                exists=True, to_dict=lambda: {"status": "erledigt"}
            )
            msg2 = mod.record_chat_learning(
                fake_db,
                {"when": "Provider policy update > 30d deadline", "then": "Propose snooze 4 weeks prior", "correction": True},
                card_id="mail-train-123",
                card_thema="Policy Update",
                frage="repeat",
            )
            self.assertIn("bereits entschieden", msg2)
            self.assertEqual(card_set_call.call_count, 1)

    def test_chat_daemon_turn_queue_and_thread_history(self):
        import importlib.machinery
        import importlib.util
        import threading
        import time
        from unittest import mock

        loader = importlib.machinery.SourceFileLoader("octo_cd_q_mod", str(REPO / "core/octo-chat-daemon"))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        mod = importlib.util.module_from_spec(spec)
        fake_google = mock.MagicMock()
        with mock.patch.dict(sys.modules, {
            "google": fake_google,
            "google.cloud": fake_google,
            "google.cloud.firestore": fake_google,
            "google.cloud.storage": fake_google,
        }):
            loader.exec_module(mod)

        # 1) TurnQueue enforces strict FIFO single-turn serialization + instant cancel while waiting
        tq = mod.TurnQueue(max_concurrent=1)
        events: list[str] = []
        waits: list[tuple[str, int]] = []
        t1_acquired = threading.Event()
        t1_release = threading.Event()
        t2_waiting = threading.Event()
        t3_waiting = threading.Event()

        def worker(doc_id: str, hold: bool = False, wait_ev: threading.Event | None = None):
            def _on_w(pos: int):
                waits.append((doc_id, pos))
                if wait_ev is not None:
                    wait_ev.set()

            ok = tq.enter(doc_id, on_wait=_on_w)
            if not ok:
                events.append(f"cancelled:{doc_id}")
                return
            try:
                events.append(f"start:{doc_id}")
                if hold:
                    t1_acquired.set()
                    t1_release.wait(timeout=5.0)
                events.append(f"end:{doc_id}")
            finally:
                tq.leave(doc_id)

        th1 = threading.Thread(target=worker, args=("c-1", True))
        th1.start()
        self.assertTrue(t1_acquired.wait(timeout=3.0))

        th2 = threading.Thread(target=worker, args=("c-2", False, t2_waiting))
        th2.start()
        self.assertTrue(t2_waiting.wait(timeout=3.0))

        th3 = threading.Thread(target=worker, args=("c-3", False, t3_waiting))
        th3.start()
        self.assertTrue(t3_waiting.wait(timeout=3.0))

        # Cancel c-3 while queued -> wakes immediately without waiting for c-1
        tq.cancel("c-3")
        th3.join(timeout=3.0)
        self.assertFalse(th3.is_alive())
        self.assertIn("cancelled:c-3", events)

        # Release c-1 -> c-2 runs strictly AFTER c-1 ends
        t1_release.set()
        th1.join(timeout=3.0)
        th2.join(timeout=3.0)
        self.assertEqual(events, ["start:c-1", "cancelled:c-3", "end:c-1", "start:c-2", "end:c-2"])
        self.assertIn(("c-2", 1), waits)
        self.assertIn(("c-3", 2), waits)

        # 2) load_recent_thread_history preserves chronological completed turns & respects budget
        def _mk_doc(doc_id: str, payload: dict):
            m = mock.MagicMock()
            m.id = doc_id
            m.to_dict.return_value = payload
            return m

        fake_snaps = [
            _mk_doc("c-103", {"status": "streaming", "zeit": "2026-11-25T16:03:00Z", "frage": "current", "antwort": ""}),
            _mk_doc("c-102", {"status": "erledigt", "zeit": "2026-11-25T16:02:00Z", "frage": "Zweite Frage", "antwort": "Zweite Antwort"}),
            _mk_doc("c-101", {"status": "erledigt", "zeit": "2026-11-25T16:01:00Z", "frage": "Erste Frage", "antwort": "Erste Antwort"}),
            _mk_doc("c-104", {"status": "offen", "zeit": "2026-11-25T16:04:00Z", "frage": "ignore pending", "antwort": ""}),
        ]
        fake_db = mock.MagicMock()
        fake_db.collection.return_value.where.return_value.stream.return_value = fake_snaps
        hist = mod.load_recent_thread_history(fake_db, "task-demo", exclude_doc_id="c-103", limit=6)
        self.assertEqual([h["id"] for h in hist], ["c-101", "c-102"])

        prompt = mod.build_prompt("Dritte Frage", {}, has_session=False, att_paths=[], thread_history=hist)
        self.assertIn("BISHERIGER VERLAUF DIESES THREADS", prompt)
        self.assertLess(prompt.index("Erste Frage"), prompt.index("Zweite Frage"))
        self.assertLess(prompt.index("Zweite Antwort"), prompt.index("Dritte Frage"))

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

    def test_goal_loop_auto_resolves_escalated_goal_and_bounded_async_heal(self):
        import importlib.machinery
        import importlib.util
        import json
        from unittest import mock

        loader = importlib.machinery.SourceFileLoader("octo_qw_goal_mod", str(REPO / "core/octo-queue-worker"))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)

        with tempfile.TemporaryDirectory() as td:
            tdp = pathlib.Path(td)
            goal_dir = tdp / "goals" / "demo-goal"
            goal_dir.mkdir(parents=True)
            heal_py = goal_dir / "heal.py"
            heal_py.write_text("#!/usr/bin/env python3\nimport sys; print('bg_job_started'); sys.exit(4)\n", encoding="utf-8")
            aut_file = tdp / "autonomy.json"
            aut_file.write_text(json.dumps({"demo-goal": {"stage": 2, "max_stage": 2}}), encoding="utf-8")
            ledger = octo_kernel.EffectLedger(tdp / "ledger")

            writes = []
            def fake_tafel(*args):
                writes.append(args)
                return (0, "", "")

            # 1) Escalated waiting_for_owner goal auto-resolves & closes card when verifier returns rc=3
            q_esc = {
                "id": "goal-demo", "mode": "until_done", "status": "waiting_for_owner", "phase": "escalated",
                "arm": "Ops", "job_key": "demo-goal", "last_rc": 1, "consecutive_errors": 3,
                "escalation_card_id": "goal-ask-goal-demo",
                "check_cmd": "octo-goal-check demo-goal",
                "next_check_at": "2020-01-01T00:00:00Z",
            }
            meld_open = {"goal-ask-goal-demo": {"id": "goal-ask-goal-demo", "status": "offen"}}
            with mock.patch.object(mod, "OCTO_HOME", tdp), \
                 mock.patch.object(mod, "AUTONOMY_FILE", aut_file), \
                 mock.patch.object(mod, "LEDGER", ledger), \
                 mock.patch.object(mod, "active_stopps", return_value=set()), \
                 mock.patch.object(mod, "tafel", side_effect=fake_tafel), \
                 mock.patch.object(mod, "log_feedback"), \
                 mock.patch.object(mod.subprocess, "run", return_value=mock.Mock(returncode=3, stdout=json.dumps({"state": "RUNNING", "reason_code": "healthy", "summary": "All healthy now"}) + "\n", stderr="")):
                self.assertTrue(mod.process_until_done_goal(q_esc, meld_open))

            card_upd = [json.loads(w[2]) for w in writes if w[0] == "update" and w[1] == "meldungen/goal-ask-goal-demo"]
            q_upd = [json.loads(w[2]) for w in writes if w[0] == "update" and w[1] == "queue/goal-demo"]
            self.assertEqual(card_upd[-1]["status"], "erledigt")
            self.assertEqual(card_upd[-1]["ergebnis"], "auto_resolved")
            self.assertEqual(q_upd[-1]["status"], "watching")
            self.assertEqual(q_upd[-1]["phase"], "idle_green")
            self.assertEqual(q_upd[-1]["consecutive_errors"], 0)

            # 2) Async self-heal (heal.py exit 4) -> phase=working & consecutive_errors=0 while below cap
            writes.clear()
            q_watch = {
                "id": "goal-demo", "mode": "until_done", "status": "watching", "phase": "idle_green",
                "arm": "Ops", "job_key": "demo-goal", "consecutive_errors": 0, "async_heal_waits": 0,
                "max_async_heal_waits": 2, "max_auto_retries": 2,
                "check_cmd": "octo-goal-check demo-goal",
                "next_check_at": "2020-01-01T00:00:00Z",
            }
            def fake_sub(cmd, *a, **kw):
                if str(heal_py) in [str(x) for x in cmd]:
                    return mock.Mock(returncode=4, stdout="supply_started: worker active\n", stderr="")
                return mock.Mock(returncode=1, stdout="Short supply\n", stderr="")

            with mock.patch.object(mod, "OCTO_HOME", tdp), \
                 mock.patch.object(mod, "AUTONOMY_FILE", aut_file), \
                 mock.patch.object(mod, "LEDGER", ledger), \
                 mock.patch.object(mod, "active_stopps", return_value=set()), \
                 mock.patch.object(mod, "tafel", side_effect=fake_tafel), \
                 mock.patch.object(mod, "log_feedback"), \
                 mock.patch.object(mod.subprocess, "run", side_effect=fake_sub):
                self.assertTrue(mod.process_until_done_goal(q_watch, {}))

            q_async = [json.loads(w[2]) for w in writes if w[0] == "update" and w[1] == "queue/goal-demo"][-1]
            self.assertEqual(q_async["phase"], "working")
            self.assertEqual(q_async["consecutive_errors"], 0)
            self.assertEqual(q_async["async_heal_waits"], 1)

            # 3) Once max_async_heal_waits is exhausted, exit 4 is treated as a real error (no silent hiding!)
            writes.clear()
            q_exhausted = dict(q_watch, async_heal_waits=2, iteration=5)
            with mock.patch.object(mod, "OCTO_HOME", tdp), \
                 mock.patch.object(mod, "AUTONOMY_FILE", aut_file), \
                 mock.patch.object(mod, "LEDGER", ledger), \
                 mock.patch.object(mod, "active_stopps", return_value=set()), \
                 mock.patch.object(mod, "tafel", side_effect=fake_tafel), \
                 mock.patch.object(mod, "log_feedback"), \
                 mock.patch.object(mod.subprocess, "run", side_effect=fake_sub):
                self.assertTrue(mod.process_until_done_goal(q_exhausted, {}))

            q_err = [json.loads(w[2]) for w in writes if w[0] == "update" and w[1] == "queue/goal-demo"][-1]
            self.assertEqual(q_err["phase"], "retrying")
            self.assertEqual(q_err["consecutive_errors"], 1)

            # 4) Owner clicking 'ok' resumes immediately (next_check_at == resumed_at, not +15 min)
            writes.clear()
            meld_ok = {"goal-ask-goal-demo": {"id": "goal-ask-goal-demo", "status": "erledigt", "ergebnis": "ok"}}
            with mock.patch.object(mod, "OCTO_HOME", tdp), \
                 mock.patch.object(mod, "AUTONOMY_FILE", aut_file), \
                 mock.patch.object(mod, "LEDGER", ledger), \
                 mock.patch.object(mod, "active_stopps", return_value=set()), \
                 mock.patch.object(mod, "tafel", side_effect=fake_tafel), \
                 mock.patch.object(mod, "log_feedback"):
                self.assertTrue(mod.process_until_done_goal(q_esc, meld_ok))
            q_res = [json.loads(w[2]) for w in writes if w[0] == "update" and w[1] == "queue/goal-demo"][-1]
            self.assertEqual(q_res["status"], "watching")
            self.assertEqual(q_res["next_check_at"], q_res["resumed_at"])

    def test_schedule_view_never_shows_red_error_without_card(self):
        import importlib.machinery
        import importlib.util
        import json
        from unittest import mock

        loader = importlib.machinery.SourceFileLoader("octo_sv_mod", str(REPO / "core/octo-schedule-view"))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        sv = importlib.util.module_from_spec(spec)
        loader.exec_module(sv)

        fake_rows = [
            {"id": "g-retry", "mode": "until_done", "status": "watching", "phase": "retrying", "consecutive_errors": 2, "goal": "Retry Goal", "last_summary": "Retry 2/2"},
            {"id": "g-work", "mode": "until_done", "status": "watching", "phase": "working", "consecutive_errors": 0, "goal": "Async Heal", "last_summary": "Auto-Repair läuft"},
            {"id": "g-esc", "mode": "until_done", "status": "waiting_for_owner", "phase": "escalated", "consecutive_errors": 3, "goal": "Escalated Goal", "last_summary": "Eskaliert"},
            {"id": "g-need", "mode": "until_done", "status": "waiting_for_owner", "phase": "needs_owner", "consecutive_errors": 0, "goal": "Needs Owner", "last_summary": "Entscheidung"},
            {"id": "g-ok", "mode": "until_done", "status": "watching", "phase": "idle_green", "consecutive_errors": 0, "goal": "Green Goal", "last_summary": "Alles grün"},
        ]
        stdout = "\n".join(json.dumps(r) for r in fake_rows) + "\n"
        with mock.patch.object(sv.subprocess, "run", return_value=mock.Mock(returncode=0, stdout=stdout, stderr="")):
            by_id = {g["id"]: g for g in sv.list_goals()}

        # Auto-retrying & async working NEVER show red "fehler" without a card
        self.assertEqual(by_id["g-retry"]["status"], "ok")
        self.assertTrue(by_id["g-retry"]["titel"].startswith("🔵 "))
        self.assertIn("Auto-Repair aktiv", by_id["g-retry"]["zweck"])

        self.assertEqual(by_id["g-work"]["status"], "ok")
        self.assertTrue(by_id["g-work"]["titel"].startswith("🔵 "))

        # ONLY escalated with open card shows red "fehler" + explicit card pointer
        self.assertEqual(by_id["g-esc"]["status"], "fehler")
        self.assertTrue(by_id["g-esc"]["titel"].startswith("🔴 "))
        self.assertIn("Karte auf 1. AKTIONEN", by_id["g-esc"]["zweck"])

        # Needs-owner shows yellow "wartet" + card pointer
        self.assertEqual(by_id["g-need"]["status"], "wartet")
        self.assertTrue(by_id["g-need"]["titel"].startswith("🟡 "))
        self.assertIn("Karte auf 1. AKTIONEN", by_id["g-need"]["zweck"])

        # Healthy green goal
        self.assertEqual(by_id["g-ok"]["status"], "ok")
        self.assertTrue(by_id["g-ok"]["titel"].startswith("🎯 "))

    def test_issue8_button_action_learn_rule_and_unmodified_triage_click(self):
        import importlib.machinery
        import importlib.util
        import json
        from unittest import mock

        loader = importlib.machinery.SourceFileLoader("octo_qw_i8", str(REPO / "core/octo-queue-worker"))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)

        with tempfile.TemporaryDirectory() as td:
            tdp = pathlib.Path(td)
            ledger = octo_kernel.EffectLedger(tdp / "ledger")
            writes: list[tuple[str, str, str]] = []

            def fake_tafel(*args):
                if args and args[0] in ("set", "update"):
                    writes.append((args[0], args[1], args[2] if len(args) > 2 else ""))
                return 0, "", ""

            # 1) button_actions with First-Class learn_rule: executes archive + saves rule immediately under real job_key
            card_ba = {
                "id": "mail-train-msg99",
                "arm": "Inbox",
                "job_key": "inbox-triage",
                "thema": "Promo von Acme GmbH",
                "status": "erledigt",
                "ergebnis": "ja",
                "karte": {
                    "text": "Eingang: promo@example.com",
                    "rule_when": "Marketing-Absender promo@example.com",
                    "rule_then": "Archivieren + Label Agent/FYI",
                    "button_actions": {
                        "ja": {
                            "type": "archive",
                            "label": "Agent/FYI",
                            "learn_rule": True,
                        }
                    },
                },
            }
            with mock.patch.object(mod, "OCTO_HOME", tdp), \
                 mock.patch.object(mod, "LEARNED_RULES_JSON", tdp / "learned_rules.json"), \
                 mock.patch.object(mod, "LEARNED_RULES_FILE", tdp / "learned_rules.md"), \
                 mock.patch.object(mod, "GOLDEN_FILE", tdp / "golden.jsonl"), \
                 mock.patch.object(mod, "AUTONOMY_FILE", tdp / "autonomy.json"), \
                 mock.patch.object(mod, "LEDGER", ledger), \
                 mock.patch.object(mod, "tafel", side_effect=fake_tafel), \
                 mock.patch.object(mod, "archive_mail_thread", return_value="archived_thread(1)+Agent/FYI") as m_arch, \
                 mock.patch.object(mod, "log_feedback"):
                res_ba = mod.process_mail_card(card_ba)

            m_arch.assert_called_once()
            self.assertIn("archived_thread(1)+Agent/FYI", res_ba)
            self.assertIn("rule_saved(1)", res_ba)
            saved = json.loads((tdp / "learned_rules.json").read_text(encoding="utf-8"))
            self.assertEqual(len(saved), 1)
            self.assertEqual(saved[0]["job"], "inbox-triage")
            self.assertEqual(saved[0]["when"], "Marketing-Absender promo@example.com")
            self.assertEqual(saved[0]["then"], "Archivieren + Label Agent/FYI")
            job_rules_writes = [json.loads(w[2]) for w in writes if w[1] == "system/job_rules"]
            self.assertTrue(job_rules_writes, "system/job_rules must be synced")
            self.assertIn("inbox-triage", job_rules_writes[-1]["jobs"])

            # 2) Unmodified Triage click (NO manual edit, NO 'REGEL:' in notiz) MUST still save rule under real job_key!
            card_triage = {
                "id": "mail-train-msg100",
                "arm": "Mail",
                "job_key": "inbox-triage",
                "thema": "Konto-Alert: Login",
                "status": "erledigt",
                "ergebnis": "ja",
                "notiz": "",
                "karte": {
                    "text": "Eingang: security@example.org",
                    "rule_when": "Security-Alerts von security@example.org",
                    "rule_then": "Archivieren + Agent/Admin",
                    "knoepfe": ["ja", "nein"],
                },
            }
            with mock.patch.object(mod, "OCTO_HOME", tdp), \
                 mock.patch.object(mod, "LEARNED_RULES_JSON", tdp / "learned_rules.json"), \
                 mock.patch.object(mod, "LEARNED_RULES_FILE", tdp / "learned_rules.md"), \
                 mock.patch.object(mod, "GOLDEN_FILE", tdp / "golden.jsonl"), \
                 mock.patch.object(mod, "AUTONOMY_FILE", tdp / "autonomy.json"), \
                 mock.patch.object(mod, "LEDGER", ledger), \
                 mock.patch.object(mod, "tafel", side_effect=fake_tafel), \
                 mock.patch.object(mod, "archive_mail_thread", return_value="archived_thread(1)+Agent/Admin"), \
                 mock.patch.object(mod, "log_feedback"):
                res_tr = mod.process_mail_card(card_triage)

            self.assertIn("rule_saved(2)", res_tr)
            saved2 = json.loads((tdp / "learned_rules.json").read_text(encoding="utf-8"))
            self.assertEqual(len(saved2), 2)
            self.assertEqual(saved2[1]["job"], "inbox-triage")
            self.assertEqual(saved2[1]["when"], "Security-Alerts von security@example.org")
            self.assertEqual(saved2[1]["then"], "Archivieren + Agent/Admin")

    def test_issue8_explicit_rule_click1_and_goal_ask_exclusion_and_gate_block(self):
        import importlib.machinery
        import importlib.util
        import json
        from unittest import mock

        # 1) Explicit reversible rule active from click #1, while hard boundaries & emergency stop still hold
        st = {"inbox-triage": {"stage": 1, "streak": 0, "max_stage": 2}}
        self.assertEqual(
            octo_kernel.decide("inbox-triage", "reversible", st, {"inbox-triage": 2}, set(), has_explicit_rule=True).mode,
            "AUTO",
        )
        self.assertEqual(
            octo_kernel.decide("inbox-triage", "external", st, {"inbox-triage": 3}, set(), has_explicit_rule=True).mode,
            "CARD",
        )
        self.assertEqual(
            octo_kernel.decide("inbox-triage", "destructive", st, {"inbox-triage": 3}, set(), has_explicit_rule=True).mode,
            "CARD",
        )
        self.assertEqual(
            octo_kernel.decide("inbox-triage", "reversible", st, {"inbox-triage": 3}, {"all"}, has_explicit_rule=True).mode,
            "DENY",
        )

        # 2) octo-post-card blocks generic goal-ask batch ack cards without button_actions
        pc_loader = importlib.machinery.SourceFileLoader("octo_pc_i8", str(REPO / "core/octo-post-card"))
        pc_spec = importlib.util.spec_from_loader(pc_loader.name, pc_loader)
        pc = importlib.util.module_from_spec(pc_spec)
        pc_loader.exec_module(pc)

        ok_batch, reason_batch = pc.hard_check("goal-ask-inbox", {
            "quelle": "goal-loop",
            "thema": "Entscheidung nötig: Inbox Triage",
            "karte": {"text": "4 neue Mails im Posteingang gefunden", "knoepfe": ["ok", "skip"]},
        })
        self.assertFalse(ok_batch)
        self.assertIn("Sammel-Quittung", reason_batch)

        ok_real, _ = pc.hard_check("mail-train-42", {
            "quelle": "goal-loop",
            "thema": "Rechnung von Acme prüfen",
            "karte": {
                "text": "Rechnung über 49 EUR eingegangen.",
                "knoepfe": ["ja", "nein"],
                "button_actions": {"ja": {"type": "archive", "learn_rule": True}},
            },
        })
        self.assertTrue(ok_real)

        # 3) goal-ask-* ack NEVER inflates autonomy streak AND rc=2 does NOT bypass gate with allow_alarm=True
        qw_loader = importlib.machinery.SourceFileLoader("octo_qw_i8b", str(REPO / "core/octo-queue-worker"))
        qw_spec = importlib.util.spec_from_loader(qw_loader.name, qw_loader)
        qw = importlib.util.module_from_spec(qw_spec)
        qw_loader.exec_module(qw)

        with tempfile.TemporaryDirectory() as td:
            tdp = pathlib.Path(td)
            aut_file = tdp / "autonomy.json"
            aut_file.write_text(json.dumps({"inbox-triage": {"stage": 1, "streak": 0, "human_clean": 0, "learned_rules": 0}}), encoding="utf-8")
            ledger = octo_kernel.EffectLedger(tdp / "ledger")
            writes: list[tuple[str, str, str]] = []

            def fake_tafel(*args):
                if args and args[0] in ("set", "update"):
                    writes.append((args[0], args[1], args[2] if len(args) > 2 else ""))
                return 0, "", ""

            q_wait = {
                "id": "goal-inbox-triage", "job_key": "inbox-triage", "arm": "Inbox",
                "goal": "Inbox Triage", "status": "waiting_for_owner", "phase": "needs_owner",
                "escalation_card_id": "goal-ask-goal-inbox-triage",
                "check_cmd": "octo-goal-check inbox-triage",
            }
            meld_ok = {"goal-ask-goal-inbox-triage": {"id": "goal-ask-goal-inbox-triage", "status": "erledigt", "ergebnis": "ok"}}
            with mock.patch.object(qw, "OCTO_HOME", tdp), \
                 mock.patch.object(qw, "AUTONOMY_FILE", aut_file), \
                 mock.patch.object(qw, "LEDGER", ledger), \
                 mock.patch.object(qw, "active_stopps", return_value=set()), \
                 mock.patch.object(qw, "tafel", side_effect=fake_tafel), \
                 mock.patch.object(qw, "log_feedback"):
                self.assertTrue(qw.process_until_done_goal(q_wait, meld_ok))
            aut_after = json.loads(aut_file.read_text(encoding="utf-8"))["inbox-triage"]
            self.assertEqual(aut_after["streak"], 0)
            self.assertEqual(aut_after["human_clean"], 0)

            # rc=2 must call post_board_card with allow_alarm=False and NOT force-write on BLOCK
            writes.clear()
            q_rc2 = {
                "id": "goal-inbox-triage", "job_key": "inbox-triage", "arm": "Inbox",
                "goal": "Inbox Triage", "status": "watching", "phase": "idle_green",
                "check_cmd": "octo-goal-check inbox-triage",
            }
            post_calls = []

            def fake_post(cid, card, allow_alarm=False):
                post_calls.append((cid, allow_alarm))
                return 2, "BLOCK: Generische Sammel-Quittung"

            with mock.patch.object(qw, "OCTO_HOME", tdp), \
                 mock.patch.object(qw, "AUTONOMY_FILE", aut_file), \
                 mock.patch.object(qw, "LEDGER", ledger), \
                 mock.patch.object(qw, "active_stopps", return_value=set()), \
                 mock.patch.object(qw, "tafel", side_effect=fake_tafel), \
                 mock.patch.object(qw, "post_board_card", side_effect=fake_post), \
                 mock.patch.object(qw, "_whitelisted_goal_argv", return_value=["/bin/true"]), \
                 mock.patch.object(qw.subprocess, "run", return_value=mock.Mock(returncode=2, stdout=json.dumps({"state": "NEEDS_OWNER", "blocking": True, "reason_code": "open_mails", "summary": "3 Mails offen"}), stderr="")), \
                 mock.patch.object(qw, "log_feedback"):
                self.assertTrue(qw.process_until_done_goal(q_rc2, {}))

            self.assertEqual(
                post_calls,
                [("goal-ask-goal-inbox-triage", False), ("goal-ask-goal-inbox-triage", True)],
            )
            fallback_cards = [json.loads(w[2]) for w in writes if w[1] == "meldungen/goal-ask-goal-inbox-triage"]
            self.assertTrue(fallback_cards, "P0 fallback alarm card must prevent silent gate_blocked trap")
            self.assertIn("Gate-Fallback", fallback_cards[-1]["thema"])
            q_after = [json.loads(w[2]) for w in writes if w[1] == "queue/goal-inbox-triage"][-1]
            self.assertEqual(q_after["phase"], "needs_owner")

    def test_issue9_rc2_goal_and_stall_guard_pass_real_gate(self):
        import importlib.machinery
        import importlib.util
        import json
        from unittest import mock

        pc_loader = importlib.machinery.SourceFileLoader("octo_pc_i9", str(REPO / "core/octo-post-card"))
        pc_spec = importlib.util.spec_from_loader(pc_loader.name, pc_loader)
        pc = importlib.util.module_from_spec(pc_spec)
        pc_loader.exec_module(pc)

        qw_loader = importlib.machinery.SourceFileLoader("octo_qw_i9", str(REPO / "core/octo-queue-worker"))
        qw_spec = importlib.util.spec_from_loader(qw_loader.name, qw_loader)
        qw = importlib.util.module_from_spec(qw_spec)
        qw_loader.exec_module(qw)

        with tempfile.TemporaryDirectory() as td:
            tdp = pathlib.Path(td)
            aut_file = tdp / "autonomy.json"
            aut_file.write_text("{}", encoding="utf-8")
            ledger = octo_kernel.EffectLedger(tdp / "ledger")
            writes: list[tuple[str, str, str]] = []

            def fake_tafel(*args):
                if args and args[0] in ("set", "update"):
                    writes.append((args[0], args[1], args[2] if len(args) > 2 else ""))
                return 0, "", ""

            def real_hard_gate(cid, card, allow_alarm=False):
                with mock.patch.object(pc, "GATE_LOG", tdp / "card_gate.log"):
                    verdict, reason, _ = pc.post_card(cid, card, use_ai=False, dry_run=True, allow_alarm=allow_alarm)
                return (0 if verdict != "BLOCK" else 2), f"{verdict}: {reason}"

            # 1) Regular rc=2 goal MUST pass real octo-post-card gate and enter waiting_for_owner/needs_owner
            q_rc2 = {
                "id": "goal-billing-check", "job_key": "billing-check", "arm": "Finance",
                "goal": "Offene Rechnungen prüfen", "status": "watching", "phase": "idle_green",
                "check_cmd": "octo-goal-check billing-check",
            }
            with mock.patch.object(qw, "OCTO_HOME", tdp), \
                 mock.patch.object(qw, "AUTONOMY_FILE", aut_file), \
                 mock.patch.object(qw, "LEDGER", ledger), \
                 mock.patch.object(qw, "active_stopps", return_value=set()), \
                 mock.patch.object(qw, "tafel", side_effect=fake_tafel), \
                 mock.patch.object(qw, "post_board_card", side_effect=real_hard_gate), \
                 mock.patch.object(qw, "_whitelisted_goal_argv", return_value=["/bin/true"]), \
                 mock.patch.object(qw.subprocess, "run", return_value=mock.Mock(returncode=2, stdout=json.dumps({"state": "NEEDS_OWNER", "blocking": True, "reason_code": "unpaid_invoice", "summary": "Rechnung #42 unbezahlt"}), stderr="")), \
                 mock.patch.object(qw, "log_feedback"):
                self.assertTrue(qw.process_until_done_goal(q_rc2, {}))
            q_upd = [json.loads(w[2]) for w in writes if w[1] == "queue/goal-billing-check"][-1]
            self.assertEqual(q_upd["status"], "waiting_for_owner")
            self.assertEqual(q_upd["phase"], "needs_owner")

            # 2) Anti-Exit-0-Lie Stall Guard (max_stagnant_hours) triggers rc=2 -> MUST pass real gate!
            writes.clear()
            q_stall = {
                "id": "goal-outreach", "job_key": "outreach", "arm": "Sales",
                "goal": "Outreach Replies", "status": "watching", "phase": "idle_green",
                "check_cmd": "octo-goal-check outreach",
                "max_stagnant_hours": 12,
                "last_outcome_sig": "0 replies sent",
                "last_outcome_changed_at": "2020-01-01T00:00:00Z",
            }
            with mock.patch.object(qw, "OCTO_HOME", tdp), \
                 mock.patch.object(qw, "AUTONOMY_FILE", aut_file), \
                 mock.patch.object(qw, "LEDGER", ledger), \
                 mock.patch.object(qw, "active_stopps", return_value=set()), \
                 mock.patch.object(qw, "tafel", side_effect=fake_tafel), \
                 mock.patch.object(qw, "post_board_card", side_effect=real_hard_gate), \
                 mock.patch.object(qw, "_whitelisted_goal_argv", return_value=["/bin/true"]), \
                 mock.patch.object(qw.subprocess, "run", return_value=mock.Mock(returncode=3, stdout=json.dumps({"state": "RUNNING", "reason_code": "watching", "summary": "0 replies sent"}), stderr="")), \
                 mock.patch.object(qw, "log_feedback"):
                self.assertTrue(qw.process_until_done_goal(q_stall, {}))
            q_st_upd = [json.loads(w[2]) for w in writes if w[1] == "queue/goal-outreach"][-1]
            self.assertEqual(q_st_upd["status"], "waiting_for_owner")
            self.assertEqual(q_st_upd["phase"], "needs_owner")

    def test_issue9_gmail_connector_honest_ok_false_and_naive_timestamp(self):
        import importlib.machinery
        import importlib.util
        loader = importlib.machinery.SourceFileLoader("octo_cc_i9", str(REPO / "core/octo-connector-check"))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        cc = importlib.util.module_from_spec(spec)
        loader.exec_module(cc)

        st_fail, msg_fail = cc._check_google_oauth("gmail", {"mail_status": {"ok": False, "updated_at": "2026-11-25T09:00:00Z", "note": "OAuth revoked"}})
        self.assertEqual(st_fail, "red")
        self.assertIn("OAuth revoked", msg_fail)

        # Naive local timestamp >24h old must NOT raise TypeError into fake "green"!
        st_old, msg_old = cc._check_google_oauth("gmail", {"mail_status": {"ok": True, "updated_at": "2020-01-01 08:00"}})
        self.assertEqual(st_old, "yellow")
        self.assertIn("Letzter Sync vor", msg_old)

        # Unparseable timestamp must return yellow, NEVER green
        st_bad, _ = cc._check_google_oauth("gmail", {"mail_status": {"ok": True, "updated_at": "not-a-date"}})
        self.assertEqual(st_bad, "yellow")

    def test_issue9_long_rules_word_boundary_and_dynamic_job_rules_sync(self):
        import json
        with tempfile.TemporaryDirectory() as td:
            tdp = pathlib.Path(td)
            long_then = " ".join(f"wort{i}" for i in range(60))  # ~400 chars
            rules, w, t = octo_kernel.save_learned_rule_locked(
                tdp / "learned_rules.json",
                tdp / "learned_rules.md",
                "inbox-triage",
                "Absender sendet monatliche Abrechnung mit PDF Anhang",
                long_then,
                org_name="TestOrg",
            )
            self.assertEqual(t, long_then, "400-char rule must NOT be truncated")
            too_long = " ".join(f"longword{i}" for i in range(100))  # >1000 chars
            cut = octo_kernel.truncate_at_word(too_long, 600)
            self.assertLessEqual(len(cut), 600)
            self.assertTrue(cut.endswith("…"))
            self.assertNotIn("longwor…", cut, "Must break at word boundary, never mid-word")

            payload = octo_kernel.build_job_rules_payload(rules, {"ops": {"auto": "a", "click": "c", "sources": []}})
            self.assertIn("ops", payload["jobs"])
            self.assertIn("inbox-triage", payload["jobs"], "Dynamic job keys must be preserved in system/job_rules")

    def test_issue9_board_app_blocks_case_bypass_and_promotion_verified(self):
        # Verify static guard in board/app.py blocks promotion_verified and ALL status/ergebnis/karte mutations on signed cards
        app_src = (REPO / "board/app.py").read_text(encoding="utf-8")
        self.assertIn('"promotion_verified" in body', app_src)
        self.assertIn('"signiert" in body', app_src)
        self.assertIn('request.method == "PUT" or not is_explicit_reject', app_src)

    def test_issue8_octo_mail_cli_capabilities_and_hard_boundaries(self):
        import os
        import subprocess
        mail_bin = REPO / "core/octo-mail"
        self.assertTrue(mail_bin.is_file(), "core/octo-mail must exist in octo-oss")
        self.assertTrue(os.access(mail_bin, os.X_OK), "core/octo-mail must be executable")
        r_help = subprocess.run([sys.executable, str(mail_bin), "--help"], capture_output=True, text=True, check=False)
        self.assertEqual(r_help.returncode, 0)
        for subcmd in ("labels", "list", "read", "label", "draft"):
            self.assertIn(subcmd, r_help.stdout)
        for forbidden in ("send", "delete", "trash"):
            r_bad = subprocess.run([sys.executable, str(mail_bin), forbidden], capture_output=True, text=True, check=False)
            self.assertNotEqual(r_bad.returncode, 0, f"octo-mail must NEVER support '{forbidden}'")

    def test_issue10_vm_chrome_hard_boundaries_shadow_dom_allowlist_and_stop(self):
        import importlib.machinery
        import importlib.util
        import json
        import re
        from unittest import mock

        # 1) background.js: Unicode word boundaries, umlaut "überweisen", press Enter guard & Shadow-DOM deep lookup
        bg_src = (REPO / "modules/chrome-bridge/vm-extension/background.js").read_text(encoding="utf-8")
        m_rx = re.search(r"const HARD_BOUNDARY_RX = /(.*)/([a-z]+);", bg_src)
        self.assertIsNotNone(m_rx, "HARD_BOUNDARY_RX must exist in background.js")
        js_pat, js_flags = m_rx.group(1), m_rx.group(2)
        self.assertIn("u", js_flags, "HARD_BOUNDARY_RX must use Unicode flag 'u'")
        self.assertIn('new RegExp(hardRxSource, "iu")', bg_src)
        self.assertIn("findByOctoIdDeep", bg_src)
        self.assertIn('key.toLowerCase() === "enter"', bg_src)
        # Verify the exact word group matches German umlauts & external send/order verbs via Python Unicode \w
        py_pat = js_pat.replace(r"[\p{L}\p{N}]", r"[^\W_]")
        rx = re.compile(py_pat, re.I)
        for blocked_lbl in (
            "Jetzt überweisen",
            "Konto löschen",
            "Nachricht senden",
            "Formular abschicken",
            "Jetzt bestellen",
            "Beitrag veröffentlichen",
            "Vertrag kündigen",
        ):
            self.assertIsNotNone(rx.search(blocked_lbl), f"Hard boundary MUST match {blocked_lbl!r}")
        for safe_lbl in ("Weiter", "Details anzeigen", "Tab wechseln"):
            self.assertIsNone(rx.search(safe_lbl), f"Safe label must not trigger hard boundary: {safe_lbl!r}")

        # 2) octo-vm-chrome-bridge: _load_effective_allowlist merges connectors.json (used in BOTH startup & /poll)
        br_loader = importlib.machinery.SourceFileLoader("octo_vm_br_i10", str(REPO / "core/octo-vm-chrome-bridge"))
        br_spec = importlib.util.spec_from_loader(br_loader.name, br_loader)
        br = importlib.util.module_from_spec(br_spec)
        with tempfile.TemporaryDirectory() as td:
            tdp = pathlib.Path(td)
            cfg_d = tdp / "cfg"
            cfg_d.mkdir()
            (cfg_d / "vm-chrome-allowlist.json").write_text(json.dumps({"allowlist": ["example.com"]}), encoding="utf-8")
            (cfg_d / "connectors.json").write_text(json.dumps({
                "connectors": [{"id": "portal1", "login_url": "https://portal.custom.example/login"}]
            }), encoding="utf-8")
            rt_ext = tdp / "rt-ext"
            with mock.patch.dict("os.environ", {"OCTO_CONFIG_DIR": str(cfg_d), "OCTO_VM_EXT_DIR": str(rt_ext)}):
                br_loader.exec_module(br)
                al = br._load_effective_allowlist()
            self.assertIn("example.com", al)
            self.assertIn("portal.custom.example", al)
            self.assertTrue((rt_ext / "vm_config.json").is_file(), "Runtime vm_config.json must be written outside git repo")
            self.assertIn("hmac.compare_digest", (REPO / "core/octo-vm-chrome-bridge").read_text(encoding="utf-8"))

        # 3) octo-chrome-run: fail-closed NOT-AUS + strict no-tools settings
        cr_loader = importlib.machinery.SourceFileLoader("octo_cr_i10", str(REPO / "core/octo-chrome-run"))
        cr_spec = importlib.util.spec_from_loader(cr_loader.name, cr_loader)
        cr = importlib.util.module_from_spec(cr_spec)
        cr_loader.exec_module(cr)

        with tempfile.TemporaryDirectory() as td:
            cfg_p = pathlib.Path(td) / "cfg.json"
            cfg_p.write_text("{}", encoding="utf-8")
            with mock.patch.dict("os.environ", {"OCTO_CONFIG": str(cfg_p)}), \
                 mock.patch.object(cr.subprocess, "run", return_value=mock.Mock(returncode=0, stdout='{"name":"all","aktiv":true}\n', stderr="")):
                stopped, reason = cr._check_emergency_stop()
            self.assertTrue(stopped)
            self.assertIn("NOT-AUS", reason)

            with mock.patch.dict("os.environ", {"OCTO_CONFIG": str(cfg_p)}), \
                 mock.patch.object(cr.subprocess, "run", return_value=mock.Mock(returncode=1, stdout="", stderr="err")):
                stopped_fc, _ = cr._check_emergency_stop()
            self.assertTrue(stopped_fc, "Must fail closed when stopps/* cannot be read")

        self.assertEqual(cr.NO_TOOLS_SETTINGS["permissions"]["allow"], [])
        self.assertIn("command(*)", cr.NO_TOOLS_SETTINGS["permissions"]["deny"])

    def test_issue11_multi_user_deploy_setup_thread_and_clean_connector_check(self):
        import importlib.machinery
        import importlib.util
        import io
        import json
        import urllib.error
        from unittest import mock

        # 1) board/deploy.sh space-separates allowed_emails & board/app.py splits on whitespace/comma + exposes /api/health
        dep_src = (REPO / "board/deploy.sh").read_text(encoding="utf-8")
        self.assertIn("' '.join", dep_src)
        app_src = (REPO / "board/app.py").read_text(encoding="utf-8")
        self.assertIn('re.split(r"[\\s,]+", os.environ.get("ALLOWED_EMAILS"', app_src)
        self.assertIn('@app.route("/api/health")', app_src)
        self.assertIn('@app.route("/readyz")', app_src)

        # 2) core/octo-connector-check has zero hardcoded owner-workspace path or cross-instance glob
        cc_src = (REPO / "core/octo-connector-check").read_text(encoding="utf-8")
        self.assertNotIn('.glob(".config/octo-*/meeting-bot.env")', cc_src)
        self.assertNotIn('/ "proj' + 'ects" / "octo"', cc_src)

        # 3) octo-mail thread (1 API call), <style>/<script> HTML strip & 401 auto-refresh retry
        ml_loader = importlib.machinery.SourceFileLoader("octo_mail_i11", str(REPO / "core/octo-mail"))
        ml_spec = importlib.util.spec_from_loader(ml_loader.name, ml_loader)
        ml = importlib.util.module_from_spec(ml_spec)
        ml_loader.exec_module(ml)

        import base64
        html_raw = "<style>body{color:red}</style><script>alert(1)</script><p>Hallo Welt</p>"
        b64_html = base64.urlsafe_b64encode(html_raw.encode("utf-8")).decode("ascii")
        cleaned = ml._extract_body({"mimeType": "text/html", "body": {"data": b64_html}})
        self.assertEqual(cleaned, "Hallo Welt")

        # Test 401 triggers exactly one force_refresh=True retry
        tok_calls = []
        def fake_get_tok(*, force_refresh=False):
            tok_calls.append(force_refresh)
            return "fresh-tok" if force_refresh else "stale-tok"

        req_attempts = {"n": 0}
        class FakeResp:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self): return json.dumps({"messages": [{"id": "m1", "threadId": "t1", "labelIds": ["INBOX"]}]}).encode("utf-8")

        def fake_urlopen(req, timeout=20):
            req_attempts["n"] += 1
            if req_attempts["n"] == 1:
                raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, io.BytesIO(b"expired"))
            return FakeResp()

        with mock.patch.object(ml, "get_access_token", side_effect=fake_get_tok), \
             mock.patch.object(ml.urllib.request, "urlopen", side_effect=fake_urlopen):
            res_thr = ml.api("/threads/t1?format=minimal")
        self.assertEqual(tok_calls, [False, True])
        self.assertEqual(res_thr["messages"][0]["id"], "m1")

        # 4) octo-queue-worker archive_mail_thread uses 1-call `octo-mail thread <tid>` instead of N+1 `list`
        qw_loader = importlib.machinery.SourceFileLoader("octo_qw_i11", str(REPO / "core/octo-queue-worker"))
        qw_spec = importlib.util.spec_from_loader(qw_loader.name, qw_loader)
        qw = importlib.util.module_from_spec(qw_spec)
        qw_loader.exec_module(qw)

        sub_cmds = []
        def fake_mail_sub(cmd, **kw):
            sub_cmds.append(cmd)
            if len(cmd) >= 2 and cmd[1] == "thread":
                return mock.Mock(returncode=0, stdout=json.dumps([
                    {"id": "m1", "threadId": "t1", "labelIds": ["INBOX"]},
                    {"id": "m2", "threadId": "t1", "labelIds": ["SENT"]},
                ]), stderr="")
            return mock.Mock(returncode=0, stdout="{}", stderr="")

        with mock.patch.object(qw, "active_stopps", return_value=set()), \
             mock.patch.object(qw.subprocess, "run", side_effect=fake_mail_sub):
            res_arch = qw.archive_mail_thread("m1", label="Agent/FYI", thread_id="t1")
        self.assertEqual(res_arch, "archived_thread(1)+Agent/FYI")
        self.assertEqual(sub_cmds[0][1:3], ["thread", "t1"])
        self.assertFalse(any(len(c) > 1 and c[1] == "list" for c in sub_cmds))

        # 5) octo-setup: doctor checks octo-queue-worker.service Result & init sets 0600 + grant-roles.sh
        setup_src = (REPO / "core/octo-setup").read_text(encoding="utf-8")
        self.assertIn("os.chmod(out_cfg, 0o600)", setup_src)
        self.assertIn("grant-roles.sh", setup_src)
        self.assertIn("octo-queue-worker.service", setup_src)
        self.assertIn("Result,ExecMainStatus", setup_src)
        self.assertIn("cmd_doctor(argparse.Namespace(fix=False, instance=", setup_src)

    def test_shared_stt_engine_and_resilient_dictation(self):
        import glob
        import os
        import shutil
        import subprocess

        # 1) Core wiring checks across Octo-OSS board
        app_src = (REPO / "board/app.py").read_text(encoding="utf-8")
        self.assertIn('@app.route("/stt.js")', app_src)
        self.assertIn('@app.route("/api/stt-diag", methods=["POST"])', app_src)
        self.assertIn('f"https://{DG_HOST}/v1/auth/grant"', app_src)
        self.assertIn('"ttl_seconds": 30', app_src)
        self.assertIn("_ALLOWED_DG_HOSTS", app_src)

        dep_src = (REPO / "board/deploy.sh").read_text(encoding="utf-8")
        self.assertIn("DEPLOY_REGION=$REGION", dep_src)
        self.assertIn("DEEPGRAM_HOST=$DGHOST", dep_src)

        for rel in ("board/static/board.html", "board/static/meeting.html"):
            txt = (REPO / rel).read_text(encoding="utf-8")
            self.assertIn("window.OctoSTT.createSession", txt, f"{rel} must use shared OctoSTT")
        meeting_src = (REPO / "board/static/meeting.html").read_text(encoding="utf-8")
        self.assertIn("if (!micActive) {", meeting_src)

        # 2) Behavioral JS regression tests against board/static/stt.js (R1-R5 + all P0/P1s)
        node_bin = shutil.which("node")
        if not node_bin:
            cands = sorted(glob.glob(os.path.expanduser("~/.nvm/versions/node/*/bin/node")))
            if cands:
                node_bin = cands[-1]
        if not node_bin:
            self.skipTest("node binary not installed in this environment")

        stt_path = REPO / "board/static/stt.js"
        chk = subprocess.run([node_bin, "--check", str(stt_path)], capture_output=True, text=True)
        self.assertEqual(chk.returncode, 0, f"stt.js syntax error: {chk.stderr}")

        harness = r"""
const assert = require("assert");
const fs = require("fs");
const vm = require("vm");

const code = fs.readFileSync(process.argv[1], "utf8");

function makeEnv(opts = {}) {
  const sockets = [];
  const recorders = [];
  const streams = [];
  const diagCalls = [];
  let tokenCalls = 0;
  let activeIntervals = 0;
  const realSetInterval = setInterval;
  const realClearInterval = clearInterval;

  class FakeTrack {
    constructor() { this.readyState = "live"; this.muted = false; this.stopped = false; }
    stop() { this.stopped = true; this.readyState = "ended"; }
  }
  class FakeStream {
    constructor() { this.track = new FakeTrack(); streams.push(this); }
    getAudioTracks() { return [this.track]; }
    getTracks() { return [this.track]; }
  }
  class FakeMediaRecorder {
    static isTypeSupported(mt) { return mt === "audio/webm;codecs=opus"; }
    constructor(stream, o) {
      this.stream = stream; this.mimeType = (o && o.mimeType) || "";
      this.state = "inactive"; this.requested = 0;
      recorders.push(this);
    }
    start(ms) { this.state = "recording"; this.timeslice = ms; }
    requestData() { this.requested += 1; }
    stop() {
      this.state = "inactive";
      if (opts.emitFinalChunkOnStop && this.ondataavailable) {
        this.ondataavailable({ data: { size: 77, finalFlush: true } });
      }
      if (this.onstop) this.onstop();
    }
    emitChunk(size = 128) {
      if (this.ondataavailable) this.ondataavailable({ data: { size } });
    }
  }
  class FakeWebSocket {
    constructor(url, protocols) {
      this.url = url; this.protocols = protocols;
      this.readyState = 0; this.sent = [];
      sockets.push(this);
      setTimeout(() => {
        if (this.readyState === 3) return;
        if (opts.failFirstEuHandshake && sockets.length === 1 && url.includes("api.eu.deepgram.com")) {
          this.readyState = 3;
          if (this.onclose) this.onclose({ code: 1006, reason: "" });
          return;
        }
        this.readyState = 1;
        if (this.onopen) this.onopen();
      }, opts.wsOpenDelayMs || 5);
    }
    send(data) {
      this.sent.push(data);
      if (opts.flushTranscriptOnCloseStream && typeof data === "string" && data.includes("CloseStream")) {
        setTimeout(() => {
          if (this.onmessage) {
            this.onmessage({ data: JSON.stringify({
              type: "Results", is_final: true,
              channel: { alternatives: [{ transcript: "letzter satz" }] }
            }) });
          }
          setTimeout(() => this.close(1000, ""), 10);
        }, 15);
      }
    }
    close(code = 1000, reason = "") {
      if (this.readyState === 3) return;
      this.readyState = 3;
      if (this.onclose) this.onclose({ code, reason });
    }
  }

  class FakeAbortController {
    constructor() { this.signal = { aborted: false, listeners: [] }; }
    abort() {
      this.signal.aborted = true;
      this.signal.listeners.forEach((fn) => fn());
    }
  }

  const sandbox = {
    URLSearchParams, Date, Math, JSON, String, Number, Boolean, Array, Object, Set, Error, Promise,
    setTimeout, clearTimeout,
    AbortController: FakeAbortController,
    setInterval(fn, ms) { activeIntervals += 1; return realSetInterval(fn, ms); },
    clearInterval(id) { if (id) activeIntervals = Math.max(0, activeIntervals - 1); return realClearInterval(id); },
    MediaRecorder: FakeMediaRecorder,
    WebSocket: FakeWebSocket,
    navigator: {
      mediaDevices: {
        async getUserMedia() {
          if (opts.gumDelayMs) await new Promise((r) => setTimeout(r, opts.gumDelayMs));
          return new FakeStream();
        }
      }
    },
    async fetch(url, init) {
      if (String(url).includes("/api/stt-diag")) {
        diagCalls.push(JSON.parse(init.body));
        return { ok: true, status: 200, async json() { return { ok: true }; } };
      }
      tokenCalls += 1;
      if (opts.hangTokenFetch) {
        return await new Promise((_, reject) => {
          if (init && init.signal) {
            init.signal.listeners.push(() => {
              const e = new Error("aborted"); e.name = "AbortError"; reject(e);
            });
          }
        });
      }
      if (opts.tokenDelayMs) await new Promise((r) => setTimeout(r, opts.tokenDelayMs));
      return {
        ok: true, status: 200,
        async json() {
          return { token: "tok-" + tokenCalls, ws_url: opts.wsUrl || "wss://api.eu.deepgram.com/v1/listen" };
        }
      };
    }
  };
  sandbox.window = sandbox;
  sandbox.globalThis = sandbox;
  vm.runInNewContext(code, sandbox);
  return {
    OctoSTT: sandbox.OctoSTT,
    sockets, recorders, streams, diagCalls,
    getTokenCalls: () => tokenCalls,
    getActiveIntervals: () => activeIntervals
  };
}

const wait = (ms) => new Promise((r) => setTimeout(r, ms));

(async () => {
  // R1 (P0): Double-click during connecting -> isActive() is immediately true, 2nd start() is no-op, 1 socket only
  {
    const env = makeEnv({ tokenDelayMs: 40, gumDelayMs: 40 });
    const s = env.OctoSTT.createSession({});
    s.start();
    assert.strictEqual(s.isActive(), true, "R1: must be active immediately during connecting");
    s.start(); // duplicate click must not spawn 2nd session
    await wait(90);
    assert.strictEqual(env.sockets.length, 1, "R1: exactly 1 socket after double start");
    assert.strictEqual(env.recorders.length, 1, "R1: exactly 1 recorder after double start");
    s.destroy();
    assert.strictEqual(env.getActiveIntervals(), 0);
  }

  // R2 (P1): stop() while getUserMedia is pending -> newly acquired track is stopped immediately (no mic leak)
  {
    const env = makeEnv({ gumDelayMs: 60, tokenDelayMs: 10 });
    const s = env.OctoSTT.createSession({});
    s.start();
    await wait(15);
    s.stop();
    await wait(80);
    assert.strictEqual(env.streams.length, 1);
    assert.strictEqual(env.streams[0].track.stopped, true, "R2: track resolved after stop() must be stopped");
    assert.strictEqual(env.sockets.length, 0, "R2: no socket opened after stop()");
  }

  // R2b (P1): stop() while custom getStream() callback is pending -> newly acquired track MUST also be stopped
  {
    const env = makeEnv({ tokenDelayMs: 10 });
    let acquiredTrack = null;
    const s = env.OctoSTT.createSession({
      getStream: async () => {
        await wait(60);
        acquiredTrack = { readyState: "live", muted: false, stopped: false, stop() { this.stopped = true; this.readyState = "ended"; } };
        return { getAudioTracks: () => [acquiredTrack], getTracks: () => [acquiredTrack] };
      }
    });
    s.start();
    await wait(15);
    s.stop();
    await wait(80);
    assert.ok(acquiredTrack, "R2b: custom getStream resolved");
    assert.strictEqual(acquiredTrack.stopped, true, "R2b: track from custom getStream after stop() must be stopped");
    assert.strictEqual(env.sockets.length, 0);
  }

  // R3 (P1): Graceful stop flushes final MediaRecorder chunk AND delivers final CloseStream transcript
  {
    const env = makeEnv({ emitFinalChunkOnStop: true, flushTranscriptOnCloseStream: true });
    const finals = [];
    const s = env.OctoSTT.createSession({
      onTranscript: (t) => { if (t.isFinal) finals.push(t.text); }
    });
    s.start();
    await wait(25);
    s.stop();
    await wait(60);
    const sent = env.sockets[0].sent;
    const chunkIdx = sent.findIndex((x) => x && x.finalFlush);
    const closeIdx = sent.findIndex((x) => typeof x === "string" && x.includes("CloseStream"));
    assert.ok(chunkIdx >= 0 && closeIdx > chunkIdx, "R3: final audio chunk must be sent BEFORE CloseStream");
    assert.deepStrictEqual(finals, ["letzter satz"], "R3: final CloseStream transcript must not be dropped");
    assert.strictEqual(env.getActiveIntervals(), 0);
  }

  // R4 (P0): Upstream Deepgram freeze (chunks flowing, 0 server messages) -> caught as dg_silent + diag logged
  {
    const env = makeEnv();
    const states = [];
    const s = env.OctoSTT.createSession({
      maxReconnects: 0,
      dgSilentFailMs: 100,
      stallWarnMs: 5000,
      stallFailMs: 9000,
      onState: (st, d) => states.push([st, d])
    });
    s.start();
    await wait(25);
    // Keep audio chunks flowing while Deepgram sends ZERO messages
    const pump = setInterval(() => { if (env.recorders[0]) env.recorders[0].emitChunk(200); }, 250);
    await wait(2200);
    clearInterval(pump);
    const errEv = states.find(([st]) => st === "error");
    assert.ok(errEv, "R4: upstream Deepgram freeze must emit loud error");
    assert.strictEqual(errEv[1].code, "dg_silent");
    assert.ok(env.diagCalls.length >= 1 && env.diagCalls[0].code === "dg_silent", "R4: diag beacon recorded");
    assert.strictEqual(env.getActiveIntervals(), 0);
  }

  // R5 (P2): Warning state clears back to listening once audio chunks resume
  {
    const env = makeEnv();
    const states = [];
    const s = env.OctoSTT.createSession({
      stallWarnMs: 50,
      stallFailMs: 9000,
      dgSilentFailMs: 9000,
      onState: (st, d) => states.push([st, d])
    });
    s.start();
    await wait(2150); // triggers stallWarnMs
    assert.ok(states.some(([st, d]) => st === "warn" && d.code === "audio_stall_check"));
    env.recorders[0].emitChunk(256);
    assert.ok(states.some(([st, d]) => st === "listening" && d.recoveredFromWarn === true), "R5: warn must recover to listening");
    s.destroy();
  }

  // P1 #5: No silent EU->US data residency downgrade by default; and even with opt-in, never after openedOnce
  {
    const env = makeEnv({ failFirstEuHandshake: true });
    const states = [];
    const s = env.OctoSTT.createSession({
      allowRegionFallback: false,
      maxReconnects: 0,
      onState: (st, d) => states.push([st, d])
    });
    s.start();
    await wait(40);
    assert.strictEqual(env.sockets.length, 1);
    assert.ok(env.sockets[0].url.startsWith("wss://api.eu.deepgram.com/v1/listen"));
    assert.ok(states.some(([st]) => st === "error"), "EU handshake fail must NOT silently switch to US by default");
  }

  // P1 #9: Sliding-window drop cap prevents infinite reconnect loops even if reconnects receive messages
  {
    const env = makeEnv();
    const states = [];
    const s = env.OctoSTT.createSession({
      maxReconnects: 2,
      maxDropsInWindow: 2,
      dropWindowMs: 60000,
      reconnectDelayMs: 10,
      onState: (st, d) => states.push([st, d])
    });
    s.start();
    await wait(25);
    // Drop 1 -> reconnects, receives 3 msgs (resets consecutive streak)
    env.sockets[0].close(1011, "t1");
    await wait(40);
    for (let i = 0; i < 3; i++) env.sockets[1].onmessage({ data: JSON.stringify({ type: "Results", is_final: false, channel: { alternatives: [{ transcript: "" }] } }) });
    // Drop 2 -> reconnects (window count = 2 <= 2)
    env.sockets[1].close(1011, "t2");
    await wait(40);
    for (let i = 0; i < 3; i++) env.sockets[2].onmessage({ data: JSON.stringify({ type: "Results", is_final: false, channel: { alternatives: [{ transcript: "" }] } }) });
    // Drop 3 -> exceeds maxDropsInWindow (3 > 2) -> MUST fail loudly!
    env.sockets[2].close(1011, "t3");
    await wait(30);
    const errEv = states.find(([st]) => st === "error");
    assert.ok(errEv && errEv[1].reason.includes("3 drops"), "P1 #9: sliding window must stop chronic reconnect loops");
    assert.strictEqual(env.getActiveIntervals(), 0);
  }

  // P2 #13: Hanging token fetch aborts cleanly via fetchTimeoutMs
  {
    const env = makeEnv({ hangTokenFetch: true });
    const states = [];
    const s = env.OctoSTT.createSession({
      fetchTimeoutMs: 60,
      maxReconnects: 0,
      onState: (st, d) => states.push([st, d])
    });
    s.start();
    await wait(120);
    const errEv = states.find(([st]) => st === "error");
    assert.ok(errEv && errEv[1].code === "token_timeout", "P2 #13: hanging token fetch must abort");
  }

  console.log("ALL_STT_REGRESSION_TESTS_OK");
})().catch((e) => { console.error(e); process.exit(1); });
"""
        res = subprocess.run([node_bin, "-e", harness, str(stt_path)], capture_output=True, text=True, timeout=20)
        self.assertEqual(res.returncode, 0, f"stt.js regression tests failed:\nSTDOUT: {res.stdout}\nSTDERR: {res.stderr}")
        self.assertIn("ALL_STT_REGRESSION_TESTS_OK", res.stdout)

    def test_issue12_chrome_bridge_react_fill_and_verification(self):
        import glob
        import os
        import shutil
        import subprocess

        vm_bg = REPO / "modules/chrome-bridge/vm-extension/background.js"
        ext_ab = REPO / "modules/chrome-bridge/extension/agent_bridge.js"
        ctl_src = (REPO / "core/octo-chrome-ctl").read_text(encoding="utf-8")
        self.assertIn('"native-fill"', ctl_src)

        node_bin = shutil.which("node")
        if not node_bin:
            cands = sorted(glob.glob(os.path.expanduser("~/.nvm/versions/node/*/bin/node")))
            if cands:
                node_bin = cands[-1]
        if not node_bin:
            self.skipTest("node binary not installed in this environment")

        for js_file in (vm_bg, ext_ab):
            chk = subprocess.run([node_bin, "--check", str(js_file)], capture_output=True, text=True)
            self.assertEqual(chk.returncode, 0, f"{js_file.name} syntax error: {chk.stderr}")

        harness = r"""
const assert = require("assert");
const fs = require("fs");
const vm = require("vm");

const vmBgCode = fs.readFileSync(process.argv[1], "utf8");
const extAbCode = fs.readFileSync(process.argv[2], "utf8");

function makeReactDom() {
  class BaseEl {
    constructor(tag, id, attrs = {}) {
      this.tagName = tag.toUpperCase();
      this._attrs = Object.assign({ "data-octo-id": id }, attrs);
      this._nativeValue = attrs.value || "";
      this._events = [];
      this.focused = false;
    }
    getAttribute(k) { return this._attrs[k] ?? null; }
    scrollIntoView() {}
    focus() { this.focused = true; }
    getBoundingClientRect() { return { left: 10, top: 20, width: 100, height: 30 }; }
    dispatchEvent(ev) {
      this._events.push(ev.type);
      if (this._onEvent) this._onEvent(ev);
      return true;
    }
  }
  class HTMLInputElement extends BaseEl {}
  Object.defineProperty(HTMLInputElement.prototype, "value", {
    configurable: true,
    get() { return this._nativeValue; },
    set(v) { this._nativeValue = String(v); }
  });
  class HTMLTextAreaElement extends BaseEl {}
  Object.defineProperty(HTMLTextAreaElement.prototype, "value", {
    configurable: true,
    get() { return this._nativeValue; },
    set(v) { this._nativeValue = String(v); }
  });
  class HTMLSelectElement extends BaseEl {
    constructor(id, options) {
      super("select", id, { value: options[0].value });
      this.options = options;
    }
  }
  Object.defineProperty(HTMLSelectElement.prototype, "value", {
    configurable: true,
    get() { return this._nativeValue; },
    set(v) {
      if (this.options.some((o) => o.value === String(v))) this._nativeValue = String(v);
    }
  });

  // React 16-19 controlled input: instance value setter silently syncs _valueTracker
  // so direct `el.value = x` hides the change from React! Only native prototype setter triggers React onChange.
  function makeReactControlled(el, opts = {}) {
    let tracked = el._nativeValue;
    let reactState = el._nativeValue;
    el._valueTracker = {
      getValue: () => tracked,
      setValue: (v) => { tracked = String(v); }
    };
    Object.defineProperty(el, "value", {
      configurable: true,
      get() { return this._nativeValue; },
      set(v) {
        this._nativeValue = String(v);
        tracked = String(v); // React's overridden instance setter swallows change!
      }
    });
    el._onEvent = (ev) => {
      if (ev.type === "input" || ev.type === "change") {
        if (opts.rejectSynthetic) {
          // Simulates masked/Formik field that resets value on next React render unless CDP typed it
          setTimeout(() => { el._nativeValue = reactState; }, 15);
          return;
        }
        if (el._nativeValue !== tracked) {
          tracked = el._nativeValue;
          reactState = el._nativeValue;
        } else {
          // React ignored change -> next render snaps back to previous state
          setTimeout(() => { el._nativeValue = reactState; }, 15);
        }
      }
    };
    el._acceptCdpText = (txt) => {
      if (opts.rejectAlways) return;
      const formatted = opts.phoneMask ? ("+39 " + txt.replace(/^\+?39/, "").trim()) : txt;
      el._nativeValue = formatted;
      tracked = formatted;
      reactState = formatted;
    };
    return el;
  }

  const els = {
    o1: makeReactControlled(new HTMLInputElement("input", "o1", { type: "text" })),
    o2: makeReactControlled(new HTMLTextAreaElement("textarea", "o2")),
    o3: makeReactControlled(new HTMLSelectElement("o3", [{ value: "DE", text: "Deutschland" }, { value: "IT", text: "Italia" }])),
    o4: makeReactControlled(new HTMLInputElement("input", "o4", { type: "tel", value: "+39" }), { rejectSynthetic: true, phoneMask: true }),
    o5: makeReactControlled(new HTMLInputElement("input", "o5", { type: "text", value: "" }), { rejectSynthetic: true, rejectAlways: true }),
    o6: new HTMLInputElement("input", "o6", { type: "password" }),
  };

  const document = {
    querySelector(sel) {
      const m = sel.match(/data-octo-id="([^"]+)"/);
      return m ? (els[m[1]] || null) : null;
    },
    querySelectorAll() { return []; }
  };

  class FakeEvent { constructor(type, init) { this.type = type; Object.assign(this, init || {}); } }
  return {
    els, document,
    HTMLInputElement, HTMLTextAreaElement, HTMLSelectElement,
    Event: FakeEvent, InputEvent: FakeEvent, FocusEvent: FakeEvent, KeyboardEvent: FakeEvent,
    CSS: { escape: (s) => String(s) }
  };
}

(async () => {
  // --- Part 1: Test VM Extension (background.js: domActionFn + handleCmd + CDP nativeFillTab fallback) ---
  {
    const dom = makeReactDom();
    const cdpCalls = [];
    let activeEl = null;
    const origFocus = dom.els.o4.focus.bind(dom.els.o4);
    Object.values(dom.els).forEach((el) => {
      const f = el.focus.bind(el);
      el.focus = () => { activeEl = el; f(); };
    });

    const sandbox = Object.assign({
      URL, Set, Array, Object, String, Number, Boolean, JSON, Math, Date, RegExp, Error, Promise,
      setTimeout, clearTimeout,
      fetch: async () => ({ ok: false }),
      chrome: {
        alarms: { create() {}, onAlarm: { addListener() {} } },
        runtime: { getURL: () => "", onStartup: { addListener() {} }, onInstalled: { addListener() {} } },
        tabs: {
          async query() { return [{ id: 1, active: true, url: "https://example.test/form", title: "Form" }]; },
          async get() { return { id: 1, active: true, url: "https://example.test/form", title: "Form" }; }
        },
        scripting: {
          async executeScript({ func, args = [] }) {
            if (func.name === "domSnapshotFn") return [{ result: { url: "https://example.test/form", elements: [] } }];
            return [{ result: func(...args) }];
          }
        },
        debugger: {
          async attach() { cdpCalls.push("attach"); },
          async detach() { cdpCalls.push("detach"); },
          async sendCommand(_dbg, method, params) {
            cdpCalls.push(method);
            if (method === "Input.insertText" && activeEl && activeEl._acceptCdpText) {
              activeEl._acceptCdpText(params.text);
            }
          }
        }
      }
    }, dom);
    sandbox.window = sandbox;
    // Strip trailing auto pollLoop() so it stays deterministic in VM
    const cleanBg = vmBgCode.replace(/pollLoop\(\);\s*$/, "");
    vm.runInNewContext(cleanBg + "\nCFG.allowlist=['example.test']; globalThis.__handleCmd = handleCmd;", sandbox);

    // 1) React controlled <input> works via native prototype setter (no CDP needed)
    const r1 = await sandbox.__handleCmd({ type: "fill", id: "o1", value: "Max Mustermann" });
    assert.strictEqual(r1.ok, true, "React input fill must succeed: " + JSON.stringify(r1));
    assert.strictEqual(r1.steps[0].actual, "Max Mustermann");
    assert.strictEqual(dom.els.o1._nativeValue, "Max Mustermann");
    assert.ok(dom.els.o1._events.includes("blur"), "Must dispatch blur for Formik validation");
    assert.strictEqual(cdpCalls.length, 0, "Should not need CDP for standard React input");

    // 2) React controlled <textarea>
    const r2 = await sandbox.__handleCmd({ type: "fill", id: "o2", value: "Hallo Welt" });
    assert.strictEqual(r2.ok, true);
    assert.strictEqual(r2.steps[0].actual, "Hallo Welt");

    // 3) React controlled <select> matched by visible option label ("Italia" -> "IT")
    const r3 = await sandbox.__handleCmd({ type: "fill", id: "o3", value: "Italia" });
    assert.strictEqual(r3.ok, true, "Select by label must succeed: " + JSON.stringify(r3));
    assert.strictEqual(r3.steps[0].actual, "IT");

    // 4) Masked phone input that reverts synthetic fill -> auto-fallback to CDP Input.insertText
    const r4 = await sandbox.__handleCmd({ type: "fill", id: "o4", value: "3331234567" });
    assert.strictEqual(r4.ok, true, "Masked phone input must succeed via CDP fallback: " + JSON.stringify(r4));
    assert.strictEqual(r4.steps[0].native_filled, true);
    assert.strictEqual(r4.steps[0].actual, "+39 3331234567");
    assert.ok(cdpCalls.includes("Input.insertText"), "Must invoke CDP Input.insertText");

    // 5) Stubborn rejecting input -> MUST return ok: false (NEVER blind ok: true!)
    const r5 = await sandbox.__handleCmd({ type: "fill", id: "o5", value: "Rejected" });
    assert.strictEqual(r5.ok, false, "Rejected field must NOT lie with ok:true");
    assert.strictEqual(r5.steps[0].actual, "");
    assert.strictEqual(r5.steps[0].mismatch, true);

    // 6) Password field hard-blocked on both fill and native-fill
    const r6 = await sandbox.__handleCmd({ type: "fill", id: "o6", value: "secret" });
    assert.strictEqual(r6.ok, false);
    assert.ok(r6.error.includes("Passwort"));
    const r6n = await sandbox.__handleCmd({ type: "native-fill", id: "o6", value: "secret" });
    assert.strictEqual(r6n.ok, false);
    assert.ok(r6n.error.includes("Passwort"));
  }

  // --- Part 2: Test activeTab extension (agent_bridge.js) ---
  {
    const dom = makeReactDom();
    let capturedCmd = null;
    const sandbox = Object.assign({
      Set, Array, Object, String, Number, Boolean, JSON, Math, Date, RegExp, Error, Promise,
      setTimeout, clearTimeout, setInterval: () => 1, clearInterval() {},
      location: { href: "https://example.test/form", hostname: "example.test" },
      chrome: { runtime: { sendMessage: (_m, cb) => cb({ ok: true, data: {} }) } }
    }, dom);
    sandbox.window = sandbox;
    // Expose execSingle for direct behavioral verification
    const instrumented = extAbCode.replace("window.__octoStartBridge =", "window.__execSingle = execSingle; window.__setCfg = (c) => { cfg = c; }; window.__octoStartBridge =");
    vm.runInNewContext(instrumented, sandbox);
    sandbox.__setCfg({ lockedHost: "example.test", mode: "auto" });

    const a1 = await sandbox.__execSingle({ type: "fill", id: "o1", value: "Anna Test" });
    assert.strictEqual(a1.ok, true, "agent_bridge React input must succeed");
    assert.strictEqual(a1.actual, "Anna Test");

    const a3 = await sandbox.__execSingle({ type: "fill", id: "o3", value: "Italia" });
    assert.strictEqual(a3.ok, true, "agent_bridge select by label must succeed");
    assert.strictEqual(a3.actual, "IT");

    const a5 = await sandbox.__execSingle({ type: "fill", id: "o5", value: "Rejected" });
    assert.strictEqual(a5.ok, false, "agent_bridge must fail loudly when React resets field");
    assert.strictEqual(a5.mismatch, true);
    assert.strictEqual(a5.actual, "");
  }

  console.log("ALL_ISSUE12_FILL_TESTS_OK");
})().catch((e) => { console.error(e); process.exit(1); });
"""
        res = subprocess.run([node_bin, "-e", harness, str(vm_bg), str(ext_ab)], capture_output=True, text=True, timeout=20)
        self.assertEqual(res.returncode, 0, f"Issue #12 fill regression tests failed:\nSTDOUT: {res.stdout}\nSTDERR: {res.stderr}")
        self.assertIn("ALL_ISSUE12_FILL_TESTS_OK", res.stdout)

    def test_one_truth_goal_work_py_scheduled_and_async(self):
        import importlib.machinery
        import importlib.util
        import json
        from unittest import mock

        loader = importlib.machinery.SourceFileLoader("octo_qw_work_mod", str(REPO / "core/octo-queue-worker"))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        qw = importlib.util.module_from_spec(spec)
        loader.exec_module(qw)

        with tempfile.TemporaryDirectory() as td:
            tdp = pathlib.Path(td)
            gdir = tdp / "goals" / "demo-work"
            gdir.mkdir(parents=True)
            marker = tdp / "work_ran.txt"
            work_py = gdir / "work.py"
            work_py.write_text(
                f"import pathlib\npathlib.Path({str(marker)!r}).write_text('ran', encoding='utf-8')\nprint('work_done_ok')\n",
                encoding="utf-8",
            )
            fake_chk = tdp / "fake-check"
            fake_chk.write_text("#!/usr/bin/env bash\necho 'Goal green: 10/10'\nexit 3\n", encoding="utf-8")
            fake_chk.chmod(0o755)

            updates: list[dict] = []

            def fake_tafel(cmd, doc, payload=""):
                if cmd == "update" and doc == "queue/goal-demo-work":
                    updates.append(json.loads(payload))
                return (0, "", "")

            q_doc = {
                "id": "goal-demo-work",
                "mode": "until_done",
                "status": "watching",
                "arm": "Ops",
                "job_key": "demo-work",
                "goal": "Demo One-Truth Work Goal",
                "check_cmd": "octo-goal-check demo-work",
                "check_every_min": 60,
                "work_every_min": 30,
                "next_check_at": "2099-01-01T00:00:00Z",
                "next_work_at": "2020-01-01T00:00:00Z",
            }
            ledger = octo_kernel.EffectLedger(tdp / "ledger")
            with mock.patch.object(qw, "OCTO_HOME", tdp), \
                 mock.patch.object(qw, "AUTONOMY_FILE", tdp / "autonomy.json"), \
                 mock.patch.object(qw, "LEDGER", ledger), \
                 mock.patch.object(qw, "tafel", side_effect=fake_tafel), \
                 mock.patch.object(qw, "active_stopps", return_value=set()), \
                 mock.patch.object(qw, "_whitelisted_goal_argv", return_value=[str(fake_chk)]), \
                 mock.patch.object(qw, "log_feedback"):
                acted = qw.process_until_done_goal(q_doc, {})

            self.assertTrue(acted)
            self.assertTrue(marker.is_file(), "work.py should execute when work_every_min is due")
            self.assertTrue(any(u.get("last_work_at") and u.get("next_work_at") for u in updates))

            # Async rc=4 enters bounded `working` phase cleanly
            work_py.write_text("import sys\nprint('async_hunt_started')\nsys.exit(4)\n", encoding="utf-8")
            updates.clear()
            ledger2 = octo_kernel.EffectLedger(tdp / "ledger2")
            with mock.patch.object(qw, "OCTO_HOME", tdp), \
                 mock.patch.object(qw, "AUTONOMY_FILE", tdp / "autonomy.json"), \
                 mock.patch.object(qw, "LEDGER", ledger2), \
                 mock.patch.object(qw, "tafel", side_effect=fake_tafel), \
                 mock.patch.object(qw, "active_stopps", return_value=set()), \
                 mock.patch.object(qw, "_whitelisted_goal_argv", return_value=[str(fake_chk)]), \
                 mock.patch.object(qw, "log_feedback"):
                acted2 = qw.process_until_done_goal(q_doc, {})

            self.assertTrue(acted2)
            self.assertTrue(any(u.get("phase") == "working" and u.get("last_rc") == 4 for u in updates))


if __name__ == "__main__":
    unittest.main()
