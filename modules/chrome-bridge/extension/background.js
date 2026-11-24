// Manifest V3 background service worker: relays HTTPS polls to the user's Octo Board
// outside any webpage's Content-Security-Policy (connect-src). Zero extra permissions needed.
chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  if (!msg || msg.type !== "octo_poll") return false;
  (async () => {
    try {
      const r = await fetch(`${msg.boardUrl}/api/ext/session/${encodeURIComponent(msg.sid)}/poll`, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Octo-Ext-Token": msg.token,
        },
        body: JSON.stringify(msg.body || {}),
      });
      const text = await r.text();
      let data = {};
      try { data = JSON.parse(text); } catch (_) {}
      sendResponse({ ok: r.ok, status: r.status, data });
    } catch (e) {
      sendResponse({ ok: false, status: 0, error: String(e && e.message || e) });
    }
  })();
  return true; // keep message channel open for async response
});
