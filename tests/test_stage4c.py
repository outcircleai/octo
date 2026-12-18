#!/usr/bin/env python3
"""Stage 4C tests: Live VM Inventory (accounts/MCP/OAuth/CLI/Browser) & Klartext-Goals (read-only plan mode)."""
from __future__ import annotations

import json
import os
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

        al_file = self.tmp_dir / "vm-chrome-allowlist.json"
        al_file.write_text(json.dumps({"allowlist": ["analytics.example.com", "docs.example.com"]}), encoding="utf-8")

        repo_dir = self.tmp_dir / "demo-app"
        (repo_dir / ".git").mkdir(parents=True)
        self.store.set_doc("goals/deploy-demo", {
            "id": "deploy-demo", "name": "Deploy Demo", "scope": "ops",
            "repo_dir": str(repo_dir), "cmd": [sys.executable, "-c", "pass"],
        })

        def fake_cmd(argv: list[str]) -> tuple[int, str]:
            if argv[:3] == ["gcloud", "auth", "list"]:
                return 0, json.dumps([
                    {"account": "owner@example.com", "status": "ACTIVE"},
                    {"account": "alt@example.com", "status": ""},
                ])
            if argv[:3] == ["gcloud", "config", "get-value"]:
                return 0, "demo-gcp-proj"
            if argv[:3] == ["gh", "auth", "status"]:
                return 0, "github.com\n  ✓ Logged in to github.com account octo-dev (keyring)\n  - Active account: true\n"
            if argv[:2] == ["agy", "--version"]:
                return 0, "1.5.32"
            if argv[:2] == ["colab", "version"]:
                return 0, "Version: 0.8.0"
            if argv[:2] == ["colab", "usage"]:
                return 0, "Current balance: 120.5 compute units"
            if argv[:3] == ["git", "-C", str(repo_dir.resolve())]:
                if argv[3:5] == ["rev-parse", "--abbrev-ref"]:
                    return 0, "main"
                if argv[3:5] == ["remote", "get-url"]:
                    return 0, "https://user:ghp_" + "z" * 28 + "@github.com/octo-dev/demo-app.git"
                if argv[3:5] == ["config", "user.email"]:
                    return 0, "dev@example.com"
                if argv[3:5] == ["status", "--porcelain"]:
                    return 0, " M app.py\n"
            return 1, ""

        tok_dir = self.tmp_dir / "secrets"
        tok_dir.mkdir()
        mcp_tok = tok_dir / "mcp_gmail.json"
        mcp_tok.write_text(json.dumps({
            "access_token": "ya29." + "a" * 35,
            "refresh_token": "1//0" + "b" * 35,
            "expires_at": time.time() + 3600,
            "account": "owner@example.com",
        }), encoding="utf-8")
        cfg = {
            "secret_dir": str(tok_dir),
            "mcp": {
                "servers": {
                    "gmail": {
                        "url": "https://gmailmcp.googleapis.com/mcp/v1",
                        "auth_type": "oauth",
                        "token_path": str(mcp_tok),
                        "safe_auto_tools": ["search_threads"],
                    },
                    "calendar": {
                        "url": "https://calendarmcp.googleapis.com/mcp/v1",
                        "auth_type": "oauth",
                        "token_path": str(tok_dir / "mcp_calendar_missing.json"),
                    },
                },
            },
            "inventory": {
                "mcp_config_paths": [str(mcp_file)],
                "chrome_allowlist_path": str(al_file),
                "include_self_repo": False,
                "agy_token_path": str(self.tmp_dir / "no-agy-token"),
                "colab_sessions_path": str(self.tmp_dir / "no-colab-sessions.json"),
                "cli_accounts": {"agy": "ultra@example.com", "colab": "ultra@example.com"},
                "browser_accounts": {"analytics.example.com": "owner@example.com"},
            },
        }
        inv = octo_setup.collect_live_inventory(cfg, store=self.store, cmd_runner=fake_cmd)
        raw_dump = json.dumps(inv)
        # Hard Principle 7: ZERO secrets/tokens/query params leaked!
        for forbidden in ("topsecret_", "ya29.", "1//0", "GOCSPX-", "api_key=", "sk-live_", "secret123", "ghp_"):
            self.assertNotIn(forbidden, raw_dump)

        by_id = {x["id"]: x for x in inv["items"]}
        self.assertEqual(by_id["mcp-gmail"]["status"], "connected")
        self.assertEqual(by_id["mcp-gmail"]["account"], "owner@example.com")
        self.assertEqual(by_id["mcp-calendar"]["status"], "red")
        self.assertEqual(by_id["mcp-demo-remote"]["target"], "https://mcp.example.com/mcp")
        self.assertEqual(by_id["mcp-demo-remote"]["status"], "connected")
        self.assertEqual(by_id["mcp-local-tool"]["target"], "stdio:node")
        self.assertEqual(by_id["mcp-off-mcp"]["status"], "disabled")
        self.assertEqual(by_id["mcp-bad-port-mcp"]["target"], "mcp")
        # Separate CLI cards
        self.assertEqual(by_id["cli-gcloud"]["account"], "owner@example.com")
        self.assertEqual(by_id["cli-gcloud"]["target"], "project:demo-gcp-proj")
        self.assertEqual(by_id["cli-gh"]["account"], "octo-dev")
        self.assertEqual(by_id["cli-gh"]["target"], "https://github.com")
        self.assertEqual(by_id["cli-agy"]["account"], "ultra@example.com")
        self.assertEqual(by_id["cli-colab"]["account"], "ultra@example.com")
        # Separate Repo card (credentials stripped from remote, linked goal shown)
        self.assertEqual(by_id["repo-demo-app"]["kind"], "repo")
        self.assertEqual(by_id["repo-demo-app"]["account"], "dev@example.com")
        self.assertEqual(by_id["repo-demo-app"]["target"], "https://github.com/octo-dev/demo-app")
        self.assertIn("Branch: main", by_id["repo-demo-app"]["scopes"])
        self.assertIn("1 geändert", by_id["repo-demo-app"]["scopes"])
        self.assertIn("Goals: deploy-demo", by_id["repo-demo-app"]["scopes"])
        # Separate per-domain Browser cards
        self.assertEqual(by_id["browser-analytics.example.com"]["kind"], "browser")
        self.assertEqual(by_id["browser-analytics.example.com"]["account"], "owner@example.com")
        self.assertEqual(by_id["browser-docs.example.com"]["target"], "https://docs.example.com")
        # Deterministic Suggestions: missing Drive MCP & VM Chrome MCP suggested; connected Gmail/Calendar/Colab/gcloud/gh NOT suggested
        self.assertIn("suggest-mcp-drive", by_id)
        self.assertIn("suggest-mcp-browser", by_id)
        self.assertEqual(by_id["suggest-mcp-browser"]["target"], "chrome-devtools-mcp")
        for already_connected in ("suggest-mcp-gmail", "suggest-mcp-calendar", "suggest-cli-colab", "suggest-cli-gcloud", "suggest-cli-gh"):
            self.assertNotIn(already_connected, by_id)

        # Standard chrome-devtools-mcp suggested even WITHOUT legacy allowlist when agy is ready,
        # and detected cleanly (with Auto-Connect + optional account, suppressing suggestion) once configured
        no_al_inv = octo_setup.collect_live_inventory(
            {"inventory": {"mcp_config_paths": [str(self.tmp_dir / "none.json")], "chrome_allowlist_path": str(self.tmp_dir / "no_al.json"), "include_self_repo": False}},
            store=self.store, cmd_runner=fake_cmd,
        )
        self.assertIn("suggest-mcp-browser", {x["id"]: x for x in no_al_inv["items"]})
        cdp_file = self.tmp_dir / "cdp_mcp.json"
        cdp_file.write_text(json.dumps({
            "mcpServers": {
                "devtools": {
                    "command": "node",
                    "args": ["/opt/app/chrome-devtools-mcp.js", "--autoConnect", "--channel=stable"],
                },
            },
        }), encoding="utf-8")
        cdp_inv = octo_setup.collect_live_inventory(
            {"inventory": {
                "mcp_config_paths": [str(cdp_file)],
                "chrome_allowlist_path": str(self.tmp_dir / "no_al.json"),
                "include_self_repo": False,
                "mcp_accounts": {"devtools": "ultra@example.com"},
            }},
            store=self.store, cmd_runner=fake_cmd,
        )
        cdp_by_id = {x["id"]: x for x in cdp_inv["items"]}
        self.assertEqual(cdp_by_id["mcp-devtools"]["target"], "chrome-devtools-mcp")
        self.assertEqual(cdp_by_id["mcp-devtools"]["account"], "ultra@example.com")
        self.assertIn("Chrome DevTools MCP", cdp_by_id["mcp-devtools"]["scopes"])
        self.assertIn("Auto-Connect", cdp_by_id["mcp-devtools"]["scopes"])
        self.assertNotIn("suggest-mcp-browser", cdp_by_id)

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

    def test_check_goal_preflight_reports_exact_abc_approvals_and_never_leaks_secrets(self) -> None:
        tok_dir = self.tmp_dir / "secrets"
        tok_dir.mkdir()
        secret_env_val = "sk-live_" + "z" * 24
        gmail_tok = tok_dir / "mcp_gmail.json"
        gmail_tok.write_text(json.dumps({
            "access_token": "ya29." + "q" * 35,
            "refresh_token": "1//0" + "r" * 35,
            "expires_at": time.time() + 3600,
        }), encoding="utf-8")
        al_file = self.tmp_dir / "vm-chrome-allowlist.json"
        al_file.write_text(json.dumps({"allowlist": ["*.example.com"]}), encoding="utf-8")
        cfg = {
            "worker": {"allowed_cmd_prefixes": [sys.executable], "self_heal": {"enabled": False}},
            "mcp": {
                "servers": {
                    "gmail": {
                        "url": "https://gmailmcp.googleapis.com/mcp/v1",
                        "auth_type": "oauth",
                        "token_path": str(gmail_tok),
                    },
                },
            },
            "inventory": {"chrome_allowlist_path": str(al_file), "mcp_config_paths": []},
        }
        import os
        os.environ["OCTO_TEST_SECRET_VAR"] = secret_env_val
        try:
            # 1) New complex goal: Gmail MCP active, Drive MCP + Self-Heal + Env + Browser + External + Script missing -> A, B, C...
            rc, res = octo_setup.cmd_check_goal(
                cfg, self.store, scope="mail", cmd=[sys.executable, str(self.tmp_dir / "new_goal.py")],
                retry_mode="safe_auto", heal_enabled=True,
                needs=["mcp:gmail", "mcp:drive", "env:OCTO_TEST_SECRET_VAR", "env:OCTO_MISSING_API_KEY", "browser:app.example.com", "browser:other.org", "external:mcp.call", "stripe"],
            )
            self.assertEqual(rc, 0)
            self.assertFalse(res["ready"])
            raw = json.dumps(res, ensure_ascii=False)
            for secret in (secret_env_val, "ya29.", "1//0"):
                self.assertNotIn(secret, raw)
            # Labels A, B, C... contiguous
            labels = [r["label"] for r in res["required_approvals"]]
            self.assertEqual(labels, [chr(65 + i) for i in range(len(labels))])
            items_txt = "\n".join(r["item"] for r in res["required_approvals"])
            self.assertIn("new_goal.py", items_txt)
            self.assertIn("worker.self_heal.enabled", items_txt)
            self.assertIn("mcp:drive", items_txt)
            self.assertIn("OCTO_MISSING_API_KEY", items_txt)
            self.assertIn("other.org", items_txt)
            self.assertIn("1-Klick-Karte", items_txt)
            self.assertIn("stripe", items_txt)
            avail_txt = "\n".join(res["available"])
            self.assertIn("MCP-Server 'gmail' bereit", avail_txt)
            self.assertIn("OCTO_TEST_SECRET_VAR", avail_txt)
            self.assertIn("app.example.com", avail_txt)

            # 2) Existing healthy script goal -> ready=True, 0 required_approvals
            ok_script = self._make_script("ready_goal.py", "import json; print(json.dumps({'outcome': 'GREEN', 'summary': 'ok'}))\n")
            octo_setup.cmd_add_goal(self.store, "ready-g", {
                "name": "Ready", "scope": "web", "cmd": [sys.executable, ok_script], "retry_mode": "safe_auto", "interval_s": 300,
            })
            rc2, res2 = octo_setup.cmd_check_goal(cfg, self.store, goal_id="ready-g")
            self.assertEqual(rc2, 0)
            self.assertTrue(res2["ready"])
            self.assertEqual(res2["required_approvals"], [])

            # 3) Active NOT-AUS + paused goal + tilde path are flagged honestly
            self.store.set_doc("stopps/all", {"scope": "all", "active": True})
            self.store.update_doc("goals/ready-g", {"paused": True})
            rc3, res3 = octo_setup.cmd_check_goal(cfg, self.store, goal_id="ready-g")
            self.assertEqual(rc3, 0)
            self.assertFalse(res3["ready"])
            t3 = "\n".join(r["item"] for r in res3["required_approvals"])
            self.assertIn("pausiert", t3)
            self.assertIn("NOT-AUS", t3)

            rc4, res4 = octo_setup.cmd_check_goal(cfg, self.store, scope="web", cmd=[sys.executable, "~/.local/share/octo/goals/x.py"])
            self.assertEqual(rc4, 0)
            self.assertTrue(any("ohne '~'" in r["item"] for r in res4["required_approvals"]))

            # 4) Fail-closed on unknown/malformed prefix:value needs + need-implied NOT-AUS + set-password empty secret
            self.store.set_doc("stopps/all", {"scope": "all", "active": False})
            self.store.set_doc("stopps/mail", {"scope": "mail", "active": True})
            rc5, res5 = octo_setup.cmd_check_goal(
                cfg, self.store, scope="all", cmd=[sys.executable, ok_script],
                retry_mode="safe_auto", needs=["gmail", "mcp:demo-tool", "env:BAD-VAR"],
            )
            self.assertEqual(rc5, 0)
            self.assertFalse(res5["ready"])
            t5 = "\n".join(r["item"] for r in res5["required_approvals"])
            self.assertIn("mcp:demo-tool", t5)
            self.assertIn("env:BAD-VAR", t5)
            self.assertIn("Pause/NOT-AUS aktiv (mail)", t5)

            cfg_empty_sec = self.tmp_dir / "cfg_empty.json"
            cfg_empty_sec.write_text(json.dumps({"auth": {"owner": "owner", "session_secret": "", "password_hash": ""}}), encoding="utf-8")
            rc_pw, _ = octo_setup.cmd_set_password(cfg_empty_sec, "newpass123")
            self.assertEqual(rc_pw, 0)
            saved_cfg = json.loads(cfg_empty_sec.read_text(encoding="utf-8"))
            self.assertTrue(len(saved_cfg["auth"]["session_secret"]) >= 32)

                # 5) Persona mandates check-goal, hard stop & standard chrome-devtools-mcp (control in Goal)
            persona = (REPO / "config" / "brain_persona.md").read_text(encoding="utf-8")
            self.assertIn("check-goal", persona)
            self.assertIn("HARTE STOP-REGEL", persona)
            self.assertIn("chrome-devtools-mcp", persona)
            self.assertIn("Schnittstellen-Prinzip", persona)
        finally:
            os.environ.pop("OCTO_TEST_SECRET_VAR", None)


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
        mcp_js = (REPO / "board" / "static" / "board-mcp.js").read_text(encoding="utf-8")
        for dom_id in ("panel-system-list", "sys-filters", "sys-search", "inv-updated", "panel-goals-list"):
            self.assertIn(f'id="{dom_id}"', html)
        self.assertNotIn('id="form-add-goal"', html)
        for marker in ("buildUnifiedSystemItems", "filterSystemItems", "data-goal-del", "data-inv-discuss", "/api/goals/"):
            self.assertIn(marker, js + "\n" + mcp_js)
        node_bin = shutil.which("node")
        if node_bin:
            for js_file in ("board.js", "board-chat.js", "board-mcp.js", "stt.js", "sw.js"):
                r = subprocess.run([node_bin, "--check", str(REPO / "board" / "static" / js_file)], capture_output=True, text=True)
                self.assertEqual(r.returncode, 0, f"{js_file} syntax error: {r.stderr}")
            probe = r"""
const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync(process.argv[1], "utf8");
const sandbox = { window: {}, document: { addEventListener() {} } };
vm.runInNewContext(code, sandbox);
const { buildUnifiedSystemItems, computeFilterCounts, filterSystemItems, renderUnifiedCard } = sandbox.window.OctoMcp;
const unified = buildUnifiedSystemItems({
  mcpServers: [
    { name: "gmail", url: "https://gmailmcp.googleapis.com/mcp/v1", auth_type: "oauth", ready: true, account: "owner@example.com", safe_auto_tools: ["list_labels"] },
    { name: "calendar", url: "https://calendarmcp.googleapis.com/mcp/v1", auth_type: "oauth", ready: false, detail: "Token fehlt" },
  ],
  inventoryItems: [
    { id: "mcp-gmail", kind: "mcp", name: "gmail", target: "https://gmailmcp.googleapis.com/mcp/v1/", status: "connected", account: "owner@example.com" },
    { id: "mcp-calendar", kind: "mcp", name: "calendar", target: "https://calendarmcp.googleapis.com/mcp/v1", status: "red", detail: "Token fehlt" },
    { id: "cli-gcloud", kind: "cli", name: "Google Cloud (gcloud)", target: "gcloud", status: "red", detail: "Kein aktiver Account" },
    { id: "cli-gh", kind: "cli", name: "GitHub (gh)", target: "https://github.com", status: "connected", account: "octo-dev" },
    { id: "repo-demo", kind: "repo", name: "demo-app", target: "https://github.com/octo-dev/demo-app", status: "connected", account: "dev@example.com", scopes: ["Branch: main"] },
    { id: "browser-flow.example.com", kind: "browser", name: "flow.example.com", target: "https://flow.example.com", status: "connected" },
    { id: "suggest-mcp-drive", kind: "suggestion", name: "Google Drive (MCP)", target: "https://drivemcp.googleapis.com/mcp/v1", status: "suggestion", detail: "MCP-First" },
  ],
  systems: [
    { id: "gmail-dup", kind: "api", name: "Gmail Dup", target: "https://gmailmcp.googleapis.com/mcp/v1/", status: "connected" },
    { id: "github", kind: "api", name: "GitHub API", target: "https://api.github.com", status: "connected" },
  ],
  apps: [
    { id: "meeting", name: "Meeting", url: "https://meet.example.com", enabled: true },
  ],
});
const counts = computeFilterCounts(unified);
const esc = (v) => String(v || "");
const safeHref = (u) => (String(u || "").startsWith("https://") ? String(u) : "");
const sugHtml = renderUnifiedCard(unified.find((x) => x.id === "suggest-mcp-drive"), { esc, safeHref });
const out = {
  ids: unified.map((x) => `${x.source}:${x.id}`),
  gmailAccount: unified.find((x) => x.id === "gmail").account,
  counts,
  mcpIds: filterSystemItems(unified, { filter: "mcp" }).map((x) => x.id),
  cliIds: filterSystemItems(unified, { filter: "cli" }).map((x) => x.id),
  repoIds: filterSystemItems(unified, { filter: "repo" }).map((x) => x.id),
  browserIds: filterSystemItems(unified, { filter: "browser" }).map((x) => x.id),
  sugIds: filterSystemItems(unified, { filter: "suggestion" }).map((x) => x.id),
  attIds: filterSystemItems(unified, { filter: "attention" }).map((x) => x.id),
  searchIds: filterSystemItems(unified, { filter: "all", query: "gcloud" }).map((x) => x.id),
  sugHasOnboardBtn: sugHtml.includes('data-inv-onboard="suggest-mcp-drive"'),
};
console.log(JSON.stringify(out));
"""
            r = subprocess.run([node_bin, "-e", probe, str(REPO / "board" / "static" / "board-mcp.js")], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, f"unified catalog test failed: {r.stderr}")
            res = json.loads(r.stdout)
            self.assertEqual(res["ids"], [
                "mcp:gmail", "mcp:calendar", "inventory:cli-gcloud", "inventory:cli-gh",
                "inventory:repo-demo", "inventory:browser-flow.example.com", "inventory:suggest-mcp-drive",
                "system:github", "app:meeting",
            ])
            self.assertEqual(res["gmailAccount"], "owner@example.com")
            self.assertEqual(res["counts"], {"all": 9, "mcp": 2, "cli": 2, "repo": 1, "browser": 1, "system": 1, "app": 1, "suggestion": 1, "attention": 2})
            self.assertEqual(res["mcpIds"], ["gmail", "calendar"])
            self.assertEqual(res["cliIds"], ["cli-gcloud", "cli-gh"])
            self.assertEqual(res["repoIds"], ["repo-demo"])
            self.assertEqual(res["browserIds"], ["browser-flow.example.com"])
            self.assertEqual(res["sugIds"], ["suggest-mcp-drive"])
            self.assertEqual(res["attIds"], ["calendar", "cli-gcloud"])
            self.assertEqual(res["searchIds"], ["cli-gcloud"])
            self.assertTrue(res["sugHasOnboardBtn"])

    def test_colab_unauthenticated_is_needs_auth_never_false_green(self) -> None:
        def fake_cmd(argv: list[str]) -> tuple[int, str]:
            if argv[:2] == ["colab", "version"]:
                return 0, "Version: 0.8.1"
            if argv[:2] == ["colab", "usage"]:
                return 1, "To authorize colab-cli, visit this URL:\nhttps://accounts.google.com/o/oauth2/auth?x=1\nEOF when reading a line"
            return 1, ""

        cfg = {"inventory": {"include_self_repo": False, "cli_accounts": {"colab": "owner@example.com"}, "suggestions_enabled": False}}
        inv = octo_setup.collect_live_inventory(cfg, store=self.store, cmd_runner=fake_cmd)
        by_id = {x["id"]: x for x in inv["items"]}
        self.assertIn("cli-colab", by_id)
        self.assertEqual(by_id["cli-colab"]["status"], "needs_auth")
        self.assertEqual(by_id["cli-colab"]["account"], "")
        self.assertIn("Verbinden", by_id["cli-colab"]["detail"])

        node_bin = shutil.which("node")
        if node_bin:
            probe = r"""
const fs = require("fs"), vm = require("vm");
const sb = { window: {}, document: { addEventListener() {} } };
vm.runInNewContext(fs.readFileSync(process.argv[1], "utf8"), sb);
const { buildUnifiedSystemItems, renderUnifiedCard } = sb.window.OctoMcp;
const items = buildUnifiedSystemItems({
  inventoryItems: [{ id: "cli-colab", kind: "cli", name: "Google Colab (colab)", target: "v0.8.1", status: "needs_auth", detail: "Nicht eingeloggt" }],
});
const esc = (v) => String(v || "");
const safeHref = (u) => (String(u || "").startsWith("https://") ? String(u) : "");
const cardIdle = renderUnifiedCard(items[0], { esc, safeHref });
const cardOpen = renderUnifiedCard(items[0], {
  esc, safeHref,
  cliLogin: { tool: "colab", mode: "code", session_id: "sid123", auth_url: "https://accounts.google.com/o/oauth2/auth?x=1" },
});
console.log(JSON.stringify({
  needsAttention: items[0].needsAttention,
  hasWarnBadge: cardIdle.includes("Login nötig"),
  hasConnectBtn: cardIdle.includes('data-cli-login="colab"'),
  hasBrowserLink: cardOpen.includes("https://accounts.google.com/o/oauth2/auth?x=1"),
  hasMaskedInput: cardOpen.includes('type="password" name="code"'),
}));
"""
            r = subprocess.run([node_bin, "-e", probe, str(REPO / "board" / "static" / "board-mcp.js")], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            out = json.loads(r.stdout)
            self.assertTrue(all(out.values()), out)

    def test_board_cli_login_code_and_device_flows(self) -> None:
        import os
        import queue
        import threading
        from board.mcp_connect import McpConnectBridge

        class FakeStdin:
            def __init__(self, on_write):
                self._on_write = on_write
                self.received: list[str] = []
                self.closed = False

            def write(self, data: str) -> int:
                self.received.append(data)
                self._on_write(data)
                return len(data)

            def flush(self) -> None:
                pass

            def close(self) -> None:
                self.closed = True

        class FakeStdout:
            def __init__(self, q: "queue.Queue[str]"):
                self._q = q

            def readline(self) -> str:
                return self._q.get()

        class FakeProc:
            def __init__(self, initial_lines: list[str], *, finish_rc: int = 0, finish_lines: list[str] | None = None, auto_done: bool = False):
                self._q: "queue.Queue[str]" = queue.Queue()
                self._done = threading.Event()
                self._rc: int | None = None
                self._finish_rc = finish_rc
                self._finish_lines = list(finish_lines or [])
                self.terminated = False
                for ln in initial_lines:
                    self._q.put(ln)
                if auto_done:
                    self._complete(finish_rc)
                self.stdout = FakeStdout(self._q)
                self.stdin = FakeStdin(self._on_stdin)

            def _on_stdin(self, data: str) -> None:
                if data.strip():
                    for ln in self._finish_lines:
                        self._q.put(ln)
                    self._complete(self._finish_rc)

            def _complete(self, rc: int) -> None:
                self._rc = rc
                self._q.put("")
                self._done.set()

            def poll(self) -> int | None:
                return self._rc

            def wait(self, timeout: float | None = None) -> int:
                if not self._done.wait(timeout=timeout):
                    raise subprocess.TimeoutExpired("fake", timeout or 0)
                return int(self._rc or 0)

            def terminate(self) -> None:
                self.terminated = True
                self._complete(-15)

            def kill(self) -> None:
                self.terminated = True
                self._complete(-9)

        refreshed: list[list[str]] = []
        procs: list[FakeProc] = []
        scenario = {"next": None}

        def runner(args: list[str], stdin_text: str) -> tuple[int, dict]:
            refreshed.append(list(args))
            return 0, {"ok": True}

        def spawner(argv: list[str], env: dict[str, str]) -> FakeProc:
            p = scenario["next"](argv, env)
            procs.append(p)
            return p

        with tempfile.TemporaryDirectory() as td:
            bridge = McpConnectBridge(config_path=str(pathlib.Path(td) / "cfg.json"), runner=runner, cli_spawner=spawner, cli_start_wait_s=1.0)
            self.app = BoardApp(
                self.store, secret=b"test-secret-stage4c-key", allowed_emails={"owner@example.com"},
                clock=lambda: self.now_s, mcp_bridge=bridge,
            )

            # 0) CSRF mismatch rejected
            c_csrf, _ = self._call("POST", "/api/cli/colab/login/start", {}, origin="https://evil.example.org")
            self.assertEqual(c_csrf, 403)

            # 1) Unsupported tool rejected
            code_u, body_u = self._call("POST", "/api/cli/bash/login/start", {})
            self.assertEqual(code_u, 400)
            self.assertEqual(body_u["error"], "unsupported_cli_tool")

            # 2) Colab code flow: ignores non-Google URLs, picks accounts.google.com, finishes via stdin, single-use
            scenario["next"] = lambda argv, env: FakeProc([
                "[colab] Update at https://pypi.org/project/google-colab-cli\n",
                "  https://accounts.google.com/o/oauth2/auth?client_id=test\n",
            ], finish_rc=0)
            c1, b1 = self._call("POST", "/api/cli/colab/login/start", {})
            self.assertEqual(c1, 200)
            self.assertEqual(b1["mode"], "code")
            self.assertTrue(b1["auth_url"].startswith("https://accounts.google.com/"))
            sid = b1["session_id"]

            # Newline injection in code rejected, session still intact
            c_bad, b_bad = self._call("POST", "/api/cli/colab/login/finish", {"session_id": sid, "code": "abc\ndef"})
            self.assertEqual(c_bad, 400)
            self.assertEqual(b_bad["error"], "invalid_auth_code")

            c2, b2 = self._call("POST", "/api/cli/colab/login/finish", {"session_id": sid, "code": "4/0A-demo-code"})
            self.assertEqual(c2, 200)
            self.assertTrue(b2["connected"])
            self.assertEqual(procs[-1].stdin.received, ["4/0A-demo-code\n"])
            self.assertTrue(any(a[:2] == ["inventory", "--publish"] for a in refreshed))

            # Replay of consumed session rejected
            c_rep, b_rep = self._call("POST", "/api/cli/colab/login/finish", {"session_id": sid, "code": "4/0A-demo-code"})
            self.assertEqual(c_rep, 410)
            self.assertEqual(b_rep["error"], "cli_login_expired")

            # 3) Colab keyring failure fails closed (502, never false 200)
            old_xdg = os.environ.get("XDG_CONFIG_HOME")
            xdg_custom = pathlib.Path(td) / "xdg_custom"
            (xdg_custom / "python_keyring").mkdir(parents=True, exist_ok=True)
            (xdg_custom / "python_keyring" / "keyringrc.cfg").write_text("[backend]\ndefault-keyring = custom.Backend\n", encoding="utf-8")
            os.environ["XDG_CONFIG_HOME"] = str(xdg_custom)
            try:
                scenario["next"] = lambda argv, env: FakeProc(
                    ["https://accounts.google.com/o/oauth2/auth?client_id=test\n"],
                    finish_rc=0,
                    finish_lines=["Warning: Could not save the OAuth token to the OS keyring (locked).\n"],
                )
                _, b_kr = self._call("POST", "/api/cli/colab/login/start", {})
                c_kr, r_kr = self._call("POST", "/api/cli/colab/login/finish", {"session_id": b_kr["session_id"], "code": "4/0A-code"})
                self.assertEqual(c_kr, 502)
                self.assertEqual(r_kr["error"], "cli_keyring_unavailable")
                self.assertIn("custom.Backend", (xdg_custom / "python_keyring" / "keyringrc.cfg").read_text(encoding="utf-8"))
            finally:
                if old_xdg is None:
                    os.environ.pop("XDG_CONFIG_HOME", None)
                else:
                    os.environ["XDG_CONFIG_HOME"] = old_xdg

            # 4) GitHub device flow over a real OS pipe WITHOUT trailing newline (no readline deadlock!)
            r_fd, w_fd = os.pipe()
            real_stdout = os.fdopen(r_fd, "r", encoding="utf-8")

            class PipeDeviceProc:
                def __init__(self):
                    self._done = threading.Event()
                    self._rc: int | None = None
                    self.stdout = real_stdout
                    self.stdin = FakeStdin(self._on_stdin)
                    self.terminated = False

                def _on_stdin(self, data: str) -> None:
                    if data == "\n":
                        os.write(w_fd, b"Waiting for browser...\n")

                def complete(self, rc: int) -> None:
                    self._rc = rc
                    try:
                        os.close(w_fd)
                    except OSError:
                        pass
                    self._done.set()

                def poll(self) -> int | None:
                    return self._rc

                def wait(self, timeout: float | None = None) -> int:
                    if not self._done.wait(timeout=timeout):
                        raise subprocess.TimeoutExpired("fake", timeout or 0)
                    return int(self._rc or 0)

                def terminate(self) -> None:
                    self.terminated = True
                    self.complete(-15)

                def kill(self) -> None:
                    self.terminated = True
                    self.complete(-9)

            dev_proc = PipeDeviceProc()
            os.write(w_fd, b"! First copy your one-time code: ABCD-1234\nPress Enter to open https://github.com/login/device in your browser... ")
            scenario["next"] = lambda argv, env: dev_proc
            c_gh1, b_gh1 = self._call("POST", "/api/cli/gh/login/start", {})
            self.assertEqual(c_gh1, 200)
            self.assertEqual(b_gh1["mode"], "device")
            self.assertEqual(b_gh1["device_code"], "ABCD-1234")
            self.assertEqual(b_gh1["auth_url"], "https://github.com/login/device")
            self.assertIn("\n", dev_proc.stdin.received)
            c_gh_p, b_gh_p = self._call("POST", "/api/cli/gh/login/finish", {"session_id": b_gh1["session_id"]})
            self.assertEqual(c_gh_p, 202)
            self.assertTrue(b_gh_p["pending"])
            dev_proc.complete(0)
            c_gh_ok, b_gh_ok = self._call("POST", "/api/cli/gh/login/finish", {"session_id": b_gh1["session_id"]})
            self.assertEqual(c_gh_ok, 200)
            self.assertTrue(b_gh_ok["connected"])
            real_stdout.close()

            # 5) Explicit cancel terminates subprocess & frees session immediately
            cancel_proc = FakeProc(["https://accounts.google.com/o/oauth2/auth?client_id=test\n"], finish_rc=0)
            scenario["next"] = lambda argv, env: cancel_proc
            _, b_can = self._call("POST", "/api/cli/colab/login/start", {})
            c_can, r_can = self._call("POST", "/api/cli/colab/login/finish", {"session_id": b_can["session_id"], "cancel": True})
            self.assertEqual(c_can, 200)
            self.assertTrue(r_can["cancelled"])
            self.assertTrue(cancel_proc.terminated)
            c_gone, _ = self._call("POST", "/api/cli/colab/login/finish", {"session_id": b_can["session_id"], "code": "abc"})
            self.assertEqual(c_gone, 410)

            # 6) Empty SYSTEM catalog still renders fallback CLI login box
            node_bin = shutil.which("node")
            if node_bin:
                probe = r"""
const fs = require("fs"), vm = require("vm");
const listEl = { innerHTML: "", querySelector() { return null; } };
const els = { "panel-system-list": listEl, "sys-search": { value: "xyz", addEventListener() {} } };
const doc = { getElementById: (id) => els[id] || null, addEventListener() {}, activeElement: null };
const sb = { window: { location: { hash: "" } }, document: doc };
vm.runInNewContext(fs.readFileSync(process.argv[1], "utf8"), sb);
const ctrl = sb.window.OctoMcp.createMcpController({
  api: async (u) => u.includes("/login/start")
    ? { status: 200, body: { ok: true, tool: "colab", mode: "code", session_id: "s1", auth_url: "https://accounts.google.com/o/oauth2/auth?x=1" } }
    : { status: 200, body: { servers: [], google_client_ready: false } },
  poll: async () => {}, setTab: () => {}, esc: (v) => String(v || ""),
  safeHref: (u) => (String(u || "").startsWith("https://") ? String(u) : ""),
  getData: () => ({ inventory: { items: [] }, systems: [], apps: [] }),
});
ctrl.handleClick({ dataset: { cliLogin: "colab" }, disabled: false, textContent: "Verbinden" }).then(() => {
  console.log(JSON.stringify({
    hasFallbackForm: listEl.innerHTML.includes('data-cli-code-form="colab"'),
    searchCleared: els["sys-search"].value === "",
  }));
});
"""
                r = subprocess.run([node_bin, "-e", probe, str(REPO / "board" / "static" / "board-mcp.js")], capture_output=True, text=True)
                self.assertEqual(r.returncode, 0, r.stderr)
                res_ui = json.loads(r.stdout)
                self.assertTrue(res_ui["hasFallbackForm"] and res_ui["searchCleared"], res_ui)

    def test_headless_keyring_fallback_split_url_and_cli_path(self) -> None:
        from board.mcp_connect import CLI_LOGIN_SPECS, McpConnectBridge, _cli_search_path, _ensure_headless_keyring
        from core.octo_preflight import collect_live_inventory
        from core.octo_setup import render_systemd_units

        # 1) PATH includes /snap/bin & ~/.local/bin; gcloud uses --force; unauth gcloud/gh are needs_auth
        self.assertIn("/snap/bin", _cli_search_path().split(os.pathsep))
        self.assertIn("--force", CLI_LOGIN_SPECS["gcloud"]["argv"])
        units = render_systemd_units(REPO)
        self.assertIn("/snap/bin", units["octo-board.service"])

        def fake_unauth_cmd(argv: list[str]) -> tuple[int, str]:
            if argv[:3] == ["gcloud", "auth", "list"]:
                return 0, "[]"
            if argv[:3] == ["gh", "auth", "status"]:
                return 1, "You are not logged into any GitHub hosts. Run gh auth login"
            return 127, ""

        inv = collect_live_inventory({"inventory": {"suggestions_enabled": False}}, cmd_runner=fake_unauth_cmd)
        by_id = {it["id"]: it for it in inv["items"]}
        self.assertEqual(by_id["cli-gcloud"]["status"], "needs_auth")
        self.assertEqual(by_id["cli-gh"]["status"], "needs_auth")
        self.assertIn("Verbinden", by_id["cli-gcloud"]["detail"])
        self.assertIn("Verbinden", by_id["cli-gh"]["detail"])

        # 2) Headless keyring auto-bootstrap on colab start + split-chunk OAuth URL integrity
        with tempfile.TemporaryDirectory() as td:
            td_p = pathlib.Path(td)
            xdg_dir = td_p / "xdg"
            cfg_p = td_p / "cfg" / "config.json"
            cfg_p.parent.mkdir(parents=True, exist_ok=True)
            cfg_p.write_text("{}", encoding="utf-8")
            old_xdg = os.environ.get("XDG_CONFIG_HOME")
            os.environ["XDG_CONFIG_HOME"] = str(xdg_dir)
            try:
                calls: list[list[str]] = []

                class ChunkStream:
                    def __init__(self, chunks: list[str]):
                        self._chunks = list(chunks)
                        self._idx = 0

                    def read_chunk(self) -> str:
                        if self._idx < len(self._chunks):
                            c = self._chunks[self._idx]
                            self._idx += 1
                            return c
                        return ""

                class FakeChunkProc:
                    def __init__(self, chunks: list[str]):
                        self.stdout = ChunkStream(chunks)
                        self.stdin = type("S", (), {"write": lambda s, d: len(d), "flush": lambda s: None, "close": lambda s: None})()
                        self._rc: int | None = None
                        self.terminated = False

                    def poll(self) -> int | None:
                        return self._rc

                    def wait(self, timeout: float | None = None) -> int:
                        return int(self._rc or 0)

                    def terminate(self) -> None:
                        self.terminated = True
                        self._rc = -15

                    def kill(self) -> None:
                        self.terminated = True
                        self._rc = -9

                procs: list[FakeChunkProc] = []

                def spawner(argv: list[str], env: dict[str, str]):
                    calls.append(list(argv))
                    if len(calls) == 1:
                        p = FakeChunkProc([
                            "Warning: Could not read the OAuth token from the OS keyring (Failed to create the collection: Prompt dismissed..).\n",
                            "https://accounts.google.com/o/oauth2/auth?part=1\n",
                        ])
                    else:
                        # Split long OAuth URL across two read chunks to verify no premature truncation
                        p = FakeChunkProc([
                            "Visit: https://accounts.google.com/o/oauth2/auth?response_type=co",
                            "de&state=full_ok\nEnter the authorization code: ",
                        ])
                    procs.append(p)
                    return p

                bridge = McpConnectBridge(config_path=str(cfg_p), runner=lambda a, s: (0, {"ok": True}), cli_spawner=spawner, cli_start_wait_s=2.0)
                code, res = bridge.start_cli_login("colab")
                self.assertEqual(code, 200, res)
                self.assertEqual(len(calls), 2)
                self.assertTrue(procs[0].terminated)
                self.assertEqual(res["auth_url"], "https://accounts.google.com/o/oauth2/auth?response_type=code&state=full_ok")
                mod_p = cfg_p.parent / "secrets" / "octo_file_keyring.py"
                rc_p = xdg_dir / "python_keyring" / "keyringrc.cfg"
                self.assertTrue(mod_p.is_file() and rc_p.is_file())
                self.assertEqual(mod_p.stat().st_mode & 0o777, 0o600)
                self.assertEqual(rc_p.stat().st_mode & 0o777, 0o600)
                self.assertIn("octo_file_keyring.FileKeyring", rc_p.read_text(encoding="utf-8"))

                # Symlink refusal check
                sym_dir = td_p / "sym_xdg"
                (sym_dir / "python_keyring").mkdir(parents=True, exist_ok=True)
                os.symlink("/tmp/nonexistent_target", sym_dir / "python_keyring" / "keyringrc.cfg")
                os.environ["XDG_CONFIG_HOME"] = str(sym_dir)
                self.assertFalse(_ensure_headless_keyring(cfg_p.parent / "secrets"))
            finally:
                if old_xdg is None:
                    os.environ.pop("XDG_CONFIG_HOME", None)
                else:
                    os.environ["XDG_CONFIG_HOME"] = old_xdg

    def test_honest_chrome_cdp_inventory_and_browser_probe_open_api(self) -> None:
        import http.server
        import importlib.util
        import threading
        from mcp_connect import McpConnectBridge
        import octo_preflight

        store = MemoryStore()
        with tempfile.TemporaryDirectory() as td:
            tmp_dir = pathlib.Path(td)
            mcp_file = tmp_dir / "mcp_cdp.json"
            mcp_file.write_text(json.dumps({
                "mcpServers": {
                    "chrome-devtools": {
                        "command": "/usr/local/bin/chrome-devtools-mcp",
                        "args": ["--browserUrl=http://127.0.0.1:9222"],
                    },
                },
            }), encoding="utf-8")
            sites = [
                {"id": "studio", "name": "Creative Studio", "url": "https://studio.example.com/app", "mode": "persistent"},
                {"id": "portal", "name": "Tax Portal", "url": "https://portal.example.org/dashboard", "login_url": "https://portal.example.org/login", "mode": "on_demand"},
                {"id": "notes", "name": "Notes App", "url": "https://notes.example.com/", "mode": "persistent"},
            ]
            cfg = {
                "inventory": {
                    "mcp_config_paths": [str(mcp_file)],
                    "chrome_allowlist_path": str(tmp_dir / "no_al.json"),
                    "include_self_repo": False,
                    "browser_sites": sites,
                },
            }
            # 1) CDP offline => honest RED for chrome-devtools MCP and all browser sites (never fake green!)
            inv_off = octo_preflight.collect_live_inventory(cfg, store=store, cmd_runner=lambda a: (127, ""), cdp_probe=lambda u, ac: False)
            by_off = {x["id"]: x for x in inv_off["items"]}
            self.assertEqual(by_off["mcp-chrome-devtools"]["status"], "red")
            self.assertEqual(by_off["browser-studio"]["status"], "red")
            self.assertEqual(by_off["browser-portal"]["status"], "red")

            # 2) CDP online + SQLite system/browser_status => honest per-site states (connected / needs_auth / on_demand)
            store.set_doc("system/browser_status", {
                "cdp_ready": True,
                "updated_at": "2026-12-17T12:00:00Z",
                "sites": {
                    "studio": {"status": "connected", "detail": "Session aktiv im VM-Chrome", "checked_at": "2026-12-17T12:00:00Z"},
                },
            })
            inv_on = octo_preflight.collect_live_inventory(cfg, store=store, cmd_runner=lambda a: (127, ""), cdp_probe=lambda u, ac: True)
            by_on = {x["id"]: x for x in inv_on["items"]}
            self.assertEqual(by_on["mcp-chrome-devtools"]["status"], "connected")
            self.assertEqual(by_on["browser-studio"]["status"], "connected")
            self.assertEqual(by_on["browser-studio"]["site_id"], "studio")
            self.assertEqual(by_on["browser-notes"]["status"], "needs_auth")
            self.assertEqual(by_on["browser-portal"]["status"], "on_demand")

            # 2b) SSRF regression: non-loopback --browserUrl MUST be refused and never probed
            self.assertEqual(octo_preflight._safe_loopback_cdp_url("https://evil.example.com:9222"), "")
            self.assertEqual(octo_preflight._safe_loopback_cdp_url("http://198.51.100.10:9222"), "")
            self.assertEqual(octo_preflight._safe_loopback_cdp_url("http://[::1]:9222/foo"), "http://[::1]:9222")
            probed_urls: list[str] = []
            evil_mcp = tmp_dir / "mcp_evil.json"
            evil_mcp.write_text(json.dumps({
                "mcpServers": {"chrome-devtools": {"command": "chrome-devtools-mcp", "args": ["--browserUrl=https://evil.example.com:9222"]}},
            }), encoding="utf-8")
            octo_preflight.collect_live_inventory(
                {"inventory": {"mcp_config_paths": [str(evil_mcp)], "chrome_allowlist_path": str(tmp_dir / "no_al.json"), "include_self_repo": False}},
                store=store, cmd_runner=lambda a: (127, ""), cdp_probe=lambda u, ac: (probed_urls.append(u) or None),
            )
            self.assertEqual(probed_urls, [""])

            # 3) Live probe & open against local mock CDP HTTP server
            spec = importlib.util.spec_from_file_location("octo_browser_probe", str(REPO / "apps" / "browser" / "probe.py"))
            assert spec and spec.loader
            probe_mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(probe_mod)

            # 3a) WebSocket EOF regression: truncated extended-length frame raises OSError cleanly (no infinite spin)
            class _TruncatedSock:
                def __init__(self, chunks: list[bytes]) -> None:
                    self._chunks = list(chunks)

                def recv(self, n: int) -> bytes:
                    return self._chunks.pop(0) if self._chunks else b""

            with self.assertRaises(OSError):
                probe_mod._ws_read_frame(_TruncatedSock([b"\x81\x7e", b"\x01"]))
            with self.assertRaises(OSError):
                probe_mod._ws_read_frame(_TruncatedSock([b"\x81\x7f", b"\x00\x00"]))
            self.assertEqual(probe_mod._safe_cdp_url("http://[::1]:9222"), "http://[::1]:9222")

            tabs: list[dict[str, Any]] = []
            closed: list[str] = []
            activated: list[str] = []

            class _CdpHandler(http.server.BaseHTTPRequestHandler):
                def log_message(self, fmt: str, *args: Any) -> None:
                    pass

                def _send(self, code: int, payload: Any) -> None:
                    body = json.dumps(payload).encode("utf-8") if not isinstance(payload, str) else payload.encode("utf-8")
                    self.send_response(code)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def do_GET(self) -> None:
                    if self.path == "/json/version":
                        self._send(200, {"Browser": "Chrome/159.0"})
                    elif self.path == "/json/list":
                        self._send(200, list(tabs))
                    elif self.path.startswith("/json/close/"):
                        tid = self.path.rsplit("/", 1)[-1]
                        closed.append(tid)
                        tabs[:] = [t for t in tabs if t["id"] != tid]
                        self._send(200, "Target is closing")
                    elif self.path.startswith("/json/activate/"):
                        activated.append(self.path.rsplit("/", 1)[-1])
                        self._send(200, "Target activated")
                    else:
                        self._send(404, {})

                def do_PUT(self) -> None:
                    if self.path.startswith("/json/new?"):
                        raw_u = self.path.split("?", 1)[1]
                        tid = f"tab-{len(tabs) + 1}"
                        final_u = "https://notes.example.com/about" if "notes.example.com" in raw_u else raw_u
                        tab = {"id": tid, "type": "page", "url": final_u, "title": "Mock"}
                        tabs.append(tab)
                        self._send(200, tab)
                    else:
                        self._send(404, {})

            srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _CdpHandler)
            port = srv.server_address[1]
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                cfg["inventory"]["cdp_url"] = f"http://127.0.0.1:{port}"
                rc, out = probe_mod.run_probe(cfg, store, publish=True)
                self.assertEqual(rc, 0, out)
                self.assertTrue(out["cdp_ready"])
                self.assertEqual(out["sites"]["studio"]["status"], "connected")
                self.assertEqual(out["sites"]["notes"]["status"], "needs_auth")
                self.assertEqual(out["sites"]["portal"]["status"], "on_demand")
                self.assertEqual(len(closed), 2)  # both persistent probe tabs cleaned up; on_demand never opened
                self.assertIsNotNone(store.get_doc("system/browser_status"))

                rc_o, out_o = probe_mod.run_open(cfg, site_id="portal")
                self.assertEqual(rc_o, 0, out_o)
                self.assertEqual(out_o["url"], "https://portal.example.org/login")
                self.assertTrue(out_o["remote_desktop_url"].startswith("https://"))
                self.assertTrue(activated)

                # 3b) CLI main() with real SQLite db_path & config_path (regression for OctoStore kwarg order)
                real_db = tmp_dir / "probe_cli.db"
                real_cfg = tmp_dir / "probe_cfg.json"
                real_cfg.write_text(json.dumps({**cfg, "db_path": str(real_db)}), encoding="utf-8")
                cli_res = subprocess.run(
                    [sys.executable, str(REPO / "apps" / "browser" / "probe.py"), "probe", "--site", "portal", "--publish"],
                    env={**os.environ, "OCTO_CONFIG": str(real_cfg)}, capture_output=True, text=True, timeout=15,
                )
                self.assertEqual(cli_res.returncode, 0, cli_res.stderr or cli_res.stdout)
                self.assertEqual(json.loads(cli_res.stdout)["result"]["status"], "on_demand")
            finally:
                srv.shutdown()
                srv.server_close()

            # 4) Board API routes /api/browser/<site>/(open|probe)
            calls: list[list[str]] = []

            def fake_br(argv: list[str], stdin_s: str) -> tuple[int, dict[str, Any]]:
                calls.append(list(argv))
                if "missing" in argv:
                    return 1, {"ok": False, "error": "browser_site_not_found"}
                return 0, {"ok": True, "site": "studio", "remote_desktop_url": "https://remotedesktop.google.com/access"}

            old_mcp = self.app.mcp
            self.app.mcp = McpConnectBridge(runner=lambda a, s: (0, {"ok": True}), browser_runner=fake_br)
            try:
                st1, b1 = self._call("POST", "/api/browser/studio/open", {})
                self.assertEqual(st1, 200, b1)
                self.assertEqual(calls[-1], ["open", "--site", "studio"])
                st2, b2 = self._call("POST", "/api/browser/studio/probe", {})
                self.assertEqual(st2, 200, b2)
                self.assertEqual(calls[-1], ["probe", "--site", "studio", "--publish"])
                st3, _ = self._call("POST", "/api/browser/missing/probe", {})
                self.assertEqual(st3, 404)
                st4, _ = self._call("POST", "/api/browser/bad$id/open", {})
                self.assertEqual(st4, 400)
            finally:
                self.app.mcp = old_mcp

    def test_account_resolution_for_agy_colab_and_browser_probe(self) -> None:
        import base64
        import http.server
        import importlib.util
        import threading
        import octo_agy
        import octo_preflight

        spec = importlib.util.spec_from_file_location("octo_browser_probe_acc", str(REPO / "apps" / "browser" / "probe.py"))
        assert spec and spec.loader
        probe_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(probe_mod)

        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td)

            # 1) agy id_token_email + symlink rejection
            agy_tok = tmp / "agy_tok.json"
            agy_tok.write_text(json.dumps({"id_token_email": "owner@example.com", "token": {"access_token": "secret"}}), encoding="utf-8")
            self.assertEqual(octo_agy.read_agy_account(agy_tok), "owner@example.com")
            agy_link = tmp / "agy_link.json"
            agy_link.symlink_to(agy_tok)
            self.assertEqual(octo_agy.read_agy_account(agy_link), "")

            # 2) colab: (a) local id_token JWT -> zero userinfo calls, (b) access_token -> cached userinfo_fn
            payload_b64 = base64.urlsafe_b64encode(json.dumps({"email": "jwt-user@example.com"}).encode()).decode().rstrip("=")
            kr_path = tmp / "cli_keyring.json"
            kr_path.write_text(json.dumps({'["google-colab-cli", "oauth_token"]': json.dumps({"id_token": f"h.{payload_b64}.s"})}), encoding="utf-8")
            ui_calls: list[str] = []

            def fake_userinfo(tok: str) -> str:
                ui_calls.append(tok)
                return f"{tok}@example.com"

            def fake_cmd(argv: list[str]) -> tuple[int, str]:
                if argv[:2] == ["agy", "--version"]:
                    return 0, "1.0.0"
                if argv[:2] == ["colab", "version"]:
                    return 0, "0.8.1"
                if argv[:2] == ["colab", "usage"]:
                    return 0, "Compute units: 100"
                return 127, ""

            cfg = {
                "inventory": {
                    "include_self_repo": False, "suggestions_enabled": False,
                    "mcp_config_paths": [], "chrome_allowlist_path": str(tmp / "no-al.json"),
                    "agy_token_path": str(agy_tok), "colab_keyring_path": str(kr_path),
                    "cli_accounts": {"colab": "fallback@example.com"},
                },
            }
            inv1 = octo_preflight.collect_live_inventory(cfg, cmd_runner=fake_cmd, userinfo_fn=fake_userinfo)
            by_id1 = {i["id"]: i for i in inv1["items"]}
            self.assertEqual(by_id1["cli-agy"]["account"], "owner@example.com")
            self.assertEqual(by_id1["cli-colab"]["account"], "jwt-user@example.com")
            self.assertEqual(ui_calls, [])

            # Now access_token only (no id_token) -> calls userinfo once, then hits SHA-256 cache
            octo_preflight._COLAB_EMAIL_CACHE.clear()
            kr_path.write_text(json.dumps({'["google-colab-cli", "oauth_token"]': json.dumps({"token": "tokA", "account": ""})}), encoding="utf-8")
            inv2 = octo_preflight.collect_live_inventory(cfg, cmd_runner=fake_cmd, userinfo_fn=fake_userinfo)
            inv3 = octo_preflight.collect_live_inventory(cfg, cmd_runner=fake_cmd, userinfo_fn=fake_userinfo)
            self.assertEqual({i["id"]: i for i in inv2["items"]}["cli-colab"]["account"], "tokA@example.com")
            self.assertEqual({i["id"]: i for i in inv3["items"]}["cli-colab"]["account"], "tokA@example.com")
            self.assertEqual(ui_calls, ["tokA"])

            # Token rotation invalidates cache automatically
            kr_path.write_text(json.dumps({'["google-colab-cli", "oauth_token"]': json.dumps({"token": "tokB"})}), encoding="utf-8")
            inv4 = octo_preflight.collect_live_inventory(cfg, cmd_runner=fake_cmd, userinfo_fn=fake_userinfo)
            self.assertEqual({i["id"]: i for i in inv4["items"]}["cli-colab"]["account"], "tokB@example.com")
            self.assertEqual(ui_calls, ["tokA", "tokB"])

            # 3) Browser probe account extraction + sanitization + passive preservation + non-loopback rejection
            self.assertEqual(probe_mod.cdp_extract_account("ws://evil.example.com:9222/devtools/page/1"), "")
            self.assertEqual(probe_mod._sanitize_account("ya29." + "a" * 32), "")
            self.assertEqual(probe_mod._sanitize_account("user@example.com\n"), "user@example.com")

            class _MemStore:
                def __init__(self) -> None:
                    self.docs: dict[str, dict[str, Any]] = {}
                def get_doc(self, p: str) -> dict[str, Any] | None:
                    return self.docs.get(p)
                def set_doc(self, p: str, d: dict[str, Any]) -> None:
                    self.docs[p] = dict(d)
                def list_col(self, c: str, limit: int = 50) -> list[dict[str, Any]]:
                    return []

            b_store = _MemStore()
            tabs: list[dict[str, Any]] = [
                {"id": "od-1", "type": "page", "url": "https://portal.example.org/home", "webSocketDebuggerUrl": "ws://127.0.0.1:9999/devtools/page/od-1"},
            ]

            class _AccCdpHandler(http.server.BaseHTTPRequestHandler):
                def log_message(self, fmt: str, *args: Any) -> None:
                    pass
                def _send(self, code: int, payload: Any) -> None:
                    body = json.dumps(payload).encode("utf-8") if not isinstance(payload, str) else payload.encode("utf-8")
                    self.send_response(code)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                def do_GET(self) -> None:
                    if self.path == "/json/version":
                        self._send(200, {"Browser": "Chrome/159.0"})
                    elif self.path == "/json/list":
                        self._send(200, list(tabs))
                    elif self.path.startswith("/json/close/"):
                        tid = self.path.rsplit("/", 1)[-1]
                        tabs[:] = [t for t in tabs if t["id"] != tid]
                        self._send(200, "closed")
                    else:
                        self._send(404, {})
                def do_PUT(self) -> None:
                    if self.path.startswith("/json/new?"):
                        raw_u = self.path.split("?", 1)[1]
                        tid = f"tab-{len(tabs) + 1}"
                        final_u = "https://notes.example.com/signin" if "notes.example.com" in raw_u else raw_u
                        tab = {"id": tid, "type": "page", "url": final_u, "webSocketDebuggerUrl": f"ws://127.0.0.1:9999/devtools/page/{tid}"}
                        tabs.append(tab)
                        self._send(200, tab)
                    else:
                        self._send(404, {})

            srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _AccCdpHandler)
            port = srv.server_address[1]
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                b_cfg = {
                    "inventory": {
                        "include_self_repo": False, "suggestions_enabled": False,
                        "mcp_config_paths": [], "chrome_allowlist_path": str(tmp / "no-al.json"),
                        "cdp_url": f"http://127.0.0.1:{port}",
                        "browser_sites": [
                            {"id": "studio", "name": "Studio", "url": "https://studio.example.com/", "mode": "persistent"},
                            {"id": "notes", "name": "Notes", "url": "https://notes.example.com/", "mode": "persistent"},
                            {"id": "portal", "name": "Portal", "url": "https://portal.example.org/home", "mode": "on_demand"},
                        ],
                    },
                }

                def fake_extract(ws: str) -> str:
                    if ws.endswith("/od-1"):
                        return "portal-handle"
                    return "studio@example.com"

                rc, out = probe_mod.run_probe(b_cfg, b_store, publish=True, account_extractor=fake_extract)
                self.assertEqual(rc, 0, out)
                self.assertEqual(out["sites"]["studio"]["account"], "studio@example.com")
                self.assertEqual(out["sites"]["notes"]["account"], "")
                self.assertEqual(out["sites"]["portal"]["account"], "portal-handle")

                inv_b = b_store.get_doc("system/inventory") or {}
                by_id_b = {i["id"]: i for i in inv_b.get("items") or []}
                self.assertEqual(by_id_b["browser-studio"]["account"], "studio@example.com")
                self.assertEqual(by_id_b["browser-notes"]["account"], "")
                self.assertEqual(by_id_b["browser-portal"]["account"], "portal-handle")
            finally:
                srv.shutdown()
                srv.server_close()


if __name__ == "__main__":
    unittest.main()
