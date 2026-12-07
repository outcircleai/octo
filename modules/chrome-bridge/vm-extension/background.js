// Octo VM Chrome Manager — 24/7 Multi-Tab Service Worker (localhost-only bridge)
// Talks strictly to 127.0.0.1:8792 using the local token baked into vm_config.json (chmod 600).
// Enforces domain allowlist, blocks password fields, and blocks irreversible destructive clicks.

let CFG = { bridgeUrl: "http://127.0.0.1:8792", token: "", allowlist: [] };
let polling = false;
let lastPollBeat = 0;
let pollGen = 0;

async function fetchWithTimeout(url, opts, timeoutMs) {
  const ac = new AbortController();
  const timer = setTimeout(() => ac.abort(), timeoutMs);
  try {
    return await fetch(url, { ...opts, signal: ac.signal });
  } finally {
    clearTimeout(timer);
  }
}

const HARD_BOUNDARY_RX = /(?<![\p{L}\p{N}])(delete|löschen|entfernen|remove|pay|bezahlen|kaufen|purchase|überweisen|transfer|send money|geld senden|senden|abschicken|absenden|bestellen|order|veröffentlichen|publish|kündigen|submit)(?![\p{L}\p{N}])/iu;

async function loadConfig() {
  try {
    const r = await fetch(chrome.runtime.getURL("vm_config.json"));
    if (r.ok) {
      const d = await r.json();
      if (d && d.token) CFG = { ...CFG, ...d };
    }
  } catch (_) {}
}

function isHostAllowed(urlStr) {
  try {
    const u = new URL(urlStr);
    if (u.protocol !== "https:") return false;
    const host = u.hostname.toLowerCase();
    const list = Array.isArray(CFG.allowlist) ? CFG.allowlist : [];
    return list.some((pat) => {
      const p = String(pat || "").toLowerCase().trim();
      if (!p) return false;
      if (p.startsWith("*.")) return host === p.slice(2) || host.endsWith("." + p.slice(2));
      return host === p || host.endsWith("." + p);
    });
  } catch (_) {
    return false;
  }
}

function domSnapshotFn() {
  const SEL = "a, button, input, textarea, select, [role='button'], [role='menuitem'], [role='textbox'], [contenteditable]:not([contenteditable='false'])";
  function collectDeep(root, out) {
    for (const el of root.querySelectorAll(SEL)) out.push(el);
    for (const el of root.querySelectorAll("*")) {
      if (el.shadowRoot) collectDeep(el.shadowRoot, out);
    }
  }
  const items = [];
  const els = [];
  collectDeep(document, els);
  let idx = 0;
  for (const el of els) {
    if (idx >= 140) break;
    const rect = el.getBoundingClientRect();
    if (!rect.width || !rect.height) continue;
    if (rect.bottom < 0 || rect.top > window.innerHeight + 600) continue;
    idx += 1;
    const oid = "o" + idx;
    el.setAttribute("data-octo-id", oid);
    const tag = el.tagName.toLowerCase();
    const type = (el.getAttribute("type") || "").toLowerCase();
    const isPwd = type === "password" || /cc-|password/i.test(el.getAttribute("autocomplete") || "");
    const label = (
      el.innerText || el.getAttribute("aria-label") || el.getAttribute("placeholder") || el.getAttribute("name") || ""
    ).replace(/\s+/g, " ").trim().slice(0, 70);
    items.push({
      id: oid,
      tag,
      type: type || undefined,
      editable: el.isContentEditable || undefined,
      label,
      val: isPwd ? "[PROTECTED]" : (tag === "input" || tag === "textarea" || tag === "select" ? String(el.value || "").slice(0, 40) : undefined),
    });
  }
  const headings = Array.from(document.querySelectorAll("h1,h2,h3"))
    .map((h) => (h.innerText || "").replace(/\s+/g, " ").trim())
    .filter(Boolean)
    .slice(0, 12);
  const textRoot = document.querySelector(".msg-s-message-list-content") || document.querySelector("main") || document.body;
  const text = (textRoot ? textRoot.innerText || "" : "").replace(/\n{3,}/g, "\n\n").trim().slice(0, 6000);
  return { url: location.href, host: location.hostname, title: document.title, headings, elements: items, text };
}

