#!/usr/bin/env python3
"""Stage 3 verification suite: Google connectors, stateless Mail-Triage + Airbag E2E, and octo_setup."""
from __future__ import annotations

import base64
import json
import os
import pathlib
import stat
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from typing import Any

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "core"))
sys.path.insert(0, str(REPO_ROOT / "tests"))

import octo_google
import octo_mail_triage
import octo_setup
import octo_store
import octo_worker
from test_stage2 import MemoryBoardStore


class FakeMailConn:
    """In-memory GmailConnector stand-in for E2E triage + worker tests."""

    def __init__(self, messages: list[dict[str, Any]], attachments: dict[tuple[str, str], bytes] | None = None):
        self.messages = {m["id"]: m for m in messages}
        self.attachments = dict(attachments or {})
        self.archived: list[tuple[list[str], list[str]]] = []
        self.list_calls = 0

    def list_unseen(self, *, query: str = "", max_results: int = 20) -> list[dict[str, str]]:
        self.list_calls += 1
        return [{"id": mid, "thread_id": m.get("thread_id", "")} for mid, m in list(self.messages.items())[:max_results]]

    def get_message(self, message_id: str) -> dict[str, Any]:
        return dict(self.messages[message_id])

    def download_attachment(self, *, message_id: str, attachment_id: str) -> dict[str, Any]:
        return {"content": self.attachments[(message_id, attachment_id)], "mime_type": "application/pdf"}

    def archive(self, message_ids: list[str], *, labels: list[str] | None = None) -> dict[str, Any]:
        self.archived.append((list(message_ids), list(labels or [])))
        return {"url": f"https://mail.google.com/mail/u/0/#all/{message_ids[0]}", "labels": list(labels or [])}


class FakeDriveConn:
    def __init__(self) -> None:
        self.uploaded: list[dict[str, Any]] = []

    def find_by_octo_key(self, *, folder_id: str, octo_key: str) -> dict[str, Any] | None:
        return None

    def upload_file(self, *, folder_id: str, filename: str, content: bytes, mime_type: str = "application/pdf", octo_key: str = "") -> dict[str, Any]:
        self.uploaded.append({"folder_id": folder_id, "filename": filename, "octo_key": octo_key})
        return {"file_id": "drv-1", "url": "https://drive.google.com/file/d/drv-1/view"}


class FakeBundle:
    def __init__(self, mail: FakeMailConn, drive: FakeDriveConn | None = None):
        self.mail = mail
        self.drive = drive
        self.calendar = None


