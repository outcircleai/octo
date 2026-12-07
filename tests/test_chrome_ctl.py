"""Unit tests for core/octo-chrome-ctl and VM Chrome extension background.js."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import io
import json
import pathlib
import shutil
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

REPO = pathlib.Path(__file__).resolve().parents[1]
CTL_PATH = REPO / "core" / "octo-chrome-ctl"
BG_JS = REPO / "modules" / "chrome-bridge" / "vm-extension" / "background.js"


def _load_ctl():
    loader = importlib.machinery.SourceFileLoader("octo_chrome_ctl_mod", str(CTL_PATH))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class TestChromeCtl(unittest.TestCase):
    def setUp(self):
        self.ctl = _load_ctl()

    def _run_main(self, argv: list[str], vm_res=None):
        buf = io.StringIO()
        with mock.patch("sys.argv", ["octo-chrome-ctl", *argv]):
            with mock.patch.object(self.ctl, "_vm_exec", return_value=vm_res) as vm_mock:
                with redirect_stdout(buf):
                    rc = self.ctl.main()
        return rc, buf.getvalue().strip(), vm_mock

    def test_upload_file_requires_path(self):
        rc, out, vm_mock = self._run_main(["upload-file"])
        self.assertEqual(rc, 1)
        self.assertIn("Dateipfad erforderlich", out)
        vm_mock.assert_not_called()

    def test_upload_file_missing_and_directory_and_symlink_loop_rejected(self):
        rc, out, vm_mock = self._run_main(["upload-file", "/tmp/definitely-missing-octo-file-12345.mp4"])
        self.assertEqual(rc, 1)
        self.assertIn("Datei nicht gefunden", out)
        vm_mock.assert_not_called()

        with tempfile.TemporaryDirectory() as td:
            rc, out, vm_mock = self._run_main(["upload-file", td])
            self.assertEqual(rc, 1)
            self.assertIn("Kein regulärer Dateipfad", json.loads(out)["error"])
            vm_mock.assert_not_called()

            loop_a = pathlib.Path(td) / "loop_a"
            loop_b = pathlib.Path(td) / "loop_b"
            loop_a.symlink_to(loop_b)
            loop_b.symlink_to(loop_a)
            rc, out, vm_mock = self._run_main(["upload-file", str(loop_a)])
            self.assertEqual(rc, 1)
            self.assertIn("Datei nicht gefunden", out)
            vm_mock.assert_not_called()

    def test_upload_file_blocks_sensitive_dirs_and_filenames(self):
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            blocked: list[pathlib.Path] = []
            # Sensitive directory segments (incl. Octo's own runtime secrets & browser profile)
            for dname, fname in (
                (".ssh", "authorized_keys"),
                (".docker", "config.json"),
                ("secrets", "oauth.json"),
                ("vm-extension", "vm_config.json"),
                ("vm-chrome-profile", "Cookies"),
            ):
                d = base / dname
                d.mkdir()
                f = d / fname
                f.write_text("dummy", encoding="utf-8")
                blocked.append(f)

            # Sensitive filename patterns
            for fname in (".env", ".netrc", "vm_config.json", "cert.pem", "store.p12", "client.pfx", "api_token.txt"):
                f = base / fname
                f.write_text("dummy", encoding="utf-8")
                blocked.append(f)

            # Symlink pointing to sensitive file must be resolved and blocked
            f_link = base / "innocent_video.mp4"
            f_link.symlink_to(base / ".env")
            blocked.append(f_link)

            for bad in blocked:
                rc, out, vm_mock = self._run_main(["upload-file", str(bad)])
                self.assertEqual(rc, 1, f"Expected block for {bad}, got {out}")
                self.assertIn("Sicherheits-Stopp", out, f"Missing security stop for {bad}")
                vm_mock.assert_not_called()

    def test_upload_file_regular_file_sends_resolved_path_and_selector(self):
        with tempfile.TemporaryDirectory() as td:
            media = pathlib.Path(td) / "demo..v2.mp4"
            media.write_bytes(b"mp4-bytes")
            rc, out, vm_mock = self._run_main(
                ["upload-file", str(media), "input[accept*='video']", "--tab", "42"],
                vm_res={"ok": True, "tab_id": 42, "uploaded": str(media.resolve())},
            )
            self.assertEqual(rc, 0)
            payload = vm_mock.call_args[0][0]
            self.assertEqual(payload["type"], "upload-file")
            self.assertEqual(payload["path"], str(media.resolve()))
            self.assertEqual(payload["selector"], "input[accept*='video']")
            self.assertEqual(payload["tab_id"], "42")
            parsed = json.loads(out)
            self.assertTrue(parsed["ok"])

    def test_upload_file_fails_closed_without_vm_bridge(self):
        with tempfile.TemporaryDirectory() as td:
            media = pathlib.Path(td) / "demo.mp4"
            media.write_bytes(b"mp4-bytes")
            rc, out, _ = self._run_main(["upload-file", str(media)], vm_res=None)
            self.assertEqual(rc, 1)
            parsed = json.loads(out)
            self.assertFalse(parsed["ok"])
            self.assertIn("VM-Chrome-Bridge nicht verbunden", parsed["error"])

    def test_vm_only_fails_closed_without_laptop_fallback(self):
        rc, out, _ = self._run_main(["tabs", "--vm-only"], vm_res=None)
        self.assertEqual(rc, 1)
        parsed = json.loads(out)
        self.assertFalse(parsed["ok"])
        self.assertIn("--vm-only", parsed["error"])


class TestVmExtensionBackgroundJs(unittest.TestCase):
    def test_background_js_syntax_and_guards(self):
        src = BG_JS.read_text(encoding="utf-8")
        self.assertIn("SENSITIVE_DIR_RX", src)
        self.assertIn("SENSITIVE_FILE_RX", src)
        self.assertIn("DOM.setFileInputFiles", src)
        self.assertIn("[contenteditable]:not([contenteditable='false'])", src)
        self.assertIn("VM-Chrome Befehl Timeout (18s)", src)
        self.assertIn("konnte nicht innerhalb 3s geschlossen werden", src)
        self.assertIn("fetchWithTimeout", src)
        self.assertIn("AbortController", src)
        self.assertIn("lastPollBeat", src)
        self.assertIn("periodInMinutes: 0.5", src)

        node = shutil.which("node")
        if node:
            chk = subprocess.run([node, "--check", str(BG_JS)], capture_output=True, text=True, check=False)
            self.assertEqual(chk.returncode, 0, f"node --check failed: {chk.stderr}")

            # Verify sensitive-path regexes, path traversal segment check, and fillValuesMatch in Node
            probe = r"""