function domActionFn(actions, hardRxSource) {
  const hardRx = new RegExp(hardRxSource, "iu");
  function findByOctoIdDeep(root, octoId) {
    const sel = `[data-octo-id="${CSS.escape(String(octoId || ""))}"]`;
    const direct = root.querySelector(sel);
    if (direct) return direct;
    for (const node of root.querySelectorAll("*")) {
      if (node.shadowRoot) {
        const hit = findByOctoIdDeep(node.shadowRoot, octoId);
        if (hit) return hit;
      }
    }
    return null;
  }
  function getActiveDeep(root) {
    let cur = root.activeElement;
    while (cur && cur.shadowRoot && cur.shadowRoot.activeElement) {
      cur = cur.shadowRoot.activeElement;
    }
    return cur;
  }
  const results = [];
  for (const act of actions) {
    if (!act || !act.type) continue;
    if (act.type === "scroll") {
      window.scrollBy({ top: Number(act.dy || 400), behavior: "instant" });
      results.push({ ok: true, scrollY: Math.round(window.scrollY) });
    } else if (act.type === "click") {
      const el = findByOctoIdDeep(document, act.id);
      if (!el) return { ok: false, error: "Element nicht gefunden: " + act.id, steps: results };
      const lbl = (el.innerText || el.getAttribute("aria-label") || el.getAttribute("value") || "").replace(/\s+/g, " ").trim().slice(0, 80);
      if (hardRx.test(lbl)) {
        return { ok: false, error: `Sicherheits-Stopp: Klick auf „${lbl}“ erfordert menschliche Freigabe`, steps: results };
      }
      el.scrollIntoView({ block: "center", behavior: "instant" });
      el.dispatchEvent(new PointerEvent("pointerdown", { bubbles: true, cancelable: true }));
      el.dispatchEvent(new MouseEvent("mousedown", { bubbles: true, cancelable: true }));
      el.dispatchEvent(new PointerEvent("pointerup", { bubbles: true, cancelable: true }));
      el.dispatchEvent(new MouseEvent("mouseup", { bubbles: true, cancelable: true }));
      if (el.tagName === "BUTTON" && (el.getAttribute("type") || "").toLowerCase() === "submit" && el.form && typeof el.form.requestSubmit === "function") {
        el.form.requestSubmit(el);
      } else {
        el.click();
      }
      results.push({ ok: true, clicked: lbl || act.id });
    } else if (act.type === "press") {
      const el = act.id
        ? findByOctoIdDeep(document, act.id)
        : (getActiveDeep(document) || document.body);
      if (!el) return { ok: false, error: "Element nicht gefunden: " + act.id, steps: results };
      const key = String(act.key || "Enter");
      if (key.toLowerCase() === "enter") {
        const ownLbl = (el.innerText || el.getAttribute("aria-label") || el.getAttribute("value") || "").replace(/\s+/g, " ").trim().slice(0, 80);
        const submitBtn = el.form ? el.form.querySelector('button[type="submit"], input[type="submit"], button:not([type])') : null;
        const submitLbl = submitBtn ? (submitBtn.innerText || submitBtn.getAttribute("aria-label") || submitBtn.getAttribute("value") || "").replace(/\s+/g, " ").trim().slice(0, 80) : "";
        const checkLbl = hardRx.test(ownLbl) ? ownLbl : (hardRx.test(submitLbl) ? submitLbl : "");
        if (checkLbl) {
          return { ok: false, error: `Sicherheits-Stopp: Enter auf „${checkLbl}“ erfordert menschliche Freigabe`, steps: results };
        }
      }
      el.focus();
      const code = key === "Enter" ? "Enter" : (key === "Escape" ? "Escape" : key);
      const keyCode = key === "Enter" ? 13 : (key === "Escape" ? 27 : 0);
      const evInit = { key, code, keyCode, which: keyCode, bubbles: true, cancelable: true };
      el.dispatchEvent(new KeyboardEvent("keydown", evInit));
      el.dispatchEvent(new KeyboardEvent("keypress", evInit));
      el.dispatchEvent(new KeyboardEvent("keyup", evInit));
      results.push({ ok: true, pressed: key, id: act.id || "active" });
    } else if (act.type === "fill") {
      const el = findByOctoIdDeep(document, act.id);
      if (!el) return { ok: false, error: "Feld nicht gefunden: " + act.id, steps: results };
      const type = (el.getAttribute("type") || "").toLowerCase();
      const ac = (el.getAttribute("autocomplete") || "").toLowerCase();
      if (type === "password" || /cc-|password/.test(ac)) {
        return { ok: false, error: "Passwortfelder sind gesperrt", password_blocked: true, steps: results };
      }
      el.scrollIntoView({ block: "center", behavior: "instant" });
      el.focus();
      const val = String(act.value ?? "");
      const tag = (el.tagName || "").toUpperCase();
      const prevVal = el.isContentEditable ? String(el.innerText || el.textContent || "") : String(el.value ?? "");
      let expected = val;
      if (el.isContentEditable) {
        try { el.dispatchEvent(new InputEvent("beforeinput", { bubbles: true, cancelable: true, data: val, inputType: "insertText" })); } catch (_) {}
        try {
          const sel = window.getSelection();
          const range = document.createRange();
          range.selectNodeContents(el);
          sel.removeAllRanges();
          sel.addRange(range);
          document.execCommand("insertText", false, val);
        } catch (_) {
          el.innerText = val;
        }
        try { el.dispatchEvent(new InputEvent("input", { bubbles: true, data: val, inputType: "insertText" })); } catch (_) { el.dispatchEvent(new Event("input", { bubbles: true })); }
        el.dispatchEvent(new KeyboardEvent("keyup", { key: " ", bubbles: true }));
        el.dispatchEvent(new FocusEvent("blur", { bubbles: true }));
      } else {
        let targetVal = val;
        const isSelect = tag === "SELECT" || (typeof HTMLSelectElement !== "undefined" && el instanceof HTMLSelectElement);
        if (isSelect && el.options) {
          const opts = Array.from(el.options);
          const exact = opts.find((o) => o.value === val);
          if (!exact) {
            const low = val.trim().toLowerCase();
            const byLbl = opts.find((o) => String(o.text || o.label || "").trim().toLowerCase() === low)
              || opts.find((o) => String(o.text || o.label || "").trim().toLowerCase().includes(low));
            if (byLbl) targetVal = byLbl.value;
          }
          expected = targetVal;
        }
        const proto = isSelect
          ? (typeof HTMLSelectElement !== "undefined" ? HTMLSelectElement.prototype : null)
          : ((tag === "TEXTAREA" || (typeof HTMLTextAreaElement !== "undefined" && el instanceof HTMLTextAreaElement))
            ? (typeof HTMLTextAreaElement !== "undefined" ? HTMLTextAreaElement.prototype : null)
            : (typeof HTMLInputElement !== "undefined" ? HTMLInputElement.prototype : null));
        const desc = proto ? Object.getOwnPropertyDescriptor(proto, "value") : null;
        if (desc && typeof desc.set === "function") {
          desc.set.call(el, targetVal);
        } else {
          el.value = targetVal;
        }
        // Reset React 16-19 internal value tracker so onChange is guaranteed to fire
        const tracker = el._valueTracker;
        if (tracker && typeof tracker.setValue === "function") {
          try { tracker.setValue(prevVal === targetVal ? "" : prevVal); } catch (_) {}
        }
        if (isSelect) {
          el.dispatchEvent(new Event("input", { bubbles: true }));
        } else {
          let inpEv;
          try { inpEv = new InputEvent("input", { bubbles: true, cancelable: true, data: targetVal, inputType: "insertText" }); }
          catch (_) { inpEv = new Event("input", { bubbles: true }); }
          el.dispatchEvent(inpEv);
        }
        el.dispatchEvent(new Event("change", { bubbles: true }));
        el.dispatchEvent(new FocusEvent("blur", { bubbles: true }));
      }
      const actual = el.isContentEditable ? String(el.innerText || el.textContent || "").trim() : String(el.value ?? "");
      const normActual = actual.trim();
      const normExpected = expected.trim();
      const expDigits = normExpected.replace(/\D+/g, "");
      const actDigits = normActual.replace(/\D+/g, "");
      const digitsMatch = expDigits.length >= 4 && actDigits.length >= expDigits.length && actDigits.endsWith(expDigits);
      const matched = actual === expected || normActual === normExpected || digitsMatch;
      results.push({
        ok: matched,
        filled: act.id,
        tag: tag.toLowerCase(),
        actual,
        expected,
        prev: prevVal,
        mismatch: !matched,
        ...(matched ? {} : { warning: `Wert nicht übernommen (erwartet ${JSON.stringify(expected)}, aktuell ${JSON.stringify(actual)})` }),
      });
    } else {
      return { ok: false, error: "Unbekannte DOM-Aktion: " + String(act.type), steps: results };
    }
  }
  return { ok: true, steps: results };
}

