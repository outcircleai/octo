#!/usr/bin/env python3
"""Regression tests for Issues #26, #27, and dual blind-review hardening fixes."""
from __future__ import annotations

import argparse
import ast
import base64
import importlib.machinery
import importlib.util
import io
import json
import os
import pathlib
import re
import stat
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from unittest import mock

REPO = pathlib.Path(__file__).resolve().parents[1]


def _load(name: str, rel_path: str):
    path = REPO / rel_path
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class TestIssue26AckQueueFailures(unittest.TestCase):
    def test_brain_oversight_ack_ids_self_first_and_rate_limit_timestamp(self):
        bo = _load("bo_ack_test", "core/octo-brain-oversight")
        now_dt = datetime(2026, 12, 4, 10, 0, tzinfo=timezone.utc)

        class _Store:
            def __init__(self, docs):
                self._docs = docs

            def list_col(self, col, *filters):
                return list(self._docs) if col == "queue" else []

            def notify(self, title, body):
                pass

        docs = [
            {"id": f"job-red-{i:02d}", "job_key": f"k-{i:02d}", "status": "RED", "scope": "ops", "priority": 1, "updated_at": "2026-12-04T09:00:00Z", "summary": "boom"}
            for i in range(30)
        ]
        with mock.patch.object(bo, "synthesize_diagnosis", side_effect=lambda _p, fb: fb):
            inc = bo.run_incident(
                _Store(docs[:2]),
                job_id="job-red-00",
                scope="ops",
                priority=1,
                reason="boom",
                self_id="brain-inc-job-red-00",
                now_dt=now_dt,
            )
            self.assertEqual(inc["card"]["ack_queue_ids"], ["brain-inc-job-red-00", "job-red-00"])
            self.assertEqual(inc["card"]["queue_job_id"], "")

            # Even with 30 REDs (>25 cap), self_id is prepended first and never truncated away
            pb = bo.run_post_batch(_Store(docs), now_dt, "brain-post-batch-2026-12-04")
            self.assertEqual(pb["card"]["ack_queue_ids"][0], "brain-post-batch-2026-12-04")
            self.assertEqual(len(pb["card"]["ack_queue_ids"]), 25)
            self.assertEqual(pb["card"]["queue_job_id"], "")

        # Acknowledging a RECENT run still counts toward rate limits (no cooldown bypass)
        recent_acked = {
            "id": "brain-red-ops-2026120409",
            "type": "brain_oversight",
            "scope": "ops",
            "priority": 1,
            "status": "acknowledged",
            "summary": "incident_diagnosed:job-red-00",
            "started_at": "2026-12-04T09:30:00Z",
            "updated_at": "2026-12-04T09:45:00Z",
        }
        allowed, rl_reason = bo.check_rate_limits(
            [recent_acked], scope="ops", priority=1, self_id="brain-red-ops-2026120410", now_dt=now_dt
        )
        self.assertFalse(allowed)
        self.assertIn("rate_limited_goal_6h", rl_reason)

        # Acknowledging an OLD run (>6h ago / yesterday) whose updated_at was bumped to NOW
        # MUST NOT poison today's 6h cooldown or daily cap
        old_acked_today = {
            "id": "brain-red-ops-2026120309",
            "type": "brain_oversight",
            "scope": "ops",
            "priority": 1,
            "status": "acknowledged",
            "summary": "incident_diagnosed:job-old",
            "started_at": "2026-12-03T09:00:00Z",
            "updated_at": "2026-12-04T09:55:00Z",
        }
        allowed_old, _ = bo.check_rate_limits(
            [old_acked_today], scope="ops", priority=1, self_id="brain-red-ops-2026120410", now_dt=now_dt
        )
        self.assertTrue(allowed_old)

        # Acknowledged newer run must supersede an older RED run for the same job_key
        mixed_docs = [
            {"id": "job-1-old", "job_key": "sync-a", "status": "RED", "scope": "ops", "priority": 1, "updated_at": "2026-12-04T08:00:00Z"},
            {"id": "job-1-new", "job_key": "sync-a", "status": "acknowledged", "scope": "ops", "priority": 1, "updated_at": "2026-12-04T09:00:00Z"},
        ]
        self.assertEqual(bo.find_unresolved_reds(mixed_docs, now_dt, window_h=24), [])

    def test_card_actions_acknowledges_safely_and_validates_queue_job_id(self):
        ca = _load("ca_ack_test", "core/octo-card-actions")
        fake_db = {
            "queue/job-red-1": {"id": "job-red-1", "status": "RED", "started_at": "2026-12-04T08:00:00Z"},
            "queue/job-newer": {"id": "job-newer", "status": "RED", "started_at": "2026-12-04T11:00:00Z"},
            "queue/job-green-1": {"id": "job-green-1", "status": "GREEN"},
            "queue/q-legacy-9": {"id": "q-legacy-9", "status": "failed"},
            "queue/brain-inc-1": {"id": "brain-inc-1", "type": "brain_oversight", "status": "NEEDS_OWNER", "started_at": "2026-12-04T08:59:00Z"},
            "queue/ext-send-1": {"id": "ext-send-1", "type": "cmd", "status": "NEEDS_OWNER"},
        }
        updates: dict[str, dict] = {}

        def _fake_tafel(*args):
            cmd, path = args[0], args[1]
            if cmd == "get":
                doc = fake_db.get(path)
                return (0, json.dumps(doc), "") if doc else (1, "", "NOT_FOUND")
            if cmd == "update":
                updates[path] = json.loads(args[2])
                return (0, "", "")
            return (1, "", "unsupported")

        with mock.patch.object(ca, "tafel", side_effect=_fake_tafel):
            res1 = ca.acknowledge_queue_failures(
                {
                    "id": "qcard-brain-1",
                    "erstellt": "2026-12-04T09:00:00Z",
                    "ack_queue_ids": [
                        "job-red-1", "job-newer", "brain-inc-1", "ext-send-1",
                        "job-green-1", "..", ".", "foo..bar", "../etc/passwd",
                    ],
                },
                "quittieren",
            )
            self.assertEqual(res1, "ack_queue->job-red-1,brain-inc-1")
            self.assertIn("queue/job-red-1", updates)
            self.assertIn("queue/brain-inc-1", updates)
            # Newer run started after card creation must NOT be clobbered
            self.assertNotIn("queue/job-newer", updates)
            # Non-brain NEEDS_OWNER must NOT be touched
            self.assertNotIn("queue/ext-send-1", updates)
            self.assertNotIn("queue/job-green-1", updates)
            self.assertNotIn("queue/..", updates)

            # Legacy alert-queue-fail-<qid> card
            res2 = ca.acknowledge_queue_failures({"id": "alert-queue-fail-q-legacy-9"}, "ok")
            self.assertEqual(res2, "ack_queue->q-legacy-9")
            self.assertEqual(updates["queue/q-legacy-9"]["status"], "acknowledged")

            # Invalid queue_job_id in process_other_card raises before hitting tafel
            with self.assertRaises(RuntimeError):
                ca.process_other_card({"id": "c1", "queue_job_id": "../secret", "ergebnis": "ja"})


