(() => {
  if (window.__octoBridgeLoaded) return;
  window.__octoBridgeLoaded = true;

  let active = false, timer = null, cfg = null, startedAt = 0, busy = false;
  const MAX_MS = 15 * 60 * 1000;
  // Hard irreversible boundaries (ALWAYS require confirmation)
  const HARD_BOUNDARY_RX = /\b(delete|löschen|entfernen|remove|pay|bezahlen|kaufen|purchase|überweisen|transfer|send money|geld senden)\b/i;
  // Strict mode additionally confirms save/create/submit
  const STRICT_RX = /\b(save|speichern|create|erstellen|submit|senden|abschicken|confirm|bestätigen|grant)\b/i;

  function removeBanner() {
    const el = document.getElementById("__octo_bridge_banner");
    if (el) el.remove();
  }

  function showBanner(host, mode) {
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
    txt.textContent = `🔴 Octo ${mode === "auto" ? "⚡Auto" : "🛡️Streng"} (${host})`;
    const btn = document.createElement("button");
    btn.textContent = "Stopp";
    btn.style.cssText = "background:#e11d48;color:#fff;border:none;border-radius:4px;padding:3px 8px;font:700 11px Inter,sans-serif;cursor:pointer";
    btn.onclick = () => window.__octoStopBridge();
    b.append(txt, btn);
    document.documentElement.appendChild(b);
  }

  function takeSnapshot() {
    const items = [];
    const els = document.querySelectorAll("a, button, input, textarea, select, [role='button'], [role='menuitem'], [role='textbox'], [role='combobox'], [role='option'], [role='listbox'], [role='radio'], [role='checkbox'], [role='switch'], [contenteditable]:not([contenteditable='false'])");
    let idx = 0;
    for (const el of els) {
      if (idx >= 140) break;
      if (el.closest("#__octo_bridge_banner")) continue;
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

  async function execSingle(cmd) {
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
      window.scrollBy({ top: Number(cmd.dy || 400), behavior: "instant" });
      return { ok: true, scrollY: Math.round(window.scrollY) };
    }
    if (cmd.type === "wait") {
      await new Promise((r) => setTimeout(r, Math.min(3000, Math.max(100, Number(cmd.ms || 400)))));
      return { ok: true };
    }
    if (cmd.type === "click") {
      const el = document.querySelector(`[data-octo-id="${CSS.escape(String(cmd.id || ""))}"]`);
      if (!el) return { ok: false, error: "Element nicht gefunden: " + cmd.id };
      const lbl = (el.innerText || el.getAttribute("aria-label") || "").replace(/\s+/g, " ").trim().slice(0, 60);
      const needConfirm = HARD_BOUNDARY_RX.test(lbl) || (cfg.mode === "strict" && STRICT_RX.test(lbl));
      if (needConfirm) {
        const ok = window.confirm(`Octo Sicherheits-Stopp:\nKlick auf „${lbl}“ erlauben?`);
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
      const ac = (el.getAttribute("autocomplete") || "").toLowerCase();
      if (type === "password" || /cc-|password/.test(ac)) {
        return { ok: false, error: "Passwortfelder sind für Octo gesperrt" };
      }
      el.scrollIntoView({ block: "center", behavior: "instant" });
      el.focus();
      const val = String(cmd.value ?? "");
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
      // Allow React/Formik re-render to settle before verifying actual DOM value
      await new Promise((r) => setTimeout(r, 120));
      const actual = el.isContentEditable ? String(el.innerText || el.textContent || "").trim() : String(el.value ?? "");
      const expDigits = expected.replace(/\D+/g, "");
      const actDigits = actual.replace(/\D+/g, "");
      const digitsMatch = expDigits.length >= 4 && actDigits.length >= expDigits.length && actDigits.endsWith(expDigits);
      const matched = actual === expected || actual.trim() === expected.trim() || digitsMatch;
      if (!matched) {
        return {
          ok: false,
          filled: cmd.id,
          actual,
          expected,
          mismatch: true,
          error: `Wert wurde vom Feld nicht übernommen (erwartet ${JSON.stringify(expected)}, aktuell ${JSON.stringify(actual)})`,
        };
      }
      return { ok: true, filled: cmd.id, actual, expected };
    }
    return { ok: false, error: "Unbekannter Befehl: " + cmd.type };
  }

  async function execCmd(cmd) {
    if (cmd && cmd.type === "batch" && Array.isArray(cmd.actions)) {
      const results = [];
      for (const act of cmd.actions.slice(0, 10)) {
        const r = await execSingle(act);
        results.push(r);
        if (!r.ok) return { ok: false, error: r.error, steps: results };
        await new Promise((res) => setTimeout(res, 120));
      }
      await new Promise((res) => setTimeout(res, 350));
      return { ok: true, steps: results, snapshot: takeSnapshot() };
    }
    return execSingle(cmd);
  }

  async function pollOnce(lastResult = null) {
    if (!active || !cfg || (busy && !lastResult)) return;
    if (Date.now() - startedAt > MAX_MS) {
      window.__octoStopBridge();
      return;
    }
    busy = true;
    try {
      const body = { url: location.href, host: location.hostname, title: document.title };
      if (lastResult) body.result = lastResult;
      const resp = await new Promise((resolve) => {
        chrome.runtime.sendMessage(
          { type: "octo_poll", boardUrl: cfg.boardUrl, sid: cfg.sid, token: cfg.token, body },
          (res) => resolve(res || { ok: false, status: 0 })
        );
      });
      if (resp.status === 401 || resp.status === 404 || resp.status === 410) {
        window.__octoStopBridge();
        return;
      }
      if (!resp.ok) return;
      const data = resp.data || {};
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
    finally { busy = false; }
  }

  window.__octoStartBridge = (c) => {
    cfg = c;
    active = true;
    startedAt = Date.now();
    showBanner(c.lockedHost, c.mode || "auto");
    if (timer) clearInterval(timer);
    pollOnce({ ok: true, snapshot: takeSnapshot(), cmd_id: "init" });
    timer = setInterval(() => pollOnce(null), 350);
  };

  window.__octoStopBridge = () => {
    active = false;
    if (timer) { clearInterval(timer); timer = null; }
    removeBanner();
    cfg = null;
  };
})();