function domFindCenterFn(target, byText, hardRxSource) {
  const hardRx = new RegExp(hardRxSource, "iu");
  function findDeep(root) {
    if (!byText) {
      const hit = root.querySelector(`[data-octo-id="${CSS.escape(String(target || ""))}"]`);
      if (hit) return hit;
    } else {
      const want = String(target || "").trim().toLowerCase();
      const cands = root.querySelectorAll("button, a, [role='button'], [role='menuitem']");
      let best = null;
      for (const c of cands) {
        const r = c.getBoundingClientRect();
        if (!r.width || !r.height) continue;
        const lbl = (c.innerText || c.getAttribute("aria-label") || "").replace(/\s+/g, " ").trim();
        const low = lbl.toLowerCase();
        if (low === want || low.endsWith(" " + want) || low.includes(want)) best = c;
      }
      if (best) return best;
      for (const c of root.querySelectorAll("div, span, p, li, label")) {
        const r = c.getBoundingClientRect();
        if (!r.width || !r.height || r.width > 420 || r.height > 120) continue;
        const lbl = (c.innerText || "").replace(/\s+/g, " ").trim().toLowerCase();
        if (lbl === want || lbl === ("check " + want)) best = c;
      }
      if (best) return best;
    }
    for (const el of root.querySelectorAll("*")) {
      if (el.shadowRoot) {
        const h = findDeep(el.shadowRoot);
        if (h) return h;
      }
    }
    return null;
  }
  const el = findDeep(document);
  if (!el) return { ok: false, error: "Element nicht gefunden: " + target };
  const lbl = (el.innerText || el.getAttribute("aria-label") || "").replace(/\s+/g, " ").trim().slice(0, 60);
  if (hardRx.test(lbl)) {
    return { ok: false, error: `Sicherheits-Stopp: Klick auf „${lbl}“ erfordert menschliche Freigabe` };
  }
  el.scrollIntoView({ block: "center", behavior: "instant" });
  const r = el.getBoundingClientRect();
  if (!r.width || !r.height) return { ok: false, error: "Element nicht sichtbar: " + target };
  return { ok: true, x: Math.round(r.left + r.width / 2), y: Math.round(r.top + r.height / 2), label: lbl || String(target) };
}

