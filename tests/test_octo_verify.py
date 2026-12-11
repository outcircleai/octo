"""Offline unit tests for hard operational gates in core/octo-verify."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
import os
import pathlib
import tempfile
import unittest
from unittest import mock

REPO = pathlib.Path(__file__).resolve().parent.parent


def _load_octo_verify():
    path = str(REPO / "core/octo-verify")
    loader = SourceFileLoader("octo_verify_mod", path)
    spec = spec_from_loader(loader.name, loader)
    assert spec is not None
    mod = module_from_spec(spec)
    loader.exec_module(mod)
    return mod


OV = _load_octo_verify()


class TestDaemonFreshnessGate(unittest.TestCase):
    def test_stale_daemon_files_detects_newer_mtime_and_unreadable(self):
        with tempfile.TemporaryDirectory() as td:
            f1 = pathlib.Path(td) / "daemon.py"
            f2 = pathlib.Path(td) / "kernel.py"
            f1.write_text("ok", encoding="utf-8")
            f2.write_text("ok", encoding="utf-8")
            os.utime(f1, (1000.0, 1000.0))
            os.utime(f2, (1010.0, 1010.0))

            # Process started at 1015 -> both fresh
            self.assertEqual(OV._stale_daemon_files(1015.0, [f1, f2]), [])
            # Process started at 1009 -> within 2s grace -> still fresh
            self.assertEqual(OV._stale_daemon_files(1009.0, [f1, f2]), [])
            # Process started at 1005 -> f2 is newer -> flagged
            self.assertEqual(OV._stale_daemon_files(1005.0, [f1, f2]), ["kernel.py"])
            # Missing file fails closed
            missing = pathlib.Path(td) / "missing.py"
            self.assertEqual(OV._stale_daemon_files(2000.0, [missing]), ["missing.py(unreadable)"])

    def test_check_daemon_freshness_uses_systemd_start_timestamp_fail_closed(self):
        with tempfile.TemporaryDirectory() as td:
            f1 = pathlib.Path(td) / "octo-chat-daemon"
            f1.write_text("code", encoding="utf-8")
            os.utime(f1, (2000.0, 2000.0))

            # Daemon started at 1500, file modified at 2000 -> FAIL
            stale_run = mock.MagicMock(
                returncode=0,
                stdout="ExecMainStartTimestamp=@1500\nExecMainPID=12345\n",
                stderr="",
            )
            with mock.patch.object(OV.shutil, "which", return_value="/usr/bin/systemctl"), \
                 mock.patch.object(OV.subprocess, "run", return_value=stale_run):
                ok, msg = OV.check_daemon_freshness([("octo-chat-daemon.service", [f1])])
            self.assertFalse(ok)
            self.assertIn("octo-chat-daemon.service(octo-chat-daemon)", msg)

            # Daemon started at 2500 -> newer than file -> PASS
            fresh_run = mock.MagicMock(
                returncode=0,
                stdout="ExecMainStartTimestamp=@2500\nExecMainPID=12345\n",
                stderr="",
            )
            with mock.patch.object(OV.shutil, "which", return_value="/usr/bin/systemctl"), \
                 mock.patch.object(OV.subprocess, "run", return_value=fresh_run):
                ok, msg = OV.check_daemon_freshness([("octo-chat-daemon.service", [f1])])
            self.assertTrue(ok)
            self.assertIn("1/1 up-to-date", msg)

            # Zero PID / missing timestamp -> FAIL closed
            zero_run = mock.MagicMock(
                returncode=0,
                stdout="ExecMainStartTimestamp=\nExecMainPID=0\n",
                stderr="",
            )
            with mock.patch.object(OV.shutil, "which", return_value="/usr/bin/systemctl"), \
                 mock.patch.object(OV.subprocess, "run", return_value=zero_run):
                ok, msg = OV.check_daemon_freshness([("octo-chat-daemon.service", [f1])])
            self.assertFalse(ok)
            self.assertIn("no-start-ts", msg)

            # Subprocess timeout -> FAIL closed without traceback
            with mock.patch.object(OV.shutil, "which", return_value="/usr/bin/systemctl"), \
                 mock.patch.object(OV.subprocess, "run", side_effect=OV.subprocess.TimeoutExpired("systemctl", 10)):
                ok, msg = OV.check_daemon_freshness([("octo-chat-daemon.service", [f1])])
            self.assertFalse(ok)
            self.assertIn("TimeoutExpired", msg)


class TestLiveInvariantsGate(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 8, 17, 40, 0, tzinfo=timezone.utc)
        self.iso_now = self.now.strftime("%Y-%m-%dT%H:%M:%SZ")
        self.iso_5m_ago = (self.now - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.iso_1h_ago = (self.now - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")

    def _clean_fixture(self):
        goals = [
            {"id": "mail-triage", "scope": "mail-triage", "enabled": True, "entrypoint": "/opt/goals/mail/job.py"},
        ]
        queue_docs = [
            {
                "id": "per-mail-triage",
                "job_key": "mail-triage",
                "scope": "mail-triage",
                "status": "GREEN",
                "updated_at": self.iso_5m_ago,
                "run_at": self.iso_5m_ago,
            }
        ]
        open_cards = []
        queue_status = {"aktualisiert": self.iso_now, "running": [], "fehler": 0}
        return goals, queue_docs, open_cards, queue_status

    def test_clean_state_passes(self):
        goals, qdocs, cards, qs = self._clean_fixture()
        v = OV.evaluate_live_invariants(goals, qdocs, cards, qs, now_dt=self.now, path_exists=lambda _: True)
        self.assertEqual(v, [])

    def test_stale_heartbeat_and_queue_bloat_fail(self):
        goals, qdocs, cards, qs = self._clean_fixture()
        qs["aktualisiert"] = (self.now - timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%SZ")
        v = OV.evaluate_live_invariants(
            goals, qdocs, cards, qs, now_dt=self.now, max_queue_docs=0, path_exists=lambda _: True,
        )
        self.assertTrue(any("queue_status stale" in x for x in v), v)
        self.assertTrue(any("queue bloat" in x for x in v), v)

    def test_missing_goal_entrypoint_fails_and_paused_goal_skipped(self):
        goals, qdocs, cards, qs = self._clean_fixture()
        goals.append({"id": "broken-goal", "enabled": True})
        goals.append({"id": "ghost-goal", "enabled": True, "entrypoint": "/does/not/exist/job.py"})
        goals.append({"id": "paused-goal", "enabled": False})
        v = OV.evaluate_live_invariants(
            goals, qdocs, cards, qs, now_dt=self.now,
            path_exists=lambda p: p == "/opt/goals/mail/job.py",
        )
        self.assertIn("goal:broken-goal missing entrypoint", v)
        self.assertIn("goal:ghost-goal entrypoint missing on disk", v)
        self.assertFalse(any("paused-goal" in x for x in v), v)

    def test_zombie_stuck_card_detected_when_scope_green(self):
        goals, qdocs, _, qs = self._clean_fixture()
        zombie_card = {
            "id": "stuck-mail-triage",
            "status": "offen",
            "arm": "mail-triage",
            "stuck_goal": "mail-triage",
        }
        v = OV.evaluate_live_invariants(goals, qdocs, [zombie_card], qs, now_dt=self.now, path_exists=lambda _: True)
        self.assertIn("zombie_stuck_card:stuck-mail-triage", v)

    def test_dangling_queue_job_id_fails_unless_explicit_button_actions(self):
        goals, qdocs, _, qs = self._clean_fixture()
        qdocs.append({
            "id": "job-needs-owner",
            "scope": "mail-triage",
            "status": "NEEDS_OWNER",
            "updated_at": self.iso_5m_ago,
        })
        cards = [
            {"id": "c-green-ref", "status": "offen", "queue_job_id": "per-mail-triage"},
            {"id": "c-missing-ref", "status": "offen", "queue_job_id": "gone-job"},
            {"id": "c-valid-needs-owner", "status": "offen", "queue_job_id": "job-needs-owner"},
            {
                "id": "c-explicit-ba",
                "status": "offen",
                "queue_job_id": "per-mail-triage",
                "karte": {"button_actions": {"ja": {"type": "run_goal_cmd"}}},
            },
        ]
        v = OV.evaluate_live_invariants(goals, qdocs, cards, qs, now_dt=self.now, path_exists=lambda _: True)
        self.assertIn("dangling_card_queue_ref:c-green-ref->per-mail-triage(GREEN)", v)
        self.assertIn("dangling_card_queue_ref:c-missing-ref->gone-job(missing)", v)
        self.assertFalse(any("c-valid-needs-owner" in x for x in v), v)
        self.assertFalse(any("c-explicit-ba" in x for x in v), v)

    def test_active_red_fails_but_superseded_recheck_red_is_ignored(self):
        goals, qdocs, cards, qs = self._clean_fixture()
        # Historical recheck RED older than newer GREEN per-mail-triage -> ignored
        qdocs.append({
            "id": "recheck-mail-triage-2026-12-08-1640",
            "job_key": "mail-triage",
            "scope": "mail-triage",
            "status": "RED",
            "updated_at": self.iso_1h_ago,
        })
        v = OV.evaluate_live_invariants(goals, qdocs, cards, qs, now_dt=self.now, path_exists=lambda _: True)
        self.assertEqual(v, [])

        # Real non-superseded active RED -> FAIL
        qdocs.append({
            "id": "sales-hunt-2026-12-08-1400",
            "job_key": "sales-hunt",
            "scope": "sales-outreach",
            "status": "RED",
            "retry_mode": "safe_auto",
            "updated_at": self.iso_5m_ago,
        })
        v2 = OV.evaluate_live_invariants(goals, qdocs, cards, qs, now_dt=self.now, path_exists=lambda _: True)
        self.assertTrue(any("active_red_jobs(1): sales-hunt-2026-12-08-1400" in x for x in v2), v2)

    def test_superseded_safe_auto_slot_red_ignored_but_blockers_stay_active(self):
        goals, qdocs, cards, qs = self._clean_fixture()
        # Older safe_auto slot RED superseded by newer GREEN run of same (scope, job_key) -> ignored
        qdocs.extend([
            {
                "id": "batch-chunk-2026-12-08-1000",
                "job_key": "batch-chunk",
                "scope": "mail-triage",
                "status": "RED",
                "retry_mode": "safe_auto",
                "action_class": "self_heal",
                "priority": 2,
                "updated_at": self.iso_1h_ago,
            },
            {
                "id": "batch-chunk-2026-12-08-1100",
                "job_key": "batch-chunk",
                "scope": "mail-triage",
                "status": "GREEN",
                "retry_mode": "safe_auto",
                "updated_at": self.iso_5m_ago,
            },
        ])
        v = OV.evaluate_live_invariants(goals, qdocs, cards, qs, now_dt=self.now, path_exists=lambda _: True)
        self.assertEqual(v, [])

        # Unconditional blockers / no_auto_retry / external / cross-scope / ACKNOWLEDGED / empty-scope must NEVER be superseded
        qdocs.extend([
            {
                "id": "batch-chunk-no-retry",
                "job_key": "batch-chunk",
                "scope": "mail-triage",
                "status": "RED",
                "retry_mode": "no_auto_retry",
                "updated_at": self.iso_1h_ago,
            },
            {
                "id": "batch-chunk-p0",
                "job_key": "batch-chunk",
                "scope": "mail-triage",
                "status": "RED",
                "retry_mode": "safe_auto",
                "priority": 0,
                "updated_at": self.iso_1h_ago,
            },
            {
                "id": "batch-chunk-other-scope",
                "job_key": "batch-chunk",
                "scope": "other-goal",
                "status": "RED",
                "retry_mode": "safe_auto",
                "updated_at": self.iso_1h_ago,
            },
            {
                "id": "batch-chunk-no-scope",
                "job_key": "batch-chunk",
                "scope": "",
                "status": "RED",
                "retry_mode": "safe_auto",
                "updated_at": self.iso_1h_ago,
            },
            {
                "id": "ack-only-1000",
                "job_key": "ack-only-chunk",
                "scope": "mail-triage",
                "status": "acknowledged",
                "retry_mode": "safe_auto",
                "updated_at": self.iso_5m_ago,
            },
            {
                "id": "ack-only-1200",
                "job_key": "ack-only-chunk",
                "scope": "mail-triage",
                "status": "RED",
                "retry_mode": "safe_auto",
                "updated_at": self.iso_1h_ago,
            },
        ])
        v2 = OV.evaluate_live_invariants(goals, qdocs, cards, qs, now_dt=self.now, path_exists=lambda _: True)
        self.assertEqual(len(v2), 1)
        for must_keep in ("batch-chunk-no-retry", "batch-chunk-p0", "batch-chunk-other-scope", "batch-chunk-no-scope", "ack-only-1200"):
            self.assertIn(must_keep, v2[0])

    def test_expired_and_missing_running_lease_detected(self):
        goals, qdocs, cards, qs = self._clean_fixture()
        qdocs.extend([
            {
                "id": "job-healthy-run",
                "status": "running",
                "lease_until": (self.now + timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            },
            {
                "id": "job-within-grace",
                "status": "running",
                "lease_until": (self.now - timedelta(seconds=60)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            },
            {
                "id": "job-stuck-lease",
                "status": "running",
                "lease_until": (self.now - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            },
            {
                "id": "job-no-lease",
                "status": "running",
            },
        ])
        v = OV.evaluate_live_invariants(goals, qdocs, cards, qs, now_dt=self.now, path_exists=lambda _: True)
        self.assertIn("expired_running_lease:job-stuck-lease", v)
        self.assertIn("running_job_missing_lease:job-no-lease", v)
        self.assertFalse(any("job-healthy-run" in x for x in v), v)
        self.assertFalse(any("job-within-grace" in x for x in v), v)

    def test_business_goal_slo_red_exempt_but_crashes_and_blockers_fail(self):
        goals, qdocs, cards, qs = self._clean_fixture()
        goals.append({"id": "pipeline-goal", "scope": "pipeline-goal", "entrypoint": "/srv/pipeline.py", "enabled": True})
        # Clean periodic business-SLO deficit (non-p0, non-crash, active goal scope) -> OK for system gate
        qdocs.append({
            "id": "per-pipeline-slo",
            "job_key": "pipeline-slo",
            "scope": "pipeline-goal",
            "status": "RED",
            "priority": 1,
            "in_flight": False,
            "summary": "pipeline_low: 10/15 ready",
            "updated_at": self.iso_5m_ago,
        })
        v = OV.evaluate_live_invariants(goals, qdocs, cards, qs, now_dt=self.now, path_exists=lambda _: True)
        self.assertEqual(v, [])

        # Crashes, blockers, priority=0, unknown scope, non-SLO periodics MUST still fail hard
        must_fail = [
            {
                "id": "per-crash-slo",
                "job_key": "crash-slo",
                "scope": "pipeline-goal",
                "status": "RED",
                "priority": 1,
                "summary": "slo check rc=1: traceback",
                "updated_at": self.iso_5m_ago,
            },
            {
                "id": "per-lease-slo",
                "job_key": "lease-slo",
                "scope": "pipeline-goal",
                "status": "RED",
                "priority": 1,
                "reason": "lease_expired",
                "summary": "lease_expired",
                "updated_at": self.iso_5m_ago,
            },
            {
                "id": "per-p0-slo",
                "job_key": "p0-slo",
                "scope": "pipeline-goal",
                "status": "RED",
                "priority": 0,
                "summary": "prod outage",
                "updated_at": self.iso_5m_ago,
            },
            {
                "id": "per-deadline-slo",
                "job_key": "deadline-slo",
                "scope": "pipeline-goal",
                "status": "RED",
                "priority": 1,
                "deadline_at": self.iso_1h_ago,
                "summary": "missed deadline",
                "updated_at": self.iso_5m_ago,
            },
            {
                "id": "per-orphan-slo",
                "job_key": "orphan-slo",
                "scope": "unknown-goal",
                "status": "RED",
                "priority": 1,
                "summary": "pipeline_low: 0/5",
                "updated_at": self.iso_5m_ago,
            },
            {
                "id": "per-card-actions",
                "job_key": "card-actions",
                "scope": "pipeline-goal",
                "status": "RED",
                "priority": 1,
                "summary": "card dispatch failed",
                "updated_at": self.iso_5m_ago,
            },
        ]
        for bad in must_fail:
            v_bad = OV.evaluate_live_invariants(goals, [*qdocs, bad], cards, qs, now_dt=self.now, path_exists=lambda _: True)
            self.assertTrue(
                any(bad["id"] in x for x in v_bad),
                f"Expected {bad['id']} to fail live invariants, got {v_bad}",
            )

    def test_workspace_python_missing_fails_closed(self):
        with tempfile.TemporaryDirectory() as td:
            ws = pathlib.Path(td)
            (ws / "goals").mkdir()
            (ws / "goals/sample.py").write_text("x = 1\n", encoding="utf-8")
            (ws / "tests").mkdir()
            with mock.patch.object(OV, "check_py_compile", return_value=(True, "ok")), \
                 mock.patch.object(OV, "check_cmd", return_value=(True, "ok")):
                rc = OV.main(["--ci", "--workspace", str(ws), "--workspace-python", str(ws / "no-such-python")])
            self.assertEqual(rc, 1)


if __name__ == "__main__":
    unittest.main()
