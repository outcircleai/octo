#!/usr/bin/env python3
"""Regression tests for Issues #26 (queue failure ack) and #27 (thread_id dedup + mail attachments)."""
from __future__ import annotations

import argparse
import base64
import importlib.machinery
import importlib.util
import io
import json
import pathlib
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
    def test_brain_oversight_sets_ack_queue_ids(self):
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
            {"id": "job-red-1", "status": "RED", "scope": "ops", "priority": 1, "updated_at": "2026-12-04T09:00:00Z", "summary": "boom"},
            {"id": "job-red-2", "status": "RED", "scope": "sales", "priority": 2, "updated_at": "2026-12-04T09:30:00Z", "summary": "err"},
        ]
        with mock.patch.object(bo, "synthesize_diagnosis", side_effect=lambda _p, fb: fb):
            inc = bo.run_incident(
                _Store(docs),
                job_id="job-red-1",
                scope="ops",
                priority=1,
                reason="boom",
                self_id="brain-inc-job-red-1",
                now_dt=now_dt,
            )
            self.assertEqual(inc["card"]["ack_queue_ids"], ["job-red-1"])
            self.assertEqual(inc["card"]["queue_job_id"], "")

            pb = bo.run_post_batch(_Store(docs), now_dt, "brain-post-batch-2026-12-04")
            self.assertEqual(pb["card"]["ack_queue_ids"], ["job-red-1", "job-red-2"])
            self.assertEqual(pb["card"]["queue_job_id"], "")

        # Acknowledged newer run must supersede an older RED run for the same job_key
        mixed_docs = [
            {"id": "job-1-old", "job_key": "sync-a", "status": "RED", "scope": "ops", "priority": 1, "updated_at": "2026-12-04T08:00:00Z"},
            {"id": "job-1-new", "job_key": "sync-a", "status": "acknowledged", "scope": "ops", "priority": 1, "updated_at": "2026-12-04T09:00:00Z"},
        ]
        self.assertEqual(bo.find_unresolved_reds(mixed_docs, now_dt, window_h=24), [])

    def test_card_actions_acknowledges_red_and_legacy_alert_cards(self):
        ca = _load("ca_ack_test", "core/octo-card-actions")
        fake_db = {
            "queue/job-red-1": {"id": "job-red-1", "status": "RED"},
            "queue/job-green-1": {"id": "job-green-1", "status": "GREEN"},
            "queue/q-legacy-9": {"id": "q-legacy-9", "status": "failed"},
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
            # Brain oversight card with ack_queue_ids + unsafe path traversal entries + GREEN entry
            res1 = ca.acknowledge_queue_failures(
                {"id": "qcard-brain-1", "ack_queue_ids": ["job-red-1", "job-green-1", "..", ".", "foo..bar", "../etc/passwd"]},
                "quittieren",
            )
            self.assertEqual(res1, "ack_queue->job-red-1")
            self.assertIn("queue/job-red-1", updates)
            self.assertEqual(updates["queue/job-red-1"]["status"], "acknowledged")
            self.assertNotIn("queue/job-green-1", updates)
            self.assertNotIn("queue/..", updates)
            self.assertNotIn("queue/.", updates)

            # Legacy alert-queue-fail-<qid> card
            res2 = ca.acknowledge_queue_failures(
                {"id": "alert-queue-fail-q-legacy-9"},
                "ok",
            )
            self.assertEqual(res2, "ack_queue->q-legacy-9")
            self.assertEqual(updates["queue/q-legacy-9"]["status"], "acknowledged")

            # Unrelated choice does not acknowledge
            res3 = ca.acknowledge_queue_failures(
                {"id": "qcard-brain-1", "ack_queue_ids": ["job-red-1"]},
                "snooze",
            )
            self.assertIsNone(res3)


class TestIssue27ThreadDedupAndMailAttachments(unittest.TestCase):
    def test_post_card_dedups_open_card_with_same_thread_id(self):
        pc = _load("pc_dedup_test", "core/octo-post-card")
        existing_open = json.dumps({
            "id": "mail-train-msg1",
            "status": "offen",
            "thread_id": "thr-abc123",
            "thema": "Original Thread Card",
        })
        new_card = {
            "arm": "Ops",
            "thema": "Follow-up in same thread",
            "status": "offen",
            "thread_id": "thr-abc123",
            "karte": {
                "typ": "text",
                "text": "Zweite Mail im selben Thread mit konkretem Inhalt.",
                "knoepfe": ["ok"],
                "warum": "Thread-Antwort eingegangen",
                "haengt_daran": "Antwort auf bestehende Anfrage",
            },
        }
        calls: list[list[str]] = []

        def _fake_run(cmd, **kwargs):
            calls.append(cmd)
            if "list" in cmd:
                return subprocess.CompletedProcess(cmd, 0, stdout=existing_open + "\n", stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with mock.patch.object(pc.subprocess, "run", side_effect=_fake_run), mock.patch.object(pc, "log_gate"):
            verdict, reason, _ = pc.post_card("mail-train-msg2", new_card, use_ai=False, dry_run=False)
            self.assertEqual(verdict, "DEDUP")
            self.assertIn("mail-train-msg1", reason)
            # Must NOT have called `set meldungen/mail-train-msg2`
            self.assertFalse(any("set" in c for c in calls))

            # Updating the SAME card id is allowed
            verdict_same, _, _ = pc.post_card("mail-train-msg1", new_card, use_ai=False, dry_run=False)
            self.assertEqual(verdict_same, "PASS")
            self.assertTrue(any("set" in c for c in calls))

    def test_octo_mail_attachments_list_download_and_read_metadata(self):
        om = _load("om_att_test", "core/octo-mail")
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
                    {
                        "mimeType": "text/plain",
                        "body": {"data": base64.urlsafe_b64encode(b"Please see attached.").decode("ascii")},
                    },
                    {
                        "filename": "../../Invoice 2026.pdf",
                        "mimeType": "application/pdf",
                        "body": {"attachmentId": "ATT_ID_1", "size": len(pdf_bytes)},
                    },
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
            # 1) read includes attachments metadata
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = om.cmd_read(argparse.Namespace(id="19a1b2c3d4e5f600"))
            self.assertEqual(rc, 0)
            read_out = json.loads(buf.getvalue())
            self.assertEqual(len(read_out["attachments"]), 1)
            self.assertEqual(read_out["attachments"][0]["mimeType"], "application/pdf")

            # 2) attachments --save-dir downloads safely with sanitized filename
            with tempfile.TemporaryDirectory() as td:
                buf2 = io.StringIO()
                with redirect_stdout(buf2):
                    rc2 = om.cmd_attachments(argparse.Namespace(id="19a1b2c3d4e5f600", save_dir=td))
                self.assertEqual(rc2, 0)
                att_out = json.loads(buf2.getvalue())
                saved = pathlib.Path(att_out["attachments"][0]["saved_path"])
                self.assertEqual(saved.parent, pathlib.Path(td))
                self.assertNotIn("..", saved.name)
                self.assertEqual(saved.read_bytes(), pdf_bytes)


if __name__ == "__main__":
    unittest.main()