async function nativeClickTab(tabId, target, byText) {
  const [{ result: info }] = await chrome.scripting.executeScript({
    target: { tabId },
    func: domFindCenterFn,
    args: [target, !!byText, HARD_BOUNDARY_RX.source],
  });
  if (!info || !info.ok) return info || { ok: false, error: "Element-Suche fehlgeschlagen" };
  const dbg = { tabId };
  let attached = false;
  try {
    await chrome.debugger.attach(dbg, "1.3");
    attached = true;
    await chrome.debugger.sendCommand(dbg, "Input.dispatchMouseEvent", { type: "mouseMoved", x: info.x, y: info.y });
    await chrome.debugger.sendCommand(dbg, "Input.dispatchMouseEvent", { type: "mousePressed", x: info.x, y: info.y, button: "left", clickCount: 1 });
    await chrome.debugger.sendCommand(dbg, "Input.dispatchMouseEvent", { type: "mouseReleased", x: info.x, y: info.y, button: "left", clickCount: 1 });
  } finally {
    if (attached) {
      try { await chrome.debugger.detach(dbg); } catch (_) {}
    }
  }
  await new Promise((r) => setTimeout(r, 350));
  const [{ result: snap }] = await chrome.scripting.executeScript({ target: { tabId }, func: domSnapshotFn });
  return { ok: true, tab_id: tabId, steps: [{ native_clicked: info.label, x: info.x, y: info.y, ok: true }], snapshot: snap };
}

