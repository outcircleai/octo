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
        self.assertIn("BISHERIGER VERLAUF:", seen_calls[2]["prompt"])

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
        self.assertIn("Jetzt laufen", persona_txt)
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
        # Daemon persists tool-only stream_steps on done
        self.store.set_doc("chat", "m-steps", {"question": "Run", "thread_id": "default", "status": "open", "created_at": "2026-12-16T12:11:00Z"})
        daemon = octo_chat.SlimChatDaemon(
            self.store,
            runner=lambda p, **kw: {"text": "Fertig", "session_id": "s1", "steps": ["🟣 Denkt nach …", "⚙️ Check", "✍️ Antwortet …"], "cancelled": False, "blocked": None},
            cfg={"mode": "agent"},
        )
        self.assertEqual(daemon.poll_once(), ["DONE"])
        doc = self.store.get_doc("chat", "m-steps")
        self.assertEqual(doc["stream_steps"], ["⚙️ Check"])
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


if __name__ == "__main__":
    unittest.main()