const fs = require('fs');
const vm = require('vm');
const src = fs.readFileSync(process.argv[1], 'utf8');
const dirMatch = src.match(/const SENSITIVE_DIR_RX = (\/.+\/[a-z]*);/);
const fileMatch = src.match(/const SENSITIVE_FILE_RX = (\/.+\/[a-z]*);/);
const fnMatch = src.match(/function fillValuesMatch[\s\S]*?\n\}/);
if (!dirMatch || !fileMatch || !fnMatch) process.exit(2);
const dirRx = eval(dirMatch[1]);
const fileRx = eval(fileMatch[1]);
const blockedDirs = [
  '/tmp/.ssh/a', '/etc/passwd', '/home/you/.config/x', '/proc/self/environ',
  '/home/you/.local/share/octo/vm-extension/vm_config.json',
  '/home/you/.local/share/octo/vm-chrome-profile/Cookies',
  '/tmp/secrets/key.json', '/home/you/.docker/config.json'
];
for (const p of blockedDirs) if (!dirRx.test(p)) { console.error('dir not blocked:', p); process.exit(3); }
const blockedFiles = ['.env', '.env.local', '.netrc', 'vm_config.json', 'id_rsa', 'my_secret.json', 'priv.pem', 'auth.key', 'a.p12', 'b.pfx', 'api_token.txt'];
for (const f of blockedFiles) if (!fileRx.test(f)) { console.error('file not blocked:', f); process.exit(4); }
if (dirRx.test('/tmp/demo/clip..v2.mp4') || fileRx.test('clip..v2.mp4')) { console.error('false positive'); process.exit(5); }
if ('/tmp/demo/clip..v2.mp4'.split('/').includes('..')) { console.error('dotdot false positive'); process.exit(6); }
if (!'/tmp/../etc/passwd'.split('/').includes('..')) { console.error('dotdot missed'); process.exit(7); }
const sandbox = {};
vm.runInNewContext(fnMatch[0], sandbox);
if (!sandbox.fillValuesMatch('hello   world\n', 'hello world', '')) { console.error('fillValuesMatch ws failed'); process.exit(8); }
if (sandbox.fillValuesMatch('different', 'hello world', '')) { console.error('fillValuesMatch false match'); process.exit(9); }
console.log('OK');
"""
            res = subprocess.run([node, "-e", probe, str(BG_JS)], capture_output=True, text=True, check=False)
            self.assertEqual(res.returncode, 0, f"JS guard probe failed: {res.stderr} {res.stdout}")


class TestVmChromeBridgeReconnect(unittest.TestCase):
    def test_wait_extension_alive_succeeds_when_poll_arrives_during_grace_window(self):
        import threading
        import time

        bridge_path = REPO / "core" / "octo-vm-chrome-bridge"
        with tempfile.TemporaryDirectory() as td:
            env_patch = {
                "OCTO_CONFIG_DIR": td,
                "OCTO_VM_EXT_DIR": str(pathlib.Path(td) / "ext"),
            }
            with mock.patch.dict("os.environ", env_patch, clear=False):
                loader = importlib.machinery.SourceFileLoader("octo_vm_chrome_bridge_mod", str(bridge_path))
                spec = importlib.util.spec_from_loader(loader.name, loader)
                mod = importlib.util.module_from_spec(spec)
                loader.exec_module(mod)

                # Initially disconnected -> short wait returns False
                self.assertFalse(mod._wait_extension_alive(timeout_s=0.05))

                # Poll arrives mid-wait -> returns True promptly
                def _late_poll():
                    time.sleep(0.05)
                    mod._mark_extension_seen()

                t = threading.Thread(target=_late_poll, daemon=True)
                t.start()
                self.assertTrue(mod._wait_extension_alive(timeout_s=1.0))
                t.join(timeout=1.0)

                # Stale expiry: even if EXT_ONLINE_EV was previously set, old LAST_EXT_SEEN clears it and times out
                mod.LAST_EXT_SEEN = time.monotonic() - (mod.EXT_ALIVE_WINDOW_S + 5.0)
                mod.EXT_ONLINE_EV.set()
                self.assertFalse(mod._wait_extension_alive(timeout_s=0.05))


class TestConnectorCheckVmChrome(unittest.TestCase):
    def _load_checker(self):
        path = REPO / "core" / "octo-connector-check"
        loader = importlib.machinery.SourceFileLoader("octo_connector_check_mod", str(path))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)
        return mod

    def test_vm_chrome_portal_logged_in_and_closes_tab(self):
        mod = self._load_checker()
        calls = []

        def fake_ctl(*args, **kwargs):
            calls.append(args)
            if args[0] == "open":
                return {"ok": True, "tab": {"id": 777}}
            if args[0] == "snapshot":
                return {"ok": True, "snapshot": {"url": "https://portal.example.org/app", "title": "Portal App", "text": "Inbox ready", "elements": []}}
            if args[0] == "close":
                return {"ok": True}
            raise AssertionError(f"unexpected call {args}")

        with mock.patch.object(mod, "_run_chrome_ctl", side_effect=fake_ctl):
            st, detail = mod._check_vm_chrome_portal({
                "id": "demo",
                "check_url": "https://portal.example.org/app",
                "logged_in_markers": ["inbox"],
                "wait_s": 0,
            })
        self.assertEqual(st, "green")
        self.assertIn("Ping OK", detail)
        self.assertEqual([c[0] for c in calls], ["open", "snapshot", "close"])

    def test_vm_chrome_portal_login_redirect_marks_red_and_closes_tab(self):
        mod = self._load_checker()
        calls = []

        def fake_ctl(*args, **kwargs):
            calls.append(args)
            if args[0] == "open":
                return {"ok": True, "tab": {"id": 888}}
            if args[0] == "snapshot":
                return {"ok": True, "snapshot": {"url": "https://portal.example.org/login?next=/app", "title": "Sign In", "text": "Sign in", "elements": []}}
            if args[0] == "close":
                return {"ok": True}
            raise AssertionError(f"unexpected call {args}")

        with mock.patch.object(mod, "_run_chrome_ctl", side_effect=fake_ctl):
            st, detail = mod._check_vm_chrome_portal({
                "id": "demo",
                "check_url": "https://portal.example.org/app",
                "wait_s": 0,
            })
        self.assertEqual(st, "red")
        self.assertIn("Login abgelaufen", detail)
        self.assertEqual([c[0] for c in calls], ["open", "snapshot", "close"])

    def test_vm_chrome_portal_bridge_offline_marks_yellow(self):
        mod = self._load_checker()
        with mock.patch.object(mod, "_run_chrome_ctl", return_value={"ok": False, "error": "VM-Chrome-Bridge nicht verbunden (--vm-only)"}):
            st, detail = mod._check_vm_chrome_portal({
                "id": "demo",
                "check_url": "https://portal.example.org/app",
                "wait_s": 0,
            })
        self.assertEqual(st, "yellow")
        self.assertIn("Bridge offline", detail)

    def test_vm_chrome_portal_markers_and_empty_url_fail_closed(self):
        mod = self._load_checker()

        # Both in_markers and out_markers set, neither matches (e.g. blank/500/captcha) -> red
        def fake_blank(*args, **kwargs):
            if args[0] == "open":
                return {"ok": True, "tab": {"id": 901}}
            if args[0] == "snapshot":
                return {"ok": True, "snapshot": {"url": "https://portal.example.org/app", "title": "Error", "text": "Service Unavailable", "elements": []}}
            return {"ok": True}

        with mock.patch.object(mod, "_run_chrome_ctl", side_effect=fake_blank):
            st, _ = mod._check_vm_chrome_portal({
                "id": "demo",
                "check_url": "https://portal.example.org/app",
                "logged_in_markers": ["inbox"],
                "logged_out_markers": ["log in"],
                "wait_s": 0,
            })
        self.assertEqual(st, "red")

        # Only logged_out_markers set and matches -> red
        def fake_logged_out(*args, **kwargs):
            if args[0] == "open":
                return {"ok": True, "tab": {"id": 902}}
            if args[0] == "snapshot":
                return {"ok": True, "snapshot": {"url": "https://portal.example.org/app", "title": "Welcome", "text": "Please Log In", "elements": []}}
            return {"ok": True}

        with mock.patch.object(mod, "_run_chrome_ctl", side_effect=fake_logged_out):
            st, _ = mod._check_vm_chrome_portal({
                "id": "demo",
                "check_url": "https://portal.example.org/app",
                "logged_out_markers": ["log in"],
                "wait_s": 0,
            })
        self.assertEqual(st, "red")

        # Empty/non-https snapshot URL -> red
        def fake_empty_url(*args, **kwargs):
            if args[0] == "open":
                return {"ok": True, "tab": {"id": 903}}
            if args[0] == "snapshot":
                return {"ok": True, "snapshot": {"url": "about:blank", "title": "", "text": "", "elements": []}}
            return {"ok": True}

        with mock.patch.object(mod, "_run_chrome_ctl", side_effect=fake_empty_url):
            st, _ = mod._check_vm_chrome_portal({
                "id": "demo",
                "check_url": "https://portal.example.org/app",
                "wait_s": 0,
            })
        self.assertEqual(st, "red")

        # Snapshot error (e.g. allowlist redirect) still closes the tab
        calls = []

        def fake_snap_err(*args, **kwargs):
            calls.append(args)
            if args[0] == "open":
                return {"ok": True, "tab": {"id": 904}}
            if args[0] == "snapshot":
                return {"ok": False, "error": "Aktiver Tab nicht auf Allowlist (https://auth.other.example/login)"}
            return {"ok": True}

        with mock.patch.object(mod, "_run_chrome_ctl", side_effect=fake_snap_err):
            st, _ = mod._check_vm_chrome_portal({
                "id": "demo",
                "check_url": "https://portal.example.org/app",
                "wait_s": 0,
            })
        self.assertEqual(st, "red")
        self.assertEqual([c[0] for c in calls], ["open", "snapshot", "close"])


if __name__ == "__main__":
    unittest.main()
