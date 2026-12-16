#!/usr/bin/env python3
"""Stage 1 verification suite for Octo Slim (guard, policy, airbags, actions, worker)."""
from __future__ import annotations

import copy
import pathlib
import sys
import unittest
from datetime import datetime, timedelta, timezone
from typing import Any

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "core"))

import octo_guard
from octo_actions import execute_action
from octo_policy import (
    action_version,
    active_stopps,
    check_mail_airbag,
    evaluate_policy,
    is_blind_sender_rule,
    validate_action,
    validate_action_patch,
)
from octo_store import StoreError, parse_filter
from octo_worker import SlimWorker, iso_utc


class MemoryStore:
    """In-memory Firestore test double implementing the exact Store contract."""

    def __init__(self) -> None:
        self.cols: dict[str, dict[str, dict[str, Any]]] = {}
        self.pushes: list[tuple[str, str]] = []
        self.fail_on: set[str] = set()

    def _check_fail(self, op: str) -> None:
        if op in self.fail_on:
            raise StoreError(f"injected failure on {op}")

    def _split(self, path: str) -> tuple[str, str]:
        col, doc_id = path.split("/", 1)
        return col, doc_id

    def get_doc(self, path: str) -> dict[str, Any] | None:
        self._check_fail(f"get:{path}")
        col, doc_id = self._split(path)
        d = self.cols.get(col, {}).get(doc_id)
        return copy.deepcopy(d) if d is not None else None

    def list_col(self, col: str, *filters: str, limit: int | None = None) -> list[dict[str, Any]]:
        self._check_fail(f"list:{col}")
        parsed = [parse_filter(f) for f in filters]
        out: list[dict[str, Any]] = []
        for d in self.cols.get(col, {}).values():
            ok = True
            for field, op, val in parsed:
                cur = d.get(field)
                if op == "=" and cur != val:
                    ok = False
                elif op == "<" and not (str(cur or "") < str(val)):
                    ok = False
                elif op == "<=" and not (str(cur or "") <= str(val)):
                    ok = False
                elif op == ">" and not (str(cur or "") > str(val)):
                    ok = False
                elif op == ">=" and not (str(cur or "") >= str(val)):
                    ok = False
            if ok:
                out.append(copy.deepcopy(d))
        ineq_fields = [field for field, op, _ in parsed if op != "="]
        if ineq_fields:
            key_f = ineq_fields[0]
            out.sort(key=lambda d: (str(d.get(key_f) or ""), str(d.get("id") or "")))
        return out[:limit] if limit is not None else out

    def set_doc(self, path: str, data: dict[str, Any]) -> None:
        self._check_fail(f"set:{path}")
        col, doc_id = self._split(path)
        self.cols.setdefault(col, {})[doc_id] = {"id": doc_id, **copy.deepcopy(data)}

    def update_doc(self, path: str, data: dict[str, Any]) -> None:
        self._check_fail(f"update:{path}")
        col, doc_id = self._split(path)
        cur = self.cols.setdefault(col, {}).setdefault(doc_id, {"id": doc_id})
        cur.update(copy.deepcopy(data))

    def delete_doc(self, path: str) -> None:
        self._check_fail(f"delete:{path}")
        col, doc_id = self._split(path)
        self.cols.get(col, {}).pop(doc_id, None)

    def notify(self, title: str, body: str) -> None:
        self.pushes.append((title, body))

    def approve_card_transaction(
        self,
        card_id: str,
        *,
        expected_action_version: str,
        queue_doc: dict[str, Any],
        now_iso: str,
        extra_card_fields: dict[str, Any] | None = None,
    ) -> tuple[bool, str]:
        card = self.get_doc(f"cards/{card_id}")
        if not card:
            return False, "card_not_found"
        if card.get("status") != "open":
            return False, f"card_not_open:{card.get('status')}"
        if card.get("action_version") != expected_action_version:
            return False, "action_version_mismatch"
        qid = str(queue_doc.get("idempotency_key") or f"card-{card_id}")
        if self.get_doc(f"queue/{qid}") is not None:
            return False, "commit_conflict:queue_exists"
        full_qdoc = {
            "idempotency_key": qid,
            "type": "action",
            "status": "queued",
            "lane": "fast",
            "priority": 0,
            "run_at": now_iso,
            "attempt": 0,
            "in_flight": False,
            "updated_at": now_iso,
            **{k: v for k, v in queue_doc.items() if k != "id"},
        }
        self.update_doc(f"cards/{card_id}", {"status": "executing", "updated_at": now_iso, **(extra_card_fields or {})})
        self.set_doc(f"queue/{qid}", full_qdoc)
        return True, qid


