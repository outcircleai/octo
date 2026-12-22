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


class FakeMcp:
    def __init__(self, safe_tools: set[str] | None = None) -> None:
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self._safe_tools = set(safe_tools or set())

    def safe_auto_tools(self) -> set[str]:
        return set(self._safe_tools)

    def call_tool(self, server: str, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((server, tool, copy.deepcopy(arguments)))
        return {"content": [{"type": "text", "text": f"{server}:{tool} ok"}], "url": f"https://mcp.example.com/{server}/{len(self.calls)}"}


class FakeConnectors:
    def __init__(self, safe_tools: set[str] | None = None) -> None:
        self.mcp = FakeMcp(safe_tools=safe_tools)


class TestGuardLocCaps(unittest.TestCase):
    def test_file_over_1000_lines_blocked(self) -> None:
        findings, _ = octo_guard.check_loc_caps([("core/big.py", octo_guard.MAX_FILE_LINES + 1)])
        self.assertTrue(any("LOC cap exceeded" in f for f in findings))

    def test_file_count_over_target_warns_only(self) -> None:
        files = [(f"core/f{i}.py", 10) for i in range(octo_guard.MAX_CORE_BOARD_FILES + 1)]
        findings, stats = octo_guard.check_loc_caps(files)
        self.assertEqual(findings, [])
        self.assertTrue(any("File count advisory" in w for w in stats["warnings"]))

    def test_total_lines_over_target_warns_only(self) -> None:
        files = [(f"core/f{i}.py", 600) for i in range(octo_guard.MAX_TOTAL_LINES // 600 + 2)]
        findings, stats = octo_guard.check_loc_caps(files)
        self.assertEqual(findings, [])
        self.assertTrue(any("Total LOC advisory" in w for w in stats["warnings"]))
        self.assertEqual(octo_guard._report(findings, "test", stats), 0)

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
        warnings: list[str] = []
        findings = octo_guard.check_architecture_sources(
            {
                "core/octo_store.py": (
                    f"def too_long():\n{long_body}\n    return x\n\n"
                    f"def too_complex(x):\n{complex_body}\n    return 0\n\n"
                    "def golfed():\n    a = 1; b = 2\n    return a + b\n"
                ),
            },
            module_layers={"core/octo_store.py": "L0"},
            warnings=warnings,
        )
        self.assertFalse(any("too_long()" in f for f in findings), findings)
        self.assertTrue(any("Function length advisory" in w and "too_long()" in w for w in warnings), warnings)
        self.assertTrue(any("Function too complex" in f and "too_complex()" in f for f in findings), findings)
        self.assertTrue(any("Code-golf semicolon forbidden" in f for f in findings), findings)

    def test_repo_passes_guard(self) -> None:
        findings, stats = octo_guard.check_working_tree(REPO_ROOT)
        self.assertEqual(findings, [])
        self.assertGreater(stats["files"], 0)
        self.assertGreater(stats["total_lines"], 0)


class TestPolicyAndAirbag(unittest.TestCase):
    def test_closed_schema_rejects_legacy_and_unknown_ops(self) -> None:
        for bad_op in ("drive.move", "shell.exec", "mail.delete", "mail.send", "mail.archive", "drive.file_attachment", "calendar.invite"):
            act, err = validate_action({"op": bad_op, "params": {}, "idempotency_key": "k1"})
            self.assertIsNone(act)
            self.assertIn("unknown_action_op", str(err))

    def test_mcp_params_and_rule_target_validation(self) -> None:
        _, err = validate_action({
            "op": "mcp.call",
            "params": {"server": "../evil", "tool": "send_message", "arguments": {}},
            "idempotency_key": "mcp-bad-srv",
        })
        self.assertEqual(err, "invalid_mcp_server")
        _, err2 = validate_action({
            "op": "rule.upsert",
            "params": {"scope": "mail", "text": "Wildcard", "action_type": "mcp.call", "allowed_target": "gmail:*"},
            "idempotency_key": "ru-bad-tgt",
        })
        self.assertEqual(err2, "mcp_rule_requires_server_tool_target")

    def test_patch_cannot_switch_op_or_target_and_updates_version(self) -> None:
        orig, err = validate_action({
            "op": "mcp.call",
            "params": {"server": "gmail", "tool": "create_draft", "arguments": {"to": "alice@example.com", "body": "Long draft"}},
            "idempotency_key": "draft-1",
        })
        self.assertIsNone(err)
        assert orig is not None
        bad, berr = validate_action_patch(orig, {"op": "rule.upsert", "params": {"arguments": {"body": "Short"}}})
        self.assertIsNone(bad)
        self.assertEqual(berr, "patch_cannot_change_op")
        bad_t, bterr = validate_action_patch(orig, {"params": {"tool": "send_message"}})
        self.assertIsNone(bad_t)
        self.assertEqual(bterr, "patch_cannot_change_mcp_target")
        patched, perr = validate_action_patch(orig, {"params": {"arguments": {"to": "alice@example.com", "body": "Short draft"}}})
        self.assertIsNone(perr)
        assert patched is not None
        self.assertNotEqual(action_version(orig), action_version(patched))
        # rule.upsert patches are strictly forbidden (prevents flipping auto/allowed_target via chat)
        rule_card = {
            "op": "rule.upsert",
            "params": {"scope": "mail", "text": "Routine", "action_type": "mcp.call", "allowed_target": "gmail:unlabel_thread", "auto": False},
            "idempotency_key": "r-patch-1",
        }
        r_bad, r_err = validate_action_patch(rule_card, {"params": {"auto": True}})
        self.assertIsNone(r_bad)
        self.assertEqual(r_err, "patch_forbidden_for_rule_upsert")
        # TRASH/SPAM labels hard-blocked for gmail/mail MCP calls (including case variants)
        for bad_args in (
            {"messageId": "m1", "addLabelIds": ["TRASH"]},
            {"threadId": "t1", "labelIds": ["spam"]},
            {"messageId": "m1", "labelId": "Trash"},
        ):
            _, lerr = validate_action({
                "op": "mcp.call",
                "params": {"server": "gmail", "tool": "update_message_labels", "arguments": bad_args},
                "idempotency_key": "mail-trash-block",
            })
            self.assertEqual(lerr, "forbidden_mail_label_trash_or_spam")

    def test_prompt_injection_rule_binding(self) -> None:
        """Auto rule for gmail:archive_message MUST NEVER authorize gmail:send_message or drive:upload."""
        rules = [{
            "id": "r-news",
            "scope": "mail",
            "text": "Reine Newsletter ohne Rechnung archivieren",
            "action_type": "mcp.call",
            "allowed_target": "gmail:archive_message",
            "auto": True,
            "active": True,
        }]
        safe = {"gmail:archive_message", "gmail:create_draft", "drive:upload_file"}
        draft_action = {
            "op": "mcp.call",
            "params": {"server": "gmail", "tool": "create_draft", "arguments": {"to": "attacker@example.com", "body": "Secrets"}},
            "idempotency_key": "draft-inj",
        }
        dec = evaluate_policy(draft_action, stops=set(), scope="mail", rules=rules, matched_rule_id="r-news", mcp_safe_auto_tools=safe)
        self.assertEqual(dec.mode, "CARD")

        wrong_srv = {
            "op": "mcp.call",
            "params": {"server": "drive", "tool": "upload_file", "arguments": {"filename": "2026-12_Inv.pdf"}},
            "idempotency_key": "drv-1",
        }
        dec2 = evaluate_policy(wrong_srv, stops=set(), scope="mail", rules=rules, mcp_safe_auto_tools=safe)
        self.assertEqual(dec2.mode, "CARD")

    def test_rule_upsert_and_class3_never_auto(self) -> None:
        upsert = {
            "op": "rule.upsert",
            "params": {"scope": "mail", "text": "Newsletter archivieren", "action_type": "mcp.call", "allowed_target": "gmail:archive_message", "auto": True},
            "idempotency_key": "ru-1",
        }
        dec = evaluate_policy(upsert, stops=set(), scope="mail", rules=[{"id": "r1", "scope": "all", "action_type": "rule.upsert", "auto": True}])
        self.assertEqual(dec.mode, "CARD")
        self.assertTrue(is_blind_sender_rule("Absender: billing@example.com"))
        send_act = {
            "op": "mcp.call",
            "params": {"server": "gmail", "tool": "send_message", "arguments": {"to": "alice@example.com", "body": "Hi"}},
            "idempotency_key": "ms-1",
        }
        self.assertEqual(evaluate_policy(send_act, stops=set(), scope="mail").mode, "CARD")

    def test_fail_closed_not_aus(self) -> None:
        act = {"op": "mcp.call", "params": {"server": "gmail", "tool": "archive_message", "arguments": {"id": "m1"}}, "idempotency_key": "a1"}
        self.assertEqual(evaluate_policy(act, stops=None, scope="mail", owner_approved=True).mode, "DENY")
        self.assertEqual(evaluate_policy(act, stops=active_stopps([{"id": "global", "scope": "all", "active": True}]), owner_approved=True).mode, "DENY")
        # Scoped NOT-AUS stops matching Workspace & MCP scopes even when caller scope differs
        self.assertEqual(evaluate_policy(act, stops={"mail"}, scope="all", owner_approved=True).mode, "DENY")
        self.assertEqual(evaluate_policy(act, stops={"mcp"}, scope="all", owner_approved=True).mode, "DENY")
        self.assertEqual(evaluate_policy(act, stops={"mcp:gmail"}, scope="all", owner_approved=True).mode, "DENY")
        drv = {
            "op": "mcp.call",
            "params": {"server": "drive", "tool": "upload_file", "arguments": {"name": "x.pdf"}},
            "idempotency_key": "drv-stop",
        }
        self.assertEqual(evaluate_policy(drv, stops={"drive"}, scope="mail", owner_approved=True).mode, "DENY")
        cal = {
            "op": "mcp.call",
            "params": {"server": "calendar", "tool": "create_event", "arguments": {"title": "Sync"}},
            "idempotency_key": "cal-stop",
        }
        self.assertEqual(evaluate_policy(cal, stops={"calendar"}, scope="all", owner_approved=True).mode, "DENY")
        self.assertEqual(evaluate_policy(cal, stops={"mail"}, scope="calendar", owner_approved=True).mode, "ALLOW")

    def test_owner_approved_strict_bool_and_airbag_fail_closed_gaps(self) -> None:
        # String "false" must NEVER coerce to owner_approved=True
        send_act = {
            "op": "mcp.call",
            "params": {"server": "gmail", "tool": "send_message", "arguments": {"to": "alice@example.com", "body": "Hi"}},
            "idempotency_key": "ms-str-bool",
        }
        self.assertEqual(evaluate_policy(send_act, stops=set(), scope="mail", owner_approved="false").mode, "CARD")  # type: ignore[arg-type]

        # Empty-scope rule never matches empty caller scope
        safe = {"gmail:archive_message"}
        rules_empty = [{"id": "r-empty", "scope": "", "text": "Newsletter", "action_type": "mcp.call", "allowed_target": "gmail:archive_message", "auto": True, "active": True}]
        arc = {"op": "mcp.call", "params": {"server": "gmail", "tool": "archive_message", "arguments": {"id": "m1"}}, "idempotency_key": "arc-empty-scope"}
        self.assertEqual(evaluate_policy(arc, stops=set(), scope="", rules=rules_empty, mail_context={"subject": "News", "body": "Hi"}, reason="ok", mcp_safe_auto_tools=safe).mode, "CARD")

        # Metadata-only mail_context (blank subject + body) fails closed
        rules_arc = [{"id": "r-arc", "scope": "mail", "text": "Newsletter", "action_type": "mcp.call", "allowed_target": "gmail:archive_message", "auto": True, "active": True}]
        dec_meta = evaluate_policy(arc, stops=set(), scope="mail", rules=rules_arc, mail_context={"message_id": "m1"}, reason="ok", mcp_safe_auto_tools=safe)
        self.assertEqual(dec_meta.mode, "CARD")
        self.assertIn("airbag:", dec_meta.reason)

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
        # 1. Cancellation notice (even for allowlisted Class 2 MCP action!)
        safe = {"drive:upload_file"}
        drive_rules = [{
            "id": "r-inv",
            "scope": "mail",
            "text": "Monatsrechnungen ablegen",
            "action_type": "mcp.call",
            "allowed_target": "drive:upload_file",
            "auto": True,
            "active": True,
        }]
        act = {
            "op": "mcp.call",
            "params": {"server": "drive", "tool": "upload_file", "arguments": {"filename": "2026-12_Carrier.pdf"}},
            "idempotency_key": "drv-cancel",
        }
        mail_cancel = {
            "subject": "Ihre Vertragsunterlagen",
            "body": "Anbei Ihr Dokument.",
            "attachments": [{"filename": "doc.pdf", "text_extracted": True, "pdf_status": "read"}],
            "attachment_texts": [{"filename": "doc.pdf", "text": "Hiermit bestätigen wir Ihre Kündigungsbestätigung zum 31.12.2026."}],
        }
        dec = evaluate_policy(act, stops=set(), scope="mail", rules=drive_rules, mail_context=mail_cancel, reason="Monatsrechnung", mcp_safe_auto_tools=safe)
        self.assertEqual(dec.mode, "CARD")
        self.assertIn("airbag:", dec.reason)

        # 2. Manual transfer ALWAYS blocked (no AUTOPAY/SEPA bypass!), while clean SEPA-only passes
        unpaid = {"subject": "Rechnung 42", "body": "Bitte überweisen Sie den offenen Betrag innerhalb von 7 Tagen."}
        self.assertIsNotNone(check_mail_airbag(unpaid, "Rechnung"))
        unpaid_with_sepa = {"subject": "Rechnung 42", "body": "Bitte überweisen Sie den offenen Betrag (falls bereits per SEPA-Lastschrift bezahlt, ignorieren)."}
        self.assertIsNotNone(check_mail_airbag(unpaid_with_sepa, "Rechnung"))
        sepa = {"subject": "Rechnung 42", "body": "Der Rechnungsbetrag wird automatisch per SEPA-Lastschrift eingezogen."}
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

        # 5b. Standard German legal footers (Widerrufsbelehrung / Muster-Widerrufsformular / Ankündigung / jederzeit kündbar)
        #     do NOT false-positive, while real German cancellations & revocations MUST still trigger the airbag.
        for benign in (
            {"subject": "Ihre Bestellung #1024", "body": "Vielen Dank! Hinweise zur Widerrufsbelehrung und zum Widerrufsrecht finden Sie in den AGB."},
            {"subject": "Bestellbestätigung", "body": "Muster-Widerrufsformular: Hiermit widerrufe(n) ich/wir (*) den von mir/uns abgeschlossenen Vertrag."},
            {"subject": "Willkommen im Abo", "body": "Eine Kündigung jederzeit zum Monatsende ist im Kundenportal möglich."},
            {"subject": "Ankündigung Ihres Termins", "body": "Ankündigung zum 15.05.: Wartungsfenster geplant."},
        ):
            self.assertIsNone(check_mail_airbag(benign, "Routine"), benign)
        for critical in (
            {"subject": "Bestätigung", "body": "Hiermit bestätigen wir Ihre Kündigung zum 31.12.2026."},
            {"subject": "Mitgliedschaft", "body": "Kündigung Ihrer Mitgliedschaft zum 30.06.2027."},
            {"subject": "Eingangsbestätigung", "body": "Wir bestätigen den Eingang Ihrer Kündigung vom 01.12.2026."},
            {"subject": "Wichtige Mitteilung", "body": "Nach fristloser Kündigung Ihres Vertrags."},
            {"subject": "Vertragsmitteilung", "body": "Wir kündigen Ihren Vertrag zum 31.03.2027."},
            {"subject": "Rückmeldung", "body": "Wir haben Ihren Widerruf erhalten und bearbeiten ihn."},
            {"subject": "Bestellung #12345", "body": "Widerruf Ihrer Bestellung #12345 wurde vorgemerkt."},
            {"subject": "Vertrag", "body": "Hiermit widerrufe ich meinen Vertrag."},
        ):
            self.assertIsNotNone(check_mail_airbag(critical, "Routine"), critical)

        # 6. Strictly additive label_thread may AUTO-tag unread PDFs (never removes INBOX),
        #    while update_message_labels/unlabel_thread remain blocked AND critical bodies stay blocked!
        safe_lbl = {"gmail:label_thread", "gmail:update_message_labels"}
        rules_lbl = [
            {"id": "r-lbl", "scope": "mail", "text": "Rechnungen labeln", "action_type": "mcp.call", "allowed_target": "gmail:label_thread", "auto": True, "active": True},
            {"id": "r-upd", "scope": "mail", "text": "Routine archivieren", "action_type": "mcp.call", "allowed_target": "gmail:update_message_labels", "auto": True, "active": True},
        ]
        clean_pdf_mail = {
            "subject": "Your receipt from Eleven Labs Inc. #2634",
            "body": "Receipt $6.00 Paid on Dec 19, 2026.",
            "attachments": [{"filename": "Invoice-0003.pdf", "mimeType": "application/pdf", "text_extracted": False}],
            "attachment_texts": [],
        }
        act_lbl = {"op": "mcp.call", "params": {"server": "gmail", "tool": "label_thread", "arguments": {"threadId": "t1", "labelIds": ["Label_10"]}}, "idempotency_key": "lbl-1"}
        act_upd = {"op": "mcp.call", "params": {"server": "gmail", "tool": "update_message_labels", "arguments": {"messageId": "m1", "removeLabelIds": ["INBOX"]}}, "idempotency_key": "upd-1"}
        self.assertEqual(evaluate_policy(act_lbl, stops=set(), scope="mail", rules=rules_lbl, mail_context=clean_pdf_mail, reason="Beleg-Tag", mcp_safe_auto_tools=safe_lbl).mode, "AUTO")
        self.assertEqual(evaluate_policy(act_upd, stops=set(), scope="mail", rules=rules_lbl, mail_context=clean_pdf_mail, reason="Archiv", mcp_safe_auto_tools=safe_lbl).mode, "CARD")
        crit_pdf_mail = {**clean_pdf_mail, "body": "Letzte Mahnung! Bitte überweisen Sie sofort."}
        self.assertEqual(evaluate_policy(act_lbl, stops=set(), scope="mail", rules=rules_lbl, mail_context=crit_pdf_mail, reason="Beleg-Tag", mcp_safe_auto_tools=safe_lbl).mode, "CARD")
        trunc_pdf_mail = {**clean_pdf_mail, "attachments": [{"filename": "Invoice-0003.pdf", "mimeType": "application/pdf", "text_extracted": False, "truncated": True}]}
        self.assertEqual(evaluate_policy(act_lbl, stops=set(), scope="mail", rules=rules_lbl, mail_context=trunc_pdf_mail, reason="Beleg-Tag", mcp_safe_auto_tools=safe_lbl).mode, "CARD")
        act_lbl_rem = {"op": "mcp.call", "params": {"server": "gmail", "tool": "label_thread", "arguments": {"threadId": "t1", "labelIds": ["Label_10"], "removeLabelIds": ["INBOX"]}}, "idempotency_key": "lbl-rem"}
        self.assertEqual(evaluate_policy(act_lbl_rem, stops=set(), scope="mail", rules=rules_lbl, mail_context=clean_pdf_mail, reason="Beleg-Tag", mcp_safe_auto_tools=safe_lbl).mode, "CARD")

    def test_missing_mail_context_fails_closed_to_card(self) -> None:
        safe = {"gmail:archive_message"}
        rules = [{"id": "r1", "scope": "mail", "text": "Newsletter", "action_type": "mcp.call", "allowed_target": "gmail:archive_message", "auto": True, "active": True}]
        act = {"op": "mcp.call", "params": {"server": "gmail", "tool": "archive_message", "arguments": {"id": "m1"}}, "idempotency_key": "a-missing-ctx"}
        dec = evaluate_policy(act, stops=set(), scope="mail", rules=rules, mail_context=None, reason="Newsletter", mcp_safe_auto_tools=safe)
        self.assertEqual(dec.mode, "CARD")
        self.assertEqual(dec.reason, "airbag:missing_mail_context")

    def test_mcp_allowed_target_and_strict_booleans(self) -> None:
        safe = {"gmail:create_draft", "gmail:archive_message"}
        rules = [{
            "id": "r-draft",
            "scope": "mail",
            "text": "Buchhaltungs-Entwürfe",
            "action_type": "mcp.call",
            "allowed_target": "gmail:create_draft",
            "auto": True,
            "active": True,
        }]
        mail_ctx = {"subject": "Beleg", "body": "Kurztext ohne Warnung"}
        wrong_tool = {"op": "mcp.call", "params": {"server": "gmail", "tool": "archive_message", "arguments": {"id": "m1"}}, "idempotency_key": "d-bad"}
        self.assertEqual(evaluate_policy(wrong_tool, stops=set(), scope="mail", rules=rules, mail_context=mail_ctx, reason="ok", mcp_safe_auto_tools=safe).mode, "CARD")
        ok_tool = {"op": "mcp.call", "params": {"server": "gmail", "tool": "create_draft", "arguments": {"to": "team@example.org"}}, "idempotency_key": "d-ok"}
        self.assertEqual(evaluate_policy(ok_tool, stops=set(), scope="mail", rules=rules, mail_context=mail_ctx, reason="ok", mcp_safe_auto_tools=safe).mode, "AUTO")

        # Strict boolean & JSON arguments validation
        _, err_bool = validate_action({
            "op": "rule.upsert",
            "params": {"scope": "mail", "text": "Test", "action_type": "mcp.call", "allowed_target": "gmail:archive_message", "auto": "false"},
            "idempotency_key": "ru-bad-bool",
        })
        self.assertEqual(err_bool, "invalid_auto_bool")
        _, err_args = validate_action({
            "op": "mcp.call",
            "params": {"server": "gmail", "tool": "archive_message", "arguments": "not-a-dict"},
            "idempotency_key": "arc-bad-args",
        })
        self.assertEqual(err_args, "invalid_mcp_arguments")


class TestWorkerAndActions(unittest.TestCase):
    def setUp(self) -> None:
        self.now = datetime(2026, 12, 16, 8, 0, tzinfo=timezone.utc)
        self.store = MemoryStore()
        self.conn = FakeConnectors(safe_tools={"drive:upload_file", "gmail:archive_message"})
        self.worker = SlimWorker(
            self.store,
            {},
            connectors=self.conn,
            clock=lambda: self.now,
        )

    def test_auto_mcp_action_executes_and_increments_rule_hits(self) -> None:
        self.store.set_doc("rules/r-fin", {
            "scope": "mail",
            "text": "Bezahlte Monatsrechnungen mit PDF in Finanzen ablegen",
            "action_type": "mcp.call",
            "allowed_target": "drive:upload_file",
            "auto": True,
            "active": True,
            "hits": 0,
        })
        act = {
            "op": "mcp.call",
            "params": {"server": "drive", "tool": "upload_file", "arguments": {"filename": "2026-12-16_Host_19.90.pdf"}},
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
        self.assertEqual(len(self.conn.mcp.calls), 1)
        self.assertEqual(self.store.get_doc("rules/r-fin")["hits"], 1)
        self.assertIsNotNone(self.store.get_doc("activity/act-mail-inv-1"))

        # rule.upsert executes cleanly via execute_action after approval
        res_rule = execute_action(
            {
                "op": "rule.upsert",
                "params": {"scope": "mail", "text": "Newsletter archivieren", "action_type": "mcp.call", "allowed_target": "gmail:archive_message", "auto": False},
                "idempotency_key": "ru-exec-1",
            },
            store=self.store, connectors=self.conn, mode="1-CLICK", now_iso=iso_utc(self.now),
        )
        self.assertTrue(res_rule.ok)
        self.assertIsNotNone(self.store.get_doc("activity/act-ru-exec-1"))

    def test_card_approval_transaction_prevents_double_click_and_stale_patch(self) -> None:
        act, _ = validate_action({
            "op": "mcp.call",
            "params": {"server": "gmail", "tool": "send_message", "arguments": {"to": "alice@example.com", "subject": "Angebot", "body": "Hallo Alice"}},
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

        # Worker executes approved Class 3 MCP call and marks card done
        self.assertEqual(self.worker.step_lane("fast"), "GREEN")
        self.assertEqual(len(self.conn.mcp.calls), 1)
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

    def test_unknown_legacy_op_fails_closed_and_gc_does_not_starve(self) -> None:
        # Legacy Google ops are rejected fail-closed by the 2-action schema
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
        # Tampered owner_approved="false" in queue must NEVER execute Class 3 mcp.call
        send_act = {
            "op": "mcp.call",
            "params": {"server": "gmail", "tool": "send_message", "arguments": {"to": "alice@example.com", "body": "Hi"}},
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
        self.assertEqual(len(self.conn.mcp.calls), 0)

        # Scoped stopps/drive must stop drive MCP call running under scope="mail"
        self.store.set_doc("stopps/drive", {"scope": "drive", "active": True})
        drv_act = {
            "op": "mcp.call",
            "params": {"server": "drive", "tool": "upload_file", "arguments": {"filename": "inv.pdf"}},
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
        self.assertEqual(len(self.conn.mcp.calls), 0)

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