function domReadFieldFn(id, doBlur) {
  function findDeep(root) {
    const hit = root.querySelector(`[data-octo-id="${CSS.escape(String(id || ""))}"]`);
    if (hit) return hit;
    for (const el of root.querySelectorAll("*")) {
      if (el.shadowRoot) {
        const h = findDeep(el.shadowRoot);
        if (h) return h;
      }
    }
    return null;
  }
  const el = findDeep(document);
  if (!el) return { ok: false, error: "Feld nicht gefunden: " + id };
  const type = (el.getAttribute("type") || "").toLowerCase();
  const ac = (el.getAttribute("autocomplete") || "").toLowerCase();
  if (type === "password" || /cc-|password/.test(ac)) {
    return { ok: false, error: "Passwortfelder sind gesperrt", password_blocked: true };
  }
  if (doBlur) {
    try {
      el.dispatchEvent(new Event("change", { bubbles: true }));
      el.dispatchEvent(new FocusEvent("blur", { bubbles: true }));
    } catch (_) {}
  } else {
    el.scrollIntoView({ block: "center", behavior: "instant" });
    el.focus();
  }
  const r = el.getBoundingClientRect();
  const tag = (el.tagName || "").toLowerCase();
  const actual = el.isContentEditable ? String(el.innerText || el.textContent || "").trim() : String(el.value ?? "");
  return {
    ok: true,
    tag,
    isContentEditable: Boolean(el.isContentEditable),
    actual,
    x: Math.round(r.left + r.width / 2),
    y: Math.round(r.top + r.height / 2),
    visible: Boolean(r.width && r.height),
  };
}

function fillValuesMatch(actual, expected, prevVal) {
  const a = String(actual ?? "");
  const e = String(expected ?? "");
  if (a === e || a.trim() === e.trim()) return true;
  const normA = a.replace(/\s+/g, " ").trim();
  const normE = e.replace(/\s+/g, " ").trim();
  if (normA && normA === normE) return true;
  const expDigits = e.replace(/\D+/g, "");
  const actDigits = a.replace(/\D+/g, "");
  if (expDigits.length >= 4 && actDigits.length >= expDigits.length && actDigits.endsWith(expDigits)) {
    return true;
  }
  return false;
}

async function nativeFillTab(tabId, id, rawVal, prevVal) {
  const val = String(rawVal ?? "");
  const [{ result: info }] = await chrome.scripting.executeScript({
    target: { tabId },
    func: domReadFieldFn,
    args: [id, false],
  });
  if (!info || !info.ok) return info || { ok: false, error: "Feld-Suche fehlgeschlagen" };
  if (info.tag === "select") {
    return { ok: false, error: "native-fill unterstützt keine <select>-Felder", actual: info.actual, expected: val };
  }
  const dbg = { tabId };
  let attached = false;
  try {
    await chrome.debugger.attach(dbg, "1.3");
    attached = true;
    if (info.visible) {
      await chrome.debugger.sendCommand(dbg, "Input.dispatchMouseEvent", { type: "mouseMoved", x: info.x, y: info.y });
      await chrome.debugger.sendCommand(dbg, "Input.dispatchMouseEvent", { type: "mousePressed", x: info.x, y: info.y, button: "left", clickCount: 1 });
      await chrome.debugger.sendCommand(dbg, "Input.dispatchMouseEvent", { type: "mouseReleased", x: info.x, y: info.y, button: "left", clickCount: 1 });
    }
    // Select all (Ctrl+A) and clear existing content, then insert via native CDP Input.insertText
    await chrome.debugger.sendCommand(dbg, "Input.dispatchKeyEvent", { type: "keyDown", modifiers: 2, key: "a", code: "KeyA", windowsVirtualKeyCode: 65 });
    await chrome.debugger.sendCommand(dbg, "Input.dispatchKeyEvent", { type: "keyUp", modifiers: 2, key: "a", code: "KeyA", windowsVirtualKeyCode: 65 });
    await chrome.debugger.sendCommand(dbg, "Input.dispatchKeyEvent", { type: "keyDown", key: "Backspace", code: "Backspace", windowsVirtualKeyCode: 8 });
    await chrome.debugger.sendCommand(dbg, "Input.dispatchKeyEvent", { type: "keyUp", key: "Backspace", code: "Backspace", windowsVirtualKeyCode: 8 });
    if (val) {
      await chrome.debugger.sendCommand(dbg, "Input.insertText", { text: val });
    }
  } finally {
    if (attached) {
      try { await chrome.debugger.detach(dbg); } catch (_) {}
    }
  }
  await new Promise((r) => setTimeout(r, 120));
  const [{ result: afterBlur }] = await chrome.scripting.executeScript({
    target: { tabId },
    func: domReadFieldFn,
    args: [id, true],
  });
  await new Promise((r) => setTimeout(r, 150));
  const [{ result: check }] = await chrome.scripting.executeScript({
    target: { tabId },
    func: domReadFieldFn,
    args: [id, false],
  });
  const actual = check && check.ok ? check.actual : (afterBlur && afterBlur.actual) || "";
  const matched = fillValuesMatch(actual, val, prevVal !== undefined ? prevVal : info.actual);
  const [{ result: snap }] = await chrome.scripting.executeScript({ target: { tabId }, func: domSnapshotFn });
  const step = {
    ok: matched,
    filled: id,
    native_filled: true,
    actual,
    expected: val,
    mismatch: !matched,
    ...(matched ? {} : { warning: `Wert nach CDP-Eingabe nicht übernommen (erwartet ${JSON.stringify(val)}, aktuell ${JSON.stringify(actual)})` }),
  };
  return {
    ok: matched,
    ...(matched ? {} : { error: step.warning }),
    tab_id: tabId,
    steps: [step],
    snapshot: snap,
  };
}

