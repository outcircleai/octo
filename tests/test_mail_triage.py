"""Regression, security, and end-to-end tests for core/octo-mail-triage, core/octo-drive, and routing."""
import importlib.machinery
import importlib.util
import json
import pathlib
import tempfile
import unittest

REPO = pathlib.Path(__file__).resolve().parents[1]


def _load(rel: str, name: str):
    p = str(REPO / rel)
    spec = importlib.util.spec_from_loader(name, importlib.machinery.SourceFileLoader(name, p))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestMailTriage(unittest.TestCase):
    def test_new_reply_in_existing_thread_is_not_suppressed(self):
        mod = _load("core/octo-mail-triage", "octo_mail_triage")
        inbox = [
            {
                "id": "msg_new_reply",
                "threadId": "thr_lead_1",
                "from": "Alice <alice@example.com>",
                "subject": "Re: Video localization pilot",
                "snippet": "Here are the two videos for France and Netherlands",
                "date": "Wed, 25 Nov 2026 12:36:30 +0100",
            },
            {
                "id": "msg_old_oct",
                "threadId": "thr_lead_1",
                "from": "Alice <alice@example.com>",
                "subject": "Re: Video localization pilot",
                "snippet": "Will come back to you before Black Week",
                "date": "Mon, 26 Oct 2026 08:48:10 +0100",
            },
        ]
        pending = mod.select_pending_messages(inbox, {"msg_old_oct"})
        self.assertEqual([m["id"] for m in pending], ["msg_new_reply"])

    def test_simultaneous_identical_copies_collapsed_but_distinct_rapid_replies_kept(self):
        mod = _load("core/octo-mail-triage", "octo_mail_triage")
        inbox = [
            {
                "id": "copy_1",
                "threadId": "thr_cloud",
                "from": "Cloud <noreply@example.com>",
                "subject": "[Pricing Update] API limits",
                "snippet": "Important update to API pricing tiers starting February",
                "date": "Wed, 25 Nov 2026 06:00:10 +0000",
            },
            {
                "id": "copy_2",
                "threadId": "thr_cloud",
                "from": "Cloud <noreply@example.com>",
                "subject": "[Pricing Update] API limits",
                "snippet": "Important update to API pricing tiers starting February",
                "date": "Wed, 25 Nov 2026 06:00:14 +0000",
            },
            # Rapid genuine second message with different body within 2 minutes -> MUST NOT collapse!
            {
                "id": "rapid_1",
                "threadId": "thr_human",
                "from": "Bob <bob@example.com>",
                "subject": "Re: Offer",
                "snippet": "Yes let us do France first",
                "date": "Wed, 25 Nov 2026 10:00:00 +0000",
            },
            {
                "id": "rapid_2",
                "threadId": "thr_human",
                "from": "Bob <bob@example.com>",
                "subject": "Re: Offer",
                "snippet": "Actually also include Denmark and Netherlands please",
                "date": "Wed, 25 Nov 2026 10:02:00 +0000",
            },
            # Unparseable dates -> MUST NOT collapse!
            {
                "id": "nodate_1",
                "threadId": "thr_nodate",
                "from": "Bob <bob@example.com>",
                "subject": "Ping",
                "snippet": "Same snippet",
                "date": "invalid-date",
            },
            {
                "id": "nodate_2",
                "threadId": "thr_nodate",
                "from": "Bob <bob@example.com>",
                "subject": "Ping",
                "snippet": "Same snippet",
                "date": "",
            },
        ]
        pending = mod.select_pending_messages(inbox, set())
        ids = [m["id"] for m in pending]
        self.assertEqual(ids, ["copy_1", "rapid_1", "rapid_2", "nodate_1", "nodate_2"])
        self.assertEqual(pending[0].get("duplicate_copy_ids"), ["copy_2"])

    def test_already_replied_thread_skipped_until_new_inbound_arrives(self):
        mod = _load("core/octo-mail-triage", "octo_mail_triage")
        # 1. Owner replied after inbound_1 -> inbound_1 MUST be treated as already replied
        thread_replied = [
            {"id": "inbound_1", "threadId": "thr_1", "labelIds": ["INBOX", "IMPORTANT"]},
            {"id": "sent_1", "threadId": "thr_1", "labelIds": ["SENT"]},
        ]
        self.assertTrue(mod.is_already_replied_in_thread("inbound_1", thread_replied))

        # 2. Lead replies again after owner's SENT -> inbound_2 MUST NOT be suppressed, inbound_1 STILL suppressed
        thread_followup = thread_replied + [
            {"id": "inbound_2", "threadId": "thr_1", "labelIds": ["INBOX"]},
        ]
        self.assertTrue(mod.is_already_replied_in_thread("inbound_1", thread_followup))
        self.assertFalse(mod.is_already_replied_in_thread("inbound_2", thread_followup))

        # 3. Unsent DRAFT or TRASH after inbound MUST NOT suppress the card
        thread_draft_only = [
            {"id": "inbound_3", "threadId": "thr_2", "labelIds": ["INBOX"]},
            {"id": "draft_1", "threadId": "thr_2", "labelIds": ["SENT", "DRAFT"]},
            {"id": "trash_1", "threadId": "thr_2", "labelIds": ["SENT", "TRASH"]},
        ]
        self.assertFalse(mod.is_already_replied_in_thread("inbound_3", thread_draft_only))

        # 4. Missing message ID fails open (never silently drops mail)
        self.assertFalse(mod.is_already_replied_in_thread("unknown_msg", thread_replied))

    def test_filter_already_replied_caches_thread_and_fails_open(self):
        mod = _load("core/octo-mail-triage", "octo_mail_triage")
        with tempfile.TemporaryDirectory() as td:
            p = pathlib.Path(td)
            count_file = p / "calls.txt"
            fake_mail = p / "fake-octo-mail"
            fake_mail.write_text(
                "#!/usr/bin/env python3\n"
                "import json, sys, pathlib\n"
                f"cf = pathlib.Path({str(count_file)!r})\n"
                "cf.write_text((cf.read_text() if cf.exists() else '') + sys.argv[2] + '\\n')\n"
                "tid = sys.argv[2]\n"
                "if tid == 'thr_ok':\n"
                "    print(json.dumps([\n"
                "        {'id': 'm_old', 'threadId': 'thr_ok', 'labelIds': ['INBOX']},\n"
                "        {'id': 'm_sent', 'threadId': 'thr_ok', 'labelIds': ['SENT']},\n"
                "        {'id': 'm_new', 'threadId': 'thr_ok', 'labelIds': ['INBOX']},\n"
                "    ]))\n"
                "    sys.exit(0)\n"
                "sys.exit(1)\n",
                encoding="utf-8",
            )
            fake_mail.chmod(0o755)
            pending = [
                {"id": "m_old", "threadId": "thr_ok"},
                {"id": "m_new", "threadId": "thr_ok"},
                {"id": "m_err", "threadId": "thr_fail"},
            ]
            still, skipped = mod.filter_already_replied(pending, str(fake_mail))
            self.assertEqual([m["id"] for m in still], ["m_new", "m_err"])
            self.assertEqual([m["id"] for m in skipped], ["m_old"])
            # thr_ok queried only ONCE despite 2 messages in the same thread
            self.assertEqual(count_file.read_text().splitlines(), ["thr_ok", "thr_fail"])

    def test_blocked_cards_not_silently_marked_seen_and_covered_ids_respected(self):
        mod = _load("core/octo-mail-triage", "octo_mail_triage")
        with tempfile.TemporaryDirectory() as td:
            sent = pathlib.Path(td)
            (sent / "mail-train-msg_a.json").write_text(
                json.dumps({"thread_id": "thr_1", "covered_message_ids": ["msg_a", "msg_b"]}),
                encoding="utf-8",
            )
            (sent / "mail-train-msg_blocked.blocked.json").write_text(
                json.dumps({"thread_id": "thr_2"}),
                encoding="utf-8",
            )
            seen = mod.collect_seen_message_ids(sent)
            self.assertEqual(seen, {"msg_a", "msg_b"})
            self.assertNotIn("msg_blocked", seen)

            # With 24h resurface window: fresh sent & blocked are suppressed, stale (>24h) resurface unless open on board
            now_t = 1_800_000_000.0
            import os
            os.utime(sent / "mail-train-msg_a.json", (now_t - 90000, now_t - 90000))  # 25h old -> resurface!
            os.utime(sent / "mail-train-msg_blocked.blocked.json", (now_t - 600, now_t - 600))  # 10m old -> backoff!
            seen_24h = mod.collect_seen_message_ids(sent, resurface_after_sec=86400, now_ts=now_t, always_seen_ids={"msg_open"})
            self.assertNotIn("msg_a", seen_24h)
            self.assertIn("msg_blocked", seen_24h)
            self.assertIn("msg_open", seen_24h)

    def test_sender_spoofing_blocked_in_norm_sender(self):
        mod = _load("core/octo-mail-triage", "octo_mail_triage")
        spoofed = '"trusted-notify@example.com" <attacker@example.org>'
        self.assertEqual(mod._norm_sender(spoofed), "attacker@example.org")

    def test_flush_backfills_dup_ids_and_handles_bad_json_safely(self):
        mod = _load("core/octo-mail-triage", "octo_mail_triage")
        with tempfile.TemporaryDirectory() as td:
            p = pathlib.Path(td)
            pend = p / "pending"
            sent = p / "sent"
            pend.mkdir()
            (pend / "mail-train-m1.json").write_text(
                json.dumps({"arm": "Mail", "thread_id": "t1", "covered_message_ids": "bad_string"}),
                encoding="utf-8",
            )
            (pend / "mail-train-badlist.json").write_text("[]", encoding="utf-8")
            fake_post = p / "fake-post-card"
            fake_post.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
            fake_post.chmod(0o755)

            flushed, blocked, failed = mod.flush_pending_cards(pend, sent, str(fake_post), dup_map={"m1": ["m1_dup"]})
            self.assertEqual((flushed, blocked, failed), (1, 0, 1))
            saved = json.loads((sent / "mail-train-m1.json").read_text(encoding="utf-8"))
            self.assertEqual(saved["covered_message_ids"], ["m1", "m1_dup"])
            self.assertEqual(saved["job_key"], "mail-triage")
            self.assertEqual(saved["draft_thread_id"], "t1")

    def test_e2e_card_passes_post_card_gate_and_persists_rule_on_click1(self):
        """End-to-end: card built from octo-mail-triage schema passes octo-post-card AND saves rule in octo-queue-worker."""
        post_card = _load("core/octo-post-card", "octo_post_card_t")
        worker = _load("core/octo-queue-worker", "octo_queue_worker_t")

        card = {
            "id": "mail-train-m42",
            "arm": "Mail",
            "job_key": "mail-triage",
            "thread_id": "thr_42",
            "draft_thread_id": "thr_42",
            "covered_message_ids": ["m42"],
            "thema": "Anbieter-Sales-Follow-up (Cloud Vendor)",
            "status": "offen",
            "braucht": "klick",
            "erstellt": "2026-11-25T15:00:00Z",
            "draft_to": "",
            "draft_subject": "",
            "save_rule": True,
            "rule_when": "Automatisierte Anbieter-Sales-Nachfassmails ohne akuten Bedarf",
            "rule_then": "Als Agent/FYI + Agent/Seen labeln und ohne Antwort archivieren",
            "karte": {
                "typ": "text",
                "text": "Eingang: Vendor Sales | Follow-up\nKernaussage: Automatisierte Nachfrage nach Volumenpreisen.\nMein Vorschlag: Ohne Antwort archivieren.\n\nRegel-Vorschlag: Automatisierte Anbieter-Sales-Nachfassmails ohne akuten Bedarf künftig automatisch archivieren.\nSoll ich solche Mails künftig genau so behandeln?",
                "draft": "",
                "rule_when": "Automatisierte Anbieter-Sales-Nachfassmails ohne akuten Bedarf",
                "rule_then": "Als Agent/FYI + Agent/Seen labeln und ohne Antwort archivieren",
                "knoepfe": ["ja", "nein"],
                "button_labels": {"ja": "✓ Archivieren & Regel merken", "nein": "✗ Ablehnen"},
                "button_actions": {"ja": {"type": "archive", "label": "Agent/FYI", "learn_rule": True}},
                "warum": "Noch keine gelernte Regel für Anbieter-Sales-Sequenzen vorhanden.",
                "haengt_daran": "Archiviert die Mail und speichert die Regel dauerhaft.",
            },
        }
        ok, reason = post_card.hard_check("mail-train-m42", card)
        self.assertTrue(ok, f"Card failed octo-post-card hard_check: {reason}")

        with tempfile.TemporaryDirectory() as td:
            td_p = pathlib.Path(td)
            orig_home = worker.OCTO_HOME
            orig_md, orig_json, orig_tafel = worker.LEARNED_RULES_FILE, worker.LEARNED_RULES_JSON, worker.tafel
            orig_ledger, orig_sync = worker.LEDGER, worker.sync_job_rules
            try:
                worker.OCTO_HOME = td_p
                worker.LEARNED_RULES_FILE = td_p / "learned_rules.md"
                worker.LEARNED_RULES_JSON = td_p / "learned_rules.json"
                worker.LEDGER = worker.octo_kernel.EffectLedger(td_p / "ledger")
                worker.sync_job_rules = lambda: None
                worker.tafel = lambda *a, **k: (0, "", "")
                res = worker._apply_learn_rule_flag(card, card["karte"]["button_actions"]["ja"], "ja")
                self.assertTrue(res, "Expected click #1 to persist learned rule!")
                rules = json.loads(worker.LEARNED_RULES_JSON.read_text(encoding="utf-8"))
                self.assertEqual(len(rules), 1)
                self.assertEqual(rules[0]["job"], "mail-triage")
                self.assertIn("Anbieter-Sales", rules[0]["when"])
            finally:
                worker.OCTO_HOME = orig_home
                worker.LEARNED_RULES_FILE, worker.LEARNED_RULES_JSON, worker.tafel = orig_md, orig_json, orig_tafel
                worker.LEDGER, worker.sync_job_rules = orig_ledger, orig_sync

    def test_drive_query_escaping(self):
        drv = _load("core/octo-drive", "octo_drive_t")
        self.assertEqual(drv._escape_drive_q("a'b\\c"), "a\\'b\\\\c")

    def test_drive_upload_opt_in_gate_multipart_and_oauth_helpers(self):
        import io
        import os
        import urllib.parse
        from unittest import mock

        drv = _load("core/octo-drive", "octo_drive_issue16")

        # 1. Opt-in gate: blocked by default (missing or false), enabled only when true or env=1
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("OCTO_DRIVE_ALLOW_UPLOAD", None)
            self.assertFalse(drv.is_upload_allowed({}))
            self.assertFalse(drv.is_upload_allowed({"core": {"drive_allow_upload": False}}))
            self.assertTrue(drv.is_upload_allowed({"core": {"drive_allow_upload": True}}))
        with mock.patch.dict(os.environ, {"OCTO_DRIVE_ALLOW_UPLOAD": "1"}, clear=False):
            self.assertTrue(drv.is_upload_allowed({"core": {"drive_allow_upload": False}}))

        # 2. Multipart upload body: --as-slides MIME conversion + parents + upload blocked by default
        with tempfile.TemporaryDirectory() as td:
            td_p = pathlib.Path(td)
            src = td_p / "pitch.pptx"
            src.write_bytes(b"PK\x03\x04fake-pptx-bytes")
            body, ctype = drv.build_multipart_upload(
                src, name="Pitch Deck", folder_id="fld_abc123", convert_to="slides", boundary="TESTBND"
            )
            self.assertEqual(ctype, "multipart/related; boundary=TESTBND")
            text_head = body.split(b"PK\x03\x04")[0].decode("utf-8")
            self.assertIn("application/json; charset=UTF-8", text_head)
            self.assertIn('"name": "Pitch Deck"', text_head)
            self.assertIn('"parents": ["fld_abc123"]', text_head)
            self.assertIn('"mimeType": "application/vnd.google-apps.presentation"', text_head)
            self.assertIn("application/vnd.openxmlformats-officedocument.presentationml.presentation", text_head)
            self.assertIn(b"PK\x03\x04fake-pptx-bytes", body)

            # Default config -> PermissionError before any network call
            with mock.patch.object(drv, "is_upload_allowed", return_value=False):
                with self.assertRaises(PermissionError):
                    drv.upload_file(src, convert_to="slides")

            # Enabled -> POST multipart to UPLOAD_BASE and returns webViewLink
            fake_resp = io.BytesIO(json.dumps({
                "id": "file_99",
                "name": "Pitch Deck",
                "mimeType": "application/vnd.google-apps.presentation",
                "webViewLink": "https://docs.google.com/presentation/d/file_99/edit",
            }).encode("utf-8"))
            seen_req = {}

            def fake_open(url, *, data=None, headers=None, method=None, timeout=20):
                seen_req["url"] = url
                seen_req["method"] = method
                seen_req["headers"] = headers
                return fake_resp

            with mock.patch.object(drv, "is_upload_allowed", return_value=True), \
                 mock.patch.object(drv, "_open", side_effect=fake_open):
                res = drv.upload_file(src, name="Pitch Deck", folder_id="fld_abc123", convert_to="slides")
            self.assertEqual(seen_req["method"], "POST")
            self.assertIn("uploadType=multipart", seen_req["url"])
            self.assertIn("webViewLink", seen_req["url"])
            self.assertEqual(res["webViewLink"], "https://docs.google.com/presentation/d/file_99/edit")

        # 3. auth-url: least-privilege scopes (never full 'drive' scope)
        url_ro = drv.build_auth_url(write=False, client_id="demo-client-id")
        qs_ro = urllib.parse.parse_qs(urllib.parse.urlparse(url_ro).query)
        self.assertEqual(qs_ro["scope"][0].split(), ["https://www.googleapis.com/auth/drive.readonly"])
        self.assertEqual(qs_ro["redirect_uri"][0], "http://localhost")
        self.assertEqual(qs_ro["access_type"][0], "offline")
        self.assertEqual(qs_ro["prompt"][0], "consent")

        url_rw = drv.build_auth_url(write=True, client_id="demo-client-id")
        qs_rw = urllib.parse.parse_qs(urllib.parse.urlparse(url_rw).query)
        scopes_rw = qs_rw["scope"][0].split()
        self.assertEqual(scopes_rw, [
            "https://www.googleapis.com/auth/drive.readonly",
            "https://www.googleapis.com/auth/drive.file",
        ])
        self.assertNotIn("https://www.googleapis.com/auth/drive", scopes_rw)

        # 4. auth-exchange code extraction: redirect URL & raw code
        self.assertEqual(
            drv.extract_oauth_code("http://localhost/?code=4/0AbCdEf123&scope=https://www.googleapis.com/auth/drive.file"),
            "4/0AbCdEf123",
        )
        self.assertEqual(drv.extract_oauth_code("4/0RawCodeOnly"), "4/0RawCodeOnly")
        with self.assertRaises(ValueError):
            drv.extract_oauth_code("http://localhost/?error=access_denied")

    def test_drive_move_and_mkdir_opt_in_gate_and_requests(self):
        import io
        import urllib.parse
        from unittest import mock

        drv = _load("core/octo-drive", "octo_drive_issue22")

        # 1. Blocked by default before any network call
        with mock.patch.object(drv, "is_upload_allowed", return_value=False), \
             mock.patch.object(drv, "_open", side_effect=AssertionError("must not call network")):
            with self.assertRaises(PermissionError):
                drv.move_file("file_1", "fld_target")
            with self.assertRaises(PermissionError):
                drv.create_folder("New Folder", folder_id="fld_parent")

        # 2. move_file: GET current parents, then PATCH addParents/removeParents only
        calls = []

        def fake_open_move(url, *, data=None, headers=None, method=None, timeout=20):
            calls.append((method or "GET", url, data))
            if (method or "GET") == "GET":
                return io.BytesIO(json.dumps({
                    "id": "file_1",
                    "name": "Deck.pptx",
                    "parents": ["fld_old_a", "fld_old_b"],
                }).encode("utf-8"))
            return io.BytesIO(json.dumps({
                "id": "file_1",
                "name": "Deck.pptx",
                "parents": ["fld_target"],
                "webViewLink": "https://drive.google.com/file/d/file_1/view",
            }).encode("utf-8"))

        with mock.patch.object(drv, "is_upload_allowed", return_value=True), \
             mock.patch.object(drv, "_open", side_effect=fake_open_move):
            res = drv.move_file("file_1", "fld_target")

        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][0], "GET")
        self.assertIn("supportsAllDrives=true", calls[0][1])
        self.assertEqual(calls[1][0], "PATCH")
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(calls[1][1]).query)
        self.assertEqual(qs["addParents"], ["fld_target"])
        self.assertEqual(qs["removeParents"], ["fld_old_a,fld_old_b"])
        self.assertEqual(qs["supportsAllDrives"], ["true"])
        self.assertEqual(calls[1][2], b"{}")
        self.assertEqual(res["parents"], ["fld_target"])

        # 3. move_file idempotent no-op when already solely in target folder
        noop_calls = []

        def fake_open_noop(url, *, data=None, headers=None, method=None, timeout=20):
            noop_calls.append(method or "GET")
            return io.BytesIO(json.dumps({
                "id": "file_1", "name": "Deck.pptx", "parents": ["fld_target"],
            }).encode("utf-8"))

        with mock.patch.object(drv, "is_upload_allowed", return_value=True), \
             mock.patch.object(drv, "_open", side_effect=fake_open_noop):
            res_noop = drv.move_file("file_1", "fld_target")
        self.assertEqual(noop_calls, ["GET"])
        self.assertEqual(res_noop["parents"], ["fld_target"])

        # 4. create_folder: POST folder metadata with and without parent
        mk_calls = []

        def fake_open_mkdir(url, *, data=None, headers=None, method=None, timeout=20):
            mk_calls.append((method, url, json.loads(data.decode("utf-8"))))
            return io.BytesIO(json.dumps({
                "id": "fld_new_1",
                "name": "Q4 Archive",
                "mimeType": "application/vnd.google-apps.folder",
                "parents": ["fld_parent"],
                "webViewLink": "https://drive.google.com/drive/folders/fld_new_1",
            }).encode("utf-8"))

        with mock.patch.object(drv, "is_upload_allowed", return_value=True), \
             mock.patch.object(drv, "_open", side_effect=fake_open_mkdir):
            f1 = drv.create_folder("Q4 Archive", folder_id="fld_parent")
            drv.create_folder("Root Folder")

        self.assertEqual(mk_calls[0][0], "POST")
        self.assertIn("supportsAllDrives=true", mk_calls[0][1])
        self.assertEqual(mk_calls[0][2], {
            "name": "Q4 Archive",
            "mimeType": "application/vnd.google-apps.folder",
            "parents": ["fld_parent"],
        })
        self.assertEqual(mk_calls[1][2], {
            "name": "Root Folder",
            "mimeType": "application/vnd.google-apps.folder",
        })
        self.assertEqual(f1["id"], "fld_new_1")

    def test_zero_tool_sandbox_and_deterministic_decision_executor(self):
        mod = _load("core/octo-mail-triage", "octo_mail_triage_zt")
        with tempfile.TemporaryDirectory() as td:
            p = pathlib.Path(td)
            # 1. Zero-tool sandbox settings
            sf = mod.ensure_sandbox_settings(p / "unused.json", "/usr/bin/octo-mail")
            try:
                cfg = json.loads(sf.read_text(encoding="utf-8"))
                self.assertFalse(cfg["allowNonWorkspaceAccess"])
                self.assertEqual(cfg["permissions"]["allow"], [])
                self.assertIn("command(*)", cfg["permissions"]["deny"])
                self.assertIn("read_file(*)", cfg["permissions"]["deny"])
            finally:
                sf.unlink(missing_ok=True)

            # 2. parse_triage_decisions supports agy --output-format json wrapper & fences
            wrapped = json.dumps({
                "response": '```json\n{"decisions":[{"id":"m1","action":"archive","labels":["Agent/FYI"]}],"summary":"1 archiviert"}\n```'
            })
            parsed = mod.parse_triage_decisions(wrapped)
            self.assertEqual(len(parsed["decisions"]), 1)
            self.assertEqual(parsed["summary"], "1 archiviert")
            with self.assertRaises(ValueError):
                mod.parse_triage_decisions("no json here")

            # 3. apply_triage_decisions: sanitizes labels, handles dupes, ignores injected IDs, writes cards
            log_file = p / "mail_calls.txt"
            fake_mail = p / "fake-mail"
            fake_mail.write_text(
                "#!/usr/bin/env python3\n"
                "import pathlib, sys\n"
                f"lf = pathlib.Path({str(log_file)!r})\n"
                "lf.write_text((lf.read_text() if lf.exists() else '') + ' '.join(sys.argv[1:]) + '\\n')\n"
                "sys.exit(0)\n",
                encoding="utf-8",
            )
            fake_mail.chmod(0o755)
            pending = [
                {"id": "m_arch", "threadId": "t1", "duplicate_copy_ids": ["m_arch_dup"]},
                {"id": "m_card", "threadId": "t2", "duplicate_copy_ids": ["m_card_dup"]},
            ]
            decisions = [
                {"id": "m_injected_not_pending", "action": "archive", "labels": ["Agent/FYI"]},
                {"id": "m_arch", "action": "archive", "labels": ["--delete", "TRASH", "Agent/Admin"]},
                {
                    "id": "m_card",
                    "action": "card",
                    "card": {"thema": "Budget Alert", "karte": {"typ": "text", "text": "100% Budget", "knoepfe": ["ja", "nein"]}},
                },
            ]
            pend_dir = p / "pending"
            archived, cards_w, errs, _ = mod.apply_triage_decisions(decisions, pending, pend_dir, str(fake_mail))
            self.assertEqual((archived, cards_w, errs), (1, 1, 0))
            calls = log_file.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(calls), 2)
            self.assertIn("label m_arch --add Agent/Admin --add Agent/Seen --remove INBOX", calls[0])
            self.assertIn("label m_arch_dup --add Agent/Admin --add Agent/Seen --remove INBOX", calls[1])
            card_doc = json.loads((pend_dir / "mail-train-m_card.json").read_text(encoding="utf-8"))
            self.assertEqual(card_doc["thread_id"], "t2")
            self.assertEqual(card_doc["covered_message_ids"], ["m_card", "m_card_dup"])

    def test_queue_worker_route_ignores_urls_emails_and_snake_case(self):
        worker = _load("core/octo-queue-worker", "octo_queue_worker_r")
        orig_routes = worker.ROLE_ROUTES
        try:
            worker.ROLE_ROUTES = [
                {"keywords": ["content", "post"], "dir": "goals/content", "name": "goal-content"},
                "malformed_non_dict",
                {"keywords": "not_a_list", "dir": "goals/bad", "name": "goal-bad"},
            ]
            self.assertEqual(worker._route_queue_role("https://x.test/?response-content-disposition=1")[1], "Brain")
            self.assertEqual(worker._route_queue_role("email content@example.com postponing")[1], "Brain")
            self.assertEqual(worker._route_queue_role("fix octo_content_worker bug")[1], "Brain")
            self.assertEqual(worker._route_queue_role("write a new post today")[1], "goal-content")
        finally:
            worker.ROLE_ROUTES = orig_routes

    def test_octo_mail_draft_attach_mime_size_and_path_guard(self):
        mail_mod = _load("core/octo-mail", "octo_mail_attach_test")
        with tempfile.TemporaryDirectory() as td:
            td_p = pathlib.Path(td)
            img = td_p / "cover.png"
            img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
            pdf = td_p / "brief.pdf"
            pdf.write_bytes(b"%PDF-1.4\n%%EOF\n")

            msg, names = mail_mod._build_draft_message(
                "alice@example.com", "Draft with attachments", "Hello", [str(img), str(pdf)]
            )
            self.assertEqual(names, ["cover.png", "brief.pdf"])
            self.assertTrue(msg.is_multipart())
            att_parts = list(msg.iter_attachments())
            self.assertEqual(len(att_parts), 2)
            self.assertEqual(att_parts[0].get_filename(), "cover.png")
            self.assertEqual(att_parts[0].get_content_type(), "image/png")
            self.assertEqual(att_parts[1].get_filename(), "brief.pdf")
            self.assertEqual(att_parts[1].get_content_type(), "application/pdf")

            # Path guard: secrets/ dir, .env, .pem, token.json must be rejected
            sec_dir = td_p / "secrets"
            sec_dir.mkdir()
            sec_f = sec_dir / "note.txt"
            sec_f.write_text("top-secret")
            env_f = td_p / ".env"
            env_f.write_text("API_KEY=123")
            pem_f = td_p / "private.pem"
            pem_f.write_text("dummy-pem-payload")
            tok_f = td_p / "gmail_token.json"
            tok_f.write_text("{}")
            for bad in (sec_f, env_f, pem_f, tok_f, td_p):
                with self.assertRaises(ValueError):
                    mail_mod._validate_attachment_path(str(bad))

            # Size guard: > MAX_ATTACH_BYTES rejected
            orig_max = mail_mod.MAX_ATTACH_BYTES
            orig_tot = mail_mod.MAX_TOTAL_ATTACH_BYTES
            try:
                mail_mod.MAX_ATTACH_BYTES = 16
                with self.assertRaises(ValueError):
                    mail_mod._build_draft_message("a@b.c", "s", "b", [str(img)])
                mail_mod.MAX_ATTACH_BYTES = 1024
                mail_mod.MAX_TOTAL_ATTACH_BYTES = 45
                with self.assertRaises(ValueError):
                    mail_mod._build_draft_message("a@b.c", "s", "b", [str(img), str(pdf)])
            finally:
                mail_mod.MAX_ATTACH_BYTES = orig_max
                mail_mod.MAX_TOTAL_ATTACH_BYTES = orig_tot


if __name__ == "__main__":
    unittest.main()
