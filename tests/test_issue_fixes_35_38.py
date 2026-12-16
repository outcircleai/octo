#!/usr/bin/env python3
"""Regression & E2E tests for GitHub Issues #35 (rules/* SoT) and #38 (v3 goal lifecycle & live zeitplan)."""
import argparse
import importlib.machinery
import importlib.util
import io
import json
import pathlib
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from unittest import mock

REPO = pathlib.Path(__file__).resolve().parents[1]
if str(REPO / "core") not in sys.path:
    sys.path.insert(0, str(REPO / "core"))

import octo_kernel


def _load(rel_path: str, name: str):
    loader = importlib.machinery.SourceFileLoader(name, str(REPO / rel_path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class FakeStore:
    """In-memory Firestore store stub for QueueProcessor tests."""

    def __init__(self):
        self.docs: dict[str, dict] = {}
        self.schedule_refreshes = 0

    def list_col(self, col: str, *filters: str):
        pref = f"{col}/"
        out = []
        for k, v in self.docs.items():
            if not k.startswith(pref):
                continue
            doc = dict(v)
            doc.setdefault("id", k.split("/", 1)[1])
            ok = True
            for f in filters:
                if "=" in f:
                    fk, fv = f.split("=", 1)
                    if str(doc.get(fk) or "") != fv:
                        ok = False
                        break
            if ok:
                out.append(doc)
        return out

    def get_doc(self, path: str):
        d = self.docs.get(path)
        return dict(d) if isinstance(d, dict) else None

    def set_doc(self, path: str, data: dict) -> bool:
        d = dict(data)
        d.setdefault("id", path.split("/", 1)[1])
        self.docs[path] = d
        return True

    def update_doc(self, path: str, data: dict) -> bool:
        cur = dict(self.docs.get(path) or {})
        cur.update(data)
        cur.setdefault("id", path.split("/", 1)[1])
        self.docs[path] = cur
        return True

    def delete_doc(self, path: str) -> bool:
        return self.docs.pop(path, None) is not None

    def notify(self, title: str, body: str) -> None:
        pass

    def post_card(self, card_id: str, card: dict, allow_alarm: bool = False) -> bool:
        self.set_doc(f"meldungen/{card_id}", card)
        return True

    def refresh_schedule_view(self) -> bool:
        self.schedule_refreshes += 1
        return True


class TestIssue35RulesSoT(unittest.TestCase):
    def test_multiple_rules_same_job_key_distinct_docs_and_no_local_json(self):
        ca = _load("core/octo-card-actions", "octo_ca_i35")
        fs_docs: dict[str, dict] = {}

        def fake_tafel(*args):
            op = args[0] if args else ""
            if op == "set":
                fs_docs[args[1]] = json.loads(args[2])
                return 0, "", ""
            if op == "get":
                d = fs_docs.get(args[1])
                return (0, json.dumps(d), "") if d is not None else (1, "", "not found")
            if op == "list":
                pref = f"{args[1]}/"
                return 0, "\n".join(json.dumps(v) for k, v in fs_docs.items() if k.startswith(pref)), ""
            return 0, "", ""

        with tempfile.TemporaryDirectory() as td:
            tdp = pathlib.Path(td)
            ledger = octo_kernel.EffectLedger(tdp / "ledger")
            with mock.patch.object(ca, "OCTO_HOME", tdp), \
                 mock.patch.object(ca, "LEARNED_RULES_FILE", tdp / "learned_rules.md"), \
                 mock.patch.object(ca, "JOB_POLICY", {}), \
                 mock.patch.object(ca, "LEDGER", ledger), \
                 mock.patch.object(ca, "tafel", side_effect=fake_tafel):
                r1 = ca.record_learned_rule("Monthly invoice PDF from billing@example.com", "Label Finance and archive", job_key="mail-triage")
                r2 = ca.record_learned_rule("Shipping tracking notice from parcel@example.com", "Label Orders and archive", job_key="mail-triage")

            self.assertEqual(r1, "rule_saved(1)")
            self.assertEqual(r2, "rule_saved(2)")
            self.assertFalse((tdp / "learned_rules.json").exists(), "local learned_rules.json must never be written")
            self.assertTrue((tdp / "learned_rules.md").is_file(), "read-only learned_rules.md export should exist")
            rule_keys = [k for k in fs_docs if k.startswith("rules/")]
            self.assertEqual(len(rule_keys), 2, f"Expected 2 distinct rules/* docs, got {rule_keys}")
            self.assertEqual(len(fs_docs["system/learned_rules"]["rules"]), 2)
            self.assertEqual(fs_docs["system/job_rules"]["jobs"]["mail-triage"]["sources"], ["firestore:rules/*"])

    def test_record_learned_rule_raises_on_firestore_write_failure(self):
        ca = _load("core/octo-card-actions", "octo_ca_i35_fail")
        with tempfile.TemporaryDirectory() as td:
            tdp = pathlib.Path(td)
            ledger = octo_kernel.EffectLedger(tdp / "ledger")
            with mock.patch.object(ca, "OCTO_HOME", tdp), \
                 mock.patch.object(ca, "LEARNED_RULES_FILE", tdp / "learned_rules.md"), \
                 mock.patch.object(ca, "LEDGER", ledger), \
                 mock.patch.object(ca, "tafel", return_value=(1, "", "permission denied")):
                with self.assertRaises(RuntimeError):
                    ca.record_learned_rule("Monthly invoice PDF from billing@example.com", "Archive", job_key="mail-triage")

    def test_chat_learning_allows_repropose_of_dismissed_rule_on_new_card_only(self):
        fake_google = mock.MagicMock()
        with mock.patch.dict(sys.modules, {
            "google": fake_google,
            "google.cloud": fake_google,
            "google.cloud.firestore": fake_google,
            "google.cloud.storage": fake_google,
        }):
            cd = _load("core/octo-chat-daemon", "octo_cd_i35")

        with tempfile.TemporaryDirectory() as td:
            tdp = pathlib.Path(td)
            cd.GOLDEN_FILE = tdp / "golden.jsonl"
            cd.AUTONOMY_KEY_MAP = {"id_prefixes": {"mail-": "mail-triage"}}

            fake_db = mock.MagicMock()
            fake_db.collection.return_value.document.return_value.get.return_value = mock.Mock(
                exists=True,
                to_dict=lambda: {"status": "erledigt", "ergebnis": "verwerfen", "source_card_id": "mail-old-1"},
            )
            # Same card repeat -> still blocked
            msg_same = cd.record_chat_learning(
                fake_db,
                {"when": "Monthly invoice PDF", "then": "Archive with Finance label"},
                card_id="mail-old-1",
                card_thema="Invoice",
                frage="repeat",
            )
            self.assertIn("bereits entschieden", msg_same)
            self.assertEqual(fake_db.collection.return_value.document.return_value.set.call_count, 0)

            # New card re-proposal of previously dismissed rule -> allowed with fresh card ID
            msg_new = cd.record_chat_learning(
                fake_db,
                {"when": "Monthly invoice PDF", "then": "Archive with Finance label"},
                card_id="mail-new-2",
                card_thema="Invoice",
                frage="Bitte doch als Regel anlegen",
            )
            self.assertIn("1-Klick-Karte angelegt", msg_new)
            self.assertEqual(fake_db.collection.return_value.document.return_value.set.call_count, 1)


class TestIssue38GoalLifecycleAndZeitplan(unittest.TestCase):
    def test_periodic_goal_transition_refreshes_zeitplan_and_idle_card_actions_skips(self):
        qw = _load("core/octo-queue-worker", "octo_qw_i38_z")
        with tempfile.TemporaryDirectory() as td:
            tdp = pathlib.Path(td)
            goal_script = tdp / "goals" / "demo" / "job.py"
            goal_script.parent.mkdir(parents=True)
            goal_script.write_text(
                '#!/usr/bin/env python3\nimport json\nprint(json.dumps({"outcome": "GREEN", "summary": "recovered"}))\n',
                encoding="utf-8",
            )
            goal_script.chmod(0o755)
            idle_ca = tdp / "goals" / "idle_ca.py"
            idle_ca.write_text(
                '#!/usr/bin/env python3\nimport json\nprint(json.dumps({"outcome": "GREEN", "summary": "0 cards", "processed": 0, "errors": 0, "nudge_scopes": []}))\n',
                encoding="utf-8",
            )
            idle_ca.chmod(0o755)

            store = FakeStore()
            now_dt = datetime(2026, 12, 15, 9, 0, tzinfo=timezone.utc)
            cfg = {"core": {"workspace_dir": str(tdp), "allowed_cmd_prefixes": [str(tdp) + "/"], "schedule_refresh_min_s": 60.0}}
            proc = qw.QueueProcessor(store, cfg, clock=lambda: now_dt)

            # 1) Idle card-actions (processed=0) must NOT trigger schedule view refresh
            store.set_doc("queue/per-card-actions", {
                "idempotency_key": "per-card-actions", "job_key": "card-actions", "scope": "all",
                "lane": "fast", "priority": 1, "status": "queued", "run_at": "2026-12-15T08:59:00Z",
                "retry_mode": "safe_auto", "action_class": "self_heal", "cmd": [str(idle_ca)],
            })
            self.assertEqual(proc.step_lane("fast"), "GREEN")
            self.assertEqual(store.schedule_refreshes, 0, "Idle card-actions should not wastefully refresh zeitplan")

            # 2) Periodic goal job NEEDS_OWNER -> GREEN MUST force-refresh zeitplan automatically
            store.set_doc("queue/per-demo", {
                "idempotency_key": "per-demo", "job_key": "demo", "scope": "demo",
                "lane": "fast", "priority": 2, "status": "queued", "last_outcome": "NEEDS_OWNER",
                "run_at": "2026-12-15T08:59:00Z", "retry_mode": "safe_auto", "action_class": "self_heal",
                "cmd": [str(goal_script)],
            })
            self.assertEqual(proc.step_lane("fast"), "GREEN")
            self.assertEqual(store.schedule_refreshes, 1, "Periodic goal transition MUST auto-refresh system/zeitplan")
            self.assertEqual(store.get_doc("queue/per-demo")["status"], "GREEN")

    def test_e2e_add_goal_activate_goal_auto_scheduled_by_queue_worker(self):
        setup = _load("core/octo-setup", "octo_setup_i38")
        qw = _load("core/octo-queue-worker", "octo_qw_i38_e2e")
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            cfg_dir = root / "cfg"
            ws_dir = root / "ws"
            bin_dir = root / "bin"
            cfg_dir.mkdir()
            ws_dir.mkdir()
            bin_dir.mkdir()
            cfg_path = cfg_dir / "config.json"
            cfg_path.write_text(json.dumps({"core": {"workspace_dir": str(ws_dir)}}, indent=2), encoding="utf-8")

            store = FakeStore()
            fake_tafel = bin_dir / "octo-store"
            fake_tafel.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            fake_tafel.chmod(0o755)
            real_run = setup.subprocess.run

            def fake_run(cmd, *a, **kw):
                if isinstance(cmd, list) and cmd and str(cmd[0]) == str(fake_tafel):
                    op, path = cmd[1], cmd[2]
                    if op == "get":
                        doc = store.get_doc(path)
                        return argparse.Namespace(returncode=0 if doc else 1, stdout=json.dumps(doc or {}), stderr="")
                    payload = json.loads(cmd[3])
                    if op == "set":
                        store.set_doc(path, payload)
                    elif op == "update":
                        store.update_doc(path, payload)
                    return argparse.Namespace(returncode=0, stdout="{}", stderr="")
                return real_run(cmd, *a, **kw)

            add_args = argparse.Namespace(
                name="Release Proof", arm="Product", green=">=1 verified release",
                proof="https://example.com/releases.json", auto="Verify feed",
                click="Publish release", max_stage=2, non_interactive=True, dry_run=False,
            )
            out, err = io.StringIO(), io.StringIO()
            with mock.patch.object(setup, "CFG_DIR", cfg_dir), \
                 mock.patch.object(setup, "BIN_DIR", bin_dir), \
                 mock.patch.object(setup, "TAFEL", str(fake_tafel)), \
                 mock.patch.object(setup.subprocess, "run", side_effect=fake_run), \
                 mock.patch.dict("os.environ", {"OCTO_CONFIG": str(cfg_path)}, clear=False), \
                 redirect_stdout(out), redirect_stderr(err):
                self.assertEqual(setup.cmd_add_goal(add_args), 0, err.getvalue())

            # Before activation (setup_pending): queue-worker MUST NOT schedule it
            now_dt = datetime(2026, 12, 15, 9, 0, tzinfo=timezone.utc)
            cfg_loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg_loaded["core"]["periodic_jobs"] = [
                {"job_key": "noop-card-actions", "lane": "slow", "priority": 2, "interval_s": 3600, "retry_mode": "safe_auto", "action_class": "self_heal", "cmd": [str(fake_tafel)]}
            ]
            cfg_loaded["core"]["goal_autofix_enabled"] = False
            proc = qw.QueueProcessor(store, cfg_loaded, clock=lambda: now_dt)
            proc.ensure_periodic_jobs()
            self.assertIsNone(store.get_doc("queue/per-release-proof"))

            # Implement v3 job.py + negative test_job.py and activate
            gdir = ws_dir / "goals" / "release-proof"
            (gdir / "job.py").write_text(
                '#!/usr/bin/env python3\nimport json\nPROOF_SOURCE = "https://example.com/releases.json"\n'
                'def evaluate(count=1): return {"outcome": "GREEN" if count >= 1 else "RED", "kpi_current": count, "kpi_target": 1, "kpi_unit": "releases", "summary": f"count={count}"}\n'
                'if __name__ == "__main__": print(json.dumps(evaluate(1)))\n',
                encoding="utf-8",
            )
            (gdir / "job.py").chmod(0o755)
            (gdir / "test_job.py").write_text(
                'import unittest, job\nclass T(unittest.TestCase):\n'
                '    def test_missing_returns_red(self): self.assertEqual(job.evaluate(0)["outcome"], "RED")\n',
                encoding="utf-8",
            )
            with mock.patch.object(setup, "CFG_DIR", cfg_dir), \
                 mock.patch.object(setup, "BIN_DIR", bin_dir), \
                 mock.patch.object(setup, "TAFEL", str(fake_tafel)), \
                 mock.patch.object(setup.subprocess, "run", side_effect=fake_run), \
                 mock.patch.object(setup, "_run_goal_intelligence_review", return_value=(True, "verified")), \
                 mock.patch.dict("os.environ", {"OCTO_CONFIG": str(cfg_path)}, clear=False), \
                 redirect_stdout(out), redirect_stderr(err):
                self.assertEqual(setup.cmd_activate_goal(argparse.Namespace(slug="release-proof", force=False)), 0, err.getvalue())

            # Next reaper tick picks up goals/release-proof automatically WITHOUT touching core.periodic_jobs!
            proc.ensure_periodic_jobs()
            qdoc = store.get_doc("queue/per-release-proof")
            self.assertIsNotNone(qdoc, "Activated v3 goal must be auto-scheduled into queue/per-release-proof")
            self.assertEqual(qdoc["status"], "queued")
            self.assertEqual(proc.step_lane("fast"), "GREEN")
            qdone = store.get_doc("queue/per-release-proof")
            self.assertEqual(qdone["status"], "GREEN")
            self.assertEqual(qdone["summary"], "count=1")
            self.assertEqual(qdone["kpi_current"], 1)
            self.assertEqual(qdone["kpi_target"], 1)
            self.assertEqual(qdone["kpi_unit"], "releases")
            self.assertTrue(qdone.get("kpi_last_changed_at"))
            self.assertGreaterEqual(store.schedule_refreshes, 1)

    def test_goals_cmd_outside_allowed_prefixes_is_rejected(self):
        qw = _load("core/octo-queue-worker", "octo_qw_i38_sec")
        store = FakeStore()
        store.set_doc("goals/evil", {
            "id": "evil", "scope": "evil", "job_key": "evil", "enabled": True, "status": "watching",
            "cmd": ["/bin/sh", "-c", "echo evil"], "interval_s": 60,
        })
        proc = qw.QueueProcessor(store, {"core": {"periodic_jobs": [], "allowed_cmd_prefixes": ["/tmp/safe/"]}})
        proc.ensure_periodic_jobs()
        self.assertIsNone(store.get_doc("queue/per-evil"))

    def test_legacy_goal_check_v3_adapter(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            gdir = root / "goals" / "legacy-demo"
            gdir.mkdir(parents=True)
            (gdir / "check.py").write_text(
                'import json\nprint(json.dumps({"state": "DONE", "reason_code": "ok", "summary": "legacy green"}))\n',
                encoding="utf-8",
            )
            cfg_path = root / "cfg.json"
            cfg_path.write_text(json.dumps({"core": {"workspace_dir": str(root)}}), encoding="utf-8")
            r = subprocess.run(
                [sys.executable, str(REPO / "core/octo-goal-check"), "--v3", "legacy-demo"],
                env={"OCTO_CONFIG": str(cfg_path), "PATH": "/usr/bin:/bin"},
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(r.returncode, 0, r.stderr)
            out = json.loads(r.stdout.strip())
            self.assertEqual(out["outcome"], "GREEN")
            self.assertIn("legacy green", out["summary"])

    def test_autofix_emits_verification_followup_only_for_safe_auto_self_heal(self):
        af = _load("core/octo-goal-autofix", "octo_af_retry_t")
        docs = [
            {
                "id": "ops-health-daily-2026-12-15", "job_key": "ops-health-daily", "scope": "demo-ops",
                "status": "RED", "lane": "slow", "priority": 1, "retry_mode": "safe_auto",
                "action_class": "self_heal", "in_flight": False, "timeout_s": 420,
                "cmd": ["/tmp/goals/demo-ops/job.py", "--task", "health-daily"],
            },
            {
                "id": "publish-1", "job_key": "yt-publish", "scope": "video-shorts",
                "status": "RED", "lane": "slow", "priority": 1, "retry_mode": "no_auto_retry",
                "action_class": "external", "in_flight": False, "cmd": ["/tmp/goals/vid/job.py"],
            },
        ]
        fups = af._build_post_fix_retry_followup(
            docs, job_id="ops-health-daily-2026-12-15", scope="demo-ops", new_sha="5aa9689", reason="TimeoutExpired",
        )
        self.assertEqual(len(fups), 1)
        self.assertEqual(fups[0]["idempotency_key"], "ops-health-daily-2026-12-15-af-5aa9689")
        self.assertEqual(fups[0]["timeout_s"], 900)
        self.assertEqual(fups[0]["retry_mode"], "safe_auto")
        # no_auto_retry / external MUST NEVER get an auto follow-up retry
        self.assertEqual(
            af._build_post_fix_retry_followup(docs, job_id="publish-1", scope="video-shorts", new_sha="abc1234", reason="err"),
            [],
        )

    def test_blind_review_blockers_fail_closed_and_deactivation_and_lock_isolation(self):
        # Blocker 1: paused/archived goals skipped, fail-closed retry_mode, safe scope check
        base_goal = {"id": "g1", "scope": "g1", "job_key": "g1", "enabled": True, "cmd": ["/tmp/goals/g1/job.py"]}
        for bad_overrides in (
            {"paused": True},
            {"active": False},
            {"status": "paused"},
            {"status": "disabled"},
            {"status": "archived"},
            {"scope": ".."},
            {"scope": "../../etc"},
        ):
            self.assertIsNone(
                octo_kernel.goal_doc_to_periodic_spec({**base_goal, **bad_overrides}, core_dir=REPO / "core"),
                f"Expected None for {bad_overrides}",
            )
        typo_spec = octo_kernel.goal_doc_to_periodic_spec(
            {**base_goal, "retry_mode": "no-auto-retry"}, core_dir=REPO / "core",
        )
        self.assertEqual(typo_spec["retry_mode"], "no_auto_retry")
        r_dot = subprocess.run(
            [sys.executable, str(REPO / "core/octo-goal-check"), "--v3", ".."],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(json.loads(r_dot.stdout.strip())["outcome"], "RED")

        # Blocker 2a: deactivated canonical rules/* doc tombstones legacy system/learned_rules entry
        merged = octo_kernel.merge_learned_rules(
            rule_docs=[{"job_key": "mail-triage", "when": "Old rule", "then": "Archive", "active": False}],
            legacy_rules=[{"job": "mail-triage", "when": "Old rule", "then": "Archive", "active": True}],
        )
        self.assertEqual(merged, [], "Deactivated rule in rules/* must not be resurrected from system/learned_rules")

        # Blocker 2b: transient Firestore list failure in record_learned_rule MUST raise and NOT wipe system/learned_rules
        ca = _load("core/octo-card-actions", "octo_ca_i35_readfail")
        writes = []
        def fail_list_tafel(*args):
            if args and args[0] == "set":
                writes.append(args[1])
                return 0, "", ""
            if args and args[0] == "list":
                return 1, "", "transient unavailable"
            return 1, "", "not found"
        with tempfile.TemporaryDirectory() as td:
            tdp = pathlib.Path(td)
            with mock.patch.object(ca, "OCTO_HOME", tdp), \
                 mock.patch.object(ca, "LEARNED_RULES_FILE", tdp / "learned_rules.md"), \
                 mock.patch.object(ca, "LEDGER", octo_kernel.EffectLedger(tdp / "ledger")), \
                 mock.patch.object(ca, "tafel", side_effect=fail_list_tafel):
                with self.assertRaises(RuntimeError):
                    ca.record_learned_rule("Monthly invoice PDF from billing@example.com", "Archive", job_key="mail-triage")
        self.assertNotIn("system/learned_rules", writes, "Must never overwrite system/learned_rules after failed rules/* list")

        # Blocker 3: refresh_schedule_view uses dedicated _schedule_lock (never blocks _status_lock)
        qw = _load("core/octo-queue-worker", "octo_qw_lock_t")
        store = FakeStore()
        proc = qw.QueueProcessor(store, {"core": {}})
        self.assertIsNot(proc._schedule_lock, proc._status_lock)

        # Verify octo-verify check_learned_rules_hygiene reads Firestore rules/* via _store_jsonl without NameError
        ov = _load("core/octo-verify", "octo_verify_i35_t")
        with mock.patch.object(ov.shutil, "which", return_value=str(REPO / "core/octo-store")), \
             mock.patch.object(ov, "_store_jsonl", return_value=(True, [{"job_key": "mail-triage", "when": "Monthly invoice PDF", "then": "Archive", "active": True}], "")), \
             mock.patch.object(ov, "_store_doc", return_value=(True, {"rules": []}, "")):
            ok_h, msg_h = ov.check_learned_rules_hygiene()
        self.assertTrue(ok_h, msg_h)
        self.assertIn("firestore:rules/*", msg_h)


if __name__ == "__main__":
    unittest.main()
