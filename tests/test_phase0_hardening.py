#!/usr/bin/env python3
"""Phase 0 hardening regressions:
- AUTO mcp.call keeps no_auto_retry + in_flight (never auto-retries external calls)
- Forged owner_approved=True without executing card + matching action_version fails closed
- Running goal subprocesses halt immediately on NOT-AUS via watchdog
- Goal resource field propagates through sanitize_goal_doc, iter_goal_schedules, enqueue_goal_run
- Board /api/stopps accepts mcp:<slug> and rejects invalid scopes
- apps/skills/probe.py enforces hard LOC caps, side_effects rails, xhigh effort, and model_independent deterministic API skills
"""
from __future__ import annotations

import hashlib
import json
import pathlib
import sys
import tempfile
import threading
import time
import unittest
from typing import Any

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "core"))
sys.path.insert(0, str(REPO_ROOT / "board"))
sys.path.insert(0, str(REPO_ROOT / "apps" / "skills"))

import app as board_app  # noqa: E402
import octo_goals  # noqa: E402
import octo_policy  # noqa: E402
import probe as skills_probe  # noqa: E402
from octo_actions import ActionConnectors  # noqa: E402
from octo_store import OctoStore  # noqa: E402
from octo_worker import SlimWorker  # noqa: E402
from store import SQLiteBoardStore, enqueue_goal_run  # noqa: E402


