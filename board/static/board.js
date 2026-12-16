/* Octo Slim Board UI: 1 single card format, ETag/304 + hidden-tab poll pause, safe XSS escaping */
(() => {
  "use strict";

  const state = {
    tab: "cards",
    chatCardId: "",
    etag: "",
    pushSyncedEndpoint: "",
    data: { cards: [], chat: [], rules: [], activity: [], stopps: [], health: {} },
    timer: null,
  };

  const $ = (id) => document.getElementById(id);
  const esc = (v) =>
    String(v ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");

  const safeHref = (u) => (typeof u === "string" && /^https:\/\/[^\s"'<>]+$/i.test(u) ? u : "");

  function urlB64ToBytes(b64) {
    const pad = "=".repeat((4 - (b64.length % 4)) % 4);
    const raw = atob((b64 + pad).replace(/-/g, "+").replace(/_/g, "/"));
    return Uint8Array.from(raw, (c) => c.charCodeAt(0));
  }

  async function ensurePushSubscribed(interactive = false) {
    const vapidKey = String((state.data && state.data.vapid_public_key) || "").trim();
    if (!vapidKey || !("serviceWorker" in navigator) || !("PushManager" in window) || !("Notification" in window)) return;
    const perm = interactive ? await Notification.requestPermission() : Notification.permission;
    const btn = $("btn-push");
    if (btn) btn.classList.toggle("hidden", perm !== "default");
    if (perm !== "granted") return;
    const reg = await navigator.serviceWorker.ready;
    let sub = await reg.pushManager.getSubscription();
    if (!sub) {
      sub = await reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: urlB64ToBytes(vapidKey) });
    }
    const j = sub.toJSON ? sub.toJSON() : {};
    if (j.endpoint && (interactive || j.endpoint !== state.pushSyncedEndpoint)) {
      await api("/api/push/subscribe", { method: "POST", body: JSON.stringify({ endpoint: j.endpoint, keys: j.keys || {} }) });
      state.pushSyncedEndpoint = j.endpoint;
    }
  }

  async function api(path, opts = {}) {
    const res = await fetch(path, {
      credentials: "same-origin",
      ...opts,
      headers: { "Content-Type": "application/json", ...(opts.headers || {}) },
    });
    if (res.status === 401) {
      window.location.reload();
      throw new Error("unauthenticated");
    }
    if (res.status === 304) return { status: 304 };
    const body = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(body.error || `HTTP ${res.status}`);
    return { status: res.status, body, etag: res.headers.get("ETag") || "" };
  }

  function formatActionPreview(act) {
    if (!act || typeof act !== "object") return "(keine Aktion)";
    const op = act.op || "unknown";
    const p = act.params && typeof act.params === "object" ? act.params : {};
    const lines = [`op: ${op}`];
    for (const [k, v] of Object.entries(p)) {
      const s = typeof v === "string" ? v : JSON.stringify(v);
      lines.push(`${k}: ${s.length > 220 ? s.slice(0, 220) + "…" : s}`);
    }
    return lines.join("\n");
  }

  function isGlobalStopped() {
    return (state.data.stopps || []).some((s) => s && s.active !== false && (s.scope === "all" || s.id === "all"));
  }

  function renderBannerAndHealth() {
    const h = state.data.health || {};
    const redCount = Number(h.red_count || 0);
    const activeStops = (state.data.stopps || []).filter((s) => s && s.active !== false);
    const banner = $("error-banner");
    const msgs = [];
    if (activeStops.length > 0) {
      msgs.push(`NOT-AUS aktiv (${activeStops.map((s) => s.scope || s.id).join(", ")})`);
    }
    if (redCount > 0) {
      const items = (h.red_items || []).map((i) => `${i.id}: ${i.reason || "RED"}`).join(" · ");
      msgs.push(`${redCount} System-Fehler (RED)${items ? " — " + items : ""}`);
    }
    if (msgs.length > 0) {
      banner.textContent = msgs.join("  |  ");
      banner.classList.remove("hidden");
    } else {
      banner.classList.add("hidden");
    }

    const pill = $("health-pill");
    const hTs = h.updated_at ? Date.parse(h.updated_at) : NaN;
    const hStale = !Number.isFinite(hTs) || Date.now() - hTs > 10 * 60 * 1000;
    if (activeStops.length > 0) {
      pill.textContent = "NOT-AUS";
      pill.className = "pill pill-danger";
    } else if (redCount > 0) {
      pill.textContent = `${redCount} RED`;
      pill.className = "pill pill-danger";
    } else if (hStale) {
      pill.textContent = "Worker-Status veraltet";
      pill.className = "pill pill-warn";
    } else {
      pill.textContent = `OK · ${Number(h.queued_count || 0)} Queue`;
      pill.className = "pill pill-ok";
    }

    const stopBtn = $("btn-stop");
    const stopped = isGlobalStopped();
    stopBtn.textContent = stopped ? "NOT-AUS aufheben" : "NOT-AUS";
    stopBtn.classList.toggle("active", stopped);
  }

  /* Single Card Format (ARCHITECTURE.md Principle 3) — zero legacy layout branches */
  function renderCard(c) {
    const op = String((c.action && c.action.op) || "");
    const cls = Number(c.action_class || (c.action && c.action.action_class) || 3);
    const pillCls = cls === 3 || op === "rule.upsert" ? "pill-warn" : "pill-ok";
    const pillTxt = cls === 3 ? "1-Klick extern" : op === "rule.upsert" ? "1-Klick Regel" : "Auto-fähig";
    const status = String(c.status || "open");
    const disabled = status !== "open" ? "disabled" : "";
    const statusBadge = status === "open" ? "" : `<span class="pill pill-muted">${esc(status)}</span>`;
    return `
      <article class="card" data-card-id="${esc(c.id)}">
        <div class="card-head">
          <div>
            <span class="pill pill-muted">${esc(c.source || c.scope || "Octo")}</span>
            <span class="pill ${pillCls}">${pillTxt}</span>
            ${statusBadge}
          </div>
          <span class="muted">v:${esc(c.action_version || "-")}</span>
        </div>
        <div class="card-title">${esc(c.title || c.id)}</div>
        ${c.summary ? `<div>${esc(c.summary)}</div>` : ""}
        ${c.card_reason ? `<div class="muted">Grund: ${esc(c.card_reason)}</div>` : ""}
        <div class="card-action">${esc(formatActionPreview(c.action))}</div>
        ${c.result_note ? `<div class="muted">${esc(c.result_note)}</div>` : ""}
        <div class="card-btns">
          <button type="button" class="btn btn-primary" data-act="approve" data-cid="${esc(c.id)}" data-ver="${esc(c.action_version || "")}" ${disabled}>Ausführen</button>
          <button type="button" class="btn" data-act="reject" data-cid="${esc(c.id)}" ${disabled}>Ablehnen</button>
          <button type="button" class="btn btn-ghost" data-act="chat" data-cid="${esc(c.id)}">Chat</button>
        </div>
      </article>`;
  }

  function renderCards() {
    const cards = state.data.cards || [];
    const active = cards.filter((c) => c.status === "open" || c.status === "executing");
    const recent = cards.filter((c) => c.status !== "open" && c.status !== "executing").slice(0, 10);
    $("cnt-cards").textContent = String(active.length);
    const el = $("panel-cards");
    if (!active.length && !recent.length) {
      el.innerHTML = `<div class="card"><div class="muted">Keine offenen Karten.</div></div>`;
      return;
    }
    el.innerHTML =
      active.map(renderCard).join("") +
      (recent.length ? `<div class="muted">Zuletzt erledigt</div>` + recent.map(renderCard).join("") : "");
  }

  function renderRules() {
    const rules = state.data.rules || [];
    $("cnt-rules").textContent = String(rules.filter((r) => r.active !== false).length);
    const el = $("panel-rules");
    if (!rules.length) {
      el.innerHTML = `<div class="card"><div class="muted">Noch keine Regeln gespeichert.</div></div>`;
      return;
    }
    el.innerHTML = rules
      .map((r) => {
        const active = r.active !== false;
        const auto = r.auto === true;
        return `
          <article class="card">
            <div class="card-head">
              <div>
                <span class="pill pill-muted">${esc(r.scope || "all")}</span>
                <span class="pill ${auto ? "pill-ok" : "pill-muted"}">${auto ? "Auto" : "1-Klick"}</span>
                <span class="pill pill-muted">${esc(r.action_type || "-")}</span>
              </div>
              <span class="muted">Hits: ${Number(r.hits || 0)}</span>
            </div>
            <div>${esc(r.text || "")}</div>
            ${r.allowed_target ? `<div class="muted">Ziel: ${esc(r.allowed_target)}</div>` : ""}
            <div class="card-btns">
              <button type="button" class="btn btn-sm" data-rule-toggle="${esc(r.id)}" data-field="active" data-next="${!active}">${active ? "Deaktivieren" : "Aktivieren"}</button>
              <button type="button" class="btn btn-sm" data-rule-toggle="${esc(r.id)}" data-field="auto" data-next="${!auto}">${auto ? "Auf 1-Klick" : "Auf Auto"}</button>
              <button type="button" class="btn btn-sm btn-danger" data-rule-del="${esc(r.id)}">Löschen</button>
            </div>
          </article>`;
      })
      .join("");
  }

  function renderActivity() {
    const rows = state.data.activity || [];
    const el = $("panel-activity");
    if (!rows.length) {
      el.innerHTML = `<div class="card"><div class="muted">Noch keine Aktivitäten protokolliert.</div></div>`;
      return;
    }
    el.innerHTML = rows
      .map((a) => {
        const href = safeHref(a.receipt_url);
        return `
          <article class="card">
            <div class="card-head">
              <div>
                <span class="pill ${a.mode === "AUTO" ? "pill-ok" : "pill-muted"}">${esc(a.mode || "ALLOW")}</span>
                <span class="pill pill-muted">${esc(a.op || "")}</span>
              </div>
              <span class="muted">${esc(a.ts || "")}</span>
            </div>
            <div>${esc(a.summary || "")}</div>
            ${href ? `<a href="${esc(href)}" target="_blank" rel="noopener noreferrer">Beleg öffnen</a>` : ""}
          </article>`;
      })
      .join("");
  }

  function renderChat() {
    const cid = state.chatCardId;
    $("chat-scope").textContent = cid ? `Karte: ${cid}` : "Allgemein";
    $("btn-chat-clear-card").classList.toggle("hidden", !cid);
    const msgs = (state.data.chat || []).filter((m) => (cid ? m.card_id === cid : !m.card_id));
    const el = $("chat-log");
    if (!msgs.length) {
      el.innerHTML = `<div class="muted">${cid ? "Noch keine Fragen zu dieser Karte." : "Noch keine Chat-Nachrichten."}</div>`;
      return;
    }
    el.innerHTML = msgs
      .map((m) => {
        const hasPatch = m.proposed_patch && !m.patch_applied && m.base_action_version;
        const patchHtml = hasPatch
          ? `<div class="patch-box">
               <div class="muted">Vorgeschlagene Karten-Änderung (v:${esc(m.preview_action_version || "")}):</div>
               <div class="card-action">${esc(formatActionPreview(m.preview_action || m.proposed_patch))}</div>
               <button type="button" class="btn btn-primary btn-sm" data-apply-patch="${esc(m.id)}">Änderung übernehmen</button>
             </div>`
          : m.patch_applied
            ? `<div class="muted">Änderung übernommen (v:${esc(m.applied_action_version || "")}).</div>`
            : "";
        return `
          <div class="msg">
            <div class="msg-q">${esc(m.question || "")}</div>
            <div class="msg-a">${esc(m.answer || (m.status === "open" || m.status === "streaming" ? "Denkt nach …" : ""))}</div>
            ${patchHtml}
          </div>`;
      })
      .join("");
    el.scrollTop = el.scrollHeight;
  }

  function renderAll() {
    renderBannerAndHealth();
    renderCards();
    renderRules();
    renderActivity();
    renderChat();
  }

  function nextPollMs() {
    const pending = (state.data.chat || []).some((m) => m.status === "open" || m.status === "streaming");
    return pending ? 3000 : 15000;
  }

  function schedulePoll() {
    clearTimeout(state.timer);
    if (document.hidden) return;
    state.timer = setTimeout(poll, nextPollMs());
  }

  async function poll(force = false) {
    if (document.hidden && !force) return;
    try {
      const headers = force || !state.etag ? {} : { "If-None-Match": state.etag };
      const res = await api("/api/bootstrap", { headers });
      if (res.status === 200) {
        state.data = res.body;
        state.etag = res.etag;
        renderAll();
        ensurePushSubscribed(false).catch(() => {});
      } else if (res.status === 304) {
        renderBannerAndHealth();
      }
    } catch (err) {
      $("error-banner").textContent = `Verbindungsfehler: ${err.message}`;
      $("error-banner").classList.remove("hidden");
    } finally {
      schedulePoll();
    }
  }

  function setTab(name) {
    state.tab = name;
    document.querySelectorAll(".tab").forEach((b) => b.classList.toggle("active", b.dataset.tab === name));
    ["cards", "rules", "activity"].forEach((t) => $(`panel-${t}`).classList.toggle("hidden", t !== name));
  }

  document.addEventListener("click", async (ev) => {
    const t = ev.target.closest("button");
    if (!t) return;
    try {
      if (t.dataset.tab) {
        setTab(t.dataset.tab);
      } else if (t.id === "btn-push") {
        await ensurePushSubscribed(true);
      } else if (t.id === "btn-stop") {
        await api("/api/stopps", { method: "POST", body: JSON.stringify({ scope: "all", active: !isGlobalStopped() }) });
        await poll(true);
      } else if (t.id === "btn-logout") {
        await api("/logout", { method: "POST" });
        window.location.reload();
      } else if (t.id === "btn-chat-clear-card") {
        state.chatCardId = "";
        renderChat();
      } else if (t.dataset.act === "approve") {
        t.disabled = true;
        await api(`/api/cards/${encodeURIComponent(t.dataset.cid)}/approve`, {
          method: "POST",
          body: JSON.stringify({ action_version: t.dataset.ver }),
        });
        await poll(true);
      } else if (t.dataset.act === "reject") {
        t.disabled = true;
        await api(`/api/cards/${encodeURIComponent(t.dataset.cid)}/reject`, {
          method: "POST",
          body: JSON.stringify({ note: "Vom Owner abgelehnt" }),
        });
        await poll(true);
      } else if (t.dataset.act === "chat") {
        state.chatCardId = t.dataset.cid;
        renderChat();
        $("chat-input").focus();
      } else if (t.dataset.applyPatch) {
        t.disabled = true;
        await api(`/api/chat/${encodeURIComponent(t.dataset.applyPatch)}/apply-patch`, { method: "POST", body: "{}" });
        await poll(true);
      } else if (t.dataset.ruleToggle) {
        await api(`/api/rules/${encodeURIComponent(t.dataset.ruleToggle)}/toggle`, {
          method: "POST",
          body: JSON.stringify({ [t.dataset.field]: t.dataset.next === "true" }),
        });
        await poll(true);
      } else if (t.dataset.ruleDel) {
        await api(`/api/rules/${encodeURIComponent(t.dataset.ruleDel)}`, { method: "DELETE" });
        await poll(true);
      }
    } catch (err) {
      alert(`Fehler: ${err.message}`);
      await poll(true);
    }
  });

  $("chat-form").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const input = $("chat-input");
    const q = input.value.trim();
    if (!q) return;
    $("chat-send").disabled = true;
    try {
      await api("/api/chat", { method: "POST", body: JSON.stringify({ question: q, card_id: state.chatCardId }) });
      input.value = "";
      await poll(true);
    } catch (err) {
      alert(`Chat-Fehler: ${err.message}`);
    } finally {
      $("chat-send").disabled = false;
    }
  });

  document.addEventListener("visibilitychange", () => {
    if (document.hidden) clearTimeout(state.timer);
    else poll(false);
  });

  if ("serviceWorker" in navigator) {
    navigator.serviceWorker.register("/sw.js").catch(() => {});
  }

  poll(true);
})();