class TestIssue27AndHardening(unittest.TestCase):
    def test_post_card_merges_followup_in_open_thread_and_dedups_covered_copy(self):
        pc = _load("pc_dedup_test", "core/octo-post-card")
        existing_open = {
            "id": "mail-train-msg1",
            "status": "offen",
            "thread_id": "thr-abc123",
            "thema": "Original Thread Card",
            "karte": {"typ": "text", "text": "Erste Mail im Thread."},
        }
        followup_card = {
            "arm": "Ops",
            "thema": "Follow-up in same thread",
            "status": "offen",
            "thread_id": "thr-abc123",
            "karte": {
                "typ": "text",
                "text": "Zweite Mail im selben Thread mit neuer Frist.",
                "knoepfe": ["ok"],
                "warum": "Thread-Antwort eingegangen",
                "haengt_daran": "Antwort auf bestehende Anfrage",
            },
        }
        written: dict[str, dict] = {}

        def _fake_run_upd(cmd, **kwargs):
            if "list" in cmd:
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(existing_open) + "\n", stderr="")
            if "update" in cmd or "set" in cmd:
                written[cmd[2]] = json.loads(cmd[3])
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with mock.patch.object(pc.subprocess, "run", side_effect=_fake_run_upd), mock.patch.object(pc, "log_gate"):
            verdict, reason, merged = pc.post_card("mail-train-msg2", followup_card, use_ai=False, dry_run=False)
            self.assertEqual(verdict, "MERGED")
            self.assertIn("mail-train-msg1", reason)
            self.assertIn("meldungen/mail-train-msg1", written)
            self.assertNotIn("status", written["meldungen/mail-train-msg1"])
            self.assertNotIn("meldungen/mail-train-msg2", written)
            self.assertIn("msg2", written["meldungen/mail-train-msg1"]["covered_message_ids"])
            self.assertIn("Zweite Mail im selben Thread", written["meldungen/mail-train-msg1"]["karte"]["text"])

            # Near 3600-char boundary: new follow-up update MUST NOT be truncated away
            long_existing = {
                "id": "mail-train-long1",
                "status": "offen",
                "thread_id": "thr-long",
                "karte": {"typ": "text", "text": "A" * 3590},
            }
            changed_l, merged_l = pc._merge_thread_followup(long_existing, "mail-train-long2", followup_card)
            self.assertTrue(changed_l)
            self.assertIn("Zweite Mail im selben Thread", merged_l["karte"]["text"])
            self.assertLessEqual(len(merged_l["karte"]["text"]), 3600)

            # Empty inc_ids with identical text -> no infinite re-merge loop
            plain_existing = {"id": "card-1", "status": "offen", "thread_id": "thr-x", "karte": {"text": "Hello"}}
            plain_inc = {"status": "offen", "thread_id": "thr-x", "karte": {"text": "Hello"}}
            changed_p, _ = pc._merge_thread_followup(plain_existing, "card-2", plain_inc)
            self.assertFalse(changed_p)

            # Already-covered copy -> DEDUP (no redundant write)
            existing_open["covered_message_ids"] = ["msg2"]
            written.clear()
            verdict_dup, _, _ = pc.post_card("mail-train-msg2", followup_card, use_ai=False, dry_run=False)
            self.assertEqual(verdict_dup, "DEDUP")
            self.assertEqual(written, {})

    def test_queue_worker_post_card_and_tilde_exec_safety(self):
        qw = _load("qw_gate_test", "core/octo-queue-worker")
        sc = qw.StoreClient(env={})
        with mock.patch.object(qw.pathlib.Path, "is_file", return_value=True), \
             mock.patch.object(qw.subprocess, "run", return_value=subprocess.CompletedProcess(["octo-post-card"], 2, "", "BLOCK")), \
             mock.patch.object(sc, "set_doc") as m_set:
            self.assertFalse(sc.post_card("c-blocked", {"thema": "x"}, allow_alarm=True))
            m_set.assert_not_called()

        # ~/-prefixed command is expanded and missing binary returns 127 cleanly instead of raising OSError
        qp = qw.QueueProcessor(sc, cfg={"core": {"allowed_cmd_prefixes": ["~/.local/bin/octo-"]}})
        rc, out, err = qp._exec_cmd_with_heartbeat(
            {"id": "j-tilde", "cmd": ["~/.local/bin/octo-does-not-exist-xyz"]},
            "fast",
        )
        self.assertEqual(rc, 127)
        self.assertIn("exec_error", err)

    def test_mail_triage_collects_v3_queued_snoozes(self):
        mt = _load("mt_snooze_test", "core/octo-mail-triage")
        snooze_doc = json.dumps({
            "id": "snooze-1",
            "status": "queued",
            "type": "snooze_reminder",
            "payload": {"card_id": "mail-train-abc999"},
        })

        def _fake_run(cmd, **kwargs):
            if cmd[2] == "queue" and cmd[3] == "status=queued":
                return subprocess.CompletedProcess(cmd, 0, stdout=snooze_doc + "\n", stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with mock.patch.object(mt.subprocess, "run", side_effect=_fake_run):
            ids = mt.collect_active_board_mail_ids("/bin/true")
            self.assertIn("abc999", ids)

    def test_octo_mail_thread_validation_and_attachments_hardening(self):
        om = _load("om_att_test", "core/octo-mail")
        # cmd_thread rejects path traversal
        with self.assertRaises(SystemExit):
            om.cmd_thread(argparse.Namespace(thread_id="../messages/12345678"))

        # _validate_save_dir allows only /tmp, ~/.cache/octo, ~/Downloads
        for bad_dir in ("~/.ssh", "~/.config/octo/secrets", "~/.config/systemd/user", "~/.local/bin"):
            with self.assertRaises(ValueError):
                om._validate_save_dir(bad_dir)

        pdf_bytes = b"%PDF-1.4 sample attachment content"
        pdf_b64 = base64.urlsafe_b64encode(pdf_bytes).decode("ascii")
        fake_msg = {
            "id": "19a1b2c3d4e5f600",
            "threadId": "19a1b2c3d4e5f600",
            "labelIds": ["INBOX"],
            "snippet": "See attached PDF",
            "payload": {
                "mimeType": "multipart/mixed",
                "headers": [
                    {"name": "From", "value": "sender@example.com"},
                    {"name": "To", "value": "owner@example.com"},
                    {"name": "Subject", "value": "Invoice PDF"},
                    {"name": "Date", "value": "Thu, 04 Dec 2026 09:00:00 +0100"},
                ],
                "parts": [
                    {"mimeType": "text/plain", "body": {"data": base64.urlsafe_b64encode(b"See attached.").decode("ascii")}},
                    {"filename": "../../Invoice 2026.pdf", "mimeType": "application/pdf", "body": {"attachmentId": "ATT_ID_1", "size": len(pdf_bytes)}},
                ],
            },
        }

        def _fake_api(path, method="GET", payload=None):
            if path.endswith("?format=full"):
                return fake_msg
            if "/attachments/ATT_ID_1" in path:
                return {"size": len(pdf_bytes), "data": pdf_b64}
            raise AssertionError(f"unexpected api path: {path}")

        with mock.patch.object(om, "api", side_effect=_fake_api):
            buf = io.StringIO()
            with redirect_stdout(buf):
                self.assertEqual(om.cmd_read(argparse.Namespace(id="19a1b2c3d4e5f600")), 0)
            read_out = json.loads(buf.getvalue())
            self.assertEqual(len(read_out["attachments"]), 1)

            with tempfile.TemporaryDirectory() as td:
                buf2 = io.StringIO()
                with redirect_stdout(buf2):
                    self.assertEqual(om.cmd_attachments(argparse.Namespace(id="19a1b2c3d4e5f600", save_dir=td)), 0)
                att_out = json.loads(buf2.getvalue())
                saved = pathlib.Path(att_out["attachments"][0]["saved_path"])
                self.assertEqual(saved.parent, pathlib.Path(td))
                self.assertNotIn("..", saved.name)
                self.assertEqual(saved.read_bytes(), pdf_bytes)
                self.assertEqual(stat.S_IMODE(os.stat(saved).st_mode), 0o600)

    def test_chat_daemon_readonly_settings_and_privacy_safe_notifications(self):
        src = (REPO / "core" / "octo-chat-daemon").read_text(encoding="utf-8")
        tree = ast.parse(src)
        ns: dict = {"re": re, "json": json, "HOME": pathlib.Path.home()}
        for node in tree.body:
            if isinstance(node, ast.Assign):
                for tgt in node.targets:
                    if isinstance(tgt, ast.Name) and tgt.id in ("_HOME_STR", "CARD_NOTE_READONLY_SETTINGS"):
                        exec(compile(ast.Module(body=[node], type_ignores=[]), "<chat-daemon>", "exec"), ns)
            elif isinstance(node, ast.FunctionDef) and node.name == "_format_card_note_notification":
                exec(compile(ast.Module(body=[node], type_ignores=[]), "<chat-daemon>", "exec"), ns)

        ro_cfg = json.loads(ns["CARD_NOTE_READONLY_SETTINGS"])
        self.assertFalse(ro_cfg["allowNonWorkspaceAccess"])
        self.assertNotIn("read_file(*)", ro_cfg["permissions"]["allow"])
        self.assertIn("command(octo-mail attachments)", ro_cfg["permissions"]["allow"])
        self.assertIn("write_file", ro_cfg["permissions"]["deny"])
        self.assertIn("edit_file", ro_cfg["permissions"]["deny"])
        self.assertIn("read_file(*/.config/gcloud/*)", ro_cfg["permissions"]["deny"])
        self.assertIn("read_file(*/.ssh/*)", ro_cfg["permissions"]["deny"])
        self.assertIn("read_file(/proc/*)", ro_cfg["permissions"]["deny"])
        self.assertNotIn("command(octo-mail attachments)", ro_cfg["permissions"]["deny"])
        self.assertIn("command(octo-mail draft)", ro_cfg["permissions"]["deny"])
        self.assertIn("command(octo-mail label)", ro_cfg["permissions"]["deny"])
        self.assertIn("command(git)", ro_cfg["permissions"]["deny"])
        self.assertFalse(any("git" in a for a in ro_cfg["permissions"]["allow"]))
        self.assertNotIn("command(*)", ro_cfg["permissions"]["allow"])
        # Verify call-site guards in octo-chat-daemon source
        self.assertIn('if res.get("session_id") and not is_card_note:', src)
        self.assertIn("if not raw_ans and session_id and not is_card_note:", src)
        self.assertIn("readonly=is_card_note", src)

        t_ok, b_ok = ns["_format_card_note_notification"]("### Rechnung prüfen (`Ops`)\n\nDetails", failed=False)
        self.assertTrue(t_ok.startswith("Brain-Check fertig:"))
        self.assertIn("Rechnung prüfen (Ops)", t_ok)
        self.assertNotIn("Details", b_ok)

        t_err, b_err = ns["_format_card_note_notification"]("Rechnung prüfen", failed=True)
        self.assertTrue(t_err.startswith("Brain-Check fehlgeschlagen:"))
        self.assertIn("Fehler/Timeout", b_err)


if __name__ == "__main__":
    unittest.main()