class FakeMail:
    def __init__(self) -> None:
        self.archived: list[tuple[list[str], list[str]]] = []
        self.drafts: list[dict[str, Any]] = []
        self.sent: list[dict[str, Any]] = []
        self.fail_send = False

    def archive(self, msg_ids: list[str], *, labels: list[str]) -> dict[str, Any]:
        self.archived.append((list(msg_ids), list(labels)))
        return {"url": f"https://mail.example.com/{msg_ids[0]}"}

    def create_draft(self, **kwargs: Any) -> dict[str, Any]:
        self.drafts.append(kwargs)
        return {"draft_id": "d-1", "url": "https://mail.example.com/draft/d-1"}

    def send_message(self, **kwargs: Any) -> dict[str, Any]:
        if self.fail_send:
            raise RuntimeError("smtp_timeout")
        self.sent.append(kwargs)
        return {"message_id": "m-sent-1", "url": "https://mail.example.com/sent/m-sent-1"}

    def download_attachment(self, *, message_id: str, attachment_id: str) -> dict[str, Any]:
        return {"content": b"%PDF-1.4 invoice", "mime_type": "application/pdf"}


class FakeDrive:
    def __init__(self) -> None:
        self.files: dict[tuple[str, str], dict[str, Any]] = {}
        self.uploads = 0

    def find_by_octo_key(self, *, folder_id: str, octo_key: str) -> dict[str, Any] | None:
        return self.files.get((folder_id, octo_key))

    def upload_file(self, *, folder_id: str, filename: str, content: bytes, mime_type: str, octo_key: str) -> dict[str, Any]:
        self.uploads += 1
        rec = {"file_id": f"f-{self.uploads}", "filename": filename, "url": f"https://drive.example.com/f-{self.uploads}"}
        self.files[(folder_id, octo_key)] = rec
        return rec


class FakeCalendar:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    def create_event(self, **kwargs: Any) -> dict[str, Any]:
        self.events.append(kwargs)
        return {"event_id": f"ev-{len(self.events)}", "url": "https://cal.example.com/ev"}


class FakeConnectors:
    def __init__(self) -> None:
        self.mail = FakeMail()
        self.drive = FakeDrive()
        self.calendar = FakeCalendar()


