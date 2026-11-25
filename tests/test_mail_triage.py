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


if __name__ == "__main__":
    unittest.main()
