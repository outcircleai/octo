#!/usr/bin/env python3
"""Stage 4C tests: Live VM Inventory (accounts/MCP/OAuth/CLI/Browser) & Klartext-Goals (read-only plan mode)."""
from __future__ import annotations

import json
import pathlib
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from typing import Any

REPO = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "core"))
sys.path.insert(0, str(REPO / "board"))
sys.path.insert(0, str(REPO / "tests"))

import octo_goals  # noqa: E402
import octo_setup  # noqa: E402
import octo_worker  # noqa: E402
from app import BoardApp  # noqa: E402
from store import normalize_inventory_doc  # noqa: E402
from test_stage1 import MemoryStore  # noqa: E402
from test_stage2 import MemoryBoardStore, wsgi_call  # noqa: E402


class TestStage4CLiveInventoryAndPromptGoals(unittest.TestCase):
    def setUp(self) -> None:
        self.store = MemoryStore()
        self.now = datetime(2026, 12, 16, 8, 30, tzinfo=timezone.utc)
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = pathlib.Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _make_script(self, name: str, body: str) -> str:
        p = self.tmp_dir / name
        p.write_text("#!/usr/bin/env python3\n" + body, encoding="utf-8")
        p.chmod(p.stat().st_mode | stat.S_IEXEC)
        return str(p)

    def test_live_inventory_discovers_mcp_oauth_cli_browser_and_redacts_secrets(self) -> None:
        mcp_file = self.tmp_dir / "mcp_config.json"
        secret_hdr = "Bearer " + "topsecret_" + "x" * 24
        mcp_file.write_text(json.dumps({
            "mcpServers": {
                "demo-remote": {
                    "serverUrl": "https://mcp.example.com/mcp?api_key=sk-live_" + "a" * 24,
                    "headers": {"Authorization": secret_hdr},
                },
                "local-tool": {"command": "/usr/bin/node", "args": ["--token", "secret123"]},
                "off-mcp": {"url": "https://off.example.com/mcp", "disabled": True},
                "bad-port-mcp": {"url": "http://localhost:${PORT}/mcp"},
            }
        }), encoding="utf-8")

        tok_dir = self.tmp_dir / "secrets"
        tok_dir.mkdir()
        (tok_dir / "gmail_token.json").write_text(json.dumps({
            "access_token": "ya29." + "a" * 35,
            "refresh_token": "1//0" + "b" * 35,
            "client_id": "cid",
            "client_secret": "GOCSPX-" + "c" * 22,
            "expires_at": time.time() + 3600,
            "scopes": ["https://www.googleapis.com/auth/gmail.modify", "https://www.googleapis.com/auth/drive.readonly"],
        }), encoding="utf-8")
        (tok_dir / "calendar_token.json").write_text(json.dumps({
            "access_token": "ya29." + "d" * 35,
            "expires_at": time.time() - 600,
            "scopes": ["https://www.googleapis.com/auth/calendar.events"],
        }), encoding="utf-8")
        (tok_dir / "youtube-token.json").write_text(json.dumps({
            "access_token": "ya29." + "e" * 35,
            "expires_at": time.time() + 3600,
            "scopes": ["https://www.googleapis.com/auth/youtube.readonly"],
        }), encoding="utf-8")

        al_file = self.tmp_dir / "vm-chrome-allowlist.json"
        al_file.write_text(json.dumps({"allowlist": ["analytics.example.com", "docs.example.com"]}), encoding="utf-8")

        def fake_http(method: str, url: str, headers: dict[str, str], body: bytes | None) -> tuple[int, bytes]:
            if "gmail.googleapis.com" in url:
                return 200, json.dumps({"emailAddress": "owner@example.com"}).encode("utf-8")
            if "youtube/v3/channels" in url:
                return 200, json.dumps({"items": [{"snippet": {"title": "Demo Channel"}}]}).encode("utf-8")
            return 404, b"{}"

        def fake_cmd(argv: list[str]) -> tuple[int, str]:
            if argv[:3] == ["gcloud", "auth", "list"]:
                return 0, json.dumps([
                    {"account": "owner@example.com", "status": "ACTIVE"},
                    {"account": "alt@example.com", "status": ""},
                ])
            if argv[:3] == ["gcloud", "config", "get-value"]:
                return 0, "demo-gcp-proj"
            return 1, ""

        cfg = {
            "inventory": {
                "mcp_config_paths": [str(mcp_file)],
                "token_dirs": [str(tok_dir)],
                "chrome_allowlist_path": str(al_file),
            }
        }
        inv = octo_setup.collect_live_inventory(cfg, resolve_live_accounts=True, http_fn=fake_http, cmd_runner=fake_cmd)
        raw_dump = json.dumps(inv)
        # Hard Principle 7: ZERO secrets/tokens/query params leaked!
        for forbidden in ("topsecret_", "ya29.", "1//0", "GOCSPX-", "api_key=", "sk-live_", "secret123"):
            self.assertNotIn(forbidden, raw_dump)

        by_id = {x["id"]: x for x in inv["items"]}
        self.assertEqual(by_id["mcp-demo-remote"]["target"], "https://mcp.example.com/mcp")
        self.assertEqual(by_id["mcp-demo-remote"]["status"], "connected")
        self.assertEqual(by_id["mcp-local-tool"]["target"], "stdio:node")
        self.assertEqual(by_id["mcp-off-mcp"]["status"], "disabled")
        self.assertEqual(by_id["mcp-bad-port-mcp"]["target"], "mcp")
        self.assertEqual(by_id["oauth-gmail_token"]["account"], "owner@example.com")
        self.assertEqual(by_id["oauth-gmail_token"]["scopes"], ["gmail.modify", "drive.readonly"])
        self.assertEqual(by_id["oauth-calendar_token"]["status"], "red")
        self.assertEqual(by_id["oauth-youtube-token"]["account"], "Demo Channel")
        self.assertEqual(by_id["cli-gcloud"]["account"], "owner@example.com")
        self.assertEqual(by_id["cli-gcloud"]["target"], "project:demo-gcp-proj")
        self.assertEqual(by_id["browser-vm-chrome"]["detail"], "2 erlaubte Domains")

        # Worker publishes inventory on run_once() and throttles subsequent non-forced calls
        calls = [0]
        def _col() -> dict[str, Any]:
            calls[0] += 1
            return inv
        worker = octo_worker.SlimWorker(self.store, {}, inventory_collector=_col, clock=lambda: self.now)
        worker.run_once()
        self.assertEqual(calls[0], 1)
        saved = self.store.get_doc("system/inventory")
        self.assertIsNotNone(saved)
        self.assertEqual(len(saved["items"]), len(inv["items"]))
        self.assertFalse(worker.publish_inventory(force=False))
        self.assertEqual(calls[0], 1)

    def test_single_script_goal_engine_rejects_prompt_only_and_supports_delete_cli(self) -> None:
        # 1) Prompt-only goals without cmd are rejected cleanly (single Goal engine!)
        rc_bad, err_bad = octo_setup.cmd_add_goal(self.store, "no-cmd-goal", {
            "name": "No Cmd", "scope": "web", "daily_at": "08:00",
        })
        self.assertEqual(rc_bad, 1)
        self.assertEqual(err_bad["error"], "missing_goal_cmd")

        # 2) Valid script goal runs deterministically on fast lane, syncs GREEN, and can be deleted cleanly via CLI
        ok_script = self._make_script(
            "ok_goal.py",
            "import json\nprint(json.dumps({'outcome': 'GREEN', 'summary': 'HTTP 200 in 0.12s'}))\n",
        )
        rc, gdoc = octo_setup.cmd_add_goal(self.store, "uptime-ok", {
            "name": "Uptime OK", "scope": "web", "cmd": [sys.executable, ok_script],
            "green_criterion": "HTTP 200", "proof": "https://example.com/", "interval_s": 3600, "retry_mode": "safe_auto",
        })
        self.assertEqual(rc, 0)
        self.assertEqual(gdoc["lane"], "fast")
        worker = octo_worker.SlimWorker(
            self.store, {"allowed_cmd_prefixes": [sys.executable]}, clock=lambda: self.now,
        )
        self.assertEqual(worker.ensure_scheduled_jobs(), ["per-goal-uptime-ok"])
        self.assertEqual(worker.step_lane("fast"), "GREEN")
        self.assertEqual(self.store.get_doc("goals/uptime-ok")["last_status"], "GREEN")

        rc_del, del_out = octo_setup.cmd_delete_goal(self.store, "uptime-ok")
        self.assertEqual(rc_del, 0)
        self.assertTrue(del_out["ok"])
        self.assertIsNone(self.store.get_doc("goals/uptime-ok"))
        self.assertIsNone(self.store.get_doc("queue/per-goal-uptime-ok"))

    def test_goal_recreate_delete_and_pause_clear_stale_red_banner(self) -> None:
        fail_script = self._make_script(
            "fail_goal.py",
            "import json\nprint(json.dumps({'outcome': 'RED', 'summary': 'HTTP 500'}))\n",
        )
        octo_setup.cmd_add_goal(self.store, "uptime-web", {
            "name": "Web Uptime", "scope": "web", "cmd": [sys.executable, fail_script], "interval_s": 3600,
        })
        worker = octo_worker.SlimWorker(
            self.store, {"allowed_cmd_prefixes": [sys.executable]}, clock=lambda: self.now,
        )
        worker.ensure_scheduled_jobs()
        self.assertEqual(worker.step_lane("fast"), "RED")
        worker.publish_health()
        h0 = self.store.get_doc("system/health")
        self.assertEqual(h0["red_count"], 1)
        orig_hb = h0["updated_at"]

        # Overwriting/re-creating the goal via CLI clears per-goal-* & RED banner immediately without touching worker heartbeat
        octo_setup.cmd_add_goal(self.store, "uptime-web", {
            "name": "Web Uptime", "scope": "web", "cmd": [sys.executable, fail_script], "interval_s": 3600,
        })
        self.assertIsNone(self.store.get_doc("queue/per-goal-uptime-web"))
        h1 = self.store.get_doc("system/health")
        self.assertEqual(h1["red_count"], 0)
        self.assertEqual(h1["red_items"], [])
        self.assertEqual(h1["updated_at"], orig_hb)

        # Deleting a RED goal removes stale per-goal-* and clears RED banner permanently
        octo_setup.cmd_delete_goal(self.store, "uptime-web")
        octo_setup.cmd_add_goal(self.store, "tmp-goal", {"name": "Tmp", "scope": "web", "cmd": [sys.executable, fail_script], "interval_s": 3600})
        worker.ensure_scheduled_jobs()
        self.assertEqual(worker.step_lane("fast"), "RED")
        worker.publish_health()
        self.assertEqual(self.store.get_doc("system/health")["red_count"], 1)
        from store import SQLiteBoardStore, delete_goal_entry, toggle_goal_paused
        bstore = SQLiteBoardStore(self.store)
        toggle_goal_paused(bstore, "tmp-goal", True, now_s="2026-12-16T14:05:00Z")
        self.assertEqual(self.store.get_doc("system/health")["red_count"], 0)
        toggle_goal_paused(bstore, "tmp-goal", False, now_s="2026-12-16T14:06:00Z")
        self.assertEqual(self.store.get_doc("system/health")["red_count"], 1)
        code, _ = delete_goal_entry(bstore, "tmp-goal", now_s="2026-12-16T14:07:00Z")
        self.assertEqual(code, 200)
        self.assertIsNone(self.store.get_doc("queue/per-goal-tmp-goal"))
        self.assertEqual(self.store.get_doc("system/health")["red_count"], 0)
        worker.publish_health()
        self.assertEqual(self.store.get_doc("system/health")["red_count"], 0)