const SENSITIVE_DIR_RX = /(^|\/)(\.ssh|\.config|\.gnupg|\.aws|\.kube|\.docker|etc|proc|sys|secrets|vm-extension|vm-chrome-profile)(\/|$)/i;
const SENSITIVE_FILE_RX = /(^\.env|^\.netrc$|vm_config\.json$|id_rsa|id_ed25519|token|secret|credentials|\.pem$|\.key$|\.p12$|\.pfx$)/i;

async function uploadFileTab(tabId, filePath, selector) {
  const pathStr = String(filePath || "").trim();
  if (!pathStr || !pathStr.startsWith("/") || pathStr.split("/").includes("..")) {
    return { ok: false, error: "Absoluter Dateipfad ohne '..' erforderlich" };
  }
  const baseName = pathStr.split("/").pop() || "";
  if (SENSITIVE_DIR_RX.test(pathStr) || SENSITIVE_FILE_RX.test(baseName)) {
    return { ok: false, error: "Sicherheits-Stopp: Sensibler Dateipfad für Upload gesperrt" };
  }
  const sel = String(selector || 'input[type="file"]').trim() || 'input[type="file"]';
  const dbg = { tabId };
  let attached = false;
  try {
    await chrome.debugger.attach(dbg, "1.3");
    attached = true;
    await chrome.debugger.sendCommand(dbg, "DOM.enable");
    const doc = await chrome.debugger.sendCommand(dbg, "DOM.getDocument", { depth: -1, pierce: true });
    const q = await chrome.debugger.sendCommand(dbg, "DOM.querySelector", {
      nodeId: doc.root.nodeId,
      selector: sel,
    });
    if (!q || !q.nodeId) {
      return { ok: false, error: `Kein Datei-Input gefunden (${sel})` };
    }
    await chrome.debugger.sendCommand(dbg, "DOM.setFileInputFiles", {
      nodeId: q.nodeId,
      files: [pathStr],
    });
  } finally {
    if (attached) {
      try { await chrome.debugger.detach(dbg); } catch (_) {}
    }
  }
  await new Promise((r) => setTimeout(r, 800));
  const [{ result: snap }] = await chrome.scripting.executeScript({ target: { tabId }, func: domSnapshotFn });
  return { ok: true, tab_id: tabId, uploaded: pathStr, snapshot: snap };
}