class TestStage3GoogleConnectors(unittest.TestCase):
    def test_oauth_refresh_saves_0600_and_gmail_drive_calendar_calls(self) -> None:
        calls: list[tuple[str, str, dict[str, str], bytes | None]] = []

        def fake_http(method: str, url: str, headers: dict[str, str], body: bytes | None) -> tuple[int, bytes]:
            calls.append((method, url, headers, body))
            if "oauth2.googleapis.com/token" in url:
                return 200, json.dumps({"access_token": "fresh-tok", "expires_in": 3600}).encode("utf-8")
            if url.endswith("/labels") and method == "GET":
                return 200, json.dumps({"labels": [{"id": "LBL_SEEN", "name": "Agent/Seen"}]}).encode("utf-8")
            if "/messages/m1/modify" in url:
                return 200, b"{}"
            if "/drafts" in url:
                return 200, json.dumps({"id": "d-42"}).encode("utf-8")
            if "/messages/send" in url:
                return 200, json.dumps({"id": "s-99"}).encode("utf-8")
            if "/messages?" in url:
                return 200, json.dumps({"messages": [{"id": "m1", "threadId": "t1"}]}).encode("utf-8")
            if "/messages/m1?format=full" in url:
                body_b64 = base64.urlsafe_b64encode(b"Hallo Welt").decode("ascii")
                return 200, json.dumps({
                    "id": "m1",
                    "threadId": "t1",
                    "snippet": "Hallo",
                    "payload": {
                        "headers": [
                            {"name": "From", "value": "alice@example.com"},
                            {"name": "Subject", "value": "Rechnung"},
                            {"name": "Date", "value": "Wed, 16 Dec 2026 09:00:00 +0000"},
                        ],
                        "parts": [
                            {"mimeType": "text/plain", "body": {"data": body_b64}},
                            {"mimeType": "application/pdf", "filename": "inv.pdf", "body": {"attachmentId": "att1", "size": 12}},
                        ],
                    },
                }).encode("utf-8")
            if "/attachments/att1" in url:
                return 200, json.dumps({"data": base64.urlsafe_b64encode(b"%PDF-1.4").decode("ascii")}).encode("utf-8")
            if "drive/v3/files?" in url and method == "GET":
                return 200, json.dumps({"files": [{"id": "f1", "webViewLink": "https://drive.google.com/file/d/f1/view"}]}).encode("utf-8")
            if "upload/drive/v3/files" in url and method == "POST":
                return 200, json.dumps({"id": "f2", "webViewLink": "https://drive.google.com/file/d/f2/view"}).encode("utf-8")
            if "calendar/v3/calendars/primary/events" in url and method == "POST":
                return 200, json.dumps({"id": "ev1", "htmlLink": "https://calendar.google.com/ev1"}).encode("utf-8")
            return 404, b"not found"

        with tempfile.TemporaryDirectory() as td:
            tok_file = pathlib.Path(td) / "gmail_token.json"
            tok_file.write_text(json.dumps({
                "access_token": "expired-tok",
                "refresh_token": "ref-123",
                "client_id": "cid",
                "client_secret": "csec",
                "expires_at": 100,
            }), encoding="utf-8")

            ts = octo_google.OAuthTokenSource(tok_file, http_fn=fake_http, time_fn=lambda: 1000.0)
            gmail = octo_google.GmailConnector(ts, http_fn=fake_http)
            drive = octo_google.DriveConnector(ts, http_fn=fake_http)
            cal = octo_google.CalendarConnector(ts, http_fn=fake_http)

            # 1. Refresh happens once and writes 0600 file
            unseen = gmail.list_unseen()
            self.assertEqual(unseen, [{"id": "m1", "thread_id": "t1"}])
            self.assertEqual(stat.S_IMODE(tok_file.stat().st_mode), 0o600)
            self.assertEqual(json.loads(tok_file.read_text(encoding="utf-8"))["access_token"], "fresh-tok")

            # 2. Message + attachment + archive + draft + send
            msg = gmail.get_message("m1")
            self.assertEqual(msg["body_text"], "Hallo Welt")
            self.assertEqual(msg["attachments"][0]["filename"], "inv.pdf")
            self.assertEqual(gmail.download_attachment(message_id="m1", attachment_id="att1")["content"], b"%PDF-1.4")
            arch = gmail.archive(["m1"], labels=["Agent/Seen"])
            self.assertIn("#all/m1", arch["url"])
            dr = gmail.create_draft(to="bob@example.com", subject="Hi", body="Text")
            self.assertEqual(dr["draft_id"], "d-42")
            sn = gmail.send_message(to="bob@example.com", subject="Hi", body="Text")
            self.assertEqual(sn["message_id"], "s-99")

            # 3. CRLF header injection rejected
            with self.assertRaises(octo_google.GoogleAPIError):
                gmail.create_draft(to="bob@example.com\r\nBcc: evil@example.org", subject="Hi", body="Text")

            # 4. Drive idempotency + multipart upload with octo_key
            found = drive.find_by_octo_key(folder_id="fld'1", octo_key="k'1")
            self.assertEqual(found["file_id"], "f1")
            up = drive.upload_file(folder_id="fld1", filename="inv.pdf", content=b"%PDF-1.4", octo_key="idem-1")
            self.assertEqual(up["file_id"], "f2")
            up_body = calls[-1][3] or b""
            self.assertIn(b'"octo_key": "idem-1"', up_body)

            # 5. Calendar internal (sendUpdates=none) vs invite (sendUpdates=all)
            cal.create_event(title="Focus", start_iso="2026-12-17T10:00:00Z", end_iso="2026-12-17T11:00:00Z", attendees=[])
            self.assertIn("sendUpdates=none", calls[-1][1])
            cal.create_event(title="Call", start_iso="2026-12-17T12:00:00Z", end_iso="2026-12-17T13:00:00Z", attendees=["alice@example.com"])
            self.assertIn("sendUpdates=all", calls[-1][1])


