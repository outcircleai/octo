#!/usr/bin/env python3
"""Stage 4A verification suite: Brain-Chat agent mode, threads, attachments, cancel, Browser STT & Swiss UI."""
from __future__ import annotations

import base64
import json
import pathlib
import sys
import unittest
from typing import Any

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "core"))
sys.path.insert(0, str(REPO_ROOT / "board"))
sys.path.insert(0, str(REPO_ROOT / "tests"))

import app as board_app_mod
import octo_chat
from test_stage2 import MemoryBoardStore, wsgi_call

TINY_PNG_DATA_URL = "data:image/png;base64," + base64.b64encode(b"\x89PNG\r\n\x1a\nFAKEPNGDATA").decode("ascii")


class TestStage4ABrainChatAndSTT(unittest.TestCase):
    def setUp(self) -> None:
        self.store = MemoryBoardStore()
        self.secret = b"stage4a-unit-test-secret-0123456789"
        self.app = board_app_mod.BoardApp(
            self.store,
            secret=self.secret,
            allowed_emails={"owner@example.com"},
            clock=lambda: "2026-12-16T12:00:00Z",
            mono_clock=lambda: 100.0,
        )
        self.cookie = self.app.sign_session("owner@example.com")
        self.csrf = {"Origin": "https://octo.example.com"}

    def test_chat_threads_attachments_cancel_and_archive(self) -> None:
        # Reject invalid attachment format (XSS svg / javascript)
        c_bad, _, _ = wsgi_call(
            self.app, "POST", "/api/chat",
            body={"question": "Look", "attachments": [{"name": "x.svg", "data_url": "data:image/svg+xml;base64,PHN2Zz4="}]},
            headers=self.csrf, cookie=self.cookie,
        )
        self.assertEqual(c_bad, 400)

        # Reject CLI flag injection in model
        c_flag, _, _ = wsgi_call(
            self.app, "POST", "/api/chat",
            body={"question": "Hi", "model": "--dangerously-skip-permissions"},
            headers=self.csrf, cookie=self.cookie,
        )
        self.assertEqual(c_flag, 400)
        self.assertEqual(octo_chat.resolve_agy_model("--evil-flag", "high")[0], "gemini-4-neon-high")

        # Reject invalid effort
        c_eff, _, _ = wsgi_call(
            self.app, "POST", "/api/chat",
            body={"question": "Hi", "effort": "turbo"},
            headers=self.csrf, cookie=self.cookie,
        )
        self.assertEqual(c_eff, 400)

        # Valid thread message with model, effort & PNG attachment
        c_ok, _, raw = wsgi_call(
            self.app, "POST", "/api/chat",
            body={
                "question": "Check screenshot",
                "thread_id": "th-demo1",
                "model": "gemini-4-neon",
                "effort": "high",
                "attachments": [{"name": "shot.png", "data_url": TINY_PNG_DATA_URL}],
            },
            headers=self.csrf, cookie=self.cookie,
        )
        self.assertEqual(c_ok, 200)
        msg = json.loads(raw)
        mid = msg["id"]
        self.assertEqual(msg["thread_id"], "th-demo1")
        self.assertEqual(msg["model"], "gemini-4-neon")
        self.assertEqual(msg["effort"], "high")
        self.assertEqual(len(msg["attachments"]), 1)

        # Cancel active turn sets cancel_requested=True
        c_can, _, _ = wsgi_call(self.app, "POST", f"/api/chat/{mid}/cancel", body={}, headers=self.csrf, cookie=self.cookie)
        self.assertEqual(c_can, 200)
        self.assertIs(self.store.get_doc("chat", mid)["cancel_requested"], True)

        # Archive thread marks archived=True
        c_arch, _, araw = wsgi_call(self.app, "POST", "/api/chat/thread/th-demo1/archive", body={}, headers=self.csrf, cookie=self.cookie)
        self.assertEqual(c_arch, 200)
        self.assertEqual(json.loads(araw)["archived"], 1)
        self.assertIs(self.store.get_doc("chat", mid)["archived"], True)

        # Archiving default ("General") clears messages and UI exposes Clear button
        c_def, _, draw = wsgi_call(self.app, "POST", "/api/chat", body={"question": "General msg", "thread_id": "default"}, headers=self.csrf, cookie=self.cookie)
        self.assertEqual(c_def, 200)
        dmid = json.loads(draw)["id"]
        c_da, _, daraw = wsgi_call(self.app, "POST", "/api/chat/thread/default/archive", body={}, headers=self.csrf, cookie=self.cookie)
        self.assertEqual(c_da, 200)
        self.assertEqual(json.loads(daraw)["archived"], 1)
        self.assertIs(self.store.get_doc("chat", dmid)["archived"], True)
        c_js, _, jsraw = wsgi_call(self.app, "GET", "/board-chat.js", cookie=self.cookie)
        self.assertEqual(c_js, 200)
        self.assertIn(b"Clear General chat & reset context", jsraw)

    def test_legacy_deepgram_route_removed_and_csp_strict(self) -> None:
        c_404, hdrs, _ = wsgi_call(self.app, "POST", "/api/dg-token", body={}, headers=self.csrf, cookie=self.cookie)
        self.assertEqual(c_404, 404)
        csp = {k.lower(): v for k, v in hdrs.items()}.get("content-security-policy", "")
        self.assertIn("connect-src 'self';", csp)
        self.assertNotIn("deepgram", csp)

    def test_agent_mode_session_persistence_attachments_and_cancel(self) -> None:
        seen_calls: list[dict[str, Any]] = []
        seen_att_exists: list[bool] = []

        def fake_agent(prompt: str, *, model: str, effort: str, session_id: str, on_status: Any, is_cancelled: Any) -> dict[str, Any]:
            seen_calls.append({"prompt": prompt, "model": model, "effort": effort, "session_id": session_id})
            on_status("Liest Repo …")
            for line in prompt.splitlines():
                if line.startswith("- ") and "octo-att-" in line:
                    seen_att_exists.append(pathlib.Path(line[2:].strip()).is_file())
            return {"text": "## Ergebnis\nAlles **grün**.", "session_id": "conv-abc-123", "cancelled": False}

        daemon = octo_chat.SlimChatDaemon(
            self.store,
            runner=fake_agent,
            cfg={"mode": "agent", "default_model": "gemini-4-neon", "default_effort": "medium"},
            clock=lambda: "2026-12-16T12:05:00Z",
        )
        daemon.publish_chat_config()
        self.assertEqual(self.store.get_doc("system", "chat_config")["mode"], "agent")

        # Turn 1 with attachment -> temp file exists during call and is cleaned up after
        self.store.set_doc("chat", "m-a1", {
            "question": "Sieh dir das Bild an",
            "thread_id": "th-work",
            "model": "claude-opus-5-5",
            "effort": "high",
            "attachments": [{"name": "ui.png", "data_url": TINY_PNG_DATA_URL}],
            "status": "open",
            "created_at": "2026-12-16T12:01:00Z",
        })
        self.assertEqual(daemon.poll_once(), ["DONE"])
        self.assertEqual(seen_att_exists, [True])
        self.assertEqual(seen_calls[0]["session_id"], "")
        self.assertEqual(seen_calls[0]["model"], "claude-opus-5-5")
        self.assertEqual(self.store.get_doc("system", "chat_sessions")["sessions"]["th-work"]["sid"], "conv-abc-123")
        self.assertTrue(self.store.get_doc("system", "chat_sessions")["sessions"]["th-work"]["persona_hash"])
        # Verify temp attachment file was deleted after turn
        for line in seen_calls[0]["prompt"].splitlines():
            if line.startswith("- ") and "octo-att-" in line:
                self.assertFalse(pathlib.Path(line[2:].strip()).exists())

        # Turn 2 in same thread resumes session_id="conv-abc-123"
        self.store.set_doc("chat", "m-a2", {
            "question": "Und weiter?",
            "thread_id": "th-work",
            "status": "open",
            "created_at": "2026-12-16T12:02:00Z",
        })
        self.assertEqual(daemon.poll_once(), ["DONE"])
        self.assertEqual(seen_calls[1]["session_id"], "conv-abc-123")

        # Changing persona invalidates stale session_id and re-injects new persona + history
        daemon.cfg["persona_text"] = "NEUE PERSONA V2"
        self.store.set_doc("chat", "m-a2b", {
            "question": "Neue Regel aktiv?", "thread_id": "th-work", "status": "open", "created_at": "2026-12-16T12:02:30Z",
        })
        self.assertEqual(daemon.poll_once(), ["DONE"])
        self.assertEqual(seen_calls[2]["session_id"], "")
        self.assertIn("NEUE PERSONA V2", seen_calls[2]["prompt"])
        self.assertIn("PRIOR HISTORY:", seen_calls[2]["prompt"])

        # Recover orphaned streaming message on daemon restart
        self.store.set_doc("chat", "m-orphan", {"question": "Hi", "thread_id": "default", "status": "streaming", "created_at": "2026-12-16T12:02:40Z"})
        self.assertEqual(daemon.recover_orphaned_streaming(), 1)
        self.assertEqual(self.store.get_doc("chat", "m-orphan")["status"], "error")

        # Pre-cancelled message never calls runner
        self.store.set_doc("chat", "m-a3", {
            "question": "Stop me",
            "thread_id": "th-work",
            "status": "open",
            "cancel_requested": True,
            "created_at": "2026-12-16T12:03:00Z",
        })
        self.assertEqual(daemon.poll_once(), ["CANCELLED"])
        self.assertEqual(len(seen_calls), 3)
        self.assertEqual(self.store.get_doc("chat", "m-a3")["status"], "cancelled")

    def test_agy_runner_watchdog_interrupts_silent_cancel_not_aus_and_large_stderr(self) -> None:
        import os
        import stat
        import tempfile

        # Create a tiny executable python shim pretending to be `agy`
        with tempfile.TemporaryDirectory() as td:
            shim = pathlib.Path(td) / "fake_agy.py"
            shim.write_text(
                "#!/usr/bin/env python3\n"
                "import sys, time\n"
                "prompt = sys.argv[sys.argv.index('-p') + 1]\n"
                "if 'SILENT_HANG' in prompt:\n"
                "    time.sleep(30)\n"
                "elif 'BIG_STDERR' in prompt:\n"
                "    sys.stderr.write('E' * 120000)\n"
                "    sys.stderr.flush()\n"
                "    print('{\"type\":\"result\",\"result\":\"ok_after_stderr\",\"conversation_id\":\"conv-err-1\"}', flush=True)\n",
                encoding="utf-8",
            )
            os.chmod(shim, stat.S_IRWXU)

            runner = octo_chat.build_agy_runner({"agy_bin": str(shim), "timeout_s": 10, "watchdog_interval_s": 0.1})

            # 1. >100 KB stderr does not deadlock
            r_err = runner("BIG_STDERR", model="gemini-4-neon", effort="low")
            self.assertEqual(r_err["text"], "ok_after_stderr")
            self.assertEqual(r_err["session_id"], "conv-err-1")

            # 2. Silent hung turn is interrupted immediately by mid-turn cancel
            cancel_flag = [False]
            import threading
            threading.Timer(0.2, lambda: cancel_flag.__setitem__(0, True)).start()
            r_can = runner("SILENT_HANG", model="gemini-4-neon", effort="low", is_cancelled=lambda: cancel_flag[0])
            self.assertIs(r_can["cancelled"], True)

            # 3. Silent hung turn is interrupted immediately by mid-turn NOT-AUS
            stop_flag = [None]
            threading.Timer(0.2, lambda: stop_flag.__setitem__(0, "all")).start()
            r_blk = runner("SILENT_HANG", model="gemini-4-neon", effort="low", check_blocked=lambda: stop_flag[0])
            self.assertEqual(r_blk["blocked"], "all")

    def test_frontend_stage4a_assets_and_security_invariants(self) -> None:
        html_txt = (REPO_ROOT / "board" / "static" / "board.html").read_text(encoding="utf-8")
        chat_js = (REPO_ROOT / "board" / "static" / "board-chat.js").read_text(encoding="utf-8")
        stt_js = (REPO_ROOT / "board" / "static" / "stt.js").read_text(encoding="utf-8")
        self.assertIn("btn-discuss-error", html_txt)
        self.assertIn("/stt.js", html_txt)
        self.assertIn("/board-chat.js", html_txt)
        self.assertIn("data-copy-block", chat_js)
        self.assertIn("safeDataImg", chat_js)
        self.assertIn("SpeechRecognition", stt_js)
        self.assertIn("if (active || connecting) return;", stt_js)
        self.assertNotIn("deepgram", stt_js.lower())
        c_js, _, _ = wsgi_call(self.app, "GET", "/board-chat.js")
        c_stt, _, _ = wsgi_call(self.app, "GET", "/stt.js")
        self.assertEqual(c_js, 200)
        self.assertEqual(c_stt, 200)

    def test_default_onboarding_persona_settings_and_carbon_model(self) -> None:
        self.assertEqual(octo_chat.resolve_agy_model("gemini-4-carbon", "xhigh"), ("gemini-4-carbon-high", "high"))
        persona_file = REPO_ROOT / "config" / "brain_persona.md"
        agent_settings = REPO_ROOT / "config" / "agy_agent_settings.json"
        self.assertTrue(persona_file.is_file())
        self.assertTrue(agent_settings.is_file())
        persona_txt = persona_file.read_text(encoding="utf-8")
        self.assertIn("{{REPO_DIR}}", persona_txt)
        self.assertIn("add-goal", persona_txt)
        self.assertIn("Run now", persona_txt)
        self.assertIn("urllib.request", persona_txt)
        # Verify build_agy_runner passes default --settings when unset
        import os, stat, tempfile
        with tempfile.TemporaryDirectory() as td:
            shim = pathlib.Path(td) / "agy_args.py"
            shim.write_text(
                "#!/usr/bin/env python3\n"
                "import json, sys\n"
                "print(json.dumps({'type': 'result', 'result': ' '.join(sys.argv[1:])}), flush=True)\n",
                encoding="utf-8",
            )
            os.chmod(shim, stat.S_IRWXU)
            runner = octo_chat.build_agy_runner({"agy_bin": str(shim), "timeout_s": 10})
            res = runner("hello", model="gemini-4-carbon", effort="low")
            self.assertIn("--settings", res["text"])
            self.assertIn("agy_agent_settings.json", res["text"])
            self.assertIn("gemini-4-carbon-low", res["text"])
            # Explicit empty settings_path disables default settings
            runner_no = octo_chat.build_agy_runner({"agy_bin": str(shim), "settings_path": "", "timeout_s": 10})
            self.assertNotIn("--settings", runner_no("hello", model="gemini-4-carbon", effort="low")["text"])

    def test_agy_runner_parses_real_agy_stream_json_events_and_errors(self) -> None:
        import os, stat, tempfile

        with tempfile.TemporaryDirectory() as td:
            shim = pathlib.Path(td) / "agy_stream.py"
            shim.write_text(
                "#!/usr/bin/env python3\n"
                "import json, sys\n"
                "prompt = sys.argv[sys.argv.index('-p') + 1]\n"
                "if 'REAL_RESULT' in prompt:\n"
                "    print(json.dumps({'event': 'init', 'conversation_id': 'conv-real-1'}), flush=True)\n"
                "    print(json.dumps({'event': 'step_update', 'step_update': {'conversation_id': 'conv-real-1', 'step_type': 'user_input'}}), flush=True)\n"
                "    print(json.dumps({'event': 'step_update', 'step_update': {'conversation_id': 'conv-real-1', 'step_type': 'tool', 'tool_name': 'run_command', 'tool_info': {'parameters': {'toolSummary': 'Check uptime', 'CommandLine': 'SECRET_TOKEN=xyz curl https://x'}}}}), flush=True)\n"
                "    print(json.dumps({'event': 'step_update', 'step_update': {'conversation_id': 'conv-real-1', 'step_type': 'tool', 'tool_name': 'read_file', 'tool_info': {'parameters': {'Path': '/etc/hostname'}}}}), flush=True)\n"
                "    print(json.dumps({'event': 'step_update', 'step_update': {'conversation_id': 'conv-real-1', 'step_type': 'agent_response', 'text_delta': 'Hal'}}), flush=True)\n"
                "    print(json.dumps({'event': 'step_update', 'step_update': {'conversation_id': 'conv-real-1', 'step_type': 'agent_response', 'text_delta': 'lo'}}), flush=True)\n"
                "    print(json.dumps({'event': 'result', 'result': {'conversation_id': 'conv-real-1', 'status': 'SUCCESS', 'response': 'Hallo Welt!\\n'}}), flush=True)\n"
                "elif 'DELTA_ONLY' in prompt:\n"
                "    print(json.dumps({'event': 'step_update', 'step_update': {'conversation_id': 'conv-delta-2', 'text_delta': 'Ste'}}), flush=True)\n"
                "    print(json.dumps({'event': 'step_update', 'step_update': {'conversation_id': 'conv-delta-2', 'text_delta': 'p OK'}}), flush=True)\n"
                "elif 'RESULT_ERR' in prompt:\n"
                "    print(json.dumps({'event': 'step_update', 'step_update': {'text_delta': 'partial'}}), flush=True)\n"
                "    print(json.dumps({'event': 'result', 'result': {'conversation_id': '', 'status': 'ERROR', 'response': '', 'error': 'authentication failed'}}), flush=True)\n"
                "elif 'EMPTY_ERR' in prompt:\n"
                "    print(json.dumps({'event': 'result', 'result': {'conversation_id': '', 'status': 'ERROR', 'response': '', 'error': ''}}), flush=True)\n"
                "elif 'MID_CRASH' in prompt:\n"
                "    print(json.dumps({'event': 'step_update', 'step_update': {'text_delta': 'partial'}}), flush=True)\n"
                "    sys.stderr.write('boom\\n')\n"
                "    sys.exit(1)\n",
                encoding="utf-8",
            )
            os.chmod(shim, stat.S_IRWXU)
            runner = octo_chat.build_agy_runner({"agy_bin": str(shim), "timeout_s": 10})
            statuses: list[str] = []
            r1 = runner("REAL_RESULT", model="gemini-4-neon", effort="medium", on_status=statuses.append)
            self.assertEqual(r1["text"], "Hallo Welt!")
            self.assertEqual(r1["session_id"], "conv-real-1")
            self.assertTrue(statuses)
            self.assertTrue(any("Check uptime" in s and "hostname" in s for s in statuses))
            self.assertFalse(any("SECRET_TOKEN" in s for s in statuses))
            self.assertIn("⚙️ Check uptime", r1["steps"])
            self.assertIn("🔎 hostname", r1["steps"])
            r2 = runner("DELTA_ONLY", model="gemini-4-neon", effort="medium")
            self.assertEqual(r2["text"], "Step OK")
            self.assertEqual(r2["session_id"], "conv-delta-2")
            with self.assertRaises(RuntimeError) as ctx:
                runner("RESULT_ERR", model="gemini-4-neon", effort="medium")
            self.assertIn("authentication failed", str(ctx.exception))
            with self.assertRaises(RuntimeError) as ctx2:
                runner("EMPTY_ERR", model="gemini-4-neon", effort="medium")
            self.assertIn("agy_result_error", str(ctx2.exception))
            with self.assertRaises(RuntimeError) as ctx3:
                runner("MID_CRASH", model="gemini-4-neon", effort="medium")
            self.assertIn("boom", str(ctx3.exception))

    def test_live_chat_bootstrap_ttl_and_stream_steps_persistence(self) -> None:
        now = [100.0]
        self.app.mono_clock = lambda: now[0]
        self.store.set_doc("chat", "m-live", {"question": "Check?", "thread_id": "default", "status": "streaming", "stream_status": "⚙️ Check", "created_at": "2026-12-16T12:10:00Z"})
        c1, h1, _ = wsgi_call(self.app, "GET", "/api/bootstrap", cookie=self.cookie)
        self.assertEqual(c1, 200)
        self.store.set_doc("chat", "m-live", {"question": "Check?", "thread_id": "default", "status": "streaming", "stream_status": "🔎 config.json", "created_at": "2026-12-16T12:10:00Z"})
        now[0] += 1.5
        c2, _, b2 = wsgi_call(self.app, "GET", "/api/bootstrap", headers={"If-None-Match": h1["etag"]}, cookie=self.cookie)
        self.assertEqual(c2, 200)
        self.assertIn("config.json", b2.decode("utf-8"))
        # Daemon persists live_workers during streaming and clears them on done
        self.store.set_doc("chat", "m-steps", {"question": "Run", "thread_id": "default", "status": "open", "created_at": "2026-12-16T12:11:00Z"})
        seen_live: list[dict[str, object]] = []

        def _live_runner(p: str, **kw: object) -> dict[str, object]:
            on_live = kw.get("on_live")
            if callable(on_live):
                on_live({"stream_status": "⏱ 12s · 1 aktiv", "live_workers": [{"who": "Reviewer", "kind": "subagent", "state": "running", "detail": "🔎 app.py", "age_s": 1}]})
            mid_doc = self.store.get_doc("chat", "m-steps") or {}
            seen_live.extend(mid_doc.get("live_workers") or [])
            return {"text": "Fertig", "session_id": "s1", "steps": ["🟣 Denkt nach …", "⚙️ Check", "✍️ Antwortet …"], "cancelled": False, "blocked": None}

        daemon = octo_chat.SlimChatDaemon(self.store, runner=_live_runner, cfg={"mode": "agent"})
        self.assertEqual(daemon.poll_once(), ["DONE"])
        self.assertEqual(len(seen_live), 1)
        self.assertEqual(seen_live[0]["who"], "Reviewer")
        doc = self.store.get_doc("chat", "m-steps")
        self.assertEqual(doc["stream_steps"], ["⚙️ Check"])
        self.assertEqual(doc["live_workers"], [])
        for internal_step in ("user_input", "system_message", "ephemeral_message", "checkpoint"):
            self.assertEqual(octo_chat._format_step_label({"step_type": internal_step}), "")

    def test_card_media_endpoint_security_and_etag(self) -> None:
        import os, tempfile
        from unittest import mock

        with tempfile.TemporaryDirectory() as td:
            runs = pathlib.Path(td) / "runs"
            runs.mkdir()
            img = runs / "slide.png"
            img.write_bytes(b"\x89PNG\r\n\x1a\nfake")
            pdf = runs / "deck.pdf"
            pdf.write_bytes(b"%PDF-1.4\n%%EOF\n")
            txt = runs / "note.txt"
            txt.write_text("nope", encoding="utf-8")
            outside = pathlib.Path(td) / "secret.png"
            outside.write_bytes(b"\x89PNG\r\n\x1a\nsecret")
            sym = runs / "link.png"
            sym.symlink_to(outside)

            def put_card(cid: str, mpath: str) -> None:
                self.store.set_doc("cards", cid, {
                    "title": cid, "status": "open", "action_class": 3,
                    "action": {"op": "mcp.call", "params": {"server": "social", "tool": "social_publish_post", "arguments": {"channel": "linkedin", "mode": "publish", "media_path": mpath}}},
                })

            put_card("c-img", str(img))
            put_card("c-pdf", str(pdf))
            put_card("c-txt", str(txt))
            put_card("c-out", str(outside))
            put_card("c-sym", str(sym))
            with mock.patch.dict(os.environ, {"OCTO_RUNS_ROOT": str(runs)}):
                self.assertEqual(wsgi_call(self.app, "GET", "/api/cards/c-img/media")[0], 401)
                c1, h1, b1 = wsgi_call(self.app, "GET", "/api/cards/c-img/media", cookie=self.cookie)
                self.assertEqual(c1, 200)
                self.assertEqual(h1["content-type"], "image/png")
                self.assertEqual(b1, b"\x89PNG\r\n\x1a\nfake")
                c_304, _, _ = wsgi_call(self.app, "GET", "/api/cards/c-img/media", headers={"If-None-Match": h1["etag"]}, cookie=self.cookie)
                self.assertEqual(c_304, 304)
                c_pdf, h_pdf, _ = wsgi_call(self.app, "GET", "/api/cards/c-pdf/media", cookie=self.cookie)
                self.assertEqual(c_pdf, 200)
                self.assertEqual(h_pdf["content-type"], "application/pdf")
                self.assertEqual(wsgi_call(self.app, "GET", "/api/cards/c-txt/media", cookie=self.cookie)[0], 415)
                self.assertEqual(wsgi_call(self.app, "GET", "/api/cards/c-out/media", cookie=self.cookie)[0], 403)
                self.assertEqual(wsgi_call(self.app, "GET", "/api/cards/c-sym/media", cookie=self.cookie)[0], 403)
                c_r, h_r, b_r = wsgi_call(self.app, "GET", "/api/cards/c-img/media", headers={"Range": "bytes=0-3"}, cookie=self.cookie)
                self.assertEqual(c_r, 206)
                self.assertEqual(h_r["accept-ranges"], "bytes")
                self.assertEqual(h_r["content-range"], f"bytes 0-3/{len(b1)}")
                self.assertEqual(b_r, b"\x89PNG")
                self.assertEqual(wsgi_call(self.app, "GET", "/api/cards/c-img/media", headers={"Range": "bytes=999-1000"}, cookie=self.cookie)[0], 416)

    def test_card_inline_edit_tx_and_version_guard(self) -> None:
        import tempfile
        from app import BoardApp
        from http_utils import COOKIE_NAME
        from octo_policy import action_version
        from store import SQLiteBoardStore

        with tempfile.TemporaryDirectory() as td:
            sq_store = SQLiteBoardStore(db_path=str(pathlib.Path(td) / "octo.db"))
            sq_app = BoardApp(sq_store, secret=b"x" * 32, owner="owner@example.com")
            cookie = sq_app.sign_session("owner@example.com")
            act = {
                "op": "mcp.call",
                "params": {"server": "social", "tool": "social_publish_post", "arguments": {"channel": "linkedin", "mode": "publish", "text": "Old post body", "title": "Old Deck", "idempotency_key": "k-edit-1"}},
                "action_class": 3, "retry_mode": "no_auto_retry", "idempotency_key": "k-edit-1",
            }
            v1 = action_version(act)
            sq_store.set_doc("cards", "c-edit", {
                "title": "Post", "summary": "Intro line.\n\n---\nOld post body",
                "status": "open", "action": act, "action_class": 3, "action_version": v1,
            })
            hdrs = self.csrf
            self.assertEqual(wsgi_call(sq_app, "POST", "/api/cards/c-edit/edit", body={"action_version": v1, "text": "New"}, headers=hdrs)[0], 401)
            self.assertEqual(wsgi_call(sq_app, "POST", "/api/cards/c-edit/edit", body={"action_version": "stale", "text": "New"}, headers=hdrs, cookie=cookie)[0], 409)
            self.assertEqual(wsgi_call(sq_app, "POST", "/api/cards/c-edit/edit", body={"action_version": v1, "text": "   "}, headers=hdrs, cookie=cookie)[0], 400)
            code, _, raw = wsgi_call(sq_app, "POST", "/api/cards/c-edit/edit", body={"action_version": v1, "text": "Updated line 1\n\nUpdated line 2", "title": "New Deck"}, headers=hdrs, cookie=cookie)
            self.assertEqual(code, 200)
            res = json.loads(raw.decode("utf-8"))
            self.assertTrue(res["ok"])
            self.assertNotEqual(res["action_version"], v1)
            saved = sq_store.get_doc("cards", "c-edit")
            self.assertEqual(saved["action"]["params"]["arguments"]["text"], "Updated line 1\n\nUpdated line 2")
            self.assertEqual(saved["action"]["params"]["arguments"]["title"], "New Deck")
            self.assertEqual(saved["action"]["params"]["server"], "social")
            self.assertEqual(saved["action"]["params"]["tool"], "social_publish_post")
            self.assertEqual(saved["summary"], "Intro line.\n\n---\nUpdated line 1\n\nUpdated line 2")
            self.assertEqual(saved["action_version"], res["action_version"])
            sq_store.update_doc("cards", "c-edit", {"status": "executing"})
            self.assertEqual(wsgi_call(sq_app, "POST", "/api/cards/c-edit/edit", body={"action_version": res["action_version"], "text": "Late"}, headers=hdrs, cookie=cookie)[0], 409)

    def test_agy_idle_timeout_resets_on_stdout_and_kills_silent_hang(self) -> None:
        import os, tempfile
        from octo_agy import AGENT_IDLE_TIMEOUT_S, AGENT_TIMEOUT_S, build_agy_runner, collect_live_workers, format_step_label

        self.assertEqual(AGENT_TIMEOUT_S, 0)
        self.assertEqual(AGENT_IDLE_TIMEOUT_S, 0)
        self.assertEqual(
            format_step_label({"step_type": "tool", "tool_name": "invoke_subagent", "tool_info": {"parameters": {"Role": "Blind Reviewer"}}}),
            "🤖 Launching Blind Reviewer",
        )
        self.assertEqual(
            format_step_label({"step_type": "tool", "tool_name": "call_mcp_tool", "tool_info": {"parameters": {"ServerName": "gmail", "ToolName": "search"}}}),
            "🔌 gmail:search",
        )
        with tempfile.TemporaryDirectory() as td:
            sp = pathlib.Path(td) / "settings.json"
            sp.write_text("{}", encoding="utf-8")
            brain = pathlib.Path(td) / "brain"
            # Active script: emits stdout every 0.15s for 0.6s -> must survive idle_timeout_s=0.35
            ok_bin = pathlib.Path(td) / "fake_agy_active.py"
            ok_bin.write_text(
                "#!/usr/bin/env python3\nimport json, sys, time\n"
                "assert '--print-timeout' in sys.argv and '0s' in sys.argv\n"
                "for i in range(4):\n"
                "    print(json.dumps({'type':'step_update','step_type':'agent_response'}), flush=True)\n"
                "    time.sleep(0.15)\n"
                "print(json.dumps({'type':'result','result':'OK-ACTIVE'}), flush=True)\n",
                encoding="utf-8",
            )
            os.chmod(ok_bin, 0o755)
            runner_ok = build_agy_runner({
                "agy_bin": str(ok_bin), "settings_path": str(sp), "brain_dir": str(brain),
                "idle_timeout_s": 0.35, "watchdog_interval_s": 0.05,
            })
            self.assertEqual(runner_ok("hi")["text"], "OK-ACTIVE")

            # Silent hang script: produces no stdout and no subagent activity -> killed by explicit idle_timeout_s=0.25
            hang_bin = pathlib.Path(td) / "fake_agy_hang.py"
            hang_bin.write_text("#!/usr/bin/env python3\nimport time\ntime.sleep(5)\n", encoding="utf-8")
            os.chmod(hang_bin, 0o755)
            runner_hang = build_agy_runner({
                "agy_bin": str(hang_bin), "settings_path": str(sp), "brain_dir": str(brain),
                "timeout_s": 10, "idle_timeout_s": 0.25, "watchdog_interval_s": 0.05,
            })
            with self.assertRaises(RuntimeError) as ctx:
                runner_hang("hi")
            self.assertIn("agy_idle_timeout_", str(ctx.exception))

            # Silent parent waiting on active subagent -> subagent transcript progress keeps run alive & emits live_workers!
            sub_bin = pathlib.Path(td) / "fake_agy_subagent.py"
            sub_bin.write_text(
                "#!/usr/bin/env python3\nimport json, os, pathlib, time\n"
                "brain = pathlib.Path(os.environ['FAKE_BRAIN'])\n"
                "psid, csid = 'parent-conv-1', 'child-sub-1'\n"
                "p_log = brain / psid / '.system_generated' / 'logs' / 'transcript.jsonl'\n"
                "c_log = brain / csid / '.system_generated' / 'logs' / 'transcript.jsonl'\n"
                "p_log.parent.mkdir(parents=True, exist_ok=True)\n"
                "c_log.parent.mkdir(parents=True, exist_ok=True)\n"
                "now_iso = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())\n"
                "p_lines = [\n"
                "    json.dumps({'type':'USER_INPUT','created_at':'2020-01-01T00:00:00Z'}),\n"
                "    json.dumps({'type':'GENERIC','created_at':'2020-01-01T00:00:01Z','content':'Created the following subagent: {\"conversationId\": \"old-stale-sub\"}'}),\n"
                "    json.dumps({'type':'USER_INPUT','created_at':now_iso}),\n"
                "    json.dumps({'type':'PLANNER_RESPONSE','created_at':now_iso,'tool_calls':[{'name':'invoke_subagent','args':{'Role':'\"Frontend Migrator\"'}}]}),\n"
                "    json.dumps({'type':'GENERIC','created_at':now_iso,'content':'Created the following subagent:\\n{\"conversationId\": \"child-sub-1\"}'}),\n"
                "]\n"
                "p_log.write_text('\\n'.join(p_lines) + '\\n', encoding='utf-8')\n"
                "print(json.dumps({'type':'step_update','conversation_id':psid,'step_type':'tool','tool_name':'invoke_subagent','tool_info':{'parameters':{'Role':'Frontend Migrator'}}}), flush=True)\n"
                "for step in range(4):\n"
                "    time.sleep(0.14)\n"
                "    with c_log.open('a', encoding='utf-8') as fh:\n"
                "        fh.write(json.dumps({'type':'PLANNER_RESPONSE','tool_calls':[{'name':'edit_file','args':{'Path':f'\"/tmp/mod_{step}.js\"'}}]}) + '\\n')\n"
                "print(json.dumps({'type':'result','conversation_id':psid,'result':'SUBAGENT-DONE'}), flush=True)\n",
                encoding="utf-8",
            )
            os.chmod(sub_bin, 0o755)
            live_snaps: list[dict[str, object]] = []
            prev_env = os.environ.get("FAKE_BRAIN")
            os.environ["FAKE_BRAIN"] = str(brain)
            try:
                runner_sub = build_agy_runner({
                    "agy_bin": str(sub_bin), "settings_path": str(sp), "brain_dir": str(brain),
                    "timeout_s": 10, "idle_timeout_s": 0.35, "watchdog_interval_s": 0.05,
                })
                res_sub = runner_sub("run sub", on_live=lambda snap: live_snaps.append(snap))
            finally:
                if prev_env is None:
                    os.environ.pop("FAKE_BRAIN", None)
                else:
                    os.environ["FAKE_BRAIN"] = prev_env
            self.assertEqual(res_sub["text"], "SUBAGENT-DONE")
            all_workers = [w for snap in live_snaps for w in (snap.get("live_workers") or [])]
            self.assertTrue(any(w.get("who") == "Frontend Migrator" and "mod_" in str(w.get("detail", "")) for w in all_workers))
            self.assertFalse(any(w.get("who") == "old-stale-sub" for w in all_workers))

            # Direct check: subagent completion via SYSTEM_MESSAGE marks state=done
            p_log = brain / "parent-conv-1" / ".system_generated" / "logs" / "transcript.jsonl"
            with p_log.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"type": "SYSTEM_MESSAGE", "content": "[Message] sender=child-sub-1 done"}) + "\n")
            workers_done, _, _ = collect_live_workers(
                brain, "parent-conv-1", turn_iso="2025-01-01T00:00:00Z", elapsed_s=12, main_step="✍️ Antwortet …",
            )
            sub_rows = [w for w in workers_done if w.get("kind") == "subagent"]
            self.assertEqual(len(sub_rows), 1)
            self.assertEqual(sub_rows[0]["state"], "done")

    def test_chat_parallel_threads_and_in_flight_dedup(self) -> None:
        import tempfile, threading
        from concurrent.futures import ThreadPoolExecutor
        from octo_chat import SlimChatDaemon
        from octo_store import OctoStore

        with tempfile.TemporaryDirectory() as td:
            store = OctoStore(db_path=str(pathlib.Path(td) / "octo.db"))
            store.set_doc("chat/m-a1", {"id": "m-a1", "thread_id": "th-a", "question": "q-a1", "status": "open", "created_at": "2026-01-01T00:00:01Z"})
            store.set_doc("chat/m-a2", {"id": "m-a2", "thread_id": "th-a", "question": "q-a2", "status": "open", "created_at": "2026-01-01T00:00:02Z"})
            store.set_doc("chat/m-b1", {"id": "m-b1", "thread_id": "th-b", "question": "q-b1", "status": "open", "created_at": "2026-01-01T00:00:03Z"})

            barrier = threading.Barrier(2, timeout=3.0)
            order: list[str] = []
            order_lock = threading.Lock()
            calls: dict[str, int] = {}

            def _runner(prompt: str) -> str:
                last_line = prompt.strip().splitlines()[-1]
                tag = "a2" if "q-a2" in last_line else ("a1" if "q-a1" in last_line else "b1")
                with order_lock:
                    calls[tag] = calls.get(tag, 0) + 1
                    order.append(f"start:{tag}")
                if tag in ("a1", "b1"):
                    barrier.wait()  # proves th-a and th-b run genuinely in parallel
                with order_lock:
                    order.append(f"end:{tag}")
                return f"ans-{tag}"

            daemon = SlimChatDaemon(store, runner=_runner, cfg={"mode": "readonly", "max_workers": 2})
            with ThreadPoolExecutor(max_workers=2) as pool:
                n1 = daemon.dispatch_open(pool)
                self.assertEqual(n1, 2)  # m-a1 + m-b1 dispatched; m-a2 held back (same thread th-a)
                n2 = daemon.dispatch_open(pool)
                self.assertEqual(n2, 0)  # in_flight prevents double-dispatch on fast re-poll
            # Pool drained -> m-a1 and m-b1 finished, now dispatch m-a2
            with ThreadPoolExecutor(max_workers=2) as pool:
                n3 = daemon.dispatch_open(pool)
                self.assertEqual(n3, 1)
            self.assertEqual(calls, {"a1": 1, "b1": 1, "a2": 1})
            self.assertLess(order.index("end:a1"), order.index("start:a2"))
            self.assertEqual(store.get_doc("chat/m-a1")["status"], "done")
            self.assertEqual(store.get_doc("chat/m-b1")["status"], "done")
            self.assertEqual(store.get_doc("chat/m-a2")["status"], "done")


if __name__ == "__main__":
    unittest.main()