async function resolveTab(tabId) {
  if (tabId) {
    try { return await chrome.tabs.get(Number(tabId)); } catch (_) {}
  }
  const tabs = await chrome.tabs.query({ active: true, lastFocusedWindow: true });
  if (tabs && tabs[0]) return tabs[0];
  const all = await chrome.tabs.query({});
  return all[0] || null;
}

async function handleCmd(cmd) {
  const t = String(cmd.type || "").toLowerCase();
  if (t === "tabs") {
    const tabs = await chrome.tabs.query({});
    return {
      ok: true,
      tabs: tabs.map((x) => ({ id: x.id, active: x.active, title: x.title || "", url: x.url || "" })),
    };
  }
  if (t === "open") {
    const url = String(cmd.url || "").trim();
    if (!isHostAllowed(url)) {
      return { ok: false, error: `Domain nicht auf Allowlist: ${url}` };
    }
    const tab = await chrome.tabs.create({ url, active: true });
    await new Promise((r) => setTimeout(r, 1500));
    const fresh = await chrome.tabs.get(tab.id);
    return { ok: true, tab: { id: fresh.id, title: fresh.title || "", url: fresh.url || url } };
  }
  if (t === "switch") {
    const tab = await resolveTab(cmd.tab_id);
    if (!tab) return { ok: false, error: "Tab nicht gefunden" };
    await chrome.tabs.update(tab.id, { active: true });
    return { ok: true, tab: { id: tab.id, title: tab.title || "", url: tab.url || "" } };
  }
  if (t === "close") {
    const tab = await resolveTab(cmd.tab_id);
    if (!tab) return { ok: false, error: "Tab nicht gefunden" };
    // Never deadlock pollLoop if the tab triggers a native beforeunload dialog
    let closeTimer;
    const outcome = await Promise.race([
      chrome.tabs.remove(tab.id).then(
        () => ({ status: "closed" }),
        (err) => ({ status: "error", error: String((err && err.message) || err) }),
      ),
      new Promise((r) => {
        closeTimer = setTimeout(() => r({ status: "timeout" }), 3000);
      }),
    ]);
    clearTimeout(closeTimer);
    if (outcome.status === "closed") {
      return { ok: true, closed: tab.id };
    }
    if (outcome.status === "timeout") {
      return { ok: false, error: `Tab ${tab.id} konnte nicht innerhalb 3s geschlossen werden (Dialog offen?)` };
    }
    return { ok: false, error: `Tab ${tab.id} schließen fehlgeschlagen: ${outcome.error}` };
  }

  const tab = await resolveTab(cmd.tab_id);
  if (!tab || !tab.id || !tab.url) return { ok: false, error: "Kein aktiver Web-Tab" };
  if (!isHostAllowed(tab.url)) {
    return { ok: false, error: `Aktiver Tab nicht auf Allowlist (${tab.url})` };
  }

  if (t === "snapshot") {
    const [{ result }] = await chrome.scripting.executeScript({ target: { tabId: tab.id }, func: domSnapshotFn });
    return { ok: true, tab_id: tab.id, snapshot: result };
  }
  if (t === "native-click") {
    return await nativeClickTab(tab.id, cmd.id, false);
  }
  if (t === "native-click-text") {
    return await nativeClickTab(tab.id, cmd.text || cmd.id, true);
  }
  if (t === "native-fill") {
    return await nativeFillTab(tab.id, cmd.id, cmd.value);
  }
  if (t === "upload-file") {
    return await uploadFileTab(tab.id, cmd.path || cmd.file, cmd.selector);
  }

  const knownDom = new Set(["batch", "click", "fill", "press", "scroll"]);
  if (!knownDom.has(t)) {
    return { ok: false, error: `Unbekannter Befehl: ${t || "(leer)"}` };
  }
  const actions = t === "batch" ? (cmd.actions || []) : [cmd];
  const [{ result }] = await chrome.scripting.executeScript({
    target: { tabId: tab.id },
    func: domActionFn,
    args: [actions, HARD_BOUNDARY_RX.source],
  });
  await new Promise((r) => setTimeout(r, 250));

  // Post-render verification for fill steps (catches React/Formik async re-render resets)
  if (result && result.ok && Array.isArray(result.steps)) {
    for (let i = 0; i < result.steps.length; i++) {
      const st = result.steps[i];
      if (!st || !st.filled) continue;
      const [{ result: post }] = await chrome.scripting.executeScript({
        target: { tabId: tab.id },
        func: domReadFieldFn,
        args: [st.filled, false],
      });
      if (post && post.ok) {
        st.actual = post.actual;
        const okNow = fillValuesMatch(post.actual, st.expected, st.prev);
        st.ok = okNow;
        st.mismatch = !okNow;
        if (!okNow) {
          st.warning = `Wert nach Render zurückgesetzt (erwartet ${JSON.stringify(st.expected)}, aktuell ${JSON.stringify(post.actual)})`;
        }
      }
    }
    // For single fill: automatically retry stubborn/masked React fields via native CDP Input.insertText
    if (t === "fill" && result.steps.length === 1 && result.steps[0].mismatch && result.steps[0].tag !== "select") {
      try {
        return await nativeFillTab(tab.id, cmd.id, cmd.value, result.steps[0].prev);
      } catch (_) {}
    }
    const badFill = result.steps.find((s) => s && s.filled && s.mismatch);
    if (badFill) {
      result.ok = false;
      result.error = badFill.warning || `Feld ${badFill.filled} hat den Wert nicht übernommen`;
    }
  }

  const [{ result: snap }] = await chrome.scripting.executeScript({ target: { tabId: tab.id }, func: domSnapshotFn });
  return { ...result, tab_id: tab.id, snapshot: snap };
}