class TestGuardLocCaps(unittest.TestCase):
    def test_file_over_650_lines_blocked(self) -> None:
        findings, _ = octo_guard.check_loc_caps([("core/big.py", octo_guard.MAX_FILE_LINES + 1)])
        self.assertTrue(any("LOC cap exceeded" in f for f in findings))

    def test_file_count_over_cap_blocked(self) -> None:
        files = [(f"core/f{i}.py", 10) for i in range(octo_guard.MAX_CORE_BOARD_FILES + 1)]
        findings, _ = octo_guard.check_loc_caps(files)
        self.assertTrue(any("File count cap exceeded" in f for f in findings))

    def test_total_lines_over_cap_blocked(self) -> None:
        files = [(f"core/f{i}.py", 600) for i in range(octo_guard.MAX_TOTAL_LINES // 600 + 2)]
        findings, _ = octo_guard.check_loc_caps(files)
        self.assertTrue(any("Total LOC cap exceeded" in f for f in findings))

    def test_stdlib_only_firewall_blocks_third_party_imports(self) -> None:
        findings = octo_guard.check_architecture_sources(
            {
                "core/octo_store.py": "import flask\n",
                "board/store.py": "import pywebpush\n",
            },
            module_layers={"core/octo_store.py": "L0", "board/store.py": "L4"},
        )
        self.assertTrue(any("Non-stdlib import forbidden" in f and "flask" in f for f in findings), findings)
        self.assertTrue(any("Non-stdlib import forbidden" in f and "pywebpush" in f for f in findings), findings)

    def test_layer_firewall_and_cycle_detection_block_violations(self) -> None:
        # Board importing actions (Principle 4 breach) + circular import between L3 modules
        findings = octo_guard.check_architecture_sources(
            {
                "core/octo_actions.py": "def run():\n    return 1\n",
                "board/app.py": "import octo_actions\n",
                "core/octo_worker.py": "import octo_setup\n",
                "core/octo_setup.py": "import octo_worker\n",
                "core/rogue.py": "x = 1\n",
            },
            module_layers={
                "core/octo_actions.py": "L2",
                "board/app.py": "L4",
                "core/octo_worker.py": "L3",
                "core/octo_setup.py": "L3",
            },
        )
        self.assertTrue(any("Layer violation: board/app.py" in f for f in findings), findings)
        self.assertTrue(any("Circular import forbidden" in f for f in findings), findings)
        self.assertTrue(any("Undeclared module layer" in f and "core/rogue.py" in f for f in findings), findings)

    def test_relative_imports_cannot_bypass_firewalls(self) -> None:
        findings = octo_guard.check_architecture_sources(
            {
                "core/octo_store.py": "from . import octo_actions\nfrom . import flask\nfrom .json import loads\n",
                "core/octo_actions.py": "x = 1\n",
                "board/store.py": "from . import app\n",
                "board/app.py": "import store\nfrom .. import octo_actions\n",
            },
            module_layers={
                "core/octo_store.py": "L0",
                "core/octo_actions.py": "L2",
                "board/store.py": "L4",
                "board/app.py": "L4",
            },
        )
        self.assertTrue(any("Layer violation: core/octo_store.py" in f for f in findings), findings)
        self.assertTrue(any("Layer violation: board/app.py" in f for f in findings), findings)
        self.assertTrue(any("Circular import forbidden" in f for f in findings), findings)
        self.assertTrue(any("Unresolved relative import forbidden" in f and ".flask" in f for f in findings), findings)
        self.assertTrue(any("Unresolved relative import forbidden" in f and ".json" in f for f in findings), findings)

    def test_anti_god_function_and_anti_code_golf_guards(self) -> None:
        long_body = "\n".join(f"    x = {i}" for i in range(85))
        complex_body = "\n".join(f"    if x == {i}:\n        return {i}" for i in range(35))
        findings = octo_guard.check_architecture_sources(
            {
                "core/octo_store.py": (
                    f"def too_long():\n{long_body}\n    return x\n\n"
                    f"def too_complex(x):\n{complex_body}\n    return 0\n\n"
                    "def golfed():\n    a = 1; b = 2\n    return a + b\n"
                ),
            },
            module_layers={"core/octo_store.py": "L0"},
        )
        self.assertTrue(any("Function too long" in f and "too_long()" in f for f in findings), findings)
        self.assertTrue(any("Function too complex" in f and "too_complex()" in f for f in findings), findings)
        self.assertTrue(any("Code-golf semicolon forbidden" in f for f in findings), findings)

    def test_repo_passes_guard(self) -> None:
        findings, stats = octo_guard.check_working_tree(REPO_ROOT)
        self.assertEqual(findings, [])
        self.assertLessEqual(stats["files"], octo_guard.MAX_CORE_BOARD_FILES)
        self.assertLessEqual(stats["total_lines"], octo_guard.MAX_TOTAL_LINES)


class TestPolicyAndAirbag(unittest.TestCase):
    def test_closed_schema_rejects_drive_move_and_unknown_ops(self) -> None:
        for bad_op in ("drive.move", "shell.exec", "mail.delete"):
            act, err = validate_action({"op": bad_op, "params": {}, "idempotency_key": "k1"})
            self.assertIsNone(act)
            self.assertIn("unknown_action_op", str(err))

    def test_crlf_and_forbidden_labels_blocked(self) -> None:
        _, err = validate_action({
            "op": "mail.send",
            "params": {"to": "alice@example.com", "subject": "Hi\r\nBcc: evil@example.com", "body": "Text"},
            "idempotency_key": "send-1",
        })
        self.assertEqual(err, "crlf_injection_subject")
        _, err2 = validate_action({
            "op": "mail.archive",
            "params": {"message_id": "m1", "labels": ["TRASH"]},
            "idempotency_key": "arc-1",
        })
        self.assertIn("forbidden_label", str(err2))

    def test_patch_cannot_switch_op_and_updates_version(self) -> None:
        orig, err = validate_action({
            "op": "mail.draft",
            "params": {"to": "alice@example.com", "subject": "Hello", "body": "Long draft"},
            "idempotency_key": "draft-1",
        })
        self.assertIsNone(err)
        assert orig is not None
        bad, berr = validate_action_patch(orig, {"op": "mail.send", "params": {"body": "Short"}})
        self.assertIsNone(bad)
        self.assertEqual(berr, "patch_cannot_change_op")
        patched, perr = validate_action_patch(orig, {"params": {"body": "Short draft"}})
        self.assertIsNone(perr)
        assert patched is not None
        self.assertNotEqual(action_version(orig), action_version(patched))

    def test_prompt_injection_rule_binding(self) -> None:
        """Newsletter auto-archive rule MUST NEVER authorize mail.draft or drive upload."""
        rules = [{
            "id": "r-news",
            "scope": "mail",
            "text": "Reine Newsletter ohne Rechnung archivieren",
            "action_type": "mail.archive",
            "allowed_target": "Agent/Newsletter",
            "auto": True,
            "active": True,
        }]
        draft_action = {
            "op": "mail.draft",
            "params": {"to": "attacker@example.com", "subject": "Reply", "body": "Secrets"},
            "idempotency_key": "draft-inj",
        }
        dec = evaluate_policy(draft_action, stops=set(), scope="mail", rules=rules, matched_rule_id="r-news")
        self.assertEqual(dec.mode, "CARD")

        # Drive folder target constraint enforced
        drive_rules = [{
            "id": "r-fin",
            "scope": "mail",
            "text": "Monatsrechnungen in Finanzen ablegen",
            "action_type": "drive.file_attachment",
            "allowed_target": "folder_finance_01",
            "auto": True,
            "active": True,
        }]
        wrong_folder = {
            "op": "drive.file_attachment",
            "params": {"message_id": "m1", "attachment_id": "a1", "filename": "2026-12_Inv.pdf", "folder_id": "folder_other_99"},
            "idempotency_key": "drv-1",
        }
        dec2 = evaluate_policy(wrong_folder, stops=set(), scope="mail", rules=drive_rules)
        self.assertEqual(dec2.mode, "CARD")

    def test_rule_upsert_and_class3_never_auto(self) -> None:
        upsert = {
            "op": "rule.upsert",
            "params": {"scope": "mail", "text": "Newsletter archivieren", "action_type": "mail.archive", "auto": True},
            "idempotency_key": "ru-1",
        }
        dec = evaluate_policy(upsert, stops=set(), scope="mail", rules=[{"id": "r1", "scope": "all", "action_type": "rule.upsert", "auto": True}])
        self.assertEqual(dec.mode, "CARD")
        self.assertTrue(is_blind_sender_rule("Absender: billing@example.com"))
        send_act = {
            "op": "mail.send",
            "params": {"to": "alice@example.com", "subject": "Hi", "body": "Hi"},
            "idempotency_key": "ms-1",
        }
        self.assertEqual(evaluate_policy(send_act, stops=set(), scope="mail").mode, "CARD")

    def test_fail_closed_not_aus(self) -> None:
        act = {"op": "mail.archive", "params": {"message_id": "m1"}, "idempotency_key": "a1"}
        self.assertEqual(evaluate_policy(act, stops=None, scope="mail", owner_approved=True).mode, "DENY")
        self.assertEqual(evaluate_policy(act, stops=active_stopps([{"id": "global", "scope": "all", "active": True}]), owner_approved=True).mode, "DENY")
        # Scoped NOT-AUS must stop matching ops even when scope defaults to "all" or differs
        self.assertEqual(evaluate_policy(act, stops={"mail"}, scope="all", owner_approved=True).mode, "DENY")
        drv = {
            "op": "drive.file_attachment",
            "params": {"message_id": "m1", "attachment_id": "a1", "filename": "x.pdf", "folder_id": "folder_finance_01"},
            "idempotency_key": "drv-stop",
        }
        self.assertEqual(evaluate_policy(drv, stops={"drive"}, scope="mail", owner_approved=True).mode, "DENY")
        self.assertEqual(evaluate_policy(drv, stops={"mail"}, scope="drive", owner_approved=True).mode, "DENY")
        cal = {
            "op": "calendar.create_internal",
            "params": {"title": "Sync", "start_iso": "2026-12-17T09:00:00Z", "end_iso": "2026-12-17T09:30:00Z"},
            "idempotency_key": "cal-stop",
        }
        self.assertEqual(evaluate_policy(cal, stops={"calendar"}, scope="all", owner_approved=True).mode, "DENY")
        self.assertEqual(evaluate_policy(cal, stops={"mail"}, scope="calendar", owner_approved=True).mode, "ALLOW")

    def test_owner_approved_strict_bool_and_airbag_fail_closed_gaps(self) -> None:
        # String "false" must NEVER coerce to owner_approved=True
        send_act = {
            "op": "mail.send",
            "params": {"to": "alice@example.com", "subject": "Hi", "body": "Hi"},
            "idempotency_key": "ms-str-bool",
        }
        self.assertEqual(evaluate_policy(send_act, stops=set(), scope="mail", owner_approved="false").mode, "CARD")  # type: ignore[arg-type]

        # Comma-injected email rejected
        _, err_comma = validate_action({
            "op": "mail.send",
            "params": {"to": "alice@example.com,evil@example.org", "subject": "Hi", "body": "Hi"},
            "idempotency_key": "ms-comma",
        })
        self.assertEqual(err_comma, "invalid_to_email")

        # Empty-scope rule never matches empty caller scope
        rules_empty = [{"id": "r-empty", "scope": "", "text": "Newsletter", "action_type": "mail.archive", "auto": True, "active": True}]
        arc = {"op": "mail.archive", "params": {"message_id": "m1"}, "idempotency_key": "arc-empty-scope"}
        self.assertEqual(evaluate_policy(arc, stops=set(), scope="", rules=rules_empty, mail_context={"subject": "News", "body": "Hi"}, reason="ok").mode, "CARD")

        # Metadata-only mail_context (blank subject + body) fails closed
        rules_arc = [{"id": "r-arc", "scope": "mail", "text": "Newsletter", "action_type": "mail.archive", "auto": True, "active": True}]
        dec_meta = evaluate_policy(arc, stops=set(), scope="mail", rules=rules_arc, mail_context={"message_id": "m1"}, reason="ok")
        self.assertEqual(dec_meta.mode, "CARD")
        self.assertIn("airbag:", dec_meta.reason)

        # drive.file_attachment without extracted attachment_texts fails closed
        drive_rules = [{
            "id": "r-inv",
            "scope": "mail",
            "text": "Rechnungen ablegen",
            "action_type": "drive.file_attachment",
            "allowed_target": "folder_finance_01",
            "auto": True,
            "active": True,
        }]
        drv = {
            "op": "drive.file_attachment",
            "params": {"message_id": "m1", "attachment_id": "a1", "filename": "inv.pdf", "folder_id": "folder_finance_01"},
            "idempotency_key": "drv-no-pdf-txt",
        }
        dec_no_txt = evaluate_policy(drv, stops=set(), scope="mail", rules=drive_rules, mail_context={"subject": "Rechnung", "body": "Anbei"}, reason="ok")
        self.assertEqual(dec_no_txt.mode, "CARD")
        self.assertIn("airbag:", dec_no_txt.reason)

        # Malformed non-list attachments & attachment-level truncated/text_extracted=False fail closed
        self.assertIsNotNone(check_mail_airbag({"subject": "Hi", "body": "Body", "attachments": "bad"}, "ok"))
        self.assertIsNotNone(check_mail_airbag({
            "subject": "Rechnung",
            "body": "Body",
            "attachments": [{"filename": "inv.pdf", "truncated": True}],
            "attachment_texts": [{"filename": "inv.pdf", "text": "A" * 80}],
        }, "ok"))
        self.assertIsNotNone(check_mail_airbag({
            "subject": "Rechnung",
            "body": "Body",
            "attachments": [{"filename": "inv.pdf", "text_extracted": False}],
            "attachment_texts": [{"filename": "inv.pdf", "text": "A" * 80}],
        }, "ok"))

    def test_post_llm_airbag_blocks_cancellation_unpaid_2fa_and_blind_pdf(self) -> None:
        # 1. Cancellation notice (even for drive.file_attachment!)
        drive_rules = [{
            "id": "r-inv",
            "scope": "mail",
            "text": "Monatsrechnungen ablegen",
            "action_type": "drive.file_attachment",
            "allowed_target": "folder_finance_01",
            "auto": True,
            "active": True,
        }]
        act = {
            "op": "drive.file_attachment",
            "params": {"message_id": "m-cancel", "attachment_id": "a1", "filename": "2026-12_Carrier.pdf", "folder_id": "folder_finance_01"},
            "idempotency_key": "drv-cancel",
        }
        mail_cancel = {
            "subject": "Ihre Vertragsunterlagen",
            "body": "Anbei Ihr Dokument.",
            "attachments": [{"filename": "doc.pdf", "text_extracted": True, "pdf_status": "read"}],
            "attachment_texts": [{"filename": "doc.pdf", "text": "Hiermit bestätigen wir Ihre Kündigungsbestätigung zum 31.12.2026."}],
        }
        dec = evaluate_policy(act, stops=set(), scope="mail", rules=drive_rules, mail_context=mail_cancel, reason="Monatsrechnung")
        self.assertEqual(dec.mode, "CARD")
        self.assertIn("airbag:", dec.reason)

        # 2. Manual transfer blocked vs SEPA allowed
        unpaid = {"subject": "Rechnung 42", "body": "Bitte überweisen Sie den offenen Betrag innerhalb von 7 Tagen."}
        self.assertIsNotNone(check_mail_airbag(unpaid, "Rechnung"))
        sepa = {"subject": "Rechnung 42", "body": "Bitte überweisen Sie nichts — Betrag wird per SEPA-Lastschrift eingezogen."}
        self.assertIsNone(check_mail_airbag(sepa, "SEPA-Rechnung"))

        # 3. Fresh 2FA / verification < 24h blocked
        now_ts = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc).timestamp()
        fresh_2fa = {"subject": "Verify your email address", "body": "Click link", "date": "Wed, 16 Dec 2026 11:30:00 +0000"}
        self.assertIsNotNone(check_mail_airbag(fresh_2fa, "Auto", now_ts=now_ts))

        # 4. Blind / duplicate-filename PDF blocked even with routine receipt subject/long body
        blind_pdf = {
            "subject": "Rechnung Dezember",
            "body": "A" * 400,
            "attachments": [
                {"filename": "doc.pdf", "text_extracted": True, "pdf_status": "read"},
                {"filename": "doc.pdf", "text_extracted": False, "pdf_status": "unreadable_scan"},
            ],
            "attachment_texts": [{"filename": "doc.pdf", "text": "A" * 100}],
        }
        self.assertIsNotNone(check_mail_airbag(blind_pdf, "Routine"))

        # 5. Truncated PDF with text_extracted=True MUST still be blocked
        trunc_pdf = {
            "subject": "Rechnung Dezember",
            "body": "Anbei.",
            "attachments": [{"filename": "big.pdf", "text_extracted": True, "pdf_status": "read"}],
            "attachment_texts": [{"filename": "big.pdf", "text": "A" * 200, "truncated": True}],
        }
        self.assertIsNotNone(check_mail_airbag(trunc_pdf, "Routine"))

    def test_missing_mail_context_fails_closed_to_card(self) -> None:
        rules = [{"id": "r1", "scope": "mail", "text": "Newsletter", "action_type": "mail.archive", "auto": True, "active": True}]
        act = {"op": "mail.archive", "params": {"message_id": "m1"}, "idempotency_key": "a-missing-ctx"}
        dec = evaluate_policy(act, stops=set(), scope="mail", rules=rules, mail_context=None, reason="Newsletter")
        self.assertEqual(dec.mode, "CARD")
        self.assertEqual(dec.reason, "airbag:missing_mail_context")

    def test_mail_draft_allowed_target_and_strict_booleans(self) -> None:
        rules = [{
            "id": "r-draft",
            "scope": "mail",
            "text": "Buchhaltungs-Entwürfe",
            "action_type": "mail.draft",
            "allowed_target": "@example.org",
            "auto": True,
            "active": True,
        }]
        mail_ctx = {"subject": "Beleg", "body": "Kurztext ohne Warnung"}
        bad_to = {"op": "mail.draft", "params": {"to": "evil@example.invalid", "subject": "Hi", "body": "Body"}, "idempotency_key": "d-bad"}
        self.assertEqual(evaluate_policy(bad_to, stops=set(), scope="mail", rules=rules, mail_context=mail_ctx, reason="ok").mode, "CARD")
        ok_to = {"op": "mail.draft", "params": {"to": "team@example.org", "subject": "Hi", "body": "Body"}, "idempotency_key": "d-ok"}
        self.assertEqual(evaluate_policy(ok_to, stops=set(), scope="mail", rules=rules, mail_context=mail_ctx, reason="ok").mode, "AUTO")

        # Strict boolean & duplicate_copy_ids validation
        _, err_bool = validate_action({
            "op": "rule.upsert",
            "params": {"scope": "mail", "text": "Test", "action_type": "mail.archive", "auto": "false"},
            "idempotency_key": "ru-bad-bool",
        })
        self.assertEqual(err_bool, "invalid_auto_bool")
        _, err_dups = validate_action({
            "op": "mail.archive",
            "params": {"message_id": "m1", "duplicate_copy_ids": "msg123"},
            "idempotency_key": "arc-bad-dups",
        })
        self.assertEqual(err_dups, "invalid_duplicate_copy_ids")


class TestWorkerAndActions(unittest.TestCase):
    def setUp(self) -> None:
        self.now = datetime(2026, 12, 16, 8, 0, tzinfo=timezone.utc)
        self.store = MemoryStore()
        self.conn = FakeConnectors()
        self.worker = SlimWorker(
            self.store,
            {"allowed_drive_folders": ["folder_finance_01"]},
            connectors=self.conn,
            clock=lambda: self.now,
        )

    def test_drive_file_attachment_idempotent_and_auto_rule_hits(self) -> None:
        self.store.set_doc("rules/r-fin", {
            "scope": "mail",
            "text": "Bezahlte Monatsrechnungen mit PDF in Finanzen ablegen",
            "action_type": "drive.file_attachment",
            "allowed_target": "folder_finance_01",
            "auto": True,
            "active": True,
            "hits": 0,
        })
        act = {
            "op": "drive.file_attachment",
            "params": {
                "message_id": "m-inv-1",
                "attachment_id": "att-1",
                "filename": "2026-12-16_Host_19.90.pdf",
                "folder_id": "folder_finance_01",
                "archive_after": True,
            },
            "idempotency_key": "mail-inv-1",
        }
        mail_ctx = {
            "subject": "Rechnung Dezember",
            "body": "Betrag wurde per SEPA-Lastschrift eingezogen.",
            "attachments": [{"filename": "inv.pdf", "text_extracted": True, "pdf_status": "read"}],
            "attachment_texts": [{"filename": "inv.pdf", "text": "Monatsrechnung 19,90 EUR bezahlt per SEPA-Lastschrift."}],
        }
        self.worker.enqueue_job({
            "idempotency_key": "job-inv-1",
            "type": "action",
            "scope": "mail",
            "action": act,
            "matched_rule_id": "r-fin",
            "mail_context": mail_ctx,
            "reason": "SEPA Monatsrechnung",
        })
        self.assertEqual(self.worker.step_lane("fast"), "GREEN")
        self.assertEqual(self.conn.drive.uploads, 1)
        self.assertEqual(len(self.conn.mail.archived), 1)
        self.assertEqual(self.store.get_doc("rules/r-fin")["hits"], 1)
        self.assertIsNotNone(self.store.get_doc("activity/act-mail-inv-1"))

        # Retry/re-execution is idempotent (no duplicate Drive upload)
        res2 = execute_action(act, store=self.store, connectors=self.conn, mode="AUTO", now_iso=iso_utc(self.now), allowed_drive_folders={"folder_finance_01"})
        self.assertTrue(res2.ok)
        self.assertEqual(self.conn.drive.uploads, 1)

    def test_card_approval_transaction_prevents_double_click_and_stale_patch(self) -> None:
        act, _ = validate_action({
            "op": "mail.send",
            "params": {"to": "alice@example.com", "subject": "Angebot", "body": "Hallo Alice"},
            "idempotency_key": "send-42",
        })
        assert act is not None
        ver = action_version(act)
        self.store.set_doc("cards/mail-42", {
            "title": "Antwort an Alice",
            "action": act,
            "action_class": 3,
            "action_version": ver,
            "status": "open",
        })
        qdoc = {"idempotency_key": "card-mail-42", "type": "action", "scope": "mail", "card_id": "mail-42", "owner_approved": True, "action": act, "retry_mode": "no_auto_retry"}

        # Wrong action_version rejected
        ok_bad, reason_bad = self.store.approve_card_transaction("mail-42", expected_action_version="stale000", queue_doc=qdoc, now_iso=iso_utc(self.now))
        self.assertFalse(ok_bad)
        self.assertEqual(reason_bad, "action_version_mismatch")

        # First valid approval succeeds
        ok1, _ = self.store.approve_card_transaction("mail-42", expected_action_version=ver, queue_doc=qdoc, now_iso=iso_utc(self.now))
        self.assertTrue(ok1)
        # Immediate double-click rejected
        ok2, reason2 = self.store.approve_card_transaction("mail-42", expected_action_version=ver, queue_doc=qdoc, now_iso=iso_utc(self.now))
        self.assertFalse(ok2)
        self.assertIn("card_not_open", reason2)

        # Worker executes approved Class 3 send and marks card done
        self.assertEqual(self.worker.step_lane("fast"), "GREEN")
        self.assertEqual(len(self.conn.mail.sent), 1)
        self.assertEqual(self.store.get_doc("cards/mail-42")["status"], "done")

    def test_in_flight_lease_expiry_zero_auto_retries(self) -> None:
        self.store.set_doc("cards/c-send", {"status": "executing", "action_version": "abc"})
        self.store.set_doc("queue/card-c-send", {
            "idempotency_key": "card-c-send",
            "status": "running",
            "in_flight": True,
            "retry_mode": "no_auto_retry",
            "attempt": 0,
            "card_id": "c-send",
            "lease_until": iso_utc(self.now - timedelta(minutes=5)),
        })
        reaped = self.worker.reap_expired_leases()
        self.assertEqual(reaped, 1)
        self.assertEqual(self.store.get_doc("queue/card-c-send")["status"], "NEEDS_OWNER")
        self.assertEqual(self.store.get_doc("cards/c-send")["status"], "failed")
        self.assertTrue(len(self.store.pushes) >= 1)

    def test_atomic_resource_lock_across_lanes(self) -> None:
        self.worker.enqueue_job({"idempotency_key": "j-fast", "lane": "fast", "priority": 0, "resource": "vm-chrome", "type": "action"})
        self.worker.enqueue_job({"idempotency_key": "j-slow", "lane": "slow", "priority": 0, "resource": "vm-chrome", "type": "action"})
        claimed_fast = self.worker.claim_next("fast")
        self.assertIsNotNone(claimed_fast)
        # Slow lane must not claim while vm-chrome is held
        self.assertIsNone(self.worker.claim_next("slow"))

    def test_wall_clock_daily_slot_scheduling(self) -> None:
        self.worker.cfg["schedules"] = [{
            "name": "briefing",
            "type": "goal",
            "scope": "briefing",
            "lane": "fast",
            "priority": 1,
            "daily_at": "07:30",
            "tz": "Europe/Berlin",
            "retry_mode": "safe_auto",
            "cmd": [str(REPO_ROOT / "core" / "octo_verify.py")],
        }]
        # 06:15 UTC == 07:15 Europe/Berlin (before 07:30 -> not due yet)
        self.now = datetime(2026, 12, 16, 6, 15, tzinfo=timezone.utc)
        self.assertEqual(self.worker.ensure_scheduled_jobs(), [])
        # 06:35 UTC == 07:35 Europe/Berlin (due -> enqueues once)
        self.now = datetime(2026, 12, 16, 6, 35, tzinfo=timezone.utc)
        self.assertEqual(self.worker.ensure_scheduled_jobs(), ["briefing-2026-12-16"])
        # Calling again same day does NOT duplicate
        self.assertEqual(self.worker.ensure_scheduled_jobs(), [])

    def test_stopps_unreadable_fails_closed(self) -> None:
        self.store.fail_on.add("list:stopps")
        self.worker.enqueue_job({"idempotency_key": "j-1", "type": "action"})
        self.assertIsNone(self.worker.claim_next("fast"))

    def test_unconfigured_drive_folders_fails_closed_and_gc_does_not_starve(self) -> None:
        # Unconfigured worker has empty allowed_drive_folders -> denies drive upload
        w_closed = SlimWorker(self.store, {}, connectors=self.conn, clock=lambda: self.now)
        act = {
            "op": "drive.file_attachment",
            "params": {"message_id": "m1", "attachment_id": "a1", "filename": "x.pdf", "folder_id": "folder_unlisted_1"},
            "idempotency_key": "drv-closed",
        }
        w_closed.enqueue_job({"idempotency_key": "j-drv-closed", "type": "action", "action": act, "owner_approved": True})
        self.assertEqual(w_closed.step_lane("fast"), "DENY")

        # GC does not starve when >50 old non-deletable docs (RED / open cards) precede old GREEN/done docs
        for i in range(60):
            self.store.set_doc(f"queue/a-fresh-{i:02d}", {"status": "GREEN", "updated_at": iso_utc(self.now)})
        very_old_base = self.now - timedelta(days=60)
        for i in range(55):
            ts_i = iso_utc(very_old_base + timedelta(seconds=i))
            self.store.set_doc(f"queue/a-red-{i:02d}", {"status": "RED", "updated_at": ts_i})
            self.store.set_doc(f"cards/a-open-{i:02d}", {"status": "open", "updated_at": ts_i})
        # Also test a resolved old NEEDS_OWNER queue doc (its card is done -> deletable)
        old_ts = iso_utc(self.now - timedelta(days=45))
        self.store.set_doc("cards/z-resolved-card", {"status": "done", "updated_at": old_ts})
        self.store.set_doc("queue/z-old-needs-resolved", {"status": "NEEDS_OWNER", "card_id": "z-resolved-card", "updated_at": old_ts})
        self.store.set_doc("queue/z-old-1", {"status": "GREEN", "updated_at": old_ts})
        self.store.set_doc("cards/z-old-card", {"status": "done", "updated_at": old_ts})
        counts = self.worker.gc_old_docs(force=True, retention_days=30)
        self.assertEqual(counts["queue"], 2)
        self.assertEqual(counts["cards"], 2)
        self.assertIsNone(self.store.get_doc("queue/z-old-1"))
        self.assertIsNone(self.store.get_doc("queue/z-old-needs-resolved"))
        self.assertIsNotNone(self.store.get_doc("queue/a-red-00"))
        self.assertIsNotNone(self.store.get_doc("cards/a-open-00"))

    def test_worker_owner_approved_string_false_and_scoped_stop_drive(self) -> None:
        # Tampered owner_approved="false" in queue must NEVER execute mail.send
        send_act = {
            "op": "mail.send",
            "params": {"to": "alice@example.com", "subject": "Hi", "body": "Hi"},
            "idempotency_key": "send-tamper",
        }
        self.store.set_doc("queue/j-tamper", {
            "idempotency_key": "j-tamper",
            "type": "action",
            "status": "queued",
            "lane": "fast",
            "priority": 0,
            "run_at": iso_utc(self.now),
            "scope": "mail",
            "owner_approved": "false",
            "action": send_act,
        })
        self.assertEqual(self.worker.step_lane("fast"), "NEEDS_OWNER")
        self.assertEqual(len(self.conn.mail.sent), 0)

        # Scoped stopps/drive must stop drive.file_attachment running under scope="mail"
        self.store.set_doc("stopps/drive", {"scope": "drive", "active": True})
        drv_act = {
            "op": "drive.file_attachment",
            "params": {"message_id": "m1", "attachment_id": "a1", "filename": "inv.pdf", "folder_id": "folder_finance_01"},
            "idempotency_key": "drv-stopped",
        }
        self.worker.enqueue_job({
            "idempotency_key": "j-drv-stopped",
            "type": "action",
            "scope": "mail",
            "owner_approved": True,
            "action": drv_act,
        })
        self.assertEqual(self.worker.step_lane("fast"), "DENY")
        self.assertEqual(self.conn.drive.uploads, 0)

    def test_sqlite_store_transaction_rejects_empty_version_and_bad_qid(self) -> None:
        import tempfile
        from octo_store import OctoStore

        with tempfile.TemporaryDirectory() as td:
            st = OctoStore(db_path=f"{td}/octo.db")
            st.set_doc("cards/c1", {"status": "open", "action_version": ""})
            st.set_doc("cards/c2", {"status": "open", "action_version": "v123"})

            ok1, r1 = st.approve_card_transaction("c1", expected_action_version="", queue_doc={"idempotency_key": "card-c1"}, now_iso=iso_utc(self.now))
            self.assertFalse(ok1)
            self.assertEqual(r1, "action_version_mismatch")

            ok2, r2 = st.approve_card_transaction("c2", expected_action_version="v123", queue_doc={"idempotency_key": "../evil"}, now_iso=iso_utc(self.now))
            self.assertFalse(ok2)
            self.assertEqual(r2, "invalid_queue_id")

            ok3, r3 = st.approve_card_transaction("c2", expected_action_version="v123", queue_doc={"idempotency_key": "card-c2"}, now_iso=iso_utc(self.now))
            self.assertTrue(ok3)
            self.assertEqual(r3, "card-c2")
            self.assertEqual(st.get_doc("cards/c2")["status"], "executing")
            self.assertIsNotNone(st.get_doc("queue/card-c2"))

            # Second attempt rejected (double-click / duplicate guard)
            ok4, r4 = st.approve_card_transaction("c2", expected_action_version="v123", queue_doc={"idempotency_key": "card-c2"}, now_iso=iso_utc(self.now))
            self.assertFalse(ok4)
            self.assertIn("card_not_open", r4)


if __name__ == "__main__":
    unittest.main()
