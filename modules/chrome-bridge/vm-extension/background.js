// Octo VM Chrome Manager — 24/7 Multi-Tab Service Worker (localhost-only bridge)
// Talks strictly to 127.0.0.1:8792 using the local token baked into vm_config.json (chmod 600).
// Enforces domain allowlist, blocks password fields, and blocks irreversible destructive clicks.

let CFG = { bridgeUrl: "http://127.0.0.1:8792", token: "", allowlist: [] };
let polling = false;

const HARD_BOUNDARY_RX = /\b(delete|löschen|entfernen|remove|pay|bezahlen|kaufen|purchase|überweisen|transfer|send money|geld senden)\b/i;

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
  const items = [];
  const els = document.querySelectorAll("a, button, input, textarea, select, [role='button']");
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
      label,
      val: isPwd ? "[PROTECTED]" : (tag === "input" || tag === "textarea" || tag === "select" ? String(el.value || "").slice(0, 40) : undefined),
    });
  }
  const headings = Array.from(document.querySelectorAll("h1,h2,h3"))
    .map((h) => (h.innerText || "").replace(/\s+/g, " ").trim())
    .filter(Boolean)
    .slice(0, 12);
  return { url: location.href, host: location.hostname, title: document.title, headings, elements: items };
}

function domActionFn(actions, hardRxSource) {
  const hardRx = new RegExp(hardRxSource, "i");
  const results = [];
  for (const act of actions) {
    if (!act || !act.type) continue;
    if (act.type === "scroll") {
      window.scrollBy({ top: Number(act.dy || 400), behavior: "instant" });
      results.push({ ok: true, scrollY: Math.round(window.scrollY) });
    } else if (act.type === "click") {
      const el = document.querySelector(`[data-octo-id="${CSS.escape(String(act.id || ""))}"]`);
      if (!el) return { ok: false, error: "Element nicht gefunden: " + act.id, steps: results };
      const lbl = (el.innerText || el.getAttribute("aria-label") || "").replace(/\s+/g, " ").trim().slice(0, 60);
      if (hardRx.test(lbl)) {
        return { ok: false, error: `Sicherheits-Stopp: Klick auf „${lbl}“ erfordert menschliche Freigabe`, steps: results };
      }
      el.scrollIntoView({ block: "center", behavior: "instant" });
      el.click();
      results.push({ ok: true, clicked: lbl || act.id });
    } else if (act.type === "fill") {
      const el = document.querySelector(`[data-octo-id="${CSS.escape(String(act.id || ""))}"]`);
      if (!el) return { ok: false, error: "Feld nicht gefunden: " + act.id, steps: results };
      const type = (el.getAttribute("type") || "").toLowerCase();
      if (type === "password") return { ok: false, error: "Passwortfelder sind gesperrt", steps: results };
      el.focus();
      el.value = String(act.value || "");
      el.dispatchEvent(new Event("input", { bubbles: true }));
      el.dispatchEvent(new Event("change", { bubbles: true }));
      results.push({ ok: true, filled: act.id });
    }
  }
  return { ok: true, steps: results };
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
    await chrome.tabs.remove(tab.id);
    return { ok: true, closed: tab.id };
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

  const actions = t === "batch" ? (cmd.actions || []) : [cmd];
  const [{ result }] = await chrome.scripting.executeScript({
    target: { tabId: tab.id },
    func: domActionFn,
    args: [actions, HARD_BOUNDARY_RX.source],
  });
  await new Promise((r) => setTimeout(r, 250));
  const [{ result: snap }] = await chrome.scripting.executeScript({ target: { tabId: tab.id }, func: domSnapshotFn });
  return { ...result, tab_id: tab.id, snapshot: snap };
}

async function pollLoop() {
  if (polling) return;
  polling = true;
  if (!CFG.token) await loadConfig();
  while (CFG.token) {
    try {
      const r = await fetch(`${CFG.bridgeUrl}/poll`, {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-Octo-VM-Token": CFG.token },
        body: JSON.stringify({ ts: Date.now() }),
      });
      if (r.ok) {
        const d = await r.json();
        if (d && Array.isArray(d.allowlist)) CFG.allowlist = d.allowlist;
        if (d && d.cmd) {
          let res;
          try { res = await handleCmd(d.cmd); } catch (e) { res = { ok: false, error: String(e && e.message || e) }; }
          await fetch(`${CFG.bridgeUrl}/result`, {
            method: "POST",
            headers: { "Content-Type": "application/json", "X-Octo-VM-Token": CFG.token },
            body: JSON.stringify({ cmd_id: d.cmd.cmd_id, result: res }),
          });
          continue;
        }
      }
    } catch (_) {
      await new Promise((r) => setTimeout(r, 1500));
    }
    await new Promise((r) => setTimeout(r, 150));
  }
  polling = false;
}

chrome.alarms.create("octo_vm_keepalive", { periodInMinutes: 0.4 });
chrome.alarms.onAlarm.addListener(() => { pollLoop(); });
chrome.runtime.onStartup.addListener(() => { pollLoop(); });
chrome.runtime.onInstalled.addListener(() => { pollLoop(); });
pollLoop();