async function pollLoop() {
  const now = Date.now();
  if (polling && (now - lastPollBeat) < 25000) return;
  const myGen = ++pollGen;
  polling = true;
  lastPollBeat = now;
  if (!CFG.token) await loadConfig();
  let backoffMs = 500;
  try {
    while (CFG.token && myGen === pollGen) {
      lastPollBeat = Date.now();
      try {
        const r = await fetchWithTimeout(
          `${CFG.bridgeUrl}/poll`,
          {
            method: "POST",
            headers: { "Content-Type": "application/json", "X-Octo-VM-Token": CFG.token },
            body: JSON.stringify({ ts: Date.now() }),
          },
          12000
        );
        if (myGen !== pollGen) break;
        if (r.status === 401) {
          await loadConfig();
          await new Promise((res) => setTimeout(res, backoffMs));
          backoffMs = Math.min(backoffMs * 2, 2000);
          continue;
        }
        if (r.ok) {
          backoffMs = 500;
          const d = await r.json();
          if (d && Array.isArray(d.allowlist)) CFG.allowlist = d.allowlist;
          if (d && d.cmd) {
            lastPollBeat = Date.now();
            let res;
            let cmdTimer;
            try {
              res = await Promise.race([
                handleCmd(d.cmd),
                new Promise((resolve) => {
                  cmdTimer = setTimeout(() => resolve({ ok: false, error: "VM-Chrome Befehl Timeout (18s)" }), 18000);
                }),
              ]);
            } catch (e) { res = { ok: false, error: String(e && e.message || e) }; }
            finally { clearTimeout(cmdTimer); }
            lastPollBeat = Date.now();
            await fetchWithTimeout(
              `${CFG.bridgeUrl}/result`,
              {
                method: "POST",
                headers: { "Content-Type": "application/json", "X-Octo-VM-Token": CFG.token },
                body: JSON.stringify({ cmd_id: d.cmd.cmd_id, result: res }),
              },
              10000
            );
            continue;
          }
        } else {
          await new Promise((res) => setTimeout(res, backoffMs));
          backoffMs = Math.min(backoffMs * 2, 2000);
          continue;
        }
      } catch (_) {
        await new Promise((res) => setTimeout(res, backoffMs));
        backoffMs = Math.min(backoffMs * 2, 2000);
        continue;
      }
      await new Promise((res) => setTimeout(res, 150));
    }
  } finally {
    if (myGen === pollGen) polling = false;
  }
}

chrome.alarms.create("octo_vm_keepalive", { periodInMinutes: 0.5 });
chrome.alarms.onAlarm.addListener(() => { pollLoop(); });
chrome.runtime.onStartup.addListener(() => { pollLoop(); });
chrome.runtime.onInstalled.addListener(() => { pollLoop(); });
pollLoop();