class TestStage3MailTriageAndSetup(unittest.TestCase):
    def setUp(self) -> None:
        self.store = MemoryBoardStore()
        self.notifies: list[tuple[str, str]] = []
        self.store.notify = lambda title, body: self.notifies.append((title, body))  # type: ignore[attr-defined]
        self.now_dt = datetime(2026, 12, 16, 10, 0, 0, tzinfo=timezone.utc)
        self.now_s = "2026-12-16T10:00:00Z"

    def test_triage_e2e_auto_newsletter_and_airbag_blocks_unreadable_pdf(self) -> None:
        self.store.set_doc("rules", "r-news", {
            "scope": "mail",
            "action_type": "mail.archive",
            "text": "Reine Werbe-Newsletter archivieren",
            "auto": True,
            "active": True,
            "hits": 0,
        })
        msgs = [
            {
                "id": "m-news-1",
                "thread_id": "t-1",
                "from": "news@example.com",
                "subject": "Wochen-Newsletter",
                "date": "Wed, 16 Dec 2026 09:30:00 +0000",
                "snippet": "Neuigkeiten",
                "body_text": "Aktuelle Tipps der Woche.",
                "attachments": [],
            },
            {
                "id": "m-pdf-bad",
                "thread_id": "t-2",
                "from": "billing@example.com",
                "subject": "Dokument im Anhang",
                "date": "Wed, 16 Dec 2026 09:40:00 +0000",
                "snippet": "Siehe Anhang",
                "body_text": "Anbei das PDF.",
                "attachments": [{"attachment_id": "a1", "filename": "scan.pdf", "mime_type": "application/pdf"}],
            },
        ]
        mail_conn = FakeMailConn(msgs, attachments={("m-pdf-bad", "a1"): b"not-a-valid-pdf"})

        def fake_runner(prompt: str) -> str:
            if "m-news-1" in prompt:
                return json.dumps({
                    "skip": False,
                    "title": "Newsletter archivieren",
                    "summary": "Wöchentlicher Newsletter.",
                    "reason": "Passt auf Newsletter-Regel",
                    "rule_id": "r-news",
                    "action": {
                        "op": "mail.archive",
                        "params": {"message_id": "m-news-1"},
                        "idempotency_key": "tri-m-news-1",
                    },
                })
            # Even if LLM mistakenly tries to auto-archive the unreadable PDF email:
            return json.dumps({
                "skip": False,
                "title": "PDF-Mail archivieren",
                "summary": "Mail mit PDF.",
                "reason": "Versuche Auto-Archiv",
                "rule_id": "r-news",
                "action": {
                    "op": "mail.archive",
                    "params": {"message_id": "m-pdf-bad"},
                    "idempotency_key": "tri-m-pdf-bad",
                },
            })

        res = octo_mail_triage.run_mail_triage(
            store=self.store,
            mail_conn=mail_conn,
            runner=fake_runner,
            allowed_drive_folders={"folder_finance_01"},
            pdf_extractor=lambda _: ("", False, False),
            clock=lambda: self.now_s,
            now_ts_fn=lambda: self.now_dt.timestamp(),
        )
        self.assertEqual(res["outcome"], "NEEDS_OWNER")
        self.assertEqual(res["auto_enqueued"], 1)
        self.assertEqual(res["cards_created"], 1)

        # Zero direct external side-effects in triage itself!
        self.assertEqual(mail_conn.archived, [])
        # Unreadable PDF was forced to a single-format CARD by Post-LLM Airbag
        card = self.store.get_doc("cards", "tri-m-pdf-bad")
        self.assertIsNotNone(card)
        self.assertEqual(card["status"], "open")
        self.assertEqual(card["source"], "Gmail")
        self.assertIn("anhang", card["card_reason"].lower())
        self.assertIn("source_context", card)

        # Re-running triage is idempotent (skips already queued/carded messages)
        res2 = octo_mail_triage.run_mail_triage(
            store=self.store,
            mail_conn=mail_conn,
            runner=lambda _: (_ for _ in ()).throw(AssertionError("runner must not be called again")),
            allowed_drive_folders={"folder_finance_01"},
            clock=lambda: self.now_s,
            now_ts_fn=lambda: self.now_dt.timestamp(),
        )
        self.assertEqual(res2["outcome"], "GREEN")
        self.assertEqual(res2["auto_enqueued"], 0)
        self.assertEqual(res2["cards_created"], 0)

        # Now SlimWorker processes the queued AUTO newsletter action through octo_actions!
        worker = octo_worker.SlimWorker(
            self.store,
            {"allowed_drive_folders": ["folder_finance_01"]},
            connectors=FakeBundle(mail_conn),
            clock=lambda: self.now_dt,
        )
        self.assertEqual(worker.step_lane("fast"), "GREEN")
        self.assertEqual(mail_conn.archived, [(["m-news-1"], ["Agent/Seen"])])
        self.assertEqual(self.store.get_doc("rules", "r-news")["hits"], 1)
        self.assertTrue(len(self.store.list_col("activity")) >= 1)

    def test_triage_not_aus_and_fail_closed_stopps(self) -> None:
        mail_conn = FakeMailConn([{"id": "m1", "subject": "Hi"}])
        called: list[str] = []

        # Scoped NOT-AUS pauses triage with zero Gmail/LLM calls
        self.store.set_doc("stopps", "mail", {"scope": "mail", "active": True})
        r_stop = octo_mail_triage.run_mail_triage(
            store=self.store, mail_conn=mail_conn, runner=lambda p: (called.append(p) or "{}"),
        )
        self.assertEqual(r_stop["outcome"], "GREEN")
        self.assertEqual(mail_conn.list_calls, 0)
        self.assertEqual(called, [])

        # Unreadable stopps fails closed with RED
        self.store.fail_stopps = True
        r_red = octo_mail_triage.run_mail_triage(
            store=self.store, mail_conn=mail_conn, runner=lambda p: (called.append(p) or "{}"),
        )
        self.assertEqual(r_red["outcome"], "RED")
        self.assertEqual(mail_conn.list_calls, 0)

    def test_triage_pdf_airbag_matrix_and_per_message_isolation(self) -> None:
        self.store.set_doc("rules", "r-inv", {
            "scope": "mail",
            "action_type": "drive.file_attachment",
            "allowed_target": "folder_finance_01",
            "text": "Bezahlte Rechnungen automatisch ablegen",
            "auto": True,
            "active": True,
            "hits": 0,
        })
        msgs = [
            {
                "id": "m-good-pdf",
                "thread_id": "t-g",
                "from": "billing@example.com",
                "subject": "Beleg bezahlt",
                "date": "Wed, 16 Dec 2026 09:00:00 +0000",
                "snippet": "Automatisch abgebucht",
                "body_text": "Bereits bezahlt per SEPA-Lastschrift.",
                "attachments": [{"attachment_id": "a1", "filename": "beleg.pdf", "mime_type": "application/pdf"}],
            },
            {
                "id": "m-crit-pdf",
                "thread_id": "t-c",
                "from": "billing@example.com",
                "subject": "Vertragsdokument",
                "date": "Wed, 16 Dec 2026 09:05:00 +0000",
                "snippet": "Siehe Anhang",
                "body_text": "Anbei Ihr Dokument.",
                "attachments": [{"attachment_id": "a2", "filename": "doc.pdf", "mime_type": "application/pdf"}],
            },
            {
                "id": "m-trunc-pdf",
                "thread_id": "t-t",
                "from": "billing@example.com",
                "subject": "Langer Beleg",
                "date": "Wed, 16 Dec 2026 09:10:00 +0000",
                "snippet": "Anhang",
                "body_text": "Bereits bezahlt.",
                "attachments": [{"attachment_id": "a3", "filename": "long.pdf", "mime_type": "application/pdf"}],
            },
            {
                "id": "m-noext-pdf",
                "thread_id": "t-n",
                "from": "billing@example.com",
                "subject": "Anhang ohne Endung",
                "date": "Wed, 16 Dec 2026 09:12:00 +0000",
                "snippet": "Anhang",
                "body_text": "Bereits bezahlt.",
                "attachments": [{"attachment_id": "a4", "filename": "download", "mime_type": "application/pdf"}],
            },
            {
                "id": "m-boom",
                "thread_id": "t-b",
                "from": "x@example.com",
                "subject": "Timeout Test",
                "date": "Wed, 16 Dec 2026 09:15:00 +0000",
                "snippet": "Boom",
                "body_text": "Timeout",
                "attachments": [],
            },
        ]
        atts = {
            ("m-good-pdf", "a1"): b"GOOD",
            ("m-crit-pdf", "a2"): b"CRIT",
            ("m-trunc-pdf", "a3"): b"TRUNC",
            ("m-noext-pdf", "a4"): b"BAD",
        }
        mail_conn = FakeMailConn(msgs, attachments=atts)
        drive_conn = FakeDriveConn()

        def fake_pdf(raw: bytes) -> tuple[str, bool, bool]:
            if raw == b"GOOD":
                return ("Rechnung Nr. 12345 — Betrag 49,00 EUR bereits bezahlt per Kreditkarte.", True, False)
            if raw == b"CRIT":
                return ("Hiermit bestätigen wir die Kündigung Ihres Vertrags zum Monatsende.", True, False)
            if raw == b"TRUNC":
                return ("Sehr langer Belegtext der abgeschnitten wurde und bezahlt ist.", True, True)
            return ("", False, False)

        def fake_runner(prompt: str) -> str:
            if "m-boom" in prompt:
                raise RuntimeError("chat_runner_timeout_60s")
            for mid, aid, fn in [
                ("m-good-pdf", "a1", "beleg.pdf"),
                ("m-crit-pdf", "a2", "doc.pdf"),
                ("m-trunc-pdf", "a3", "long.pdf"),
                ("m-noext-pdf", "a4", "download"),
            ]:
                if mid in prompt:
                    return json.dumps({
                        "skip": False,
                        "title": f"Ablage {fn}",
                        "summary": "PDF ablegen",
                        "reason": "Passt auf Rechnungs-Regel",
                        "rule_id": "r-inv",
                        "action": {
                            "op": "drive.file_attachment",
                            "params": {"message_id": mid, "attachment_id": aid, "filename": fn, "folder_id": "folder_finance_01"},
                            "idempotency_key": f"tri-{mid}",
                        },
                    })
            return '{"skip": true}'

        res = octo_mail_triage.run_mail_triage(
            store=self.store,
            mail_conn=mail_conn,
            runner=fake_runner,
            allowed_drive_folders={"folder_finance_01"},
            pdf_extractor=fake_pdf,
            clock=lambda: self.now_s,
            now_ts_fn=lambda: self.now_dt.timestamp(),
        )
        # Batch survived m-boom exception and honestly reports RED + counts
        self.assertEqual(res["outcome"], "RED")
        self.assertEqual(res["errors"], 1)
        self.assertEqual(res["auto_enqueued"], 1)
        self.assertEqual(res["cards_created"], 3)

        # Readable PDF went to AUTO queue -> SlimWorker uploads to Drive!
        worker = octo_worker.SlimWorker(
            self.store,
            {"allowed_drive_folders": ["folder_finance_01"]},
            connectors=FakeBundle(mail_conn, drive_conn),
            clock=lambda: self.now_dt,
        )
        self.assertEqual(worker.step_lane("fast"), "GREEN")
        self.assertEqual(len(drive_conn.uploaded), 1)
        self.assertEqual(drive_conn.uploaded[0]["filename"], "beleg.pdf")

        # Critical PDF, truncated PDF, and extensionless unreadable PDF were all caught by Airbag
        self.assertIn("kritischer inhalt", self.store.get_doc("cards", "tri-m-crit-pdf")["card_reason"].lower())
        self.assertIn("gekürzt", self.store.get_doc("cards", "tri-m-trunc-pdf")["card_reason"].lower())
        self.assertEqual(self.store.get_doc("cards", "tri-m-noext-pdf")["status"], "open")

    def test_octo_setup_init_systemd_doctor_and_stop(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_p = pathlib.Path(td) / "config.json"
            db_p = pathlib.Path(td) / "octo.db"
            rc1, out1 = octo_setup.cmd_init(cfg_p, REPO_ROOT / "config" / "octo.example.json", db_path=str(db_p))
            self.assertEqual(rc1, 0)
            self.assertTrue(out1["created"])
            self.assertTrue(out1.get("initial_password"))
            self.assertEqual(stat.S_IMODE(cfg_p.stat().st_mode), 0o600)
            self.assertTrue(db_p.is_file())
            self.assertEqual(stat.S_IMODE(db_p.stat().st_mode), 0o600)
            # Generated config MUST load cleanly in OctoStore with zero cloud/GCP settings
            st_check = octo_store.OctoStore(config_path=str(cfg_p))
            self.assertEqual(st_check.db_path, str(db_p))
            self.assertEqual(st_check.url, "http://127.0.0.1:8787")
            rc2, out2 = octo_setup.cmd_init(cfg_p, REPO_ROOT / "config" / "octo.example.json", db_path=str(db_p))
            self.assertEqual(rc2, 0)
            self.assertFalse(out2["created"])

            # Password rotation via set-password works and persists 0600
            rc_pw, _ = octo_setup.cmd_set_password(cfg_p, "new-owner-pass-2026")
            self.assertEqual(rc_pw, 0)
            cfg_after = json.loads(cfg_p.read_text(encoding="utf-8"))
            self.assertTrue(octo_store.verify_password("new-owner-pass-2026", cfg_after["auth"]["password_hash"]))

            # Systemd units: Type=simple, Restart=always, zero standalone timers
            units = octo_setup.render_systemd_units(REPO_ROOT)
            self.assertEqual(sorted(units.keys()), ["octo-board.service", "octo-chat.service", "octo-worker.service"])
            for content in units.values():
                self.assertIn("Type=simple", content)
                self.assertIn("Restart=always", content)
                self.assertNotIn("[Timer]", content)

            # Doctor passes green on a fresh greenfield config without any Google/GCP setup
            cfg_after["chat"] = {"mode": "agent", "cmd": []}
            cfg_p.write_text(json.dumps(cfg_after), encoding="utf-8")
            rc_doc, doc_out = octo_setup.cmd_doctor(cfg_path=cfg_p, repo_root=REPO_ROOT)
            self.assertEqual(rc_doc, 0, doc_out)
            self.assertTrue(doc_out["ok"])

        # Stop / resume CLI helper
        rc_s, _ = octo_setup.cmd_stop_toggle(self.store, "mail", True)
        self.assertEqual(rc_s, 0)
        self.assertIs(self.store.get_doc("stopps", "mail")["active"], True)
        rc_bad, _ = octo_setup.cmd_stop_toggle(self.store, "bogus", True)
        self.assertEqual(rc_bad, 1)


if __name__ == "__main__":
    unittest.main()
