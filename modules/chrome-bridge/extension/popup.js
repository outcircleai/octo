const $ = (id) => document.getElementById(id);
const setStatus = (txt) => { $("status").textContent = txt; };

chrome.storage.local.get(["octoBoardUrl"], (res) => {
  if (res && res.octoBoardUrl) $("boardUrl").value = res.octoBoardUrl;
});

$("btnConnect").addEventListener("click", async () => {
  const boardUrl = ($("boardUrl").value || "").trim().replace(/\/+$/, "");
  const pairCode = ($("pairCode").value || "").trim();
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
  await chrome.storage.local.set({ octoBoardUrl: boardUrl });

  try {
    const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
    if (!tab || !tab.id || !tab.url || !tab.url.startsWith("http")) {
      setStatus("Bitte zuerst einen normalen Web-Tab (https://…) öffnen.");
      return;
    }
    const host = new URL(tab.url).hostname;
    await chrome.scripting.executeScript({
      target: { tabId: tab.id },
      files: ["agent_bridge.js"],
    });
    await chrome.scripting.executeScript({
      target: { tabId: tab.id },
      func: (cfg) => { if (window.__octoStartBridge) window.__octoStartBridge(cfg); },
      args: [{ boardUrl, sid, token, lockedHost: host }],
    });
    $("pairCode").value = "";
    setStatus(`✓ Verbunden mit ${host} (15 Min. Limit). Du kannst dieses Popup schließen.`);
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