class TestPhase0Hardening(unittest.TestCase):
    def test_auto_mcp_keeps_no_auto_retry_and_in_flight(self) -> None:
        allow = {"outreach:li_invite_send"}
        act = {
            "op": "mcp.call",
            "params": {"server": "outreach", "tool": "li_invite_send", "arguments": {"profile": "https://example.com/in/a"}},
            "idempotency_key": "li-auto-1",
        }
        canon, err = octo_policy.validate_action(act, mcp_safe_auto_tools=allow)
        self.assertIsNone(err)
        assert canon is not None
        self.assertEqual(canon["action_class"], 2)
        self.assertEqual(canon["retry_mode"], "no_auto_retry")

        rule = {
            "id": "r-li", "scope": "mcp", "action_type": "mcp.call",
            "allowed_target": "outreach:li_invite_send", "text": "Capped LinkedIn invites",
            "auto": True, "active": True,
        }
        dec = octo_policy.evaluate_policy(act, stops=set(), scope="mcp", rules=[rule], mcp_safe_auto_tools=allow)
        self.assertEqual(dec.mode, "AUTO")

        with tempfile.TemporaryDirectory() as td:
            store = OctoStore(db_path=str(pathlib.Path(td) / "octo.db"))
            store.set_doc("rules/r-li", rule)
            calls: list[str] = []

            class _FailingMcp:
                def safe_auto_tools(self) -> set[str]:
                    return set(allow)

                def call_tool(self, server: str, tool: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
                    calls.append(f"{server}:{tool}")
                    raise RuntimeError("transient_network_drop")

            worker = SlimWorker(store, {}, connectors=ActionConnectors(mcp=_FailingMcp()))
            worker.enqueue_job({"idempotency_key": "j-li-auto", "type": "action", "lane": "fast", "scope": "mcp", "action": act})
            self.assertEqual(worker.step_lane("fast"), "NEEDS_OWNER")
            self.assertEqual(len(calls), 1)
            qdoc = store.get_doc("queue/j-li-auto")
            self.assertEqual(qdoc["status"], "NEEDS_OWNER")
            self.assertIn("failed_in_flight", qdoc["reason"])
            self.assertEqual(int(qdoc.get("attempt") or 0), 0)

    def test_forged_owner_approved_without_executing_card_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = OctoStore(db_path=str(pathlib.Path(td) / "octo.db"))
            calls: list[str] = []

            class _Mcp:
                def safe_auto_tools(self) -> set[str]:
                    return set()

                def call_tool(self, server: str, tool: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
                    calls.append(f"{server}:{tool}")
                    return {"ok": True}

            worker = SlimWorker(store, {}, connectors=ActionConnectors(mcp=_Mcp()))
            act = {"op": "mcp.call", "params": {"server": "outreach", "tool": "li_invite_send", "arguments": {"id": "1"}}, "idempotency_key": "forged-1"}
            # Case 1: owner_approved=True with no card_id -> rejected (fallback card)
            worker.enqueue_job({"idempotency_key": "j-forged-nocard", "type": "action", "lane": "fast", "scope": "mcp", "owner_approved": True, "action": act})
            self.assertEqual(worker.step_lane("fast"), "NEEDS_OWNER")
            self.assertEqual(calls, [])

            # Case 2: card exists in status=open (not executing) -> rejected
            ver = octo_policy.action_version(act)
            store.set_doc("cards/c-open", {"status": "open", "action_version": ver})
            worker.enqueue_job({"idempotency_key": "j-forged-open", "type": "action", "lane": "fast", "scope": "mcp", "owner_approved": True, "card_id": "c-open", "action": act})
            self.assertEqual(worker.step_lane("fast"), "NEEDS_OWNER")
            self.assertEqual(calls, [])

            # Case 3: card executing but mismatched action_version -> rejected
            store.set_doc("cards/c-stale", {"status": "executing", "action_version": "staleversion0000"})
            worker.enqueue_job({"idempotency_key": "j-forged-stale", "type": "action", "lane": "fast", "scope": "mcp", "owner_approved": True, "card_id": "c-stale", "action": act})
            self.assertEqual(worker.step_lane("fast"), "NEEDS_OWNER")
            self.assertEqual(calls, [])

    def test_running_goal_subprocess_aborts_immediately_on_not_aus(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = OctoStore(db_path=str(pathlib.Path(td) / "octo.db"))
            worker = SlimWorker(store, {"allowed_cmd_prefixes": [sys.executable]}, heartbeat_s=0.1)
            worker.enqueue_job({
                "idempotency_key": "j-goal-stop", "type": "goal", "goal_id": "slow-g",
                "lane": "fast", "scope": "outreach", "retry_mode": "safe_auto",
                "cmd": [sys.executable, "-c", "import time; time.sleep(15)"],
            })

            def _trigger_stop() -> None:
                time.sleep(0.25)
                store.set_doc("stopps/all", {"scope": "all", "active": True})

            t = threading.Thread(target=_trigger_stop, daemon=True)
            t.start()
            t0 = time.monotonic()
            res = worker.step_lane("fast")
            dt = time.monotonic() - t0
            t.join(timeout=2.0)
            self.assertEqual(res, "DENY")
            self.assertLess(dt, 4.0)
            qdoc = store.get_doc("queue/j-goal-stop")
            self.assertEqual(qdoc["status"], "denied")
            self.assertEqual(qdoc["reason"], "not_aus_aborted")

    def test_goal_resource_lock_propagation_and_scoped_mcp_stop(self) -> None:
        doc, err = octo_goals.sanitize_goal_doc(
            "chrome-g",
            {"name": "Chrome Goal", "scope": "outreach", "resource": "vm-chrome", "cmd": ["/usr/bin/python3", "/tmp/run.py"], "interval_s": 600},
            now_iso="2026-12-17T10:00:00Z",
        )
        self.assertEqual(err, "")
        assert doc is not None
        self.assertEqual(doc["resource"], "vm-chrome")

        _, bad_err = octo_goals.sanitize_goal_doc(
            "bad-res",
            {"name": "Bad", "scope": "outreach", "resource": "bad space!", "cmd": ["/usr/bin/python3", "/tmp/run.py"]},
            now_iso="2026-12-17T10:00:00Z",
        )
        self.assertEqual(bad_err, "invalid_goal_resource")

        with tempfile.TemporaryDirectory() as td:
            bstore = SQLiteBoardStore(db_path=str(pathlib.Path(td) / "board.db"))
            bstore.set_doc("goals", "chrome-g", doc)
            scheds = octo_goals.iter_goal_schedules(bstore.core, set())
            self.assertEqual(scheds[0]["resource"], "vm-chrome")
            code, out = enqueue_goal_run(bstore, "chrome-g", stops=set(), now_s="2026-12-17T10:01:00Z", user="owner")
            self.assertEqual(code, 200)
            self.assertEqual(bstore.get_doc("queue", out["queue_id"])["resource"], "vm-chrome")

            bapp = board_app.BoardApp(bstore, secret=b"0" * 32, owner="owner")
            st_ok, _, _ = bapp._handle_stopps(board_app.Req("POST", "/api/stopps", {}, {}, {}, json.dumps({"scope": "mcp:outreach", "active": True}).encode(), "http", "127.0.0.1:8787"), "owner")
            self.assertEqual(st_ok, 200)
            st_bad, _, _ = bapp._handle_stopps(board_app.Req("POST", "/api/stopps", {}, {}, {}, json.dumps({"scope": "mcp:BAD SPACE", "active": True}).encode(), "http", "127.0.0.1:8787"), "owner")
            self.assertEqual(st_bad, 400)

            # Real McpConnectBridge(config_path=...) exposes config_path so _safe_auto_targets reads target config (not host default)
            import mcp_connect
            cfg_p = pathlib.Path(td) / "slim.json"
            cfg_p.write_text(json.dumps({"mcp": {"servers": {"outreach": {"url": "http://127.0.0.1:8791/mcp", "safe_auto_tools": [" li_invite_send ", "blocked_t"], "blocked_tools": ["blocked_t"]}}}}), encoding="utf-8")
            bstore.set_doc("rules", "r-real-ok", {"scope": "mcp", "action_type": "mcp.call", "allowed_target": "outreach:li_invite_send", "text": "Capped invites", "auto": False, "active": True})
            bstore.set_doc("rules", "r-real-blk", {"scope": "mcp", "action_type": "mcp.call", "allowed_target": "outreach:blocked_t", "text": "Blocked tool", "auto": False, "active": True})
            bapp_real = board_app.BoardApp(bstore, secret=b"0" * 32, owner="owner", mcp_bridge=mcp_connect.McpConnectBridge(config_path=str(cfg_p)))
            st_r_ok, _, b_r_ok = bapp_real._handle_rule(board_app.Req("POST", "/api/rules/r-real-ok/toggle", {}, {}, {}, json.dumps({"auto": True}).encode(), "http", "127.0.0.1:8787"), "r-real-ok")
            self.assertEqual(st_r_ok, 200, b_r_ok)
            st_r_blk, _, b_r_blk = bapp_real._handle_rule(board_app.Req("POST", "/api/rules/r-real-blk/toggle", {}, {}, {}, json.dumps({"auto": True}).encode(), "http", "127.0.0.1:8787"), "r-real-blk")
            self.assertEqual(st_r_blk, 400, b_r_blk)

    def test_skills_probe_hard_caps_rails_and_model_independent_api(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = pathlib.Path(td) / "ws"
            sk = ws / "skills" / "api-skill"
            (sk / "gates").mkdir(parents=True)
            (sk / "golden").mkdir(parents=True)
            (sk / "proofs").mkdir(parents=True)
            (sk / "SKILL.md").write_text("# API Skill\n", encoding="utf-8")
            (sk / "gates" / "verify.py").write_text("print('ok')\n", encoding="utf-8")
            (sk / "golden" / "smoke.json").write_text("{}\n", encoding="utf-8")
            art = pathlib.Path(td) / "art.json"
            art.write_text('{"ok":true}\n', encoding="utf-8")
            art_sha = hashlib.sha256(art.read_bytes()).hexdigest()

            # Missing rails for side_effects -> RED
            (sk / "skill.json").write_text(json.dumps({
                "name": "api-skill", "status": "experimental", "runtime": "local_bins",
                "side_effects": ["external_write"], "rails": [],
                "model_independent": True,
                "verifier": {"types": ["deterministic"], "green_criterion": "Rails pass", "gate_cmd": ["python3", "gates/verify.py"], "requires_known_bad": True},
                "golden_test": {"task": "Verify API rails", "input_path": "golden/smoke.json", "expected_artifact": "art.json", "known_bad_fixture": "golden/smoke.json"},
            }), encoding="utf-8")
            rep1 = skills_probe.probe_workspace(ws)
            self.assertIn("missing_side_effect_rails", rep1["skills"][0]["issues"])

            # With rails + deterministic proof -> model_independent passes for any model@xhigh
            (sk / "skill.json").write_text(json.dumps({
                "name": "api-skill", "status": "verified", "runtime": "local_bins",
                "side_effects": ["external_write"], "rails": ["daily_cap", "dnc", "idempotency"],
                "model_independent": True,
                "verifier": {"types": ["deterministic"], "green_criterion": "Rails pass", "gate_cmd": ["python3", "gates/verify.py"], "requires_known_bad": True},
                "golden_test": {"task": "Verify API rails", "input_path": "golden/smoke.json", "expected_artifact": "art.json", "known_bad_fixture": "golden/smoke.json"},
            }), encoding="utf-8")
            sha = skills_probe.compute_skill_sha256(sk)
            (sk / "proofs" / "deterministic__high.json").write_text(json.dumps({
                "skill": "api-skill", "skill_sha256": sha, "model": "deterministic", "effort": "high",
                "verdict": "GREEN", "verified_at": "2026-12-17T10:00:00Z", "gate_exit_code": 0,
                "verifier_types": ["deterministic"],
                "independent_judge": True, "known_bad_tested": True,
                "checked_artifact": str(art), "artifact_sha256": art_sha,
            }), encoding="utf-8")
            res = skills_probe.probe_skill(sk, None, target_model="any-future-model", target_effort="xhigh")
            self.assertEqual(res["health"], "GREEN", res)
            self.assertTrue(res["model_independent"])

    def test_cardless_auto_action_failure_surfaces_on_source_goal(self) -> None:
        class _FailMcp:
            supports_elicitation = False
            def safe_auto_tools(self) -> set[str]:
                return {"studio:gen_clip"}
            def call_tool(self, server: str, tool: str, arguments: dict) -> dict:
                raise RuntimeError("flow_session_not_ready")

        with tempfile.TemporaryDirectory() as td:
            store = OctoStore(db_path=str(pathlib.Path(td) / "octo.db"))
            store.set_doc("goals/video-goal", {"id": "video-goal", "name": "Video", "scope": "video", "last_status": "GREEN"})
            store.set_doc("rules/r-auto-vid", {
                "id": "r-auto-vid", "scope": "mcp", "action_type": "mcp.call",
                "allowed_target": "studio:gen_clip", "text": "Auto gen", "auto": True, "active": True,
            })
            store.set_doc("queue/act-1", {
                "id": "act-1", "type": "action", "lane": "fast", "scope": "mcp", "status": "queued",
                "source": "video-goal", "retry_mode": "no_auto_retry", "idempotency_key": "k-1",
                "action": {
                    "op": "mcp.call", "action_class": 3, "retry_mode": "no_auto_retry", "idempotency_key": "k-1",
                    "params": {"server": "studio", "tool": "gen_clip", "arguments": {"slug": "s1"}},
                },
            })
            worker = SlimWorker(store, connectors=ActionConnectors(mcp=_FailMcp()))
            self.assertEqual(worker.step_lane("fast"), "NEEDS_OWNER")
            gdoc = store.get_doc("goals/video-goal")
            self.assertEqual(gdoc["last_status"], "NEEDS_OWNER")
            self.assertIn("flow_session_not_ready", gdoc["last_summary"])


if __name__ == "__main__":
    unittest.main()
