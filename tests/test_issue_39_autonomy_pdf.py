"""End-to-end regression & security tests for GitHub Issue #39:
- Point 1: `octo-mail attachments` in STRICT READ-ONLY whitelist + `--extract-text` bounded PDF extraction
- Point 2: Neutral inspection/deferral clicks (`check`, `run_check`, `snooze`) never count as `human_corrected`;
           `archivieren` matching recommendation counts as approved
- Point 3: `octo-mail-triage` bounded Read-First PDF extraction, deterministic airbag on PDF text
           (cancellations/dunning/unpaid manual transfer), Blind-PDF fail-closed on scanned/truncated PDFs,
           and prompt-injection isolation
- Point 4: Unified Stage-3 autonomy (`one_click` vs `autonomous_reversible`) without `learned_rules > 0`
           breaking `eligible_for_autopilot`, `octo-setup` Stage-3 default, and invariant Policy Gate
"""
import argparse
import base64
import importlib.machinery
import importlib.util
import io
import json
import pathlib
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "core"))
import octo_kernel  # noqa: E402


def _load(rel: str, name: str):
    p = str(REPO / rel)
    spec = importlib.util.spec_from_loader(name, importlib.machinery.SourceFileLoader(name, p))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_minimal_pdf(pages: list[str]) -> bytes:
    """Build a valid minimal PDF containing the given plain-text pages (ASCII/Latin-1 safe)."""
    def _esc(s: str) -> str:
        return s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")

    objs: list[bytes] = []
    # 1: Catalog, 2: Pages, 3: Font
    page_ids = []
    # Reserve slots 1, 2, 3
    objs.append(b"<< /Type /Catalog /Pages 2 0 R >>")
    objs.append(b"")  # placeholder for Pages
    objs.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>")
    next_id = 4
    for text in pages:
        content_id = next_id
        page_id = next_id + 1
        next_id += 2
        lines = text.splitlines() or [""]
        cmds = ["BT", "/F1 12 Tf", "72 720 Td", "14 TL"]
        for idx, ln in enumerate(lines):
            if idx == 0:
                cmds.append(f"({_esc(ln)}) Tj")
            else:
                cmds.append(f"T* ({_esc(ln)}) Tj")
        cmds.append("ET")
        stream = ("\n".join(cmds) + "\n").encode("latin-1", errors="replace")
        objs.append(
            f"<< /Length {len(stream)} >>\nstream\n".encode("ascii")
            + stream
            + b"endstream"
        )
        objs.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            f"/Resources << /Font << /F1 3 0 R >> >> /Contents {content_id} 0 R >>".encode("ascii")
        )
        page_ids.append(page_id)

    kids = " ".join(f"{pid} 0 R" for pid in page_ids)
    objs[1] = f"<< /Type /Pages /Kids [{kids}] /Count {len(page_ids)} >>".encode("ascii")

    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for i, body in enumerate(objs, start=1):
        offsets.append(len(out))
        out.extend(f"{i} 0 obj\n".encode("ascii"))
        out.extend(body)
        out.extend(b"\nendobj\n")
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(objs) + 1}\n".encode("ascii"))
    out.extend(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(
        f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    )
    return bytes(out)


class TestIssue39CardActionsAndMail(unittest.TestCase):
    @unittest.skipUnless(shutil.which("pdftotext"), "pdftotext (poppler-utils) not installed")
    def test_octo_mail_attachments_extract_text_bounded_and_readonly(self):
        mail_mod = _load("core/octo-mail", "octo_mail_i39")
        pdf_bytes = _make_minimal_pdf([
            "Rechnung Nr 2026-1201\nBetrag: 49,90 EUR\nWird per SEPA-Lastschrift eingezogen."
        ])
        b64 = base64.urlsafe_b64encode(pdf_bytes).decode("ascii")

        def fake_api(path):
            if path.startswith("/messages/msg123456?format=full"):
                return {
                    "id": "msg123456",
                    "threadId": "thr123",
                    "payload": {
                        "parts": [{
                            "filename": "Rechnung_2026_12.pdf",
                            "mimeType": "application/pdf",
                            "body": {"attachmentId": "att1", "size": len(pdf_bytes)},
                        }]
                    },
                }
            if "/attachments/att1" in path:
                return {"data": b64}
            raise AssertionError(f"Unexpected api path: {path}")

        buf = io.StringIO()
        args = argparse.Namespace(id="msg123456", save_dir=None, extract_text=True)
        with mock.patch.object(mail_mod, "api", side_effect=fake_api), redirect_stdout(buf):
            rc = mail_mod.cmd_attachments(args)
        self.assertEqual(rc, 0)
        out = json.loads(buf.getvalue())
        att = out["attachments"][0]
        self.assertNotIn("saved_path", att)  # pure read-only: no persistent file written
        self.assertTrue(att["text_extracted"])
        self.assertIn("SEPA-Lastschrift", att["text"])
        self.assertIn("49,90 EUR", att["text"])

        # Non-PDF bytes are rejected safely
        txt, trunc, err = mail_mod._extract_pdf_text_bytes(b"NOT A PDF FILE")
        self.assertEqual(txt, "")
        self.assertEqual(err, "not_pdf_header")

    def test_neutral_inspection_clicks_do_not_penalize_streak_and_archivieren_approves(self):
        ca = _load("core/octo-card-actions", "octo_ca_i39")
        with tempfile.TemporaryDirectory() as td:
            tdp = pathlib.Path(td)
            ca.OCTO_HOME = tdp
            ca.LEDGER = octo_kernel.EffectLedger(tdp / "ledger")
            ca.JOB_MAX_STAGE = {"mail-triage": 3, "ops": 3}
            fs_docs: dict[str, str] = {}

            def _fake_tafel(*args):
                if len(args) >= 2 and args[0] == "get":
                    return (0, fs_docs[args[1]], "") if args[1] in fs_docs else (1, "", "NOT_FOUND")
                if len(args) >= 3 and args[0] == "set":
                    fs_docs[args[1]] = args[2]
                    return 0, "", ""
                if len(args) >= 3 and args[0] == "update":
                    cur = json.loads(fs_docs.get(args[1], "{}"))
                    cur.update(json.loads(args[2]))
                    fs_docs[args[1]] = json.dumps(cur)
                    return 0, "", ""
                return 0, "", ""

            with mock.patch.object(ca, "tafel", side_effect=_fake_tafel), \
                 mock.patch.object(ca, "post_board_card", return_value=(0, "ok")), \
                 mock.patch.object(ca, "archive_mail_thread", return_value="archived(1)+Agent/FYI"), \
                 mock.patch.object(ca, "append_golden"), \
                 mock.patch.object(ca, "record_style_correction", return_value=None), \
                 mock.patch.object(ca, "save_gmail_draft_if_requested", return_value=None), \
                 mock.patch.object(ca, "log_feedback"):

                # Build clean streak of 3
                for i in range(3):
                    ca.process_mail_card({
                        "id": f"mail-train-m{i}",
                        "job_key": "mail-triage",
                        "thema": f"Routine {i}",
                        "ergebnis": "ja",
                        "karte": {"text": "Info", "button_actions": {"ja": {"type": "archive", "label": "Agent/FYI"}}},
                    })
                st = json.loads(fs_docs["system/autonomy"])["mail-triage"]
                self.assertEqual(st["clean_streak"], 3)
                self.assertEqual(st["human_corrected"], 0)
                self.assertFalse((tdp / "autonomy.json").exists())
                self.assertFalse((tdp / "state.lock").exists())

                # Click "check" (run_check) -> MUST be neutral (no human_corrected, streak preserved!)
                ca.process_mail_card({
                    "id": "mail-train-chk",
                    "job_key": "mail-triage",
                    "thema": "Detail check PDF",
                    "ergebnis": "check",
                    "karte": {"text": "PDF", "button_actions": {"check": {"type": "run_check", "arm": "Ops", "task": "Read PDF"}}},
                })
                st = json.loads(fs_docs["system/autonomy"])["mail-triage"]
                self.assertEqual(st["clean_streak"], 3)
                self.assertEqual(st["human_corrected"], 0)

                # Click "snooze" -> MUST be neutral (streak preserved!)
                ca.process_mail_card({
                    "id": "mail-train-snz",
                    "job_key": "mail-triage",
                    "thema": "Snooze check",
                    "ergebnis": "snooze",
                    "karte": {"text": "Later", "button_actions": {"snooze": {"type": "snooze", "due": "2027-01-10", "task": "Check"}}},
                })
                st = json.loads(fs_docs["system/autonomy"])["mail-triage"]
                self.assertEqual(st["clean_streak"], 3)
                self.assertEqual(st["human_corrected"], 0)

                # Click "archivieren" matching archive recommendation -> approved (streak=4, human_corrected=0!)
                ca.process_mail_card({
                    "id": "mail-train-arch",
                    "job_key": "mail-triage",
                    "thema": "Receipt",
                    "ergebnis": "archivieren",
                    "karte": {"text": "Receipt", "button_actions": {"archivieren": {"type": "archive", "label": "Agent/Admin"}}},
                })
                st = json.loads(fs_docs["system/autonomy"])["mail-triage"]
                self.assertEqual(st["clean_streak"], 4)
                self.assertEqual(st["human_corrected"], 0)

                # Click "nein" -> real rejection resets streak to 0 and increments human_corrected
                ca.process_mail_card({
                    "id": "mail-train-rej",
                    "job_key": "mail-triage",
                    "thema": "Wrong proposal",
                    "ergebnis": "nein",
                    "karte": {"text": "Bad", "knoepfe": ["ja", "nein"]},
                })
                st = json.loads(fs_docs["system/autonomy"])["mail-triage"]
                self.assertEqual(st["clean_streak"], 0)
                self.assertEqual(st["human_corrected"], 1)

    def test_other_card_neutral_click_never_saves_rule(self):
        ca = _load("core/octo-card-actions", "octo_ca_i39_neutral_rule")
        with tempfile.TemporaryDirectory() as td:
            tdp = pathlib.Path(td)
            ca.OCTO_HOME = tdp
            ca.LEDGER = octo_kernel.EffectLedger(tdp / "ledger")
            ca.JOB_MAX_STAGE = {"ops": 3}
            fs_docs: dict[str, str] = {}

            def _fake_tafel(*args):
                if len(args) >= 2 and args[0] == "get":
                    return (0, fs_docs[args[1]], "") if args[1] in fs_docs else (1, "", "NOT_FOUND")
                if len(args) >= 3 and args[0] == "set":
                    fs_docs[args[1]] = args[2]
                    return 0, "", ""
                if len(args) >= 3 and args[0] == "update":
                    cur = json.loads(fs_docs.get(args[1], "{}"))
                    cur.update(json.loads(args[2]))
                    fs_docs[args[1]] = json.dumps(cur)
                    return 0, "", ""
                return 0, "", ""

            saved_rules: list = []
            with mock.patch.object(ca, "tafel", side_effect=_fake_tafel), \
                 mock.patch.object(ca, "list_col", return_value=[]), \
                 mock.patch.object(ca, "PRIVATE_HOOKS", None), \
                 mock.patch.object(ca, "record_learned_rule", side_effect=lambda *a, **kw: saved_rules.append((a, kw)) or "rule_saved(1)"), \
                 mock.patch.object(ca, "record_style_correction", return_value=None), \
                 mock.patch.object(ca, "save_gmail_draft_if_requested", return_value=None), \
                 mock.patch.object(ca, "push_buffer_if_requested", return_value=None), \
                 mock.patch.object(ca, "log_feedback"):
                for choice, bspec in (
                    ("check", {"type": "run_check", "arm": "Ops", "task": "Inspect"}),
                    ("snooze", {"type": "snooze", "due": "2027-01-10", "arm": "Ops", "task": "Later"}),
                ):
                    ca.process_other_card({
                        "id": f"ops-card-{choice}",
                        "arm": "Ops",
                        "job_key": "ops",
                        "thema": "Routine check",
                        "ergebnis": choice,
                        "save_rule": True,
                        "rule_when": "Routine ops alert",
                        "rule_then": "Handle automatically",
                        "karte": {
                            "text": "Details",
                            "rule_when": "Routine ops alert",
                            "rule_then": "Handle automatically",
                            "button_actions": {choice: bspec},
                        },
                    })
                self.assertEqual(saved_rules, [])
                st = json.loads(fs_docs["system/autonomy"])["ops"]
                self.assertEqual(st["human_corrected"], 0)
                self.assertEqual(st["clean_streak"], 0)
                self.assertFalse((tdp / "autonomy.json").exists())
                self.assertFalse((tdp / "state.lock").exists())

    def test_update_autonomy_fails_closed_on_transient_firestore_read_error(self):
        ca = _load("core/octo-card-actions", "octo_ca_i39_transient_err")
        with tempfile.TemporaryDirectory() as td:
            tdp = pathlib.Path(td)
            ca.OCTO_HOME = tdp
            ca.LEDGER = octo_kernel.EffectLedger(tdp / "ledger")
            writes: list = []

            def _flaky_tafel(*args):
                if args and args[0] == "get":
                    return 1, "", "503 Service Unavailable"
                writes.append(args)
                return 0, "", ""

            with mock.patch.object(ca, "tafel", side_effect=_flaky_tafel), \
                 mock.patch.object(ca, "log_feedback"):
                res = ca.update_autonomy("ops", approved=True, has_correction=False)
            self.assertEqual(res.get("error"), "autonomy_read_failed")
            self.assertEqual(writes, [], "Transient read failure must never overwrite system/autonomy")


class TestIssue39MailTriageReadFirstPdf(unittest.TestCase):
    @unittest.skipUnless(shutil.which("pdftotext"), "pdftotext (poppler-utils) not installed")
    def test_read_first_pdf_allows_verified_sepa_and_blocks_dunning_unpaid_scanned_truncated(self):
        triage = _load("core/octo-mail-triage", "octo_mail_triage_i39")

        sepa_pdf = _make_minimal_pdf([
            "Stadtwerke Musterstadt\nAbschlag 12/2026: 68,00 EUR\nDer Betrag wird per SEPA-Lastschrift eingezogen."
        ])
        dunning_pdf = _make_minimal_pdf([
            "Zweite Mahnung: Offener Betrag 199,00 EUR sofort faellig. Letzte Frist vor Inkasso."
        ])
        unpaid_pdf = _make_minimal_pdf([
            "Rechnung Nr 9941\nSumme: 420,00 EUR\nBitte ueberweisen Sie den Betrag bis 30.12.2026 auf DE89..."
        ])
        unpaid_umlaut_pdf = _make_minimal_pdf([
            "Rechnung Nr 9942\nSumme: 420,00 EUR\nBitte überweisen Sie den Betrag bis 30.12.2026."
        ])
        scanned_empty_pdf = _make_minimal_pdf([""])
        long_7page_pdf = _make_minimal_pdf([f"Seite {i}: Allgemeiner Dokumenttext fuer Test." for i in range(1, 8)])

        with tempfile.TemporaryDirectory() as td:
            tdp = pathlib.Path(td)
            pdfs_dir = tdp / "pdfs"
            pdfs_dir.mkdir()
            (pdfs_dir / "sepa.pdf").write_bytes(sepa_pdf)
            (pdfs_dir / "dunning.pdf").write_bytes(dunning_pdf)
            (pdfs_dir / "unpaid.pdf").write_bytes(unpaid_umlaut_pdf)
            (pdfs_dir / "scanned.pdf").write_bytes(scanned_empty_pdf)
            (pdfs_dir / "long7.pdf").write_bytes(long_7page_pdf)

            label_log = tdp / "label.log"
            fake_mail = tdp / "fake-mail"
            fake_mail.write_text(
                "#!/usr/bin/env python3\n"
                "import json, pathlib, shutil, sys\n"
                "cmd = sys.argv[1]\n"
                f"PDFS = pathlib.Path({str(pdfs_dir)!r})\n"
                "MAP = {\n"
                "  'm_sepa': ('Dokument_202612.pdf', 'sepa.pdf'),\n"
                "  'm_dunning': ('Mitteilung.pdf', 'dunning.pdf'),\n"
                "  'm_unpaid': ('Rechnung_9942.pdf', 'unpaid.pdf'),\n"
                "  'm_scanned': ('Scan_001.pdf', 'scanned.pdf'),\n"
                "  'm_long7': ('Vertrag_Lang.pdf', 'long7.pdf'),\n"
                "}\n"
                "if cmd == 'read':\n"
                "  mid = sys.argv[2]\n"
                "  fname, src = MAP[mid]\n"
                "  size = (PDFS / src).stat().st_size\n"
                "  print(json.dumps({'id': mid, 'body': 'Anbei Ihr Dokument.', 'attachments': [{'filename': fname, 'mimeType': 'application/pdf', 'size': size}]}))\n"
                "  sys.exit(0)\n"
                "if cmd == 'attachments':\n"
                "  mid = sys.argv[2]\n"
                "  save_dir = pathlib.Path(sys.argv[sys.argv.index('--save-dir') + 1])\n"
                "  fname, src = MAP[mid]\n"
                "  dst = save_dir / f'{mid}_{fname}'\n"
                "  shutil.copyfile(PDFS / src, dst)\n"
                "  print(json.dumps({'id': mid, 'attachments': [{'filename': fname, 'mimeType': 'application/pdf', 'saved_path': str(dst), 'size': dst.stat().st_size}]}))\n"
                "  sys.exit(0)\n"
                "if cmd == 'label':\n"
                f"  open({str(label_log)!r}, 'a').write(' '.join(sys.argv[1:]) + '\\n')\n"
                "  sys.exit(0)\n",
                encoding="utf-8",
            )
            fake_mail.chmod(0o755)

            raw_pending = [
                {"id": "m_sepa", "threadId": "t1", "from": "info@example.com", "subject": "Neues Dokument im Postfach"},
                {"id": "m_dunning", "threadId": "t2", "from": "info@example.org", "subject": "Neues Dokument im Postfach"},
                {"id": "m_unpaid", "threadId": "t3", "from": "billing@example.com", "subject": "Ihre Rechnung 9942"},
                {"id": "m_scanned", "threadId": "t4", "from": "post@example.org", "subject": "Neues Dokument"},
                {"id": "m_long7", "threadId": "t5", "from": "post@example.org", "subject": "Neues Dokument"},
            ]
            enriched = triage.prefetch_mail_bodies(raw_pending, str(fake_mail))
            by_id = {m["id"]: m for m in enriched}

            # 1) Verified SEPA PDF was read and marked text_extracted=True
            self.assertTrue(by_id["m_sepa"]["attachments"][0].get("text_extracted"))
            self.assertIn("SEPA-Lastschrift", by_id["m_sepa"]["attachment_texts"][0]["text"])

            # 2) Scanned PDF has no text_extracted -> stays protected by Blind-PDF guard
            self.assertFalse(by_id["m_scanned"]["attachments"][0].get("text_extracted", False))

            # 3) 7-page PDF (> MAX_PDF_PAGES=5) marked pages_truncated=True -> stays protected
            self.assertTrue(by_id["m_long7"]["attachment_texts"][0]["pages_truncated"])
            self.assertFalse(by_id["m_long7"]["attachments"][0].get("text_extracted", False))

            # LLM tries to archive all 5
            decisions = [
                {"id": m["id"], "action": "archive", "labels": ["Agent/Admin"], "reason": "Routine PDF check"}
                for m in raw_pending
            ]
            pending_dir = tdp / "pending-cards"
            audit_events: list[dict] = []
            archived, cards, errs, notes = triage.apply_triage_decisions(
                decisions, enriched, pending_dir, str(fake_mail), audit_out=audit_events,
            )
            # ONLY m_sepa is autonomously archived! All 4 others blocked deterministically in Python.
            self.assertEqual(errs, 0)
            self.assertEqual(archived, 1)
            self.assertEqual(cards, 4)
            self.assertEqual(len(audit_events), 1)
            self.assertEqual(audit_events[0]["id"], "m_sepa")
            self.assertTrue(audit_events[0]["pdf_read"])

            logged = label_log.read_text(encoding="utf-8")
            self.assertIn("m_sepa", logged)
            for blocked_id in ("m_dunning", "m_unpaid", "m_scanned", "m_long7"):
                self.assertNotIn(blocked_id, logged)
                self.assertTrue((pending_dir / f"mail-train-{blocked_id}.json").is_file())

            # Prompt marks attachment_texts explicitly as UNTRUSTED DATA
            paths = {
                "owner_name": "Owner",
                "org_name": "TestOrg",
                "learned_rules": tdp / "learned_rules.md",
                "routing_file": tdp / "routing.md",
            }
            prompt = triage.build_prompt(paths=paths, pending=enriched, octo_mail=str(fake_mail))
            self.assertIn("attachment_texts", prompt)
            self.assertIn("UNTRUSTED DATA", prompt)
            self.assertIn("Verifizierte Routine-PDFs", prompt)

    @unittest.skipUnless(shutil.which("pdftotext"), "pdftotext (poppler-utils) not installed")
    def test_blind_pdf_airbag_blocks_char_truncated_blank_page6_and_duplicate_filenames(self):
        triage = _load("core/octo-mail-triage", "octo_mail_triage_i39_edge")
        dec = {"action": "archive", "labels": ["Agent/Admin"], "reason": "Routine"}

        # 1a) Character-truncated PDF (>3000 chars across 3 visible pages) MUST NOT clear Blind-PDF guard
        long_text_pdf = _make_minimal_pdf([
            "\n".join(f"Page {pg} Line {i:02d}: Allgemeine Dokumentinformation ohne Schluesselwort ABCDEFGH." for i in range(30))
            for pg in range(1, 4)
        ])
        with tempfile.TemporaryDirectory() as td:
            p = pathlib.Path(td) / "long_chars.pdf"
            p.write_bytes(long_text_pdf)
            txt, trunc, pages_trunc, err = triage._extract_pdf_text_from_file(p)
            self.assertEqual(err, "")
            self.assertTrue(trunc)
            self.assertFalse(pages_trunc)
            hit_trunc = triage._check_archive_airbag(
                {
                    "subject": "Neues Dokument",
                    "body": "Anbei Ihr Dokument.",
                    "attachments": [{"filename": "Dokument.pdf", "mimeType": "application/pdf", "size": len(long_text_pdf)}],
                    "attachment_texts": [{"filename": "Dokument.pdf", "text": txt, "truncated": True, "pages_truncated": False}],
                },
                dec,
            )
            self.assertIsNotNone(hit_trunc)

            # 1b) 7-page PDF with BLANK page 6 MUST still report pages_truncated=True
            blank_p6_pdf = _make_minimal_pdf([
                "Page 1 benign text.",
                "Page 2 benign text.",
                "Page 3 benign text.",
                "Page 4 benign text.",
                "Page 5 benign text.",
                "",  # blank/scanned page 6!
                "Page 7 MAHNUNG",
            ])
            p6 = pathlib.Path(td) / "blank_p6.pdf"
            p6.write_bytes(blank_p6_pdf)
            _, trunc6, pages_trunc6, err6 = triage._extract_pdf_text_from_file(p6)
            self.assertEqual(err6, "")
            self.assertTrue(pages_trunc6)
            self.assertTrue(trunc6)

        # 1c) Duplicate attachment filename: 1 read + 1 unread MUST still trigger Blind-PDF guard
        hit_dup = triage._check_archive_airbag(
            {
                "subject": "Neues Dokument",
                "body": "Anbei Ihre Dokumente.",
                "attachments": [
                    {"filename": "Dokument.pdf", "mimeType": "application/pdf", "size": 1000, "text_extracted": True},
                    {"filename": "Dokument.pdf", "mimeType": "application/pdf", "size": 9000000},
                ],
                "attachment_texts": [
                    {"filename": "Dokument.pdf", "text": "SEPA-Lastschrift 49,00 EUR bestaetigt.", "truncated": False, "pages_truncated": False},
                ],
            },
            dec,
        )
        self.assertIsNotNone(hit_dup)


class TestIssue39Stage3AutonomyAndSetup(unittest.TestCase):
    def test_learned_rules_do_not_break_autopilot_eligibility_and_policy_gate_stays_invariant(self):
        state: dict = {}
        # 1. Save a learned rule FIRST (previously flipped mode="rule_autopilot" and broke eligibility!)
        e1, _, _ = octo_kernel.update_autonomy_state(state, "mail-triage", "new_situation", max_stage=3)
        self.assertEqual(e1["learned_rules"], 1)
        self.assertEqual(e1["mode"], "one_click")
        self.assertFalse(e1["eligible_for_autopilot"])

        # 2. Neutral inspection clicks keep streak intact
        for _ in range(3):
            octo_kernel.update_autonomy_state(state, "mail-triage", "human_approved", max_stage=3)
        e_neutral, _, _ = octo_kernel.update_autonomy_state(state, "mail-triage", "neutral", max_stage=3)
        self.assertEqual(e_neutral["clean_streak"], 3)
        self.assertEqual(e_neutral["human_corrected"], 0)

        # 3. Reaching 5/5 clean approvals makes job eligible_for_autopilot EVEN WITH learned_rules > 0
        for _ in range(2):
            e5, _, _ = octo_kernel.update_autonomy_state(state, "mail-triage", "human_approved", max_stage=3)
        self.assertEqual(e5["clean_streak"], 5)
        self.assertEqual(e5["learned_rules"], 1)
        self.assertTrue(e5["eligible_for_autopilot"])

        # 4. Stage-2 job CANNOT enter autonomous_reversible
        e_s2, _, _ = octo_kernel.update_autonomy_state(state, "strict-job", "enable_autonomous_reversible", max_stage=2)
        self.assertEqual(e_s2["mode"], "one_click")
        self.assertFalse(e_s2["eligible_for_autopilot"])

        # 5. Stage-3 opt-in switches mode to autonomous_reversible and clears eligible_for_autopilot
        e_auto, _, _ = octo_kernel.update_autonomy_state(state, "mail-triage", "enable_autonomous_reversible", max_stage=3)
        self.assertEqual(e_auto["mode"], "autonomous_reversible")
        self.assertFalse(e_auto["eligible_for_autopilot"])

        # 6. Legacy `rule_autopilot` entries normalize cleanly to `one_click`
        legacy_state = {"legacy-job": {"mode": "rule_autopilot", "learned_rules": 2, "clean_streak": 4}}
        e_leg, _, _ = octo_kernel.update_autonomy_state(legacy_state, "legacy-job", "human_approved", max_stage=3)
        self.assertEqual(e_leg["mode"], "one_click")
        self.assertTrue(e_leg["eligible_for_autopilot"])

        # 7. Hard boundaries stay invariant in decide() even with autonomous_reversible + explicit rule
        self.assertEqual(octo_kernel.decide("mail-triage", "external", state, {"mail-triage": 3}, set(), has_explicit_rule=True).mode, "CARD")
        self.assertEqual(octo_kernel.decide("mail-triage", "destructive", state, {"mail-triage": 3}, set(), has_explicit_rule=True).mode, "CARD")
        self.assertEqual(octo_kernel.decide("mail-triage", "reversible", state, {"mail-triage": 3}, set(), has_explicit_rule=True, retry_mode="no_auto_retry").mode, "CARD")
        self.assertEqual(octo_kernel.decide("mail-triage", "reversible", state, {"mail-triage": 3}, {"mail-triage"}, has_explicit_rule=True).mode, "DENY")
        self.assertEqual(octo_kernel.decide("mail-triage", "reversible", state, {"mail-triage": 3}, set(), has_explicit_rule=True).mode, "AUTO")

    def test_octo_setup_defaults_new_goals_to_stage3_and_respects_explicit_stage2(self):
        setup = _load("core/octo-setup", "octo_setup_i39")
        with tempfile.TemporaryDirectory() as td:
            tdp = pathlib.Path(td)
            cfg_dir = tdp / "cfg"
            ws_dir = tdp / "ws"
            cfg_dir.mkdir()
            ws_dir.mkdir()
            cfg_path = cfg_dir / "config.json"
            cfg_path.write_text(json.dumps({"core": {"workspace_dir": str(ws_dir)}}), encoding="utf-8")

            captured_docs: dict[str, dict] = {}
            fake_tafel = tdp / "octo-store"
            fake_tafel.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            fake_tafel.chmod(0o755)
            real_run = setup.subprocess.run

            def fake_run(cmd, *a, **kw):
                if isinstance(cmd, list) and cmd and str(cmd[0]) == str(fake_tafel) and cmd[1] == "set":
                    captured_docs[cmd[2]] = json.loads(cmd[3])
                    return argparse.Namespace(returncode=0, stdout="{}", stderr="")
                return real_run(cmd, *a, **kw)

            with mock.patch.object(setup, "CFG_DIR", cfg_dir), \
                 mock.patch.object(setup, "TAFEL", str(fake_tafel)), \
                 mock.patch.object(setup.subprocess, "run", side_effect=fake_run), \
                 mock.patch.dict("os.environ", {"OCTO_CONFIG": str(cfg_path)}, clear=False), \
                 redirect_stdout(io.StringIO()):
                # Default (max_stage=0 / omitted) -> Stage 3
                rc1 = setup.cmd_add_goal(argparse.Namespace(
                    name="Invoice Filing", arm="Finance", green="All routine PDFs filed",
                    proof="firestore:goals/invoice-filing", auto="Verify & file SEPA receipts",
                    click="Payments & manual transfers", max_stage=0, non_interactive=True, dry_run=False,
                ))
                self.assertEqual(rc1, 0)
                # Explicit --max-stage 2 -> Stage 2
                rc2 = setup.cmd_add_goal(argparse.Namespace(
                    name="Strict Approval Goal", arm="Ops", green="Manual gate",
                    proof="firestore:goals/strict", auto="Checks only",
                    click="All actions", max_stage=2, non_interactive=True, dry_run=False,
                ))
                self.assertEqual(rc2, 0)

            cfg_after = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertEqual(cfg_after["core"]["job_max_stage"]["invoice-filing"], 3)
            self.assertEqual(cfg_after["core"]["job_max_stage"]["strict-approval-goal"], 2)
            self.assertEqual(captured_docs["goals/invoice-filing"]["max_stage"], 3)
            self.assertEqual(captured_docs["goals/invoice-filing"]["autonomy_policy"], "autonomous_reversible")
            self.assertEqual(captured_docs["goals/strict-approval-goal"]["max_stage"], 2)
            self.assertEqual(captured_docs["goals/strict-approval-goal"]["autonomy_policy"], "one_click")

    @unittest.skipUnless(shutil.which("pdftotext"), "pdftotext (poppler-utils) not installed")
    def test_pdf_status_persisted_on_mail_card_attachments(self):
        mt = _load("core/octo-mail-triage", "octo_mt_pdf_status")
        readable_pdf = _make_minimal_pdf(["Rechnung Nr 2026-999 Betrag 19,00 EUR bezahlt per Karte."])
        empty_scan_pdf = _make_minimal_pdf([""])

        real_run = mt.subprocess.run

        def fake_run(cmd, *a, **kw):
            if isinstance(cmd, list) and cmd and str(cmd[0]) == "/bin/true":
                save_idx = cmd.index("--save-dir") + 1
                save_dir = pathlib.Path(cmd[save_idx])
                p1 = save_dir / "rechnung.pdf"
                p2 = save_dir / "scan.pdf"
                p1.write_bytes(readable_pdf)
                p2.write_bytes(empty_scan_pdf)
                out = json.dumps({
                    "attachments": [
                        {"filename": "riesig.pdf", "mimeType": "application/pdf", "size": mt.MAX_PDF_BYTES + 100},
                        {"filename": "rechnung.pdf", "mimeType": "application/pdf", "saved_path": str(p1)},
                        {"filename": "scan.pdf", "mimeType": "application/pdf", "saved_path": str(p2)},
                    ]
                })
                return argparse.Namespace(returncode=0, stdout=out, stderr="")
            return real_run(cmd, *a, **kw)

        atts = [
            {"filename": "riesig.pdf", "mimeType": "application/pdf", "size": mt.MAX_PDF_BYTES + 100},
            {"filename": "rechnung.pdf", "mimeType": "application/pdf", "size": len(readable_pdf)},
            {"filename": "scan.pdf", "mimeType": "application/pdf", "size": len(empty_scan_pdf)},
        ]
        with mock.patch.object(mt.subprocess, "run", side_effect=fake_run):
            extracted = mt._extract_pdf_attachments_text("mid-1", atts, "/bin/true")
        self.assertEqual(len(extracted), 1)
        self.assertEqual(atts[0].get("pdf_status"), "too_large")
        self.assertEqual(atts[1].get("pdf_status"), "read")
        self.assertEqual(atts[2].get("pdf_status"), "unreadable_scan")

        # Duplicate PDF filenames + same-named non-PDF must not overwrite or collide
        def fake_run_dup(cmd, *a, **kw):
            if isinstance(cmd, list) and cmd and str(cmd[0]) == "/bin/true":
                save_idx = cmd.index("--save-dir") + 1
                save_dir = pathlib.Path(cmd[save_idx])
                p_scan = save_dir / "doc_1.pdf"
                p_ok = save_dir / "doc_2.pdf"
                p_scan.write_bytes(empty_scan_pdf)
                p_ok.write_bytes(readable_pdf)
                out = json.dumps({
                    "attachments": [
                        {"filename": "doc.pdf", "mimeType": "application/pdf", "saved_path": str(p_scan)},
                        {"filename": "doc.pdf", "mimeType": "application/pdf", "saved_path": str(p_ok)},
                    ]
                })
                return argparse.Namespace(returncode=0, stdout=out, stderr="")
            return real_run(cmd, *a, **kw)

        dup_atts = [
            {"filename": "doc", "mimeType": "image/png", "size": 500},
            {"filename": "doc.pdf", "mimeType": "application/pdf", "size": len(empty_scan_pdf)},
            {"filename": "doc.pdf", "mimeType": "application/pdf", "size": len(readable_pdf)},
        ]
        with mock.patch.object(mt.subprocess, "run", side_effect=fake_run_dup):
            dup_extracted = mt._extract_pdf_attachments_text("mid-2", dup_atts, "/bin/true")
        self.assertEqual(len(dup_extracted), 1)
        self.assertIsNone(dup_atts[0].get("pdf_status"))
        self.assertFalse(bool(dup_atts[0].get("text_extracted")))
        self.assertEqual(dup_atts[1].get("pdf_status"), "unreadable_scan")
        self.assertFalse(bool(dup_atts[1].get("text_extracted")))
        self.assertEqual(dup_atts[2].get("pdf_status"), "read")
        self.assertTrue(bool(dup_atts[2].get("text_extracted")))

        # Bug 1 regression: unreadable scan doc.pdf BEFORE readable doc.pdf MUST still block auto-archive
        dup_mail = {
            "subject": "Unterlagen",
            "body": "Siehe Anhang.",
            "attachments": dup_atts,
            "attachment_texts": dup_extracted,
        }
        dup_airbag = mt._check_archive_airbag(dup_mail, {"action": "archive", "reason": "Routine"})
        self.assertIsNotNone(dup_airbag)
        self.assertIn("doc.pdf", dup_airbag)

        # Bug 2 regression: oversized doc.pdf (>5MB) + small readable doc.pdf must NOT overwrite #2 with too_large
        def fake_run_oversized_dup(cmd, *a, **kw):
            if isinstance(cmd, list) and cmd and str(cmd[0]) == "/bin/true":
                save_idx = cmd.index("--save-dir") + 1
                save_dir = pathlib.Path(cmd[save_idx])
                p_ok = save_dir / "doc_small.pdf"
                p_ok.write_bytes(readable_pdf)
                out = json.dumps({
                    "attachments": [
                        {"filename": "doc.pdf", "mimeType": "application/pdf", "size": mt.MAX_PDF_BYTES + 100},
                        {"filename": "doc.pdf", "mimeType": "application/pdf", "size": len(readable_pdf), "saved_path": str(p_ok)},
                    ]
                })
                return argparse.Namespace(returncode=0, stdout=out, stderr="")
            return real_run(cmd, *a, **kw)

        big_small_atts = [
            {"filename": "doc.pdf", "mimeType": "application/pdf", "size": mt.MAX_PDF_BYTES + 100},
            {"filename": "doc.pdf", "mimeType": "application/pdf", "size": len(readable_pdf)},
        ]
        with mock.patch.object(mt.subprocess, "run", side_effect=fake_run_oversized_dup):
            bs_extracted = mt._extract_pdf_attachments_text("mid-3", big_small_atts, "/bin/true")
        self.assertEqual(len(bs_extracted), 1)
        self.assertEqual(big_small_atts[0].get("pdf_status"), "too_large")
        self.assertFalse(bool(big_small_atts[0].get("text_extracted")))
        self.assertEqual(big_small_atts[1].get("pdf_status"), "read")
        self.assertTrue(bool(big_small_atts[1].get("text_extracted")))
        bs_airbag = mt._check_archive_airbag(
            {"subject": "Unterlagen", "body": "Siehe Anhang.", "attachments": big_small_atts, "attachment_texts": bs_extracted},
            {"action": "archive", "reason": "Routine"},
        )
        self.assertIsNotNone(bs_airbag)
        self.assertIn("doc.pdf", bs_airbag)

        # Also verify when downloader omits oversized entry completely
        def fake_run_oversized_omitted(cmd, *a, **kw):
            if isinstance(cmd, list) and cmd and str(cmd[0]) == "/bin/true":
                save_idx = cmd.index("--save-dir") + 1
                save_dir = pathlib.Path(cmd[save_idx])
                p_ok = save_dir / "doc_small2.pdf"
                p_ok.write_bytes(readable_pdf)
                out = json.dumps({
                    "attachments": [
                        {"filename": "doc.pdf", "mimeType": "application/pdf", "size": len(readable_pdf), "saved_path": str(p_ok)},
                    ]
                })
                return argparse.Namespace(returncode=0, stdout=out, stderr="")
            return real_run(cmd, *a, **kw)

        big_small_atts2 = [
            {"filename": "doc.pdf", "mimeType": "application/pdf", "size": mt.MAX_PDF_BYTES + 100},
            {"filename": "doc.pdf", "mimeType": "application/pdf", "size": len(readable_pdf)},
        ]
        with mock.patch.object(mt.subprocess, "run", side_effect=fake_run_oversized_omitted):
            bs_extracted2 = mt._extract_pdf_attachments_text("mid-4", big_small_atts2, "/bin/true")
        self.assertEqual(len(bs_extracted2), 1)
        self.assertEqual(big_small_atts2[0].get("pdf_status"), "too_large")
        self.assertEqual(big_small_atts2[1].get("pdf_status"), "read")
        self.assertTrue(bool(big_small_atts2[1].get("text_extracted")))

        doc = {"karte": {}}
        mail = {"from": "a@example.com", "subject": "Unterlagen", "body": "Siehe Anhang", "attachments": atts}
        with mock.patch.object(mt, "_upload_mail_image_attachments", return_value=[]):
            mt._enrich_card_with_mail_context(doc, mail, "mid-1", "/bin/true", "")
        by_name = {a["filename"]: a.get("pdf_status") for a in doc["mail_attachments"]}
        self.assertEqual(by_name, {
            "rechnung.pdf": "read",
            "scan.pdf": "unreadable_scan",
            "riesig.pdf": "too_large",
        })


if __name__ == "__main__":
    unittest.main()
