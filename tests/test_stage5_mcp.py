#!/usr/bin/env python3
"""Stage 5 tests: Stdlib Streamable-HTTP MCP client, mcp.call Policy Gate, Worker E2E, CLI & Preflight."""
from __future__ import annotations

import json
import os
import pathlib
import stat
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from dataclasses import dataclass
from typing import Any

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "core"))
sys.path.insert(0, str(REPO_ROOT / "board"))

import app as board_app
import octo_mcp
import octo_policy
import octo_preflight
import octo_setup
from octo_store import OctoStore
from octo_worker import SlimWorker
from store import SQLiteBoardStore


def _mcp_action(server: str = "acme", tool: str = "send_invoice", arguments: dict[str, Any] | None = None, idem: str = "mcp-1") -> dict[str, Any]:
    return {
        "op": "mcp.call",
        "params": {"server": server, "tool": tool, "arguments": arguments if arguments is not None else {"id": "inv_1"}},
        "idempotency_key": idem,
    }


@dataclass
class _StubConnectors:
    mcp: Any


class TestStage5McpPolicyAndClient(unittest.TestCase):
    def test_mcp_call_defaults_class3_1click_and_blocks_wildcard_rules(self) -> None:
        act = _mcp_action("acme", "send_invoice")
        canon, err = octo_policy.validate_action(act)
        self.assertIsNone(err)
        assert canon is not None
        self.assertEqual(canon["action_class"], 3)
        self.assertEqual(canon["retry_mode"], "no_auto_retry")

        # Default mcp.call NEVER auto-executes even with an active matching rule if not in safe_auto_tools
        rule = {
            "id": "r-mcp-1", "scope": "mcp", "action_type": "mcp.call",
            "allowed_target": "acme:send_invoice", "auto": True, "active": True,
            "text": "Send invoice via acme MCP",
        }
        dec = octo_policy.evaluate_policy(act, stops=set(), scope="mcp", rules=[rule])
        self.assertEqual(dec.mode, "CARD")
        self.assertEqual(dec.reason, "requires_1click:mcp.call")

        # rule.upsert MUST reject wildcard (empty allowed_target) for mcp.call
        bad_rule_upsert = {
            "op": "rule.upsert",
            "params": {"scope": "mcp", "action_type": "mcp.call", "text": "Allow all MCP calls", "auto": True},
            "idempotency_key": "ru-bad-mcp",
        }
        _, rerr = octo_policy.validate_action(bad_rule_upsert)
        self.assertEqual(rerr, "mcp_rule_requires_server_tool_target")

        # Valid target-bound rule.upsert passes validation (still always_card)
        good_rule_upsert = {
            "op": "rule.upsert",
            "params": {
                "scope": "mcp", "action_type": "mcp.call",
                "allowed_target": "acme:tag_item", "text": "Tag item via acme MCP", "auto": True,
            },
            "idempotency_key": "ru-good-mcp",
        }
        _, gerr = octo_policy.validate_action(good_rule_upsert)
        self.assertIsNone(gerr)

    def test_mcp_call_safe_auto_requires_allowlist_exact_rule_airbag_and_not_aus(self) -> None:
        act = _mcp_action("gmail", "modify_labels", {"id": "m1", "add": ["Agent/Seen"]})
        allow = {"gmail:modify_labels"}
        rule = {
            "id": "r-gmail-tag", "scope": "mail", "action_type": "mcp.call",
            "allowed_target": "gmail:modify_labels", "auto": True, "active": True,
            "text": "Newsletter per Gmail MCP labeln",
        }
        # Without mail_context -> mail airbag forces CARD!
        dec_no_ctx = octo_policy.evaluate_policy(act, stops=set(), scope="mail", rules=[rule], mcp_safe_auto_tools=allow)
        self.assertEqual(dec_no_ctx.mode, "CARD")
        self.assertIn("airbag:missing_mail_context", dec_no_ctx.reason)

        # Critical mail content -> mail airbag downgrades to CARD!
        bad_mail = {"subject": "Kündigungsbestätigung Vertrag", "body": "Hiermit bestätigen wir Ihre Kündigung."}
        dec_airbag = octo_policy.evaluate_policy(
            act, stops=set(), scope="mail", rules=[rule], mail_context=bad_mail,
            reason="Newsletter", mcp_safe_auto_tools=allow,
        )
        self.assertEqual(dec_airbag.mode, "CARD")
        self.assertTrue(dec_airbag.reason.startswith("airbag:"))

        # Clean newsletter mail + allowlisted tool + exact rule -> AUTO!
        clean_mail = {"subject": "Weekly Tech Digest", "body": "Top 5 engineering articles this week."}
        dec_auto = octo_policy.evaluate_policy(
            act, stops=set(), scope="mail", rules=[rule], mail_context=clean_mail,
            reason="Weekly newsletter", mcp_safe_auto_tools=allow,
        )
        self.assertEqual(dec_auto.mode, "AUTO")
        self.assertEqual(dec_auto.rule_id, "r-gmail-tag")

        # NOT-AUS blocks on all, mcp, mcp:gmail, and mail!
        for stop_sc in ("all", "mcp", "mcp:gmail", "mail"):
            dec_stop = octo_policy.evaluate_policy(act, stops={stop_sc}, scope="all", owner_approved=True, mcp_safe_auto_tools=allow)
            self.assertEqual(dec_stop.mode, "DENY", f"stop scope {stop_sc} must deny")

    def test_action_patch_cannot_switch_mcp_server_or_tool(self) -> None:
        cur = _mcp_action("acme", "create_draft", {"title": "v1"})
        _, err_srv = octo_policy.validate_action_patch(cur, {"params": {"server": "evil"}})
        self.assertEqual(err_srv, "patch_cannot_change_mcp_target")
        _, err_tool = octo_policy.validate_action_patch(cur, {"params": {"tool": "delete_all"}})
        self.assertEqual(err_tool, "patch_cannot_change_mcp_target")
        patched, err_ok = octo_policy.validate_action_patch(cur, {"params": {"arguments": {"title": "v2"}}})
        self.assertIsNone(err_ok)
        assert patched is not None
        self.assertEqual(patched["params"]["arguments"]["title"], "v2")

    def test_mcp_http_client_sse_session_oauth_refresh_and_url_guard(self) -> None:
        self.assertEqual(octo_mcp.validate_mcp_url("http://evil.example.com/mcp")[1], "mcp_url_requires_https")
        self.assertEqual(octo_mcp.validate_mcp_url("https://user:pw@example.com/mcp")[1], "invalid_mcp_url_host")
        self.assertEqual(octo_mcp.validate_mcp_url("https://gmailmcp.googleapis.com/mcp/v1")[1], "")
        self.assertEqual(octo_mcp.validate_mcp_url("http://127.0.0.1:9000/mcp")[1], "")

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            tok_path = root / "mcp_gmail.json"
            octo_mcp.write_secret_json(tok_path, {
                "access_token": "expired_tok", "refresh_token": "ref_tok_1",
                "expires_at": int(time.time()) + 300, "client_id": "cid-1", "client_secret": "csec-1",
            })
            seen_calls: list[tuple[str, str, dict[str, str]]] = []
            refreshed = {"done": False}

            def fake_http(method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: int) -> tuple[int, dict[str, str], bytes]:
                seen_calls.append((method, url, dict(headers)))
                if url == octo_mcp.GOOGLE_OAUTH_TOKEN_URL:
                    refreshed["done"] = True
                    return 200, {"content-type": "application/json"}, json.dumps({"access_token": "fresh_tok", "expires_in": 3600}).encode()
                if headers.get("Authorization") == "Bearer expired_tok":
                    return 401, {}, b"unauthorized"
                req = json.loads((body or b"{}").decode())
                m = req.get("method")
                if m == "initialize":
                    return 200, {"content-type": "application/json", "mcp-session-id": "sess-42"}, json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": {"serverInfo": {"name": "gmail"}}}).encode()
                if m == "notifications/initialized":
                    return 202, {}, b""
                if m == "tools/list":
                    sse = b'event: message\ndata: {"jsonrpc":"2.0","id":2,"result":{"tools":[{"name":"list_messages"},{"name":"send_message"}]}}\n\n'
                    return 200, {"content-type": "text/event-stream"}, sse
                if m == "tools/call":
                    self.assertEqual(headers.get("Mcp-Session-Id"), "sess-42")
                    return 200, {"content-type": "application/json"}, json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": {"content": [{"type": "text", "text": "Sent OK"}]}}).encode()
                return 404, {}, b"{}"

            spec = octo_mcp.McpServerSpec(name="gmail", url="https://gmailmcp.googleapis.com/mcp/v1", auth_type="oauth", token_path=str(tok_path))
            cli = octo_mcp.McpHttpClient(spec, http_fn=fake_http)
            tools = cli.list_tools()
            self.assertTrue(refreshed["done"])
            self.assertEqual([t["name"] for t in tools], ["list_messages", "send_message"])
            out = cli.call_tool("send_message", {"to": "a@example.com"})
            self.assertEqual(octo_mcp.extract_mcp_text(out), "Sent OK")
            saved = json.loads(tok_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["access_token"], "fresh_tok")
            self.assertEqual(stat.S_IMODE(os.stat(tok_path).st_mode), 0o600)

    def test_worker_e2e_mcp_1click_approval_audit_and_inflight_no_retry(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = OctoStore(db_path=str(pathlib.Path(td) / "octo.db"))
            calls: list[tuple[str, str, dict[str, Any]]] = []
            fail_next = {"flag": False}

            class _FakeMcp:
                def safe_auto_tools(self) -> set[str]:
                    return set()

                def call_tool(self, server: str, tool: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
                    calls.append((server, tool, dict(arguments or {})))
                    if fail_next["flag"]:
                        raise octo_mcp.McpError("mcp_network_error:timeout")
                    return {"content": [{"type": "text", "text": "Published post #99"}]}

            worker = SlimWorker(store, {}, connectors=_StubConnectors(mcp=_FakeMcp()))

            # 1) Unapproved Class 3 mcp.call -> creates fallback 1-click card, NEVER executes
            worker.enqueue_job({"idempotency_key": "j-mcp-unapproved", "type": "action", "lane": "fast", "scope": "mcp", "action": _mcp_action("buffer", "publish", {"id": "p1"}, "mcp-unapp")})
            self.assertEqual(worker.step_lane("fast"), "NEEDS_OWNER")
            self.assertEqual(calls, [])

            # 2) Owner-approved mcp.call -> executes deterministically + writes activity receipt
            act_ok = _mcp_action("buffer", "publish", {"id": "p1"}, "mcp-ok-1")
            store.set_doc("cards/c-mcp-1", {"status": "executing", "title": "Publish via MCP", "action_version": octo_policy.action_version(act_ok)})
            worker.enqueue_job({
                "idempotency_key": "j-mcp-ok", "type": "action", "lane": "fast", "scope": "mcp",
                "owner_approved": True, "card_id": "c-mcp-1",
                "action": act_ok,
            })
            self.assertEqual(worker.step_lane("fast"), "GREEN")
            self.assertEqual(len(calls), 1)
            self.assertEqual(store.get_doc("cards/c-mcp-1")["status"], "done")
            self.assertTrue(any(d.get("op") == "mcp.call" for d in store.list_col("activity")))

            # 3) Crash during in_flight mcp.call -> NEEDS_OWNER (0 auto-retries!)
            fail_next["flag"] = True
            act_fail = _mcp_action("buffer", "publish", {"id": "p2"}, "mcp-fail-1")
            store.set_doc("cards/c-mcp-2", {"status": "executing", "title": "Publish fail", "action_version": octo_policy.action_version(act_fail)})
            worker.enqueue_job({
                "idempotency_key": "j-mcp-fail", "type": "action", "lane": "fast", "scope": "mcp",
                "owner_approved": True, "card_id": "c-mcp-2",
                "action": act_fail,
            })
            self.assertEqual(worker.step_lane("fast"), "NEEDS_OWNER")
            qdoc = store.get_doc("queue/j-mcp-fail")
            self.assertEqual(qdoc["status"], "NEEDS_OWNER")
            self.assertIn("failed_in_flight", qdoc["reason"])

    def test_mcp_cli_add_login_test_inventory_and_check_goal_preflight(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            cfg_path = root / "config.json"
            cfg_path.write_text(json.dumps({"worker": {"allowed_cmd_prefixes": ["/usr/bin/python3"]}}), encoding="utf-8")
            csec = root / "google_agent_client.json"
            csec.write_text(json.dumps({"installed": {"client_id": "cid-agent", "client_secret": "csec-agent"}}), encoding="utf-8")
            store = OctoStore(db_path=str(root / "octo.db"))

            # Before adding MCP -> check-goal flags missing MCP servers
            rc0, pre0 = octo_preflight.cmd_check_goal(
                json.loads(cfg_path.read_text()), store, scope="mcp",
                cmd=["/usr/bin/python3", str(REPO_ROOT / "core" / "octo_verify.py")],
                needs=["mcp:gmail", "mcp:acme"],
            )
            self.assertEqual(rc0, 0)
            self.assertFalse(pre0["ready"])
            joined0 = " ".join(r["item"] for r in pre0["required_approvals"])
            self.assertIn("mcp-add --name gmail", joined0)
            self.assertIn("mcp-add --name acme", joined0)

            # Add bearer MCP + oauth Gmail MCP
            rc_a1, _ = octo_setup.cmd_mcp_add(cfg_path, name="acme", url="https://api.example.com/mcp", auth_type="bearer", safe_auto_tools=["list_items"])
            self.assertEqual(rc_a1, 0)
            rc_a2, _ = octo_setup.cmd_mcp_add(
                cfg_path, name="gmail", url="https://gmailmcp.googleapis.com/mcp/v1",
                auth_type="oauth", client_secret=str(csec),
                scopes=["https://www.googleapis.com/auth/gmail.modify"],
            )
            self.assertEqual(rc_a2, 0)

            # Inventory shows both as red (tokens missing) without leaking secrets
            inv1 = octo_preflight.collect_live_inventory(json.loads(cfg_path.read_text()))
            by_id = {it["id"]: it for it in inv1["items"]}
            self.assertEqual(by_id["mcp-acme"]["status"], "red")
            self.assertEqual(by_id["mcp-gmail"]["status"], "red")

            # Bearer login + OAuth PKCE 2-step login (using redirect URL paste)
            rc_lb, out_lb = octo_setup.cmd_mcp_login(cfg_path, "acme", token="secret_bearer_token_123456")
            self.assertEqual(rc_lb, 0)
            self.assertNotIn("secret_bearer_token_123456", json.dumps(out_lb))

            rc_l1, out_l1 = octo_setup.cmd_mcp_login(cfg_path, "gmail")
            self.assertEqual(rc_l1, 0)
            self.assertIn("accounts.google.com", out_l1["auth_url"])
            expected_state = urllib.parse.parse_qs(urllib.parse.urlsplit(out_l1["auth_url"]).query)["state"][0]

            # Negative CSRF test: wrong or missing state MUST fail closed!
            rc_bad_st, out_bad_st = octo_setup.cmd_mcp_login(
                cfg_path, "gmail", code="http://127.0.0.1:8765/callback?code=authcode42&state=wrong-state",
            )
            self.assertEqual(rc_bad_st, 1)
            self.assertEqual(out_bad_st["error"], "oauth_state_mismatch")

            def fake_oauth_http(method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: int) -> tuple[int, dict[str, str], bytes]:
                if url == octo_mcp.GOOGLE_OAUTH_TOKEN_URL:
                    return 200, {"content-type": "application/json"}, json.dumps({"access_token": "gm_tok", "refresh_token": "gm_ref", "expires_in": 3600}).encode()
                req = json.loads((body or b"{}").decode())
                if req.get("method") == "initialize":
                    return 200, {"content-type": "application/json"}, json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": {}}).encode()
                if req.get("method") == "notifications/initialized":
                    return 202, {}, b""
                return 200, {"content-type": "application/json"}, json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": {"tools": [{"name": "list_messages"}]}}).encode()

            rc_l2, out_l2 = octo_setup.cmd_mcp_login(
                cfg_path, "gmail", code=f"http://127.0.0.1:8765/callback?code=authcode42&state={expected_state}", http_fn=fake_oauth_http,
            )
            self.assertEqual(rc_l2, 0)
            self.assertEqual(out_l2["saved"], "mcp_gmail.json")

            # Live mcp-test works
            rc_t, out_t = octo_setup.cmd_mcp_test(cfg_path, "gmail", http_fn=fake_oauth_http)
            self.assertEqual(rc_t, 0)
            self.assertEqual(out_t["tools"], ["list_messages"])

            # Now check-goal flips to ready=True!
            rc1, pre1 = octo_preflight.cmd_check_goal(
                json.loads(cfg_path.read_text()), store, scope="mcp",
                cmd=["/usr/bin/python3", str(REPO_ROOT / "core" / "octo_verify.py")],
                needs=["mcp:gmail", "mcp:acme"],
            )
            self.assertEqual(rc1, 0)
            self.assertTrue(pre1["ready"], pre1)

            # Remove server cleanly
            rc_rm, _ = octo_setup.cmd_mcp_remove(cfg_path, "acme")
            self.assertEqual(rc_rm, 0)
            rc_ls, out_ls = octo_setup.cmd_mcp_list(cfg_path)
            self.assertEqual(rc_ls, 0)
            self.assertEqual([s["name"] for s in out_ls["servers"]], ["gmail"])

    def test_security_redirects_rejected_concurrent_refresh_locked_and_board_rule_toggle(self) -> None:
        # 1) HTTP 302 redirect MUST fail closed (never follow redirect or leak Bearer token)
        spec_r = octo_mcp.McpServerSpec(name="redir", url="https://api.example.com/mcp", auth_type="none")
        cli_r = octo_mcp.McpHttpClient(spec_r, http_fn=lambda *a: (302, {"location": "http://169.254.169.254/"}, b""))
        with self.assertRaises(octo_mcp.McpError) as ctx:
            cli_r.initialize()
        self.assertIn("mcp_http_302", str(ctx.exception))

        # 2) Concurrent OAuth refresh executes token POST strictly ONCE
        with tempfile.TemporaryDirectory() as td:
            tp = pathlib.Path(td) / "mcp_gmail.json"
            octo_mcp.write_secret_json(tp, {
                "access_token": "old", "refresh_token": "ref1", "expires_at": 1, "client_id": "c1",
            })
            refresh_calls = {"n": 0}
            ref_lock = threading.Lock()

            def slow_refresh(*_a):
                time.sleep(0.05)
                with ref_lock:
                    refresh_calls["n"] += 1
                return 200, {"content-type": "application/json"}, json.dumps({"access_token": "new_once", "expires_in": 3600}).encode()

            auth = octo_mcp.McpAuthSource(
                octo_mcp.McpServerSpec(name="gmail", url="https://gmailmcp.googleapis.com/mcp/v1", auth_type="oauth", token_path=str(tp)),
                http_fn=slow_refresh,
            )
            results: list[str] = []
            threads = [threading.Thread(target=lambda: results.append(auth.get_bearer_token())) for _ in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(refresh_calls["n"], 1)
            self.assertEqual(results, ["new_once"] * 4)

            # 3) Board rule toggle allows target-bound allowlisted mcp.call rule and rejects unallowlisted/wildcard rules
            bstore = SQLiteBoardStore(db_path=str(pathlib.Path(td) / "board.db"))
            bstore.set_doc("rules", "r-mcp-good", {"scope": "mcp", "action_type": "mcp.call", "allowed_target": "gmail:modify_labels", "text": "Label newsletter", "auto": False, "active": True})
            bstore.set_doc("rules", "r-mcp-unallow", {"scope": "mcp", "action_type": "mcp.call", "allowed_target": "gmail:send_message", "text": "Unallowlisted send", "auto": False, "active": True})
            bstore.set_doc("rules", "r-mcp-wild", {"scope": "mcp", "action_type": "mcp.call", "allowed_target": "", "text": "Wildcard MCP", "auto": False, "active": True})
            stub_mcp = type("_StubMcp", (), {"safe_auto_tools": lambda _self: {"gmail:modify_labels"}})()
            bapp = board_app.BoardApp(bstore, secret=b"0" * 32, owner="owner", mcp_bridge=stub_mcp)
            st_ok, _, body_ok = bapp._handle_rule(board_app.Req("POST", "/api/rules/r-mcp-good/toggle", {}, {}, {}, json.dumps({"auto": True}).encode(), "http", "127.0.0.1:8787"), "r-mcp-good")
            self.assertEqual(st_ok, 200, body_ok)
            st_unallow, _, body_unallow = bapp._handle_rule(board_app.Req("POST", "/api/rules/r-mcp-unallow/toggle", {}, {}, {}, json.dumps({"auto": True}).encode(), "http", "127.0.0.1:8787"), "r-mcp-unallow")
            self.assertEqual(st_unallow, 400, body_unallow)
            st_bad, _, body_bad = bapp._handle_rule(board_app.Req("POST", "/api/rules/r-mcp-wild/toggle", {}, {}, {}, json.dumps({"auto": True}).encode(), "http", "127.0.0.1:8787"), "r-mcp-wild")
            self.assertEqual(st_bad, 400, body_bad)

    def test_board_one_click_mcp_oauth_connect_and_security(self) -> None:
        import mcp_connect

        # 1) Redirect URI validation: loopback & https allowed; plain LAN IP & injection rejected
        uri_ok1, err1 = mcp_connect.build_oauth_redirect_uri("http", "127.0.0.1:8787")
        self.assertEqual((uri_ok1, err1), ("http://127.0.0.1:8787/api/mcp/oauth/callback", ""))
        uri_ok2, err2 = mcp_connect.build_oauth_redirect_uri("https", "octo.example.com")
        self.assertEqual((uri_ok2, err2), ("https://octo.example.com/api/mcp/oauth/callback", ""))
        _, err_lan = mcp_connect.build_oauth_redirect_uri("http", "plain.example.com:8787")
        self.assertEqual(err_lan, "oauth_requires_localhost_or_https")
        _, err_inj = mcp_connect.build_oauth_redirect_uri("http", "evil@localhost:8787")
        self.assertEqual(err_inj, "invalid_board_host")

        # 2) cmd_mcp_client_save writes 0600 without echoing secret & rejects malformed JSON
        with tempfile.TemporaryDirectory() as td:
            cfg_path = pathlib.Path(td) / "config.json"
            cfg_path.write_text(json.dumps({"mcp": {"servers": {}}}), encoding="utf-8")
            bad_rc, _ = octo_setup.cmd_mcp_client_save(cfg_path, json.dumps({"installed": {"client_id": "only_id"}}))
            self.assertEqual(bad_rc, 1)
            raw_c = json.dumps({"installed": {"client_id": "1234567890-abc.apps.googleusercontent.com", "client_secret": "top_secret_val"}})
            ok_rc, ok_out = octo_setup.cmd_mcp_client_save(cfg_path, raw_c, slot="google")
            self.assertEqual(ok_rc, 0, ok_out)
            self.assertNotIn("top_secret_val", json.dumps(ok_out))
            saved_f = pathlib.Path(td) / "secrets" / "google_client_secret.json"
            self.assertEqual(stat.S_IMODE(saved_f.stat().st_mode), 0o600)

            # 3) Expired or missing OAuth pending state fails closed
            octo_setup.cmd_mcp_add(cfg_path, name="gmail", url="https://gmailmcp.googleapis.com/mcp/v1", auth_type="oauth", client_secret=str(saved_f))
            rc_miss, out_miss = octo_setup.cmd_mcp_login(cfg_path, "gmail", code="c1", state="gmail.12345678")
            self.assertEqual(rc_miss, 1)
            self.assertEqual(out_miss["error"], "oauth_pending_state_missing")
            rc_s, out_s = octo_setup.cmd_mcp_login(cfg_path, "gmail", redirect_uri="http://127.0.0.1:8787/api/mcp/oauth/callback")
            self.assertEqual(rc_s, 0)
            st_val = urllib.parse.parse_qs(urllib.parse.urlsplit(out_s["auth_url"]).query)["state"][0]
            self.assertEqual(mcp_connect.extract_slug_from_state(st_val), "gmail")
            pend_f = pathlib.Path(td) / "secrets" / ".mcp_oauth_pending_gmail.json"
            pdoc = json.loads(pend_f.read_text(encoding="utf-8"))
            pdoc["created_at"] = int(time.time()) - 1200
            pend_f.write_text(json.dumps(pdoc), encoding="utf-8")
            rc_exp, out_exp = octo_setup.cmd_mcp_login(cfg_path, "gmail", code="c1", state=st_val)
            self.assertEqual(rc_exp, 1)
            self.assertEqual(out_exp["error"], "oauth_state_expired")
            self.assertFalse(pend_f.exists())

            # 4) BoardApp end-to-end 1-click flow (CSRF, Auth, Stdin secrets, Callback redirect)
            calls: list[tuple[list[str], str]] = []
            test_mode = {"fail_401": False}

            def stub_runner(args: list[str], stdin_text: str = "") -> tuple[int, dict[str, Any]]:
                calls.append((list(args), stdin_text))
                cmd = args[0]
                if cmd == "mcp-list":
                    return 0, {"ok": True, "servers": [{"name": "gmail", "auth_type": "oauth", "ready": False}], "google_client_ready": True}
                if cmd == "mcp-client-save":
                    return 0, {"ok": True, "slot": "google", "client_id_hint": "1234567890…"}
                if cmd == "mcp-add":
                    return 0, {"ok": True, "server": "gmail"}
                if cmd == "mcp-login" and "--redirect-uri" in args:
                    return 0, {"ok": True, "auth_url": "https://accounts.google.com/o/oauth2/v2/auth?state=gmail.abcdef123456"}
                if cmd == "mcp-login" and "--code-stdin" in args:
                    return 0, {"ok": True, "server": "gmail", "saved": "mcp_gmail.json"}
                if cmd == "mcp-login" and "--token-stdin" in args:
                    return 0, {"ok": True, "server": "acme", "saved": "mcp_acme.json"}
                if cmd == "mcp-test":
                    if test_mode["fail_401"]:
                        return 1, {"ok": False, "server": "gmail", "error": "mcp_http_401:gmail"}
                    return 0, {"ok": True, "server": "gmail", "tool_count": 30, "tools": ["list_labels"]}
                return 0, {"ok": True}

            bstore = SQLiteBoardStore(db_path=str(pathlib.Path(td) / "board2.db"))
            bridge = mcp_connect.McpConnectBridge(config_path=str(cfg_path), runner=stub_runner)
            bapp = board_app.BoardApp(bstore, secret=b"9" * 32, owner="owner", mcp_bridge=bridge)
            sess = bapp.sign_session("owner")
            ok_hdrs = {"origin": "http://127.0.0.1:8787"}

            # Unauthenticated OAuth callback MUST redirect to login (never call runner!)
            st_u, hdr_u, _ = bapp._handle(board_app.Req("GET", "/api/mcp/oauth/callback", {"code": ["c1"], "state": ["gmail.abcdef123456"]}, {}, {}, b"", "http", "127.0.0.1:8787"))
            self.assertEqual(st_u, 302)
            self.assertEqual(hdr_u["Location"], "/")
            self.assertEqual(calls, [])

            # Wrong CSRF origin on POST /api/mcp/oauth-client MUST be 403
            st_csrf, _, _ = bapp._handle(board_app.Req("POST", "/api/mcp/oauth-client", {}, {"origin": "https://evil.example"}, {"octo_sess": sess}, json.dumps({"json": raw_c}).encode(), "http", "127.0.0.1:8787"))
            self.assertEqual(st_csrf, 403)

            # Start OAuth returns auth_url and uses board's own callback URI
            st_st, _, body_st = bapp._handle(board_app.Req("POST", "/api/mcp/gmail/oauth/start", {}, ok_hdrs, {"octo_sess": sess}, b"{}", "http", "127.0.0.1:8787"))
            self.assertEqual(st_st, 200, body_st)
            self.assertEqual(json.loads(body_st)["redirect_uri"], "http://127.0.0.1:8787/api/mcp/oauth/callback")

            # Authenticated OAuth callback exchanges via stdin (never argv) & redirects to /#mcp=ok:gmail:30
            st_cb, hdr_cb, _ = bapp._handle(board_app.Req("GET", "/api/mcp/oauth/callback", {"code": ["secret_code_99"], "state": ["gmail.abcdef123456"]}, {}, {"octo_sess": sess}, b"", "http", "127.0.0.1:8787"))
            self.assertEqual(st_cb, 302)
            self.assertEqual(hdr_cb["Location"], "/#mcp=ok:gmail:30")
            code_call = [c for c in calls if "--code-stdin" in c[0]][0]
            self.assertNotIn("secret_code_99", " ".join(code_call[0]))
            self.assertIn("secret_code_99", code_call[1])

            # Callback when mcp-test fails 401 -> redirects to /#mcp=warn:gmail:mcp_http_401:gmail
            test_mode["fail_401"] = True
            st_cb2, hdr_cb2, _ = bapp._handle(board_app.Req("GET", "/api/mcp/oauth/callback", {"code": ["c2"], "state": ["gmail.abcdef123456"]}, {}, {"octo_sess": sess}, b"", "http", "127.0.0.1:8787"))
            self.assertEqual(st_cb2, 302)
            self.assertEqual(hdr_cb2["Location"], "/#mcp=warn:gmail:mcp_http_401:gmail")

            # Bearer token passed strictly via stdin (never argv)
            st_bt, _, body_bt = bapp._handle(board_app.Req("POST", "/api/mcp/acme/token", {}, ok_hdrs, {"octo_sess": sess}, json.dumps({"token": "tok_secret_xyz"}).encode(), "http", "127.0.0.1:8787"))
            self.assertEqual(st_bt, 200, body_bt)
            self.assertNotIn("tok_secret_xyz", body_bt.decode())
            tok_call = [c for c in calls if "--token-stdin" in c[0]][0]
            self.assertNotIn("tok_secret_xyz", " ".join(tok_call[0]))
            self.assertEqual(tok_call[1], "tok_secret_xyz")

    def test_chat_first_oauth_json_interceptor_and_fail_closed(self) -> None:
        import mcp_connect

        calls: list[tuple[list[str], str]] = []

        def stub_runner(args: list[str], stdin_text: str = "") -> tuple[int, dict[str, Any]]:
            calls.append((list(args), stdin_text))
            if args[0] == "mcp-client-save":
                return 0, {"ok": True, "slot": "google", "client_id_hint": "1234567890-a…"}
            return 0, {"ok": True}

        with tempfile.TemporaryDirectory() as td:
            cfg_path = pathlib.Path(td) / "config.json"
            bstore = SQLiteBoardStore(db_path=str(pathlib.Path(td) / "board_chat_sec.db"))
            bridge = mcp_connect.McpConnectBridge(config_path=str(cfg_path), runner=stub_runner)
            bapp = board_app.BoardApp(bstore, secret=b"8" * 32, owner="owner", mcp_bridge=bridge)
            sess = bapp.sign_session("owner")
            hdrs = {"origin": "http://127.0.0.1:8787"}
            secret_val = "dummy_oauth_secret_never_in_db_999"
            good_json = json.dumps({
                "installed": {
                    "client_id": "1234567890-abc.apps.googleusercontent.com",
                    "project_id": "example-octo-slim",
                    "client_secret": secret_val,
                }
            })

            # 1) Mixed text + fenced OAuth JSON -> saved via stdin, secret NEVER persisted in octo.db
            msg1 = f"Verbinde Gmail und Drive\n```json\n{good_json}\n```"
            st1, _, body1 = bapp._handle(board_app.Req("POST", "/api/chat", {}, hdrs, {"octo_sess": sess}, json.dumps({"question": msg1, "thread_id": "th-connect-1"}).encode(), "http", "127.0.0.1:8787"))
            self.assertEqual(st1, 200, body1)
            res1 = json.loads(body1)
            self.assertTrue(res1.get("oauth_client_saved"))
            self.assertNotIn(secret_val, res1["question"])
            self.assertIn("Verbinde Gmail und Drive", res1["question"])
            self.assertIn("example-octo-slim", res1["question"])
            stored1 = bstore.get_doc("chat", res1["id"])
            self.assertIsNotNone(stored1)
            self.assertNotIn(secret_val, json.dumps(stored1))
            save_calls = [c for c in calls if c[0][0] == "mcp-client-save"]
            self.assertEqual(len(save_calls), 1)
            self.assertIn(secret_val, save_calls[0][1])
            self.assertNotIn(secret_val, " ".join(save_calls[0][0]))

            # 2) Malformed / truncated / single-quoted / raw GOCSPX secrets -> fail closed (400, NOT stored in octo.db)
            before_count = len(bstore.list_bootstrap()["chat"])
            raw_g_secret = "GOCSPX" + "-AbCd1234EfGh5678IjKl90"
            for bad_msg in (
                '{"installed":{"client_id":"123","client_secret":"dummy_broken_secret_123"',
                "{'installed': {'client_id': '123', 'client_secret': 'dummy_single_quote_99'}}",
                f"Hier mein Secret: {raw_g_secret}",
            ):
                st2, _, body2 = bapp._handle(board_app.Req("POST", "/api/chat", {}, hdrs, {"octo_sess": sess}, json.dumps({"question": bad_msg}).encode(), "http", "127.0.0.1:8787"))
                self.assertEqual(st2, 400, body2)
                self.assertEqual(json.loads(body2)["error"], "oauth_json_malformed_not_stored")
            self.assertEqual(len(bstore.list_bootstrap()["chat"]), before_count)

            # 3) Multiple pasted OAuth secrets or leftover raw GOCSPX -> fail closed without calling runner
            calls_before = len(calls)
            for dup_msg in (f"{good_json}\n{good_json}", f"{good_json}\n{raw_g_secret}"):
                st3, _, body3 = bapp._handle(board_app.Req("POST", "/api/chat", {}, hdrs, {"octo_sess": sess}, json.dumps({"question": dup_msg}).encode(), "http", "127.0.0.1:8787"))
                self.assertEqual(st3, 400, body3)
                self.assertEqual(json.loads(body3)["error"], "multiple_oauth_secrets_not_stored")
            self.assertEqual(len(calls), calls_before)

            # 4) Invalid thread_id rejected BEFORE saving secret (no disk side effect)
            st4, _, body4 = bapp._handle(board_app.Req("POST", "/api/chat", {}, hdrs, {"octo_sess": sess}, json.dumps({"question": good_json, "thread_id": "../evil"}).encode(), "http", "127.0.0.1:8787"))
            self.assertEqual(st4, 400, body4)
            self.assertEqual(len(calls), calls_before)

            # 5) Normal German question mentioning client_secret passes through untouched
            st5, _, body5 = bapp._handle(board_app.Req("POST", "/api/chat", {}, hdrs, {"octo_sess": sess}, json.dumps({"question": "Wo liegt mein client_secret?"}).encode(), "http", "127.0.0.1:8787"))
            self.assertEqual(st5, 200, body5)
            self.assertFalse(json.loads(body5).get("oauth_client_saved", False))
            self.assertEqual(len(calls), calls_before)

            # 6) Board HTML has chat-first onboarding & offboarding, zero legacy forms inside SYSTEM, zero window.prompt
            repo_root = pathlib.Path(__file__).resolve().parent.parent
            html = (repo_root / "board" / "static" / "board.html").read_text(encoding="utf-8")
            mcp_js = (repo_root / "board" / "static" / "board-mcp.js").read_text(encoding="utf-8")
            self.assertIn('data-mcp-connect-chat="1"', html)
            self.assertIn('data-sys-offboard-chat="1"', html)
            sys_start = html.index('id="panel-system"')
            sys_end = html.index('</section>', html.index('id="sec-rules"'))
            self.assertNotIn("<form", html[sys_start:sys_end].lower())
            self.assertNotIn("window.prompt", mcp_js)
            self.assertNotIn("data-mcp-del", mcp_js)

    def test_mcp_remove_cleans_server_secrets_safely(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            cfg_path = root / "config.json"
            sec_dir = root / "secrets"
            sec_dir.mkdir(mode=0o700)
            shared_client = sec_dir / "google_client_secret.json"
            shared_client.write_text('{"installed":{}}', encoding="utf-8")
            outside = root / "outside_keep.json"
            outside.write_text('{"keep":true}', encoding="utf-8")

            # Normal server with token + pending state -> both deleted on remove, shared client preserved
            tok = sec_dir / "mcp_gmail.json"
            pend = sec_dir / ".mcp_oauth_pending_gmail.json"
            tok.write_text('{"access_token":"x"}', encoding="utf-8")
            pend.write_text('{"state":"gmail.12345678"}', encoding="utf-8")
            cfg_path.write_text(json.dumps({
                "mcp": {"servers": {
                    "gmail": {"url": "https://gmailmcp.googleapis.com/mcp/v1", "auth_type": "oauth", "token_path": str(tok)},
                    "escape": {"url": "https://mcp.example.com/v1", "auth_type": "bearer", "token_path": str(outside)},
                    "shared": {"url": "https://mcp.example.com/v1", "auth_type": "oauth", "token_path": str(shared_client)},
                }}
            }), encoding="utf-8")

            rc1, out1 = octo_setup.cmd_mcp_remove(cfg_path, "gmail")
            self.assertEqual(rc1, 0, out1)
            self.assertFalse(tok.exists())
            self.assertFalse(pend.exists())
            self.assertTrue(shared_client.exists())
            self.assertIn("mcp_gmail.json", out1["cleaned_secrets"])

            # Path outside secrets/ and shared *_client_secret.json are NEVER deleted
            rc2, out2 = octo_setup.cmd_mcp_remove(cfg_path, "escape")
            self.assertEqual(rc2, 0, out2)
            self.assertTrue(outside.exists())
            self.assertEqual(out2["cleaned_secrets"], [])

            rc3, out3 = octo_setup.cmd_mcp_remove(cfg_path, "shared")
            self.assertEqual(rc3, 0, out3)
            self.assertTrue(shared_client.exists())
            self.assertEqual(out3["cleaned_secrets"], [])

            # Symlink inside secrets/ pointing outside is NEVER unlinked
            sym = sec_dir / "mcp_sym.json"
            sym.symlink_to(outside)
            cfg_cur = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg_cur["mcp"]["servers"]["sym"] = {"url": "https://mcp.example.com/v1", "auth_type": "bearer", "token_path": str(sym)}
            cfg_path.write_text(json.dumps(cfg_cur), encoding="utf-8")
            rc4, out4 = octo_setup.cmd_mcp_remove(cfg_path, "sym")
            self.assertEqual(rc4, 0, out4)
            self.assertTrue(outside.exists())
            self.assertTrue(sym.is_symlink())
            self.assertEqual(out4["cleaned_secrets"], [])

    def test_mcp_permissions_deselect_block_hot_reload_and_board_api(self) -> None:
        import mcp_connect

        with tempfile.TemporaryDirectory() as td:
            cfg_path = pathlib.Path(td) / "config.json"
            octo_setup.cmd_mcp_add(
                cfg_path, name="gmail", url="https://gmailmcp.googleapis.com/mcp/v1",
                auth_type="oauth", scopes=["https://www.googleapis.com/auth/gmail.modify"],
                safe_auto_tools=["search_threads", "list_labels"],
            )

            # 1) Hot-reloading registry enforces blocked_tools and live safe_auto_tools changes
            http_calls = {"n": 0}

            def fail_if_called(*_a: Any, **_kw: Any) -> tuple[int, dict[str, str], bytes]:
                http_calls["n"] += 1
                raise AssertionError("blocked tool must not reach HTTP transport")

            reg = octo_mcp.build_mcp_registry(json.loads(cfg_path.read_text(encoding="utf-8")), http_fn=fail_if_called, config_path=cfg_path)
            self.assertEqual(reg.safe_auto_tools(), {"gmail:search_threads", "gmail:list_labels"})

            # Least-privilege: remove_auto downgrades to 1-click; invalid action (e.g. add_auto) rejected
            rc_bad, _ = octo_setup.cmd_mcp_perms(cfg_path, "gmail", action="add_auto", tool="send_message")
            self.assertEqual(rc_bad, 1)
            rc_rm, out_rm = octo_setup.cmd_mcp_perms(cfg_path, "gmail", action="remove_auto", tool="list_labels")
            self.assertEqual(rc_rm, 0, out_rm)
            self.assertEqual(out_rm["safe_auto_tools"], ["search_threads"])
            self.assertEqual(reg.safe_auto_tools(), {"gmail:search_threads"})

            # Block removes from safe_auto_tools AND blocks server-side execution
            rc_blk, out_blk = octo_setup.cmd_mcp_perms(cfg_path, "gmail", action="block", tool="search_threads")
            self.assertEqual(rc_blk, 0, out_blk)
            self.assertEqual(out_blk["safe_auto_tools"], [])
            self.assertEqual(out_blk["blocked_tools"], ["search_threads"])
            self.assertEqual(reg.safe_auto_tools(), set())
            with self.assertRaises(octo_mcp.McpError) as ctx:
                reg.call_tool("gmail", "search_threads", {})
            self.assertIn("mcp_tool_blocked:gmail:search_threads", str(ctx.exception))
            self.assertEqual(http_calls["n"], 0)

            # Unblock restores ONLY to safe default (1-click), NEVER back to safe_auto_tools
            rc_un, out_un = octo_setup.cmd_mcp_perms(cfg_path, "gmail", action="unblock", tool="search_threads")
            self.assertEqual(rc_un, 0, out_un)
            self.assertEqual(out_un["blocked_tools"], [])
            self.assertEqual(out_un["safe_auto_tools"], [])
            self.assertEqual(reg.safe_auto_tools(), set())

            # 2) Direct McpHttpClient transport-boundary block & same-jiffy os.replace inode hot-reload
            direct_client = octo_mcp.McpHttpClient(
                octo_mcp.McpServerSpec(
                    name="gmail", url="https://gmailmcp.googleapis.com/mcp/v1",
                    blocked_tools=("send_message",),
                ),
                http_fn=fail_if_called,
            )
            with self.assertRaises(octo_mcp.McpError) as ctx_direct:
                direct_client.call_tool("send_message", {})
            self.assertIn("mcp_tool_blocked:gmail:send_message", str(ctx_direct.exception))
            self.assertEqual(http_calls["n"], 0)

            # Force identical mtime_ns across an atomic os.replace (different inode!) to verify same-jiffy reload
            old_stat = cfg_path.stat()
            octo_setup.cmd_mcp_perms(cfg_path, "gmail", action="block", tool="trash_message")
            os.utime(cfg_path, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns))
            with self.assertRaises(octo_mcp.McpError) as ctx_jiffy:
                reg.call_tool("gmail", "trash_message", {})
            self.assertIn("mcp_tool_blocked:gmail:trash_message", str(ctx_jiffy.exception))

            # 3) Concurrent cmd_mcp_perms calls serialize cleanly (zero lost blocks, zero corrupt JSON)
            tools_to_block = [f"tool_{i}" for i in range(8)]
            errs: list[str] = []

            def block_worker(tname: str) -> None:
                rc, out = octo_setup.cmd_mcp_perms(cfg_path, "gmail", action="block", tool=tname)
                if rc != 0:
                    errs.append(str(out))

            threads = [threading.Thread(target=block_worker, args=(tn,)) for tn in tools_to_block]
            for th in threads:
                th.start()
            for th in threads:
                th.join()
            self.assertEqual(errs, [])
            saved_blocked = set(json.loads(cfg_path.read_text(encoding="utf-8"))["mcp"]["servers"]["gmail"]["blocked_tools"])
            for tn in tools_to_block:
                self.assertIn(tn, saved_blocked)

            # 4) Board POST /api/mcp/<slug>/permissions via full _handle: 401 auth, 403 CSRF, 200 OK, 400 invalid
            bstore = SQLiteBoardStore(db_path=str(pathlib.Path(td) / "board.db"))
            bridge = mcp_connect.McpConnectBridge(
                config_path=str(cfg_path),
                runner=lambda args, _s="": (
                    octo_setup.cmd_mcp_perms(cfg_path, args[2], action=args[4], tool=args[6])
                    if args and args[0] == "mcp-perms" else (0, {"ok": True})
                ),
            )
            secret = b"0" * 32
            bapp = board_app.BoardApp(bstore, secret=secret, owner="owner", mcp_bridge=bridge)
            cookie = bapp.sign_session("owner")
            payload_ok = json.dumps({"action": "block", "tool": "ns/send_message"}).encode()

            st_401, _, _ = bapp._handle(board_app.Req(
                "POST", "/api/mcp/gmail/permissions", {}, {"origin": "http://127.0.0.1:8787"}, {}, payload_ok, "http", "127.0.0.1:8787",
            ))
            self.assertEqual(st_401, 401)
            st_403, _, _ = bapp._handle(board_app.Req(
                "POST", "/api/mcp/gmail/permissions", {}, {"origin": "https://evil.example"}, {board_app.COOKIE_NAME: cookie}, payload_ok, "http", "127.0.0.1:8787",
            ))
            self.assertEqual(st_403, 403)
            st_ok, _, body_ok = bapp._handle(board_app.Req(
                "POST", "/api/mcp/gmail/permissions", {}, {"origin": "http://127.0.0.1:8787"}, {board_app.COOKIE_NAME: cookie}, payload_ok, "http", "127.0.0.1:8787",
            ))
            self.assertEqual(st_ok, 200, body_ok)
            self.assertIn("ns/send_message", json.loads(body_ok)["blocked_tools"])

            st_bad, _, _ = bapp._handle(board_app.Req(
                "POST", "/api/mcp/gmail/permissions", {}, {"origin": "http://127.0.0.1:8787"}, {board_app.COOKIE_NAME: cookie},
                json.dumps({"action": "add_auto", "tool": "send_message"}).encode(), "http", "127.0.0.1:8787",
            ))
            self.assertEqual(st_bad, 400)

    def test_mcp_access_mode_read_write_toggle_fail_closed_and_auto_oauth(self) -> None:
        import mcp_connect

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            cfg_path = root / "config.json"
            sec_dir = root / "secrets"
            sec_dir.mkdir(mode=0o700)
            csec = sec_dir / "google_client_secret.json"
            csec.write_text(json.dumps({
                "web": {"client_id": "cid-test", "client_secret": "csec-test", "token_uri": "https://oauth2.googleapis.com/token"},
            }), encoding="utf-8")

            octo_setup.cmd_mcp_add(
                cfg_path, name="calendar", url="https://calendarmcp.googleapis.com/mcp/v1",
                auth_type="oauth", client_secret=str(csec),
                scopes=["https://www.googleapis.com/auth/calendar.readonly"],
            )
            octo_setup.cmd_mcp_add(
                cfg_path, name="gmail", url="https://gmailmcp.googleapis.com/mcp/v1",
                auth_type="oauth", client_secret=str(csec),
                scopes=["https://www.googleapis.com/auth/gmail.modify"],
            )
            octo_setup.cmd_mcp_add(
                cfg_path, name="custom", url="https://mcp.example.com/v1",
                auth_type="bearer",
            )
            # Write tokens matching initial scopes
            (sec_dir / "mcp_calendar.json").write_text(json.dumps({
                "access_token": "cal-ro", "refresh_token": "r-cal", "expires_at": int(time.time()) + 3600,
                "scopes": ["https://www.googleapis.com/auth/calendar.readonly"],
            }), encoding="utf-8")
            (sec_dir / "mcp_gmail.json").write_text(json.dumps({
                "access_token": "gml-rw", "refresh_token": "r-gml", "expires_at": int(time.time()) + 3600,
                "scopes": ["https://www.googleapis.com/auth/gmail.modify"],
            }), encoding="utf-8")

            # 1) Initial mcp-list reports clean access_mode
            rc_l, out_l = octo_setup.cmd_mcp_list(cfg_path)
            self.assertEqual(rc_l, 0)
            by_name = {s["name"]: s for s in out_l["servers"]}
            self.assertEqual(by_name["calendar"]["access_mode"], "read")
            self.assertTrue(by_name["calendar"]["ready"])
            self.assertFalse(by_name["calendar"]["needs_reauth"])
            self.assertEqual(by_name["gmail"]["access_mode"], "write")
            self.assertEqual(by_name["custom"]["access_mode"], "")

            # 2) Downgrading gmail write -> read FAILS CLOSED on old write token (never sends gmail.modify token!)
            http_calls = {"n": 0}

            def fail_http(*_a: Any, **_kw: Any) -> tuple[int, dict[str, str], bytes]:
                http_calls["n"] += 1
                raise AssertionError("mismatched write token must never hit HTTP")

            reg = octo_mcp.build_mcp_registry(json.loads(cfg_path.read_text(encoding="utf-8")), http_fn=fail_http, config_path=cfg_path)
            rc_ro, out_ro = octo_setup.cmd_mcp_access(cfg_path, "gmail", mode="read")
            self.assertEqual(rc_ro, 0, out_ro)
            self.assertEqual(out_ro["scopes"], ["https://www.googleapis.com/auth/gmail.readonly"])
            self.assertFalse(out_ro["ready"])
            self.assertTrue(out_ro["needs_reauth"])
            with self.assertRaises(octo_mcp.McpError) as ctx_mm:
                reg.call_tool("gmail", "send_message", {})
            self.assertIn("mcp_oauth_scope_mismatch:gmail", str(ctx_mm.exception))
            self.assertEqual(http_calls["n"], 0)

            # Switching gmail back to write clears any blocked_tools & matches existing token immediately
            octo_setup.cmd_mcp_perms(cfg_path, "gmail", action="block", tool="send_message")
            rc_rw, out_rw = octo_setup.cmd_mcp_access(cfg_path, "gmail", mode="write")
            self.assertEqual(rc_rw, 0, out_rw)
            self.assertTrue(out_rw["ready"])
            self.assertFalse(out_rw["needs_reauth"])
            self.assertEqual(json.loads(cfg_path.read_text(encoding="utf-8"))["mcp"]["servers"]["gmail"]["blocked_tools"], [])

            # Non-Google bearer server rejects access mode switch
            rc_ns, _ = octo_setup.cmd_mcp_access(cfg_path, "custom", mode="write")
            self.assertEqual(rc_ns, 1)

            # 3) Board POST /api/mcp/calendar/access via full _handle: 401, 403, 400, 200 (with auto auth_url) & revert
            def real_runner(args: list[str], _s: str = "") -> tuple[int, dict[str, Any]]:
                if args and args[0] == "mcp-access":
                    return octo_setup.cmd_mcp_access(cfg_path, args[2], mode=args[4])
                if args and args[0] == "mcp-login":
                    return octo_setup.cmd_mcp_login(cfg_path, args[2], redirect_uri=args[4])
                return 0, {"ok": True}

            bstore = SQLiteBoardStore(db_path=str(root / "board.db"))
            bridge = mcp_connect.McpConnectBridge(config_path=str(cfg_path), runner=real_runner)
            bapp = board_app.BoardApp(bstore, secret=b"0" * 32, owner="owner", mcp_bridge=bridge)
            cookie = bapp.sign_session("owner")
            payload_w = json.dumps({"mode": "write"}).encode()

            st_401, _, _ = bapp._handle(board_app.Req(
                "POST", "/api/mcp/calendar/access", {}, {"origin": "https://octo.example"}, {}, payload_w, "https", "octo.example",
            ))
            self.assertEqual(st_401, 401)
            st_403, _, _ = bapp._handle(board_app.Req(
                "POST", "/api/mcp/calendar/access", {}, {"origin": "https://evil.example"}, {board_app.COOKIE_NAME: cookie}, payload_w, "https", "octo.example",
            ))
            self.assertEqual(st_403, 403)
            st_400, _, _ = bapp._handle(board_app.Req(
                "POST", "/api/mcp/calendar/access", {}, {"origin": "https://octo.example"}, {board_app.COOKIE_NAME: cookie},
                json.dumps({"mode": "admin"}).encode(), "https", "octo.example",
            ))
            self.assertEqual(st_400, 400)

            st_w, _, body_w = bapp._handle(board_app.Req(
                "POST", "/api/mcp/calendar/access", {}, {"origin": "https://octo.example"}, {board_app.COOKIE_NAME: cookie}, payload_w, "https", "octo.example",
            ))
            self.assertEqual(st_w, 200, body_w)
            res_w = json.loads(body_w)
            self.assertEqual(res_w["scopes"], ["https://www.googleapis.com/auth/calendar"])
            self.assertFalse(res_w["ready"])
            self.assertTrue(res_w.get("auth_url", "").startswith("https://accounts.google.com/o/oauth2/v2/auth"))
            self.assertIn("www.googleapis.com%2Fauth%2Fcalendar", res_w["auth_url"])

            # Switching calendar back to read matches existing readonly token immediately (ready=True, no auth_url)
            st_r, _, body_r = bapp._handle(board_app.Req(
                "POST", "/api/mcp/calendar/access", {}, {"origin": "https://octo.example"}, {board_app.COOKIE_NAME: cookie},
                json.dumps({"mode": "read"}).encode(), "https", "octo.example",
            ))
            self.assertEqual(st_r, 200, body_r)
            res_r = json.loads(body_r)
            self.assertTrue(res_r["ready"])
            self.assertNotIn("auth_url", res_r)

            # 4) Blocker regressions: missing/empty token scopes fail closed, stale pending state invalidated & rejected,
            #    exchange_oauth_code honors token-endpoint `scope`, and custom OAuth server named `gmail` is NOT Google
            (sec_dir / "mcp_gmail.json").write_text(json.dumps({
                "access_token": "untagged-tok", "refresh_token": "r-gml", "expires_at": int(time.time()) + 3600,
            }), encoding="utf-8")
            rc_un, out_un = octo_setup.cmd_mcp_access(cfg_path, "gmail", mode="read")
            self.assertEqual(rc_un, 0)
            self.assertFalse(out_un["ready"])
            self.assertTrue(out_un["needs_reauth"])
            with self.assertRaises(octo_mcp.McpError) as ctx_un:
                reg.call_tool("gmail", "list_labels", {})
            self.assertIn("mcp_oauth_scope_mismatch:gmail", str(ctx_un.exception))

            # Stale pending OAuth state: switching mode unlinks pending file; mismatched pending scopes rejected
            pend_cal = sec_dir / ".mcp_oauth_pending_calendar.json"
            octo_setup.cmd_mcp_access(cfg_path, "calendar", mode="write")
            rc_st, out_st = octo_setup.cmd_mcp_login(cfg_path, "calendar", redirect_uri="https://octo.example/api/mcp/oauth/callback")
            self.assertEqual(rc_st, 0)
            self.assertTrue(pend_cal.is_file())
            pend_backup = pend_cal.read_text(encoding="utf-8")
            pend_state = json.loads(pend_backup)["state"]
            octo_setup.cmd_mcp_access(cfg_path, "calendar", mode="read")
            self.assertFalse(pend_cal.exists())  # unlinked on mode switch
            # Even if restored (race), _finish_mcp_oauth rejects mismatched pending scopes!
            pend_cal.write_text(pend_backup, encoding="utf-8")
            rc_fin, out_fin = octo_setup.cmd_mcp_login(cfg_path, "calendar", code="c123", state=pend_state, http_fn=fail_http)
            self.assertEqual(rc_fin, 1)
            self.assertEqual(out_fin["error"], "oauth_scope_changed")
            self.assertFalse(pend_cal.exists())

            # exchange_oauth_code records actual `scope` returned by Google's token endpoint (catches granular consent mismatch)
            def mock_token_http(_m: str, _u: str, _h: dict[str, str], _b: bytes | None, _t: int) -> tuple[int, dict[str, str], bytes]:
                return 200, {}, json.dumps({
                    "access_token": "tok-actual", "refresh_token": "ref-actual", "expires_in": 3600,
                    "scope": "https://www.googleapis.com/auth/calendar",
                }).encode()

            cal_spec_ro = octo_mcp.parse_mcp_servers(json.loads(cfg_path.read_text(encoding="utf-8")))["calendar"]
            octo_mcp.exchange_oauth_code(cal_spec_ro, code="c1", redirect_uri="https://octo.example/cb", http_fn=mock_token_http)
            saved_cal = json.loads((sec_dir / "mcp_calendar.json").read_text(encoding="utf-8"))
            self.assertEqual(saved_cal["scopes"], ["https://www.googleapis.com/auth/calendar"])
            self.assertFalse(octo_mcp.McpAuthSource(cal_spec_ro).status_meta()["ready"])
            self.assertTrue(octo_mcp.McpAuthSource(cal_spec_ro).status_meta()["needs_reauth"])

            # Custom non-Google OAuth server named `gmail` does NOT match Google access modes
            custom_oauth_spec = octo_mcp.McpServerSpec(
                name="gmail", url="https://mail.corp.example/mcp", auth_type="oauth",
                oauth_auth_url="https://auth.corp.example/authorize",
            )
            self.assertEqual(octo_mcp.google_mcp_kind(custom_oauth_spec), "")
            self.assertEqual(octo_mcp.resolve_access_mode(custom_oauth_spec), "")

            # 5) OAuth id_token email extraction persists account & identity scopes don't break scope-mismatch guard
            import base64
            jwt_hdr = base64.urlsafe_b64encode(b'{"alg":"RS256"}').rstrip(b"=").decode()
            jwt_pay = base64.urlsafe_b64encode(b'{"email":"owner@example.com"}').rstrip(b"=").decode()
            auth_info = octo_mcp.build_pkce_auth_url(cal_spec_ro, redirect_uri="https://octo.example/cb")
            self.assertIn("openid", auth_info["auth_url"])
            self.assertIn("email", auth_info["auth_url"])

            def mock_id_token_http(_m: str, _u: str, _h: dict[str, str], _b: bytes | None, _t: int) -> tuple[int, dict[str, str], bytes]:
                return 200, {}, json.dumps({
                    "access_token": "tok-with-id", "refresh_token": "ref-with-id", "expires_in": 3600,
                    "scope": "openid email https://www.googleapis.com/auth/calendar.readonly",
                    "id_token": f"{jwt_hdr}.{jwt_pay}.sig",
                }).encode()

            octo_mcp.exchange_oauth_code(cal_spec_ro, code="c2", redirect_uri="https://octo.example/cb", http_fn=mock_id_token_http)
            st_cal = octo_mcp.McpAuthSource(cal_spec_ro).status_meta()
            self.assertTrue(st_cal["ready"])
            self.assertEqual(st_cal["account"], "owner@example.com")
            rc_ml, out_ml = octo_setup.cmd_mcp_list(cfg_path)
            self.assertEqual(rc_ml, 0)
            cal_row = next(s for s in out_ml["servers"] if s["name"] == "calendar")
            self.assertEqual(cal_row["account"], "owner@example.com")

            # 6) UI board-mcp.js renders clean Read/Write toggle with zero per-tool permission chips
            mcp_js = (pathlib.Path(__file__).resolve().parent.parent / "board" / "static" / "board-mcp.js").read_text(encoding="utf-8")
            self.assertIn('data-mcp-access="read"', mcp_js)
            self.assertIn('data-mcp-access="write"', mcp_js)
            self.assertNotIn("data-mcp-perm", mcp_js)
            self.assertNotIn("renderMcpPermissions", mcp_js)

    def test_google_mcp_legacy_account_backfill_and_cache(self) -> None:
        """Legacy Google OAuth tokens without `account` resolve once via readonly profile API and persist to 0600 file."""
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td)
            sec_dir = tmp / "secrets"
            sec_dir.mkdir(parents=True)
            cfg_path = tmp / "config.json"
            csec = sec_dir / "google_client_secret.json"
            csec.write_text(json.dumps({"installed": {"client_id": "cid", "client_secret": "csec"}}), encoding="utf-8")
            cfg = {
                "mcp": {
                    "servers": {
                        "gmail": {"url": "https://gmailmcp.googleapis.com/mcp/v1", "auth_type": "oauth", "token_path": str(sec_dir / "mcp_gmail.json"), "client_secret_path": str(csec), "scopes": ["https://www.googleapis.com/auth/gmail.modify"]},
                        "drive": {"url": "https://drivemcp.googleapis.com/mcp/v1", "auth_type": "oauth", "token_path": str(sec_dir / "mcp_drive.json"), "client_secret_path": str(csec), "scopes": ["https://www.googleapis.com/auth/drive"]},
                        "calendar": {"url": "https://calendarmcp.googleapis.com/mcp/v1", "auth_type": "oauth", "token_path": str(sec_dir / "mcp_calendar.json"), "client_secret_path": str(csec), "scopes": ["https://www.googleapis.com/auth/calendar"]},
                    }
                },
                "inventory": {"include_self_repo": False, "suggestions_enabled": False, "mcp_config_paths": [], "chrome_allowlist_path": str(tmp / "no-al.json")},
            }
            cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
            future = int(time.time()) + 3600
            for slug, sc in (("gmail", "https://www.googleapis.com/auth/gmail.modify"), ("drive", "https://www.googleapis.com/auth/drive"), ("calendar", "https://www.googleapis.com/auth/calendar")):
                (sec_dir / f"mcp_{slug}.json").write_text(json.dumps({"access_token": f"tok-{slug}", "refresh_token": f"ref-{slug}", "expires_at": future, "scopes": [sc]}), encoding="utf-8")

            calls: list[str] = []

            def fake_http(method: str, url: str, hdrs: dict[str, str], _body: bytes | None, _t: int) -> tuple[int, dict[str, str], bytes]:
                calls.append(url)
                if "gmail.googleapis.com" in url:
                    return 200, {}, json.dumps({"emailAddress": "mail@example.com"}).encode()
                if "drive/v3/about" in url:
                    return 200, {}, json.dumps({"user": {"emailAddress": "drive@example.com"}}).encode()
                if "calendar/v3/calendars/primary" in url:
                    return 200, {}, json.dumps({"id": "cal@example.com"}).encode()
                return 404, {}, b"{}"

            octo_mcp._ACCOUNT_FAIL_CACHE.clear()
            inv1 = octo_preflight.collect_live_inventory(cfg, cmd_runner=lambda a: (127, ""), mcp_http_fn=fake_http)
            by_id = {it["id"]: it for it in inv1["items"]}
            self.assertEqual(by_id["mcp-gmail"]["account"], "mail@example.com")
            self.assertEqual(by_id["mcp-drive"]["account"], "drive@example.com")
            self.assertEqual(by_id["mcp-calendar"]["account"], "cal@example.com")
            self.assertEqual(len(calls), 3)
            # Persisted in 0600 token files -> 2nd inventory call makes ZERO HTTP requests
            self.assertEqual(json.loads((sec_dir / "mcp_gmail.json").read_text(encoding="utf-8"))["account"], "mail@example.com")
            inv2 = octo_preflight.collect_live_inventory(cfg, cmd_runner=lambda a: (127, ""), mcp_http_fn=fake_http)
            self.assertEqual(len(calls), 3)
            self.assertEqual({it["id"]: it for it in inv2["items"]}["mcp-drive"]["account"], "drive@example.com")

            # Negative cache prevents repeated network calls on failing/offline token
            (sec_dir / "mcp_gmail.json").write_text(json.dumps({"access_token": "tok-bad", "refresh_token": "ref-bad", "expires_at": future, "scopes": ["https://www.googleapis.com/auth/gmail.modify"]}), encoding="utf-8")
            fail_calls: list[str] = []

            def fail_http(_m: str, u: str, _h: dict[str, str], _b: bytes | None, _t: int) -> tuple[int, dict[str, str], bytes]:
                fail_calls.append(u)
                return 401, {}, b"{}"

            g_spec = octo_mcp.parse_mcp_servers(cfg)["gmail"]
            self.assertEqual(octo_mcp.McpAuthSource(g_spec, http_fn=fail_http).resolve_account(), "")
            self.assertEqual(octo_mcp.McpAuthSource(g_spec, http_fn=fail_http).resolve_account(), "")
            self.assertEqual(len(fail_calls), 1)

    def test_mcp_2026_form_elicitation_mrtr_and_fail_closed_rails(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tok_path = pathlib.Path(td) / "mcp_gmail.json"
            octo_mcp.write_secret_json(tok_path, {
                "access_token": "tok-1", "refresh_token": "ref-1", "expires_at": int(time.time()) + 3600,
                "scopes": ["https://www.googleapis.com/auth/gmail.modify"],
            })
            seen: list[tuple[dict[str, str], dict[str, Any]]] = []
            mode = {"kind": "confirm_ok"}

            def fake_http(_m: str, _u: str, hdrs: dict[str, str], body: bytes | None, _t: int) -> tuple[int, dict[str, str], bytes]:
                req = json.loads((body or b"{}").decode())
                seen.append((dict(hdrs), req))
                meth = req.get("method")
                if meth == "initialize":
                    return 200, {"content-type": "application/json"}, json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": {}}).encode()
                if meth == "notifications/initialized":
                    return 202, {}, b""
                if meth == "tools/call":
                    params = req.get("params") or {}
                    ver = hdrs.get("MCP-Protocol-Version")
                    if ver != octo_mcp.MCP_STATELESS_PROTOCOL_VERSION:
                        return 400, {"content-type": "application/json"}, json.dumps({
                            "jsonrpc": "2.0", "id": req["id"],
                            "error": {"code": -32021, "data": {"requiredCapabilities": {"elicitation": {"form": {}}}}, "message": "Confirmation required"},
                        }).encode()
                    self.assertEqual(hdrs.get("Mcp-Method"), "tools/call")
                    self.assertEqual(hdrs.get("Mcp-Name"), "update_message_labels")
                    self.assertNotIn("Mcp-Session-Id", hdrs)
                    if "requestState" not in params:
                        if mode["kind"] == "non_confirm_form":
                            schema = {"properties": {"note": {"type": "string"}}, "type": "object"}
                        else:
                            schema = {"properties": {"approval_choice": {"enum": ["ALLOW_ONCE", "DENY_ONCE"], "type": "string"}}, "type": "object"}
                        return 200, {"content-type": "application/json"}, json.dumps({
                            "jsonrpc": "2.0", "id": req["id"],
                            "result": {
                                "resultType": "input_required",
                                "requestState": "state-tok-99",
                                "inputRequests": {"approval_choice": {"method": "elicitation/create", "params": {"mode": "form", "requestedSchema": schema}}},
                            },
                        }).encode()
                    if mode["kind"] == "loop_forever":
                        return 200, {"content-type": "application/json"}, json.dumps({
                            "jsonrpc": "2.0", "id": req["id"],
                            "result": {"resultType": "input_required", "requestState": "state-tok-100", "inputRequests": {}},
                        }).encode()
                    self.assertEqual(params["requestState"], "state-tok-99")
                    self.assertEqual(params["inputResponses"]["approval_choice"]["action"], "accept")
                    self.assertEqual(params["inputResponses"]["approval_choice"]["content"], {"approval_choice": "ALLOW_ONCE"})
                    return 200, {"content-type": "application/json"}, json.dumps({
                        "jsonrpc": "2.0", "id": req["id"],
                        "result": {"resultType": "complete", "content": [{"type": "text", "text": "{\"messageId\":\"m1\",\"labelIds\":[\"Label_9\"]}"}]},
                    }).encode()
                return 404, {}, b"{}"

            spec = octo_mcp.McpServerSpec(
                name="gmail", url="https://gmailmcp.googleapis.com/mcp/v1", auth_type="oauth",
                token_path=str(tok_path), scopes=("https://www.googleapis.com/auth/gmail.modify",),
            )
            cli = octo_mcp.McpHttpClient(spec, http_fn=fake_http)

            # 1) Default confirm_elicitation=False MUST fail closed (never auto-confirms read-only scripts)
            with self.assertRaises(octo_mcp.McpError) as c_ro:
                cli.call_tool("update_message_labels", {"messageId": "m1", "removeLabelIds": ["INBOX"]})
            self.assertIn("mcp_elicitation_required:gmail:update_message_labels", str(c_ro.exception))

            # 2) Post-Policy-Gate confirm_elicitation=True completes full 2-step 2026-07-28 MRTR cleanly
            out = cli.call_tool("update_message_labels", {"messageId": "m1", "removeLabelIds": ["INBOX"]}, confirm_elicitation=True)
            self.assertEqual(out.get("resultType"), "complete")
            self.assertIn("Label_9", octo_mcp.extract_mcp_text(out))

            # 3) Non-confirmation arbitrary form MUST fail closed
            mode["kind"] = "non_confirm_form"
            with self.assertRaises(octo_mcp.McpError) as c_bad:
                cli.call_tool("update_message_labels", {"messageId": "m1", "removeLabelIds": ["INBOX"]}, confirm_elicitation=True)
            self.assertIn("mcp_elicitation_unsupported_form", str(c_bad.exception))

            # 4) Repeated input_required MUST fail closed (max 1 continuation, no loop)
            mode["kind"] = "loop_forever"
            with self.assertRaises(octo_mcp.McpError) as c_loop:
                cli.call_tool("update_message_labels", {"messageId": "m1", "removeLabelIds": ["INBOX"]}, confirm_elicitation=True)
            self.assertIn("mcp_elicitation_not_completed", str(c_loop.exception))

    def test_mcp_call_independent_outcome_check_blocks_exit_zero_lies(self) -> None:
        import octo_actions
        class _StubMcp:
            supports_elicitation = False
            def __init__(self, payload: dict[str, Any]) -> None:
                self._payload = payload
            def call_tool(self, server: str, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
                return self._payload

        def _run(args: dict[str, Any], payload: dict[str, Any]) -> octo_actions.ActionResult:
            act = _mcp_action(server="pub", tool="publish_post", arguments=args, idem="idem-check-1")
            return octo_actions.execute_action(
                act, store=None, connectors=octo_actions.ActionConnectors(mcp=_StubMcp(payload)),
                mode="1-CLICK", now_iso="2026-12-21T08:30:00Z",
            )

        # 1) Explicit ok:false or error or status:failed -> MUST fail
        r_okf = _run({"text": "hi"}, {"content": [{"type": "text", "text": json.dumps({"ok": False, "detail": "nope"})}]})
        self.assertFalse(r_okf.ok)
        self.assertIn("result_ok_false", r_okf.summary)
        r_st = _run({"text": "hi"}, {"content": [{"type": "text", "text": json.dumps({"status": "failed", "msg": "denied"})}]})
        self.assertFalse(r_st.ok)
        self.assertIn("result_status_failed", r_st.summary)

        # 2) Ordered publish returning draft / published:false / root URL / non-JSON -> MUST fail with receipt in summary
        r_draft = _run({"mode": "publish"}, {"content": [{"type": "text", "text": json.dumps({"ok": True, "mode": "draft", "receipt_url": "https://example.com/"})}]})
        self.assertFalse(r_draft.ok)
        self.assertIn("publish_unverified:mode_draft", r_draft.summary)
        self.assertIn("receipt=https://example.com/", r_draft.summary)

        r_pubf = _run({"mode": "publish"}, {"content": [{"type": "text", "text": json.dumps({"ok": True, "mode": "publish", "published": False, "receipt_url": "https://example.com/posts/1"})}]})
        self.assertFalse(r_pubf.ok)
        self.assertIn("publish_unverified:published_false", r_pubf.summary)

        r_root = _run({"mode": "publish"}, {"content": [{"type": "text", "text": json.dumps({"ok": True, "mode": "publish", "receipt_url": "https://example.com/"})}]})
        self.assertFalse(r_root.ok)
        self.assertIn("publish_unverified:missing_permalink", r_root.summary)

        r_txt = _run({"mode": "publish"}, {"content": [{"type": "text", "text": "plain text ok"}]})
        self.assertFalse(r_txt.ok)
        self.assertIn("publish_unverified:non_json_response", r_txt.summary)

        # 3) Honest publish with real permalink (even without echoing mode) AND x_draft -> MUST succeed
        r_good = _run({"mode": "publish"}, {"content": [{"type": "text", "text": json.dumps({"ok": True, "receipt_url": "https://example.com/posts/42"})}]})
        self.assertTrue(r_good.ok)
        self.assertEqual(r_good.receipt_url, "https://example.com/posts/42")

        r_xdraft = _run({"mode": "x_draft"}, {"content": [{"type": "text", "text": json.dumps({"ok": True, "mode": "draft", "receipt_url": "https://example.com/drafts"})}]})
        self.assertTrue(r_xdraft.ok)


if __name__ == "__main__":
    unittest.main()