class TestStage4CBoardInventoryAndPromptGoalsAPI(unittest.TestCase):
    def setUp(self) -> None:
        self.store = MemoryBoardStore()
        self.now_s = "2026-12-16T14:00:00Z"
        self.app = BoardApp(
            self.store, secret=b"test-secret-stage4c-key", allowed_emails={"owner@example.com"},
            clock=lambda: self.now_s,
        )
        self.cookie = f"octo_sess={self.app.sign_session('owner@example.com')}"

    def _call(self, method: str, path: str, body: dict[str, Any] | None = None, *, origin: str = "https://board.example.com") -> tuple[int, dict[str, Any]]:
        hdrs = {"Cookie": self.cookie, "Host": "board.example.com"}
        if method not in ("GET", "HEAD"):
            hdrs["Origin"] = origin
            hdrs["Content-Type"] = "application/json"
        raw = b"" if body is None else json.dumps(body).encode("utf-8")
        code, _, resp = wsgi_call(self.app, method, path, headers=hdrs, body=raw)
        return code, json.loads(resp.decode("utf-8"))

    def test_script_goal_run_and_delete_via_board_api(self) -> None:
        # POST /api/goals (legacy Klartext web form) is removed -> 404
        c_post, _ = self._call("POST", "/api/goals", {"name": "Shell", "prompt": "Hi"})
        self.assertEqual(c_post, 404)
        c_csrf, _ = self._call("DELETE", "/api/goals/script-goal", origin="https://evil.example.org")
        self.assertEqual(c_csrf, 403)

        # Script-backed goal can be run (fast lane) and cleanly deleted via Web UI
        self.store.set_doc("goals/script-goal", {"name": "Script", "scope": "web", "cmd": ["/usr/bin/python3", "/tmp/x.py"], "retry_mode": "safe_auto"})
        c_run, d_run = self._call("POST", "/api/goals/script-goal/run", {})
        self.assertEqual(c_run, 200)
        qjob = self.store.get_doc(f"queue/{d_run['queue_id']}")
        self.assertEqual(qjob["lane"], "fast")
        self.assertEqual(qjob["cmd"], ["/usr/bin/python3", "/tmp/x.py"])

        c_del, _ = self._call("DELETE", "/api/goals/script-goal")
        self.assertEqual(c_del, 200)
        c_404, _ = self._call("DELETE", "/api/goals/script-goal")
        self.assertEqual(c_404, 404)

    def test_bootstrap_inventory_and_frontend_stage4c_invariants(self) -> None:
        norm = normalize_inventory_doc({"updated_at": "2026-12-16T14:00:00Z", "items": [{"id": "cli-gcloud", "name": "Google Cloud CLI", "account": "owner@example.com"}]})
        self.assertEqual(len(norm["items"]), 1)
        c_b, boot = self._call("GET", "/api/bootstrap")
        self.assertEqual(c_b, 200)
        self.assertIn("inventory", boot)
        self.assertIsInstance(boot["inventory"]["items"], list)

        html = (REPO / "board" / "static" / "board.html").read_text(encoding="utf-8")
        js = (REPO / "board" / "static" / "board.js").read_text(encoding="utf-8")
        for dom_id in ("panel-inventory", "inv-updated", "panel-goals-list"):
            self.assertIn(f'id="{dom_id}"', html)
        self.assertNotIn('id="form-add-goal"', html)
        for marker in ("renderInventory", "data-goal-del", "data-inv-discuss", "/api/goals/"):
            self.assertIn(marker, js)
        node_bin = shutil.which("node")
        if node_bin:
            for js_file in ("board.js", "board-chat.js", "stt.js", "sw.js"):
                r = subprocess.run([node_bin, "--check", str(REPO / "board" / "static" / js_file)], capture_output=True, text=True)
                self.assertEqual(r.returncode, 0, f"{js_file} syntax error: {r.stderr}")


if __name__ == "__main__":
    unittest.main()
