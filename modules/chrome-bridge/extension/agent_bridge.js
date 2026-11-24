(() => {
  if (window.__octoBridgeLoaded) return;
  window.__octoBridgeLoaded = true;

  let active = false, timer = null, cfg = null, startedAt = 0;
  const MAX_MS = 15 * 60 * 1000;
  const CRITICAL_RX = /\b(delete|löschen|entfernen|remove|pay|bezahlen|kaufen|purchase|submit|senden|abschicken|save|speichern|erstellen|create|grant|admin|confirm|bestätigen)\b/i;

  function removeBanner() {
    const el = document.getElementById("__octo_bridge_banner");
    if (el) el.remove();
  }

  function showBanner(host) {
    removeBanner();
    const b = document.createElement("div");
    b.id = "__octo_bridge_banner";
    b.style.cssText = [
      "position:fixed", "top:10px", "right:10px", "z-index:2147483647",
      "background:#111827", "color:#fff", "border:2px solid #e11d48",
      "border-radius:8px", "padding:7px 11px", "font:700 12px/1.2 Inter,system-ui,sans-serif",
      "display:flex", "align-items:center", "gap:8px", "box-shadow:0 10px 30px rgba(0,0,0,.35)"
    ].join(";");
    const txt = document.createElement("span");
    txt.textContent = `🔴 Octo aktiv (${host})`;
    const btn = document.createElement("button");
    btn.textContent = "Stopp";
    btn.style.cssText = "background:#e11d48;color:#fff;border:none;border-radius:4px;padding:3px 8px;font:700 11px Inter,sans-serif;cursor:pointer";
    btn.onclick = () => window.__octoStopBridge();
    b.append(txt, btn);
    document.documentElement.appendChild(b);
  }

  function takeSnapshot() {
    const items = [];
    const els = document.querySelectorAll("a, button, input, textarea, select, [role='button']");
    let idx = 0;
    for (const el of els) {
      if (idx >= 120) break;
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
    return {
      url: location.href,
      host: location.hostname,
      title: document.title,
      headings,
      elements: items,
    };
  }

  async function execCmd(cmd) {
    if (!cmd || !cmd.type) return { ok: true };
    if (location.hostname !== cfg.lockedHost) {
      return { ok: false, error: `Domain-Lock verletzt (${location.hostname} != ${cfg.lockedHost})` };
    }
    if (cmd.type === "stop") {
      window.__octoStopBridge();
      return { ok: true, stopped: true };
    }
    if (cmd.type === "snapshot") {
      return { ok: true, snapshot: takeSnapshot() };
    }
    if (cmd.type === "scroll") {
      window.scrollBy({ top: Number(cmd.dy || 400), behavior: "smooth" });
      return { ok: true, scrollY: Math.round(window.scrollY) };
    }
    if (cmd.type === "click") {
      const el = document.querySelector(`[data-octo-id="${CSS.escape(String(cmd.id || ""))}"]`);
      if (!el) return { ok: false, error: "Element nicht gefunden: " + cmd.id };
      const lbl = (el.innerText || el.getAttribute("aria-label") || "").replace(/\s+/g, " ").trim().slice(0, 60);
      if (CRITICAL_RX.test(lbl)) {
        const ok = window.confirm(`Octo möchte klicken auf:\n„${lbl}“\n\nErlauben?`);
        if (!ok) return { ok: false, error: "Vom Nutzer abgelehnt" };
      }
      el.scrollIntoView({ block: "center", behavior: "instant" });
      el.click();
      return { ok: true, clicked: lbl || cmd.id };
    }
    if (cmd.type === "fill") {
      const el = document.querySelector(`[data-octo-id="${CSS.escape(String(cmd.id || ""))}"]`);
      if (!el) return { ok: false, error: "Feld nicht gefunden: " + cmd.id };
      const type = (el.getAttribute("type") || "").toLowerCase();
      if (type === "password") return { ok: false, error: "Passwortfelder sind für Octo gesperrt" };
      el.focus();
      el.value = String(cmd.value || "");
      el.dispatchEvent(new Event("input", { bubbles: true }));
      el.dispatchEvent(new Event("change", { bubbles: true }));
      return { ok: true, filled: cmd.id };
    }
    return { ok: false, error: "Unbekannter Befehl: " + cmd.type };
  }

  async function pollOnce(lastResult = null) {
    if (!active || !cfg) return;
    if (Date.now() - startedAt > MAX_MS) {
      window.__octoStopBridge();
      return;
    }
    try {
      const body = {
        url: location.href,
        host: location.hostname,
        title: document.title,
      };
      if (lastResult) body.result = lastResult;
      const r = await fetch(`${cfg.boardUrl}/api/ext/session/${encodeURIComponent(cfg.sid)}/poll`, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Octo-Ext-Token": cfg.token,
        },
        body: JSON.stringify(body),
      });
      if (r.status === 401 || r.status === 404 || r.status === 410) {
        window.__octoStopBridge();
        return;
      }
      if (!r.ok) return;
      const data = await r.json();
      if (data.status === "closed") {
        window.__octoStopBridge();
        return;
      }
      if (data.cmd) {
        const res = await execCmd(data.cmd);
        res.cmd_id = data.cmd.cmd_id || "";
        if (active) await pollOnce(res);
      }
    } catch (_) {}
  }

  window.__octoStartBridge = (c) => {
    cfg = c;
    active = true;
    startedAt = Date.now();
    showBanner(c.lockedHost);
    if (timer) clearInterval(timer);
    pollOnce({ ok: true, snapshot: takeSnapshot(), cmd_id: "init" });
    timer = setInterval(() => pollOnce(null), 1200);
  };

  window.__octoStopBridge = () => {
    active = false;
    if (timer) { clearInterval(timer); timer = null; }
    removeBanner();
    cfg = null;
  };
})();
