const $ = (id) => document.getElementById(id);
const setStatus = (txt) => { $("status").textContent = txt; };

async function initPopup() {
  // 1) Load instance-bound Board URL baked by deploy.sh into config.json (zero typos!)
  let bakedUrl = "";
  try {
    const r = await fetch(chrome.runtime.getURL("config.json"));
    if (r.ok) {
      const cfg = await r.json();
      if (cfg && typeof cfg.boardUrl === "string" && /^https:\/\/[a-z0-9.-]+/i.test(cfg.boardUrl)) {
        bakedUrl = cfg.boardUrl.replace(/\/+$/, "");
      }
    }
  } catch (_) {}

  if (bakedUrl) {
    $("boardUrl").value = bakedUrl;
    $("boardUrl").readOnly = true;
    $("urlLockTag").textContent = "· 🔒 fest gebunden";
  } else {
    chrome.storage.local.get(["octoBoardUrl"], (res) => {
      if (res && res.octoBoardUrl) $("boardUrl").value = res.octoBoardUrl;
    });
  }

  // 2) Show Earned Autonomy domain trust count for the current active tab
  try {
    const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
    if (tab && tab.url && tab.url.startsWith("http")) {
      const host = new URL(tab.url).hostname;
      chrome.storage.local.get(["trustedHosts"], (res) => {
        const cnt = ((res && res.trustedHosts) || {})[host] || 0;
        if (cnt >= 2) {
          $("trustBadge").style.display = "block";
          $("trustBadge").textContent = `🟢 Trusted Domain (${host} · ${cnt}× sauber gelaufen)`;
        } else if (cnt === 1) {
          $("trustBadge").style.display = "block";
          $("trustBadge").style.color = "#6b7280";
          $("trustBadge").textContent = `Domain-Vertrauen: 1/2 Durchgänge (${host})`;
        }
      });
    }
  } catch (_) {}
}
initPopup();

$("btnConnect").addEventListener("click", async () => {
  const boardUrl = ($("boardUrl").value || "").trim().replace(/\/+$/, "");
  const pairCode = ($("pairCode").value || "").trim();
  const mode = (document.querySelector('input[name="octoMode"]:checked') || {}).value || "auto";
  if (!/^https:\/\/[a-z0-9.-]+/i.test(boardUrl)) {
    setStatus("Bitte gültige https:// Octo Board URL eingeben.");
    return;
  }
  const parts = pairCode.split(":");
  if (parts.length !== 2 || !parts[0].startsWith("ext-") || parts[1].length < 16) {
    setStatus("Ungültiger Pairing-Code (Format: ext-...:token).");
    return;
  }
  const [sid, token] = parts;
  if (!$("boardUrl").readOnly) {
    await chrome.storage.local.set({ octoBoardUrl: boardUrl });
  }

  try {
    const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
    if (!tab || !tab.id || !tab.url || !tab.url.startsWith("http")) {
      setStatus("Bitte zuerst einen normalen Web-Tab (https://…) öffnen.");
      return;
    }
    const host = new URL(tab.url).hostname;
    const stored = await chrome.storage.local.get(["trustedHosts"]);
    const trustedHosts = (stored && stored.trustedHosts) || {};
    trustedHosts[host] = (trustedHosts[host] || 0) + 1;
    await chrome.storage.local.set({ trustedHosts });

    await chrome.scripting.executeScript({
      target: { tabId: tab.id },
      files: ["agent_bridge.js"],
    });
    await chrome.scripting.executeScript({
      target: { tabId: tab.id },
      func: (cfg) => { if (window.__octoStartBridge) window.__octoStartBridge(cfg); },
      args: [{ boardUrl, sid, token, lockedHost: host, mode, trustCount: trustedHosts[host] }],
    });
    $("pairCode").value = "";
    setStatus(`✓ Verbunden mit ${host} (${mode === "auto" ? "⚡ Auto" : "🛡️ Streng"} · 15 Min.).`);
  } catch (e) {
    setStatus("Fehler: " + (e && e.message || e));
  }
});

$("btnStop").addEventListener("click", async () => {
  try {
    const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
    if (tab && tab.id) {
      await chrome.scripting.executeScript({
        target: { tabId: tab.id },
        func: () => { if (window.__octoStopBridge) window.__octoStopBridge(); },
      });
    }
    setStatus("⏹ Getrennt.");
  } catch (e) {
    setStatus("Hinweis: " + (e && e.message || e));
  }
});
