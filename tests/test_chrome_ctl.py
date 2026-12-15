"""Unit and localhost-HTTP integration tests for VM Chrome Bridge, extension, CLI, and connector check."""
from __future__ import annotations

import http.client
import importlib.machinery
import importlib.util
import io
import json
import pathlib
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from unittest import mock

REPO = pathlib.Path(__file__).resolve().parents[1]
CTL_PATH = REPO / "core" / "octo-chrome-ctl"
BRIDGE_PATH = REPO / "core" / "octo-vm-chrome-bridge"
RUN_PATH = REPO / "core" / "octo-chrome-run"
CHECKER_PATH = REPO / "core" / "octo-connector-check"
BG_JS = REPO / "modules" / "chrome-bridge" / "vm-extension" / "background.js"


def _find_node() -> str | None:
    found = shutil.which("node")
    if found:
        return found
    nvm_base = pathlib.Path.home() / ".nvm" / "versions" / "node"
    if nvm_base.is_dir():
        cands = sorted(nvm_base.glob("*/bin/node"), reverse=True)
        if cands:
            return str(cands[0])
    return None


def _load_mod(name: str, path: pathlib.Path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class TestChromeCtl(unittest.TestCase):
    def setUp(self):
        self.ctl = _load_mod("octo_chrome_ctl_mod", CTL_PATH)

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
            for dname, fname in (
                (".ssh", "authorized_keys"),
                (".docker", "config.json"),
                (".git", "config"),
                ("secrets", "oauth.json"),
                ("vm-extension", "vm_config.json"),
                ("vm-chrome-profile", "Cookies"),
                ("browser-profiles", "Cookies"),
            ):
                d = base / dname
                d.mkdir()
                f = d / fname
                f.write_text("dummy", encoding="utf-8")
                blocked.append(f)

            for fname in (".env", ".netrc", ".npmrc", ".bash_history", "vm_config.json", "cert.pem", "store.p12", "client.pfx", "api_token.txt"):
                f = base / fname
                f.write_text("dummy", encoding="utf-8")
                blocked.append(f)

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

    def test_flags_background_readonly_allow_approved_and_invalid_positional_tab(self):
        rc, _, vm_mock = self._run_main(["open", "https://example.org", "--background", "--vm-only"], vm_res={"ok": True})
        self.assertEqual(rc, 0)
        self.assertEqual(vm_mock.call_args[0][0], {"type": "open", "url": "https://example.org", "background": True})

        rc, _, vm_mock = self._run_main(["snapshot", "--tab", "55", "--readonly", "--vm-only"], vm_res={"ok": True})
        self.assertEqual(rc, 0)
        self.assertEqual(vm_mock.call_args[0][0], {"type": "snapshot", "tab_id": "55", "readonly": True})

        rc, _, vm_mock = self._run_main(["native-click-text", "Post", "--tab", "55", "--allow-approved-action", "--vm-only"], vm_res={"ok": True})
        self.assertEqual(rc, 0)
        self.assertEqual(vm_mock.call_args[0][0]["allow_approved_action"], True)

        rc, out, vm_mock = self._run_main(["snapshot", "not-a-tab-id", "--vm-only"], vm_res={"ok": True})
        self.assertEqual(rc, 1)
        self.assertIn("Ungültige Tab-ID", out)
        vm_mock.assert_not_called()

        rc, out, vm_mock = self._run_main(["stop", "--vm-only"], vm_res={"ok": True})
        self.assertEqual(rc, 1)
        vm_mock.assert_not_called()

    def test_chrome_run_not_aus_fails_closed_without_config(self):
        cr = _load_mod("octo_chrome_run_mod", RUN_PATH)
        with tempfile.TemporaryDirectory() as td:
            missing_cfg = pathlib.Path(td) / "missing.json"
            with mock.patch.dict("os.environ", {"OCTO_CONFIG": str(missing_cfg)}):
                stopped, reason = cr._check_emergency_stop()
        self.assertTrue(stopped)
        self.assertIn("Fail-closed", reason)


class TestVmExtensionBackgroundJs(unittest.TestCase):
    def test_background_js_syntax_and_behavior(self):
        src = BG_JS.read_text(encoding="utf-8")
        for needle in (
            "NEVER_ALLOW_RX",
            "HARD_BOUNDARY_RX",
            "SENSITIVE_DIR_RX",
            "SENSITIVE_FILE_RX",
            "DOM.setFileInputFiles",
            "[contenteditable]:not([contenteditable='false'])",
            "VM-Chrome Befehl Timeout (18s)",
            "konnte nicht innerhalb 4s geschlossen werden",
            "fetchWithTimeout",
            "AbortController",
            "lastPollBeat",
            "periodInMinutes: 0.5",
            "ensureTabAllowed",
            "MANAGED_TABS",
            "cmdInFlight",
        ):
            self.assertIn(needle, src)
        self.assertNotIn("msg-s-message-list-content", src)

        node = _find_node()
        self.assertIsNotNone(node, "Node.js is required to execute background.js behavioral tests")

        chk = subprocess.run([node, "--check", str(BG_JS)], capture_output=True, text=True, check=False)
        self.assertEqual(chk.returncode, 0, f"node --check failed: {chk.stderr}")

        probe = r"""
const fs = require('fs');
const vm = require('vm');
const assert = require('assert');
const src = fs.readFileSync(process.argv[1], 'utf8');

// Load full background.js in a sandboxed mock Chrome extension runtime
const tabsState = new Map([
  [10, { id: 10, active: true, title: 'Private Bank', url: 'https://bank.private.example/account' }],
  [20, { id: 20, active: false, title: 'Example', url: 'https://example.org/app' }],
]);
let nextTabId = 30;
let lastCreatedOpts = null;
let lastRemovedId = null;
let execCalls = [];
let redirectAfterClick = false;
let dbgAttached = false;
let dbgCmds = [];

const chromeMock = {
  runtime: {
    getURL: () => 'chrome-extension://test/vm_config.json',
    onStartup: { addListener: () => {} },
    onInstalled: { addListener: () => {} },
  },
  alarms: {
    create: () => {},
    onAlarm: { addListener: () => {} },
  },
  tabs: {
    onRemoved: { addListener: () => {} },
    query: async (q) => {
      const all = Array.from(tabsState.values());
      if (q && q.active) return all.filter((t) => t.active);
      return all;
    },
    get: async (id) => {
      if (!tabsState.has(id)) throw new Error('No tab with id: ' + id);
      return tabsState.get(id);
    },
    create: async (opts) => {
      lastCreatedOpts = opts;
      const id = nextTabId++;
      const t = { id, active: Boolean(opts.active), title: 'Opened', url: opts.url };
      tabsState.set(id, t);
      return t;
    },
    update: async (id, upd) => {
      const t = tabsState.get(id);
      Object.assign(t, upd);
      return t;
    },
    remove: async (id) => {
      lastRemovedId = id;
      tabsState.delete(id);
    },
  },
  scripting: {
    executeScript: async ({ target, func, args }) => {
      execCalls.push({ tabId: target.tabId, fnName: func.name, args });
      if (func.name === 'domActionFn' && redirectAfterClick) {
        tabsState.set(target.tabId, { id: target.tabId, active: true, title: 'Off', url: 'https://evil.other.example/login' });
        return [{ result: { ok: true, steps: [{ ok: true, clicked: 'Link' }] } }];
      }
      if (func.name === 'domFindCenterFn') {
        const yCoord = dbgAttached ? 612 : 650;
        return [{ result: { ok: true, x: 380, y: yCoord, label: 'Post' } }];
      }
      if (func.name === 'domSnapshotFn') {
        return [{ result: { url: tabsState.get(target.tabId).url, title: 'OK', headings: [], elements: [], text: 'hi' } }];
      }
      return [{ result: { ok: true, steps: [] } }];
    },
  },
  debugger: {
    attach: async () => { dbgAttached = true; },
    detach: async () => { dbgAttached = false; },
    sendCommand: async (_dbg, method, params) => { dbgCmds.push({ method, params }); return {}; },
  },
};

const ctx = {
  chrome: chromeMock,
  fetch: async () => ({ ok: false, status: 500 }),
  AbortController,
  URL,
  CSS: { escape: (s) => s },
  setTimeout,
  clearTimeout,
  console,
  Date,
  Set,
  Map,
  RegExp,
  Array,
  Object,
  String,
  Number,
  Boolean,
  Promise,
  Math,
  JSON,
};
vm.createContext(ctx);
vm.runInContext(src, ctx);
const exports = vm.runInContext(`
  CFG.allowlist = ['example.org', 'linkedin.com'];
  ({
    isHostAllowed, handleCmd, domActionFn, domFindCenterFn, domSnapshotFn,
    NEVER_ALLOW_RX, HARD_BOUNDARY_RX, SENSITIVE_DIR_RX, SENSITIVE_FILE_RX, fillValuesMatch,
  });
`, ctx);

(async () => {
  // 1) isHostAllowed strict HTTPS + subdomain check
  assert.strictEqual(exports.isHostAllowed('https://example.org/x'), true);
  assert.strictEqual(exports.isHostAllowed('https://www.linkedin.com/messaging/'), true);
  assert.strictEqual(exports.isHostAllowed('http://example.org/x'), false);
  assert.strictEqual(exports.isHostAllowed('file:///etc/passwd'), false);
  assert.strictEqual(exports.isHostAllowed('javascript:alert(1)'), false);
  assert.strictEqual(exports.isHostAllowed('https://evil-linkedin.com/'), false);
  assert.strictEqual(exports.isHostAllowed('https://accounts.google.com/'), false);

  // 2) tabs filters non-allowlisted tabs (zero leakage of private bank URL)
  const tabsRes = await exports.handleCmd({ type: 'tabs' });
  assert.strictEqual(tabsRes.ok, true);
  assert.strictEqual(tabsRes.tabs.length, 1);
  assert.strictEqual(tabsRes.tabs[0].id, 20);
  assert.strictEqual(tabsRes.hidden_count, 1);

  // 3) resolveTab fails closed when explicit tab_id is missing (NEVER closes active tab 10!)
  lastRemovedId = null;
  const closeGone = await exports.handleCmd({ type: 'close', tab_id: 9999 });
  assert.strictEqual(closeGone.ok, false);
  assert.strictEqual(lastRemovedId, null);

  // 4) close on non-allowlisted non-managed active tab is REFUSED
  const closePrivate = await exports.handleCmd({ type: 'close' });
  assert.strictEqual(closePrivate.ok, false);
  assert.strictEqual(lastRemovedId, null);

  // 5) open --background creates inactive tab; closing managed tab after off-allowlist redirect succeeds
  const openRes = await exports.handleCmd({ type: 'open', url: 'https://example.org/start', background: true });
  assert.strictEqual(openRes.ok, true);
  assert.strictEqual(lastCreatedOpts.active, false);
  const managedId = openRes.tab.id;
  tabsState.set(managedId, { id: managedId, active: false, title: 'Auth', url: 'https://accounts.google.com/v3/signin' });
  const closeManaged = await exports.handleCmd({ type: 'close', tab_id: managedId });
  assert.strictEqual(closeManaged.ok, true);
  assert.strictEqual(lastRemovedId, managedId);

  // 6) snapshot --readonly forwards readonly=true
  execCalls = [];
  const snapRes = await exports.handleCmd({ type: 'snapshot', tab_id: 20, readonly: true });
  assert.strictEqual(snapRes.ok, true);
  assert.strictEqual(execCalls[0].args[0], true);

  // 7) Redirect TOCTOU after click: post-action ensureTabAllowed fails closed before post-click snapshot
  execCalls = [];
  redirectAfterClick = true;
  const redirRes = await exports.handleCmd({ type: 'click', tab_id: 20, id: 'o1' });
  assert.strictEqual(redirRes.ok, false);
  assert.ok(redirRes.error.includes('Allowlist'));
  assert.strictEqual(execCalls.filter((c) => c.fnName === 'domSnapshotFn').length, 0);
  redirectAfterClick = false;
  tabsState.set(20, { id: 20, active: false, title: 'Example', url: 'https://example.org/app' });

  // 8) 2-Tier boundary regex + DOM bypass checks (icon+aria-label, child span inside Pay button, input value=Delete, Space/Enter press)
  const makeEl = (opts) => ({
    tagName: (opts.tag || 'BUTTON').toUpperCase(),
    innerText: opts.innerText || '',
    textContent: opts.textContent || opts.innerText || '',
    attrs: opts.attrs || {},
    form: opts.form || null,
    getAttribute(k) { return this.attrs[k] || ''; },
    closest(sel) { return opts.ancestor || null; },
    getBoundingClientRect() { return { left: 10, top: 10, width: 100, height: 30 }; },
    scrollIntoView() {},
    focus() {},
    click() { this.clicked = true; },
    dispatchEvent() {},
    querySelectorAll() { return []; },
  });

  const runAction = (el, act, allowApproved) => {
    const domCtx = {
      CSS: { escape: (s) => s },
      document: {
        body: el,
        activeElement: el,
        querySelector: () => el,
        querySelectorAll: () => [],
      },
      window: { scrollBy() {} },
      PointerEvent: class { constructor(t) { this.t = t; } },
      MouseEvent: class { constructor(t) { this.t = t; } },
      KeyboardEvent: class { constructor(t) { this.t = t; } },
      Event: class { constructor(t) { this.t = t; } },
      InputEvent: class { constructor(t) { this.t = t; } },
      FocusEvent: class { constructor(t) { this.t = t; } },
      RegExp, String, Number, Boolean, Set, Array,
    };
    vm.createContext(domCtx);
    const fn = vm.runInContext(`(${exports.domActionFn.toString()})`, domCtx);
    return fn([act], exports.HARD_BOUNDARY_RX.source, exports.NEVER_ALLOW_RX.source, allowApproved);
  };

  // Icon button with aria-label="Delete account" -> ALWAYS blocked even with allowApproved=true
  const iconDel = makeEl({ innerText: '→', attrs: { 'aria-label': 'Delete account' } });
  assert.strictEqual(runAction(iconDel, { type: 'click', id: 'o1' }, false).ok, false);
  assert.strictEqual(runAction(iconDel, { type: 'click', id: 'o1' }, true).ok, false);

  // Child <span> "$49" inside <button>Pay $49</button> -> blocked via ancestor
  const payBtn = makeEl({ innerText: 'Pay $49' });
  const spanChild = makeEl({ tag: 'SPAN', innerText: '$49', ancestor: payBtn });
  assert.strictEqual(runAction(spanChild, { type: 'click', id: 'o1' }, true).ok, false);

  // English "Send" / "Post" / "Approve" -> blocked by default; Post/Approve unlocked ONLY when allowApproved=true
  const sendBtn = makeEl({ innerText: 'Send' });
  assert.strictEqual(runAction(sendBtn, { type: 'click', id: 'o1' }, false).ok, false);
  const postBtn = makeEl({ innerText: 'Post' });
  assert.strictEqual(runAction(postBtn, { type: 'click', id: 'o1' }, false).ok, false);
  assert.strictEqual(runAction(postBtn, { type: 'click', id: 'o1' }, true).ok, true);
  const approveBtn = makeEl({ innerText: 'Approve' });
  assert.strictEqual(runAction(approveBtn, { type: 'click', id: 'o1' }, false).ok, false);
  assert.strictEqual(runAction(approveBtn, { type: 'click', id: 'o1' }, true).ok, true);

  // Space on Delete button -> blocked; Enter inside dialog with Send button -> blocked
  assert.strictEqual(runAction(iconDel, { type: 'press', id: 'o1', key: ' ' }, false).ok, false);
  const dialog = { querySelectorAll: () => [sendBtn] };
  const inputInDialog = makeEl({ tag: 'INPUT', innerText: '', ancestor: dialog });
  assert.strictEqual(runAction(inputInDialog, { type: 'press', id: 'o1', key: 'Enter' }, false).ok, false);

  // OTP / 2FA / CVV / camelCase / aria-label / placeholder blocked on fill
  for (const attrs of [
    { autocomplete: 'one-time-code' },
    { name: 'card_cvv' },
    { name: 'userPassword' },
    { id: 'otpCode' },
    { name: 'cvvNumber' },
    { id: 'verificationCode' },
    { name: 'userPin' },
    { id: 'pinCode' },
    { 'aria-label': 'Enter PIN' },
    { placeholder: '2FA Security Code' },
  ]) {
    const sens = makeEl({ tag: 'INPUT', attrs });
    assert.strictEqual(runAction(sens, { type: 'fill', id: 'o1', value: '123456' }, false).ok, false, 'Sensitive field not blocked: ' + JSON.stringify(attrs));
  }
  // Ensure benign words containing 'pin' (shipping/recipient) are NOT falsely blocked
  const shipInput = makeEl({ tag: 'INPUT', attrs: { name: 'shippingCity', id: 'recipientName' } });
  shipInput.value = '';
  assert.strictEqual(runAction(shipInput, { type: 'fill', id: 'o1', value: 'Berlin' }, false).ok, true);

  // Descendant icon <svg aria-label="Delete"> and <img alt="Pay"> inside empty <button> -> ALWAYS blocked
  const iconChildSvg = { getAttribute: (k) => (k === 'aria-label' ? 'Delete' : '') };
  const btnWithSvg = makeEl({ innerText: '', textContent: '' });
  btnWithSvg.querySelectorAll = () => [iconChildSvg];
  assert.strictEqual(runAction(btnWithSvg, { type: 'click', id: 'o1' }, true).ok, false);

  const iconChildImg = { getAttribute: (k) => (k === 'alt' ? 'Pay' : '') };
  const btnWithImg = makeEl({ innerText: '', textContent: '' });
  btnWithImg.querySelectorAll = () => [iconChildImg];
  assert.strictEqual(runAction(btnWithImg, { type: 'click', id: 'o1' }, true).ok, false);

  // Multi-line inbox conversation row (div > 80 chars) with customer snippet mentioning "send/connect/confirm" -> ALLOWED
  const inboxRow = makeEl({
    tag: 'DIV',
    innerText: 'Jane Doe\n14:22\nHappy to connect! Can you send the demo and confirm next steps for our team please?',
  });
  assert.strictEqual(runAction(inboxRow, { type: 'click', id: 'o1' }, false).ok, true);

  // domFindCenterFn blocks <input type="submit" value="Delete"> and child span inside Pay button
  const runCenter = (el, byText, target, allowApproved) => {
    const domCtx = {
      CSS: { escape: (s) => s },
      document: {
        querySelector: () => el,
        querySelectorAll: (sel) => (sel.includes('span') ? [el] : []),
      },
      RegExp, String, Number, Boolean, Set, Math,
    };
    vm.createContext(domCtx);
    const fn = vm.runInContext(`(${exports.domFindCenterFn.toString()})`, domCtx);
    return fn(target, byText, exports.HARD_BOUNDARY_RX.source, exports.NEVER_ALLOW_RX.source, allowApproved);
  };
  const submitDel = makeEl({ tag: 'INPUT', attrs: { type: 'submit', value: 'Delete' } });
  assert.strictEqual(runCenter(submitDel, false, 'o1', true).ok, false);
  assert.strictEqual(runCenter(spanChild, true, '$49', true).ok, false);

  // domSnapshotFn readonly=true does NOT mutate data-octo-id AND preserves <main> scoping (no navbar/floating-chat leak)
  let mutatedAttr = false;
  const snapEl = {
    tagName: 'BUTTON',
    innerText: 'New project',
    isContentEditable: false,
    getAttribute: () => '',
    setAttribute: (k) => { if (k === 'data-octo-id') mutatedAttr = true; },
    getBoundingClientRect: () => ({ left: 0, top: 10, bottom: 40, width: 100, height: 30 }),
  };
  const snapDom = {
    location: { href: 'https://flow.google.com/u/1/', hostname: 'flow.google.com' },
    window: { innerHeight: 900 },
    document: {
      title: 'Flow',
      body: { innerText: 'GLOBAL NAVBAR FLOATING CHAT New project' },
      querySelector: (sel) => (sel === 'main' ? { innerText: 'MAIN ONLY New project' } : null),
      querySelectorAll: (sel) => (sel.startsWith('a, button') ? [snapEl] : []),
    },
    Array, String, Boolean,
  };
  vm.createContext(snapDom);
  const snapFn = vm.runInContext(`(${exports.domSnapshotFn.toString()})`, snapDom);
  const roOut = snapFn(true);
  assert.strictEqual(mutatedAttr, false, 'readonly snapshot must NOT mutate DOM attributes');
  assert.strictEqual(roOut.elements[0].label, 'New project');
  assert.strictEqual(roOut.text, 'MAIN ONLY New project');

  // ARIA combobox/option/radio/checkbox/switch snapshot metadata + byText native-click & security boundary
  let capturedSnapSel = '';
  const ariaOpt = {
    tagName: 'DIV',
    innerText: 'Freemium',
    isContentEditable: false,
    getAttribute: (k) => ({ role: 'option', 'aria-selected': 'true' }[k] || ''),
    setAttribute: () => {},
    getBoundingClientRect: () => ({ left: 10, top: 20, bottom: 50, width: 120, height: 30 }),
  };
  const ariaRadio = {
    tagName: 'DIV',
    innerText: 'Software',
    isContentEditable: false,
    getAttribute: (k) => ({ role: 'radio', 'aria-checked': 'true' }[k] || ''),
    setAttribute: () => {},
    getBoundingClientRect: () => ({ left: 10, top: 60, bottom: 90, width: 120, height: 30 }),
  };
  const ariaSnapDom = {
    location: { href: 'https://example.com/form', hostname: 'example.com' },
    window: { innerHeight: 900 },
    document: {
      title: 'Form',
      body: { innerText: 'Freemium Software' },
      querySelector: () => null,
      querySelectorAll: (sel) => {
        if (sel.includes("[role='option']")) { capturedSnapSel = sel; return [ariaOpt, ariaRadio]; }
        return [];
      },
    },
    Array, String, Boolean,
  };
  vm.createContext(ariaSnapDom);
  const ariaSnapOut = vm.runInContext(`(${exports.domSnapshotFn.toString()})`, ariaSnapDom)(true);
  for (const r of ["combobox", "option", "listbox", "radio", "checkbox", "switch"]) {
    assert.ok(capturedSnapSel.includes(`[role='${r}']`), 'snapshot selector missing role=' + r);
  }
  assert.strictEqual(ariaSnapOut.elements[0].role, 'option');
  assert.strictEqual(ariaSnapOut.elements[0].checked, true);
  assert.strictEqual(ariaSnapOut.elements[1].role, 'radio');
  assert.strictEqual(ariaSnapOut.elements[1].checked, true);

  const safeOptEl = makeEl({ tag: 'DIV', innerText: 'Freemium', attrs: { role: 'option' } });
  const dangerOptEl = makeEl({ tag: 'DIV', innerText: 'Delete account', attrs: { role: 'option' } });
  const runOptCenter = (el, text, allowApproved) => {
    const domCtx = {
      CSS: { escape: (s) => String(s) },
      document: {
        querySelector: () => null,
        querySelectorAll: (sel) => (sel.includes("[role='option']") ? [el] : []),
      },
      RegExp, String, Number, Boolean, Set, Math,
    };
    vm.createContext(domCtx);
    return vm.runInContext(`(${exports.domFindCenterFn.toString()})`, domCtx)(
      text, true, exports.HARD_BOUNDARY_RX.source, exports.NEVER_ALLOW_RX.source, allowApproved
    );
  };
  assert.strictEqual(runOptCenter(safeOptEl, 'Freemium', false).ok, true);
  assert.strictEqual(runOptCenter(dangerOptEl, 'Delete account', true).ok, false);

  // domActionFn press ArrowDown dispatches keyCode 40
  const dispatchedKeys = [];
  const keyTarget = makeEl({ tag: 'INPUT', attrs: { role: 'combobox' } });
  keyTarget.focus = () => {};
  keyTarget.dispatchEvent = (ev) => { dispatchedKeys.push(ev); };
  const pressCtx = {
    CSS: { escape: (s) => String(s) },
    KeyboardEvent: function(type, init) { this.type = type; Object.assign(this, init); },
    document: { activeElement: keyTarget, body: keyTarget, querySelector: () => keyTarget, querySelectorAll: () => [] },
    RegExp, String, Number, Boolean, Set,
  };
  vm.createContext(pressCtx);
  const pressRes = vm.runInContext(`(${exports.domActionFn.toString()})`, pressCtx)(
    [{ type: 'press', key: 'ArrowDown', id: 'o1' }],
    exports.HARD_BOUNDARY_RX.source, exports.NEVER_ALLOW_RX.source, false
  );
  assert.strictEqual(pressRes.ok, true);
  assert.strictEqual(dispatchedKeys[0].keyCode, 40);

  // Sensitive upload path regexes + fillValuesMatch
  for (const p of ['/tmp/.ssh/a', '/etc/passwd', '/srv/octo/browser-profiles/portal/Cookies', '/tmp/.git/config']) {
    assert.strictEqual(exports.SENSITIVE_DIR_RX.test(p), true, 'dir not blocked: ' + p);
  }
  for (const f of ['.env', '.npmrc', '.bash_history', 'vm_config.json', 'priv.pem', 'api_token.txt']) {
    assert.strictEqual(exports.SENSITIVE_FILE_RX.test(f), true, 'file not blocked: ' + f);
  }
  assert.strictEqual(exports.fillValuesMatch('hello   world\n', 'hello world', ''), true);
  assert.strictEqual(exports.fillValuesMatch('different', 'hello world', ''), false);

  // 9) native-click re-measures center coords AFTER debugger.attach so infobar/reflow shift cannot miss the button
  execCalls = [];
  dbgCmds = [];
  dbgAttached = false;
  const ncRes = await exports.handleCmd({ type: 'native-click', tab_id: 20, id: 'o26', allow_approved_action: true });
  assert.strictEqual(ncRes.ok, true);
  assert.strictEqual(execCalls.filter((c) => c.fnName === 'domFindCenterFn').length, 2, 'must re-query center after attach');
  const mouseEvents = dbgCmds.filter((c) => c.method === 'Input.dispatchMouseEvent');
  assert.strictEqual(mouseEvents.length, 3);
  assert.ok(mouseEvents.every((e) => e.params.x === 380 && e.params.y === 612), 'must click post-attach shifted y=612, not pre-attach y=650');
  assert.strictEqual(ncRes.steps[0].y, 612);
  assert.strictEqual(dbgAttached, false);

  console.log('OK');
})().catch((e) => { console.error(e); process.exit(1); });
"""
        res = subprocess.run([node, "-e", probe, str(BG_JS)], capture_output=True, text=True, check=False)
        self.assertEqual(res.returncode, 0, f"JS behavioral probe failed:\nSTDOUT: {res.stdout}\nSTDERR: {res.stderr}")


class TestVmChromeBridgeHttp(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.cfg_dir = pathlib.Path(self.td.name) / "cfg"
        self.ext_dir = pathlib.Path(self.td.name) / "ext"
        self.cfg_dir.mkdir()
        self.env_patch = mock.patch.dict(
            "os.environ",
            {"OCTO_CONFIG_DIR": str(self.cfg_dir), "OCTO_VM_EXT_DIR": str(self.ext_dir)},
            clear=False,
        )
        self.env_patch.start()
        self.bridge = _load_mod(f"octo_vm_chrome_bridge_test_{id(self)}", BRIDGE_PATH)
        self.bridge.POLL_WAIT_S = 0.25
        self.bridge.EXEC_RECONNECT_WAIT_S = 1.0
        self.bridge.EXEC_TIMEOUT_S = 2.0
        self.srv = self.bridge.BridgeServer(("127.0.0.1", 0), self.bridge.Handler)
        self.port = self.srv.server_address[1]
        self.srv_thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.srv_thread.start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.env_patch.stop()
        self.td.cleanup()

    def _req(self, method: str, path: str, body: dict | bytes | None = None, headers: dict | None = None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        hdrs = dict(headers or {})
        raw = b""
        if isinstance(body, dict):
            raw = json.dumps(body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        elif isinstance(body, bytes):
            raw = body
        conn.request(method, path, body=raw if body is not None else None, headers=hdrs)
        resp = conn.getresponse()
        data = resp.read().decode("utf-8", errors="replace")
        hdr_map = {k.lower(): v for k, v in resp.getheaders()}
        conn.close()
        return resp.status, hdr_map, data

    def test_host_origin_cors_auth_and_payload_limits(self):
        # 1) Valid /health has NO wildcard CORS header
        st, hdrs, raw = self._req("GET", "/health")
        self.assertEqual(st, 200)
        self.assertNotIn("access-control-allow-origin", hdrs)
        self.assertFalse(json.loads(raw)["extension_connected"])

        # 2) DNS rebinding Host rejected
        st, _, _ = self._req("GET", "/health", headers={"Host": "evil.example:8792"})
        self.assertEqual(st, 403)

        # 3) Cross-origin web page Origin rejected on /health and /exec
        st, _, _ = self._req("GET", "/health", headers={"Origin": "https://tracker.example"})
        self.assertEqual(st, 403)

        # 4) OPTIONS rejected (no CORS preflight)
        st, _, _ = self._req("OPTIONS", "/exec")
        self.assertEqual(st, 405)

        # 5) Missing/bad auth -> 401
        st, _, _ = self._req("POST", "/exec", body={"type": "tabs"}, headers={"X-Octo-VM-Token": "wrong"})
        self.assertEqual(st, 401)

        # 6) Malformed JSON -> 400
        st, _, _ = self._req("POST", "/poll", body=b"{bad-json", headers={"X-Octo-VM-Token": self.bridge.TOKEN})
        self.assertEqual(st, 400)

        # 7) Oversized Content-Length -> 413
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.putrequest("POST", "/poll")
        conn.putheader("Host", f"127.0.0.1:{self.port}")
        conn.putheader("X-Octo-VM-Token", self.bridge.TOKEN)
        conn.putheader("Content-Length", str(self.bridge.MAX_BODY_BYTES + 10))
        conn.endheaders()
        resp = conn.getresponse()
        self.assertEqual(resp.status, 413)
        conn.close()

    def test_bridge_upload_file_enforces_realpath_and_dir_allowlist(self):
        self.bridge._mark_extension_seen("2.0.0")
        hdrs = {"X-Octo-VM-Token": self.bridge.TOKEN}

        # Symlink in /tmp pointing to sensitive .env must be blocked directly at /exec
        env_file = pathlib.Path(self.td.name) / ".env"
        env_file.write_text("SECRET=1", encoding="utf-8")
        sym = pathlib.Path(self.td.name) / "video.mp4"
        sym.symlink_to(env_file)
        st, _, raw = self._req("POST", "/exec", body={"type": "upload-file", "path": str(sym)}, headers=hdrs)
        self.assertEqual(st, 403)
        self.assertIn("Sicherheits-Stopp", raw)

        # File outside allowed upload directories must be blocked at /exec
        regular = pathlib.Path(self.td.name) / "clip.mp4"
        regular.write_bytes(b"mp4")
        with mock.patch.object(self.bridge, "_allowed_upload_dirs", return_value=[pathlib.Path(self.td.name) / "only_downloads"]):
            st, _, raw = self._req("POST", "/exec", body={"type": "upload-file", "path": str(regular)}, headers=hdrs)
        self.assertEqual(st, 403)
        self.assertIn("erlaubten Verzeichnissen", raw)

    def test_e2e_chrome_ctl_uses_bridge_reconnect_grace_window(self):
        ctl = _load_mod("octo_chrome_ctl_e2e", CTL_PATH)
        ctl.VM_BRIDGE_URL = f"http://127.0.0.1:{self.port}"
        ctl.VM_TOKEN_FILE = self.bridge.TOKEN_FILE

        def _delayed_extension():
            time.sleep(0.15)
            st, _, raw = self._req(
                "POST", "/poll",
                body={"ts": 1, "ext_ver": "2.0.0"},
                headers={"X-Octo-VM-Token": self.bridge.TOKEN, "Origin": "chrome-extension://testid"},
            )
            self.assertEqual(st, 200)
            cmd = json.loads(raw).get("cmd")
            if cmd:
                self._req(
                    "POST", "/result",
                    body={"cmd_id": cmd["cmd_id"], "result": {"ok": True, "tabs": []}},
                    headers={"X-Octo-VM-Token": self.bridge.TOKEN},
                )

        t = threading.Thread(target=_delayed_extension, daemon=True)
        t.start()
        res = ctl._vm_exec({"type": "tabs"})
        t.join(timeout=3.0)
        self.assertIsNotNone(res)
        self.assertTrue(res["ok"])

        _, _, hraw = self._req("GET", "/health")
        self.assertEqual(json.loads(hraw)["ext_ver"], "2.0.0")

    def test_stale_expired_cmd_is_discarded_and_late_result_not_leaked(self):
        self.bridge.CMD_Q.put({"cmd_id": "vm-old", "type": "click", "_expires_at": time.monotonic() - 1.0})
        st, _, raw = self._req("POST", "/poll", body={"ts": 1}, headers={"X-Octo-VM-Token": self.bridge.TOKEN})
        self.assertEqual(st, 200)
        self.assertIsNone(json.loads(raw)["cmd"])

        st, _, _ = self._req("POST", "/result", body={"cmd_id": "vm-old", "result": {"ok": True}}, headers={"X-Octo-VM-Token": self.bridge.TOKEN})
        self.assertEqual(st, 200)
        self.assertNotIn("vm-old", self.bridge.RESULTS)

    def test_allowlist_merges_check_url_and_preserves_cache_on_corrupt_json(self):
        (self.cfg_dir / "vm-chrome-allowlist.json").write_text(json.dumps({"allowlist": ["example.org"]}), encoding="utf-8")
        (self.cfg_dir / "connectors.json").write_text(
            json.dumps({"connectors": [{"id": "p1", "check_url": "https://portal.example.net/app"}]}),
            encoding="utf-8",
        )
        al = self.bridge._load_effective_allowlist()
        self.assertIn("portal.example.net", al)

        # Corrupt JSON must keep cached allowlist rather than wiping to DEFAULT_ALLOWLIST
        (self.cfg_dir / "vm-chrome-allowlist.json").write_text("{corrupt", encoding="utf-8")
        al2 = self.bridge._load_effective_allowlist()
        self.assertIn("portal.example.net", al2)


class TestConnectorCheckVmChrome(unittest.TestCase):
    def _load_checker(self):
        return _load_mod("octo_connector_check_mod", CHECKER_PATH)

    def test_vm_chrome_portal_logged_in_uses_background_readonly_and_closes_tab(self):
        mod = self._load_checker()
        calls = []

        def fake_ctl(*args, **kwargs):
            calls.append(args)
            if args[0] == "open":
                return {"ok": True, "tab": {"id": 777}}
            if args[0] == "snapshot":
                return {
                    "ok": True,
                    "snapshot": {
                        "url": "https://flow.google.com/u/1/",
                        "title": "Google Flow",
                        "headings": ["Projects"],
                        "elements": [{"id": "o1", "label": "New project"}],
                        "text": "Projects New project",
                    },
                }
            if args[0] == "close":
                return {"ok": True}
            raise AssertionError(f"unexpected call {args}")

        with mock.patch.object(mod, "_run_chrome_ctl", side_effect=fake_ctl):
            st, detail, cb = mod._check_vm_chrome_portal_ex({
                "id": "google-flow",
                "check_url": "https://flow.google.com/u/1/",
                "expected_host": "flow.google.com",
                "expected_path_prefix": "/u/1",
                "logged_in_markers": ["new project"],
                "logged_out_markers": ["sign in"],
                "wait_s": 0,
            })
        self.assertEqual(st, "green")
        self.assertFalse(cb)
        self.assertIn("Check OK", detail)
        self.assertIn("--background", calls[0])
        self.assertIn("--readonly", calls[1])
        self.assertEqual([c[0] for c in calls], ["open", "snapshot", "close"])

    def test_vm_chrome_portal_simultaneous_in_and_out_markers_fails_closed(self):
        mod = self._load_checker()

        # Logged-out Reddit page: untrusted feed text contains "create post", header button says "Log In" -> MUST be red!
        def fake_reddit_out(*args, **kwargs):
            if args[0] == "open":
                return {"ok": True, "tab": {"id": 801}}
            if args[0] == "snapshot":
                return {
                    "ok": True,
                    "snapshot": {
                        "url": "https://www.reddit.com/",
                        "title": "Reddit",
                        "headings": ["Popular"],
                        "elements": [{"id": "o1", "label": "Log In"}],
                        "text": "How do I create post on reddit?",
                    },
                }
            return {"ok": True}

        with mock.patch.object(mod, "_run_chrome_ctl", side_effect=fake_reddit_out):
            st, detail, _ = mod._check_vm_chrome_portal_ex({
                "id": "reddit",
                "check_url": "https://www.reddit.com/",
                "expected_host": "reddit.com",
                "logged_in_markers": ["create post", "open inbox"],
                "logged_out_markers": ["log in"],
                "wait_s": 0,
            })
        self.assertEqual(st, "red")
        self.assertIn("Login-Marker", detail)

        # Logged-out Google Flow marketing page (title has "Google Flow", no "New project" button) -> MUST be red!
        def fake_flow_out(*args, **kwargs):
            if args[0] == "open":
                return {"ok": True, "tab": {"id": 802}}
            if args[0] == "snapshot":
                return {
                    "ok": True,
                    "snapshot": {
                        "url": "https://flow.google.com/",
                        "title": "Google Flow – AI creative studio for video",
                        "headings": ["Google Flow"],
                        "elements": [{"id": "o1", "label": "Get started"}],
                        "text": "Google Flow AI studio",
                    },
                }
            return {"ok": True}

        with mock.patch.object(mod, "_run_chrome_ctl", side_effect=fake_flow_out):
            st, _, _ = mod._check_vm_chrome_portal_ex({
                "id": "google-flow",
                "check_url": "https://flow.google.com/u/1/",
                "expected_host": "flow.google.com",
                "expected_path_prefix": "/u/1",
                "logged_in_markers": ["new project"],
                "logged_out_markers": ["sign in", "get started"],
                "wait_s": 0,
            })
        self.assertEqual(st, "red")

    def test_vm_chrome_portal_bridge_offline_marks_red(self):
        mod = self._load_checker()
        with mock.patch.object(mod, "_run_chrome_ctl", return_value={"ok": False, "error": "VM-Chrome-Bridge nicht verbunden (--vm-only)"}):
            st, detail = mod._check_vm_chrome_portal({
                "id": "demo",
                "check_url": "https://portal.example.org/app",
                "wait_s": 0,
            })
        self.assertEqual(st, "red")
        self.assertIn("Bridge offline", detail)

    def test_vm_chrome_checkpoint_sets_circuit_breaker_and_skips_repeat_pings(self):
        mod = self._load_checker()

        def fake_checkpoint(*args, **kwargs):
            if args[0] == "open":
                return {"ok": True, "tab": {"id": 910}}
            if args[0] == "snapshot":
                return {"ok": True, "snapshot": {"url": "https://www.linkedin.com/checkpoint/challenge/123", "title": "Security", "elements": [], "text": ""}}
            return {"ok": True}

        with mock.patch.object(mod, "_run_chrome_ctl", side_effect=fake_checkpoint):
            st, detail, cb = mod._check_vm_chrome_portal_ex({
                "id": "linkedin",
                "check_url": "https://www.linkedin.com/messaging/",
                "wait_s": 0,
            })
        self.assertEqual(st, "red")
        self.assertTrue(cb)
        self.assertIn("Circuit-Breaker", detail)

        # Next check without force=True must NOT touch Chrome at all
        with mock.patch.object(mod, "_run_chrome_ctl") as ctl_mock:
            st2, detail2, cb2 = mod._check_vm_chrome_portal_ex(
                {"id": "linkedin", "check_url": "https://www.linkedin.com/messaging/", "wait_s": 0},
                prev_entry={"id": "linkedin", "status": "red", "circuit_breaker": True},
                force=False,
            )
        self.assertEqual(st2, "red")
        self.assertTrue(cb2)
        self.assertIn("Circuit-Breaker aktiv", detail2)
        ctl_mock.assert_not_called()

    def test_mode_api_preserves_vm_chrome_without_touching_chrome(self):
        mod = self._load_checker()
        prev_doc = {
            "vm_chrome_last_checked_date": "2026-12-07",
            "connectors": [
                {"id": "linkedin", "name": "LinkedIn", "mode": "vm_chrome", "category": "sales", "status": "green", "detail": "Cached OK"},
            ],
        }
        fake_catalog = [
            {"id": "buffer", "name": "Buffer", "mode": "api", "category": "marketing"},
            {"id": "linkedin", "name": "LinkedIn", "mode": "vm_chrome", "category": "sales", "check_url": "https://www.linkedin.com/messaging/"},
        ]
        with mock.patch.object(mod, "_load_catalog", return_value=fake_catalog), \
             mock.patch.object(mod, "_read_store_doc", return_value={}), \
             mock.patch.object(mod, "_check_buffer", return_value=("green", "OK")), \
             mock.patch.object(mod, "_run_chrome_ctl") as ctl_mock:
            report = mod.run_all_checks(mode="api", prev_doc=prev_doc)
        ctl_mock.assert_not_called()
        by_id = {c["id"]: c for c in report["connectors"]}
        self.assertEqual(by_id["linkedin"]["detail"], "Cached OK")
        self.assertEqual(report["vm_chrome_last_checked_date"], "2026-12-07")

    def test_connector_check_not_aus_fails_closed_without_config(self):
        mod = self._load_checker()
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.dict("os.environ", {"OCTO_CONFIG": str(pathlib.Path(td) / "nope.json")}):
                stopped, reason = mod._check_emergency_stop()
        self.assertTrue(stopped)
        self.assertIn("Fail-closed", reason)

    def test_api_mode_red_emits_needs_owner_and_store_read_fails_closed(self):
        mod = self._load_checker()

        # 1) Fail-closed when system/connectors cannot be read (transient Firestore error)
        buf = io.StringIO()
        with mock.patch("sys.argv", ["octo-connector-check", "--mode", "vm_chrome", "--queue-json"]), \
             mock.patch.object(mod, "_read_store_doc_checked", return_value=(False, {})), \
             mock.patch.object(mod, "_run_chrome_ctl") as ctl_mock, \
             mock.patch.object(mod, "_write_store_doc") as wr_mock, \
             redirect_stdout(buf):
            rc = mod.main()
        self.assertEqual(rc, 1)
        self.assertEqual(json.loads(buf.getvalue().strip())["outcome"], "RED")
        ctl_mock.assert_not_called()
        wr_mock.assert_not_called()

        # 2) --mode api --queue-json with a red API connector MUST emit NEEDS_OWNER (never fake GREEN!)
        fake_report = {
            "updated_at": "2026-12-07T14:00:00Z",
            "policy": "api_first",
            "counts": {"green": 1, "yellow": 0, "red": 1},
            "connectors": [
                {"id": "gmail", "name": "Gmail", "mode": "api", "status": "red", "detail": "OAuth revoked"},
                {"id": "linkedin", "name": "LinkedIn", "mode": "vm_chrome", "status": "green", "detail": "OK"},
            ],
        }
        buf2 = io.StringIO()
        with mock.patch("sys.argv", ["octo-connector-check", "--mode", "api", "--queue-json"]), \
             mock.patch.object(mod, "_read_store_doc_checked", return_value=(True, {})), \
             mock.patch.object(mod, "run_all_checks", return_value=fake_report), \
             mock.patch.object(mod, "_write_store_doc", return_value=(True, "")), \
             redirect_stdout(buf2):
            rc2 = mod.main()
        self.assertEqual(rc2, 0)
        out2 = json.loads(buf2.getvalue().strip())
        self.assertEqual(out2["outcome"], "NEEDS_OWNER")
        self.assertIn("API", out2["card"]["thema"])
        self.assertNotIn("VM Chrome", out2["card"]["thema"])

        # 3) _read_store_doc_checked distinguishes 404 NOT_FOUND from real errors
        with mock.patch.object(mod.subprocess, "run", return_value=mock.Mock(returncode=1, stdout="Error 404: NOT_FOUND", stderr="")):
            ok_nf, doc_nf = mod._read_store_doc_checked("system/connectors")
        self.assertTrue(ok_nf)
        self.assertEqual(doc_nf, {})

        with mock.patch.object(mod.subprocess, "run", return_value=mock.Mock(returncode=1, stdout="", stderr="503 Service Unavailable")):
            ok_err, _ = mod._read_store_doc_checked("system/connectors")
        self.assertFalse(ok_err)

    def test_vm_chrome_trigger_enqueues_daily_slow_job_and_midrun_cb_flushes(self):
        mod = self._load_checker()

        # Trigger at/after daily_hour when not checked today -> emits deterministic slow/vm-chrome follow_up
        buf = io.StringIO()
        with mock.patch("sys.argv", ["octo-connector-check", "--mode", "vm_chrome_trigger", "--daily-hour", "0", "--queue-json"]), \
             mock.patch.object(mod, "_read_store_doc_checked", return_value=(True, {})), \
             mock.patch.object(mod, "_check_emergency_stop", return_value=(False, "")), \
             redirect_stdout(buf):
            rc = mod.main()
        self.assertEqual(rc, 0)
        out = json.loads(buf.getvalue().strip())
        self.assertEqual(out["outcome"], "GREEN")
        self.assertEqual(len(out["follow_ups"]), 1)
        fup = out["follow_ups"][0]
        self.assertEqual(fup["lane"], "slow")
        self.assertEqual(fup["resource"], "vm-chrome")
        self.assertEqual(fup["timeout_s"], 240)
        self.assertTrue(fup["idempotency_key"].startswith("connector-check-vm-chrome-"))

        # Mid-run circuit breaker flushes immediately before remaining portals
        flushed = []
        fake_cat = [
            {"id": "p1", "name": "P1", "mode": "vm_chrome", "check_url": "https://a.example/"},
            {"id": "p2", "name": "P2", "mode": "vm_chrome", "check_url": "https://b.example/"},
        ]
        side_eff = [("red", "Checkpoint", True), ("green", "OK", False)]
        with mock.patch.object(mod, "_load_catalog", return_value=fake_cat), \
             mock.patch.object(mod, "_check_vm_chrome_portal_ex", side_effect=side_eff):
            mod.run_all_checks(mode="vm_chrome", prev_doc={}, on_circuit_breaker=flushed.append)
        self.assertEqual(len(flushed), 1)
        self.assertTrue(flushed[0]["connectors"][0]["circuit_breaker"])

    def test_logged_in_feed_text_does_not_false_red_or_latch_captcha_and_hydration_retries(self):
        mod = self._load_checker()

        # Logged-in Reddit with long post link saying "log in" and feed body mentioning "unusual traffic" -> stays green!
        def fake_reddit_logged_in(*args, **kwargs):
            if args[0] == "open":
                return {"ok": True, "tab": {"id": 950}}
            if args[0] == "snapshot":
                return {
                    "ok": True,
                    "snapshot": {
                        "url": "https://www.reddit.com/",
                        "title": "Reddit",
                        "headings": ["Popular posts today for developers and founders across tech"],
                        "elements": [
                            {"id": "o1", "label": "Create Post"},
                            {"id": "o2", "label": "Why can I not log in to my favorite old video game launcher anymore?"},
                        ],
                        "text": "Someone posted about unusual traffic and security verification on their site",
                    },
                }
            return {"ok": True}

        with mock.patch.object(mod, "_run_chrome_ctl", side_effect=fake_reddit_logged_in):
            st, _, cb = mod._check_vm_chrome_portal_ex({
                "id": "reddit",
                "check_url": "https://www.reddit.com/",
                "expected_host": "reddit.com",
                "logged_in_markers": ["create post"],
                "logged_out_markers": ["log in"],
                "wait_s": 0,
            })
        self.assertEqual(st, "green")
        self.assertFalse(cb)

        # Slow SPA hydration: first snapshot has nav skeleton (no in_marker yet), second snapshot after retry has "New project" -> green!
        snap_calls = {"n": 0}

        def fake_slow_spa(*args, **kwargs):
            if args[0] == "open":
                return {"ok": True, "tab": {"id": 951}}
            if args[0] == "snapshot":
                snap_calls["n"] += 1
                if snap_calls["n"] == 1:
                    return {
                        "ok": True,
                        "snapshot": {
                            "url": "https://flow.google.com/u/1/",
                            "title": "Google Flow",
                            "headings": [],
                            "elements": [{"id": "o1", "label": "Menu"}],
                            "text": "Loading workspace skeleton...",
                        },
                    }
                return {
                    "ok": True,
                    "snapshot": {
                        "url": "https://flow.google.com/u/1/",
                        "title": "Google Flow",
                        "headings": ["Projects"],
                        "elements": [{"id": "o1", "label": "New project"}],
                        "text": "Projects New project",
                    },
                }
            return {"ok": True}

        with mock.patch.object(mod, "_run_chrome_ctl", side_effect=fake_slow_spa), \
             mock.patch.object(mod.time, "sleep"):
            st2, _, _ = mod._check_vm_chrome_portal_ex({
                "id": "google-flow",
                "check_url": "https://flow.google.com/u/1/",
                "expected_host": "flow.google.com",
                "expected_path_prefix": "/u/1",
                "logged_in_markers": ["new project"],
                "logged_out_markers": ["sign in"],
                "wait_s": 0.1,
            })
        self.assertEqual(st2, "green")
        self.assertEqual(snap_calls["n"], 2)


    def test_in_page_captcha_latches_circuit_breaker_before_logged_out_markers(self):
        mod = self._load_checker()

        # In-page LinkedIn security verification modal on /messaging/ -> MUST latch circuit_breaker=True
        def fake_li_sec(*args, **kwargs):
            if args[0] == "open":
                return {"ok": True, "tab": {"id": 960}}
            if args[0] == "snapshot":
                return {
                    "ok": True,
                    "snapshot": {
                        "url": "https://www.linkedin.com/messaging/",
                        "title": "Security Verification | LinkedIn",
                        "headings": ["Let's do a quick security check"],
                        "elements": [{"id": "o1", "label": "Verify"}],
                        "text": "Let's do a quick security check",
                    },
                }
            return {"ok": True}

        with mock.patch.object(mod, "_run_chrome_ctl", side_effect=fake_li_sec):
            st, _, cb = mod._check_vm_chrome_portal_ex({
                "id": "linkedin",
                "check_url": "https://www.linkedin.com/messaging/",
                "expected_host": "linkedin.com",
                "expected_path_prefix": "/messaging",
                "logged_in_markers": ["messaging", "write a message"],
                "logged_out_markers": ["sign in", "security verification"],
                "wait_s": 0,
            })
        self.assertEqual(st, "red")
        self.assertTrue(cb, "In-page LinkedIn security verification MUST latch circuit_breaker")

        # In-page TikTok Studio slider CAPTCHA -> MUST latch circuit_breaker=True even with logged_out_markers set
        def fake_tt_cap(*args, **kwargs):
            if args[0] == "open":
                return {"ok": True, "tab": {"id": 961}}
            if args[0] == "snapshot":
                return {
                    "ok": True,
                    "snapshot": {
                        "url": "https://www.tiktok.com/tiktokstudio/upload",
                        "title": "TikTok Studio",
                        "headings": ["Verify to continue"],
                        "elements": [{"id": "o1", "label": "Drag the slider"}],
                        "text": "Verify to continue Drag the slider",
                    },
                }
            return {"ok": True}

        with mock.patch.object(mod, "_run_chrome_ctl", side_effect=fake_tt_cap):
            st2, _, cb2 = mod._check_vm_chrome_portal_ex({
                "id": "tiktok-studio",
                "check_url": "https://www.tiktok.com/tiktokstudio/upload",
                "expected_host": "tiktok.com",
                "expected_path_prefix": "/tiktokstudio",
                "logged_in_markers": ["select video"],
                "logged_out_markers": ["log in", "verify to continue"],
                "wait_s": 0,
            })
        self.assertEqual(st2, "red")
        self.assertTrue(cb2, "In-page TikTok slider CAPTCHA MUST latch circuit_breaker")


if __name__ == "__main__":
    unittest.main()
