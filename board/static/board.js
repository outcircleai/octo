/* Octo Slim Board UI: 1 single card format, 3 clean tabs (Aktionen/Goals/System), ETag/304 + hidden-tab pause. */
(() => {
  "use strict";

  const state = {
    tab: "cards",
    etag: "",
    pushSyncedEndpoint: "",
    lastErrorSummary: "",
    data: { cards: [], goals: [], chat: [], rules: [], activity: [], stopps: [], health: {}, chat_config: {}, systems: [], apps: [], inventory: { updated_at: "", items: [] } },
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
    const bannerTxt = $("error-banner-text");
    const discussBtn = $("btn-discuss-error");
    const msgs = [];
    state.lastErrorSummary = "";
    if (activeStops.length > 0) {
      msgs.push(`Pausiert (${activeStops.map((s) => s.scope || s.id).join(", ")})`);
    }
    if (redCount > 0) {
      const items = (h.red_items || []).map((i) => `${i.id}: ${i.reason || "RED"}`).join(" · ");
      const redMsg = `${redCount} System-Fehler (RED)${items ? " — " + items : ""}`;
      msgs.push(redMsg);
      state.lastErrorSummary = redMsg;
    }
    if (msgs.length > 0) {
      bannerTxt.textContent = msgs.join("  |  ");
      discussBtn.classList.toggle("hidden", redCount === 0);
      banner.classList.remove("hidden");
    } else {
      banner.classList.add("hidden");
    }

    const pill = $("health-pill");
    const hTs = h.updated_at ? Date.parse(h.updated_at) : NaN;
    const hStale = !Number.isFinite(hTs) || Date.now() - hTs > 10 * 60 * 1000;
    if (activeStops.length > 0) {
      pill.textContent = "PAUSIERT";
      pill.className = "pill pill-danger";
    } else if (redCount > 0) {
      pill.textContent = `${redCount} RED`;
      pill.className = "pill pill-danger";
    } else if (hStale) {
      pill.textContent = "Worker-Status veraltet";
      pill.className = "pill pill-warn";
    } else {
      pill.textContent = `LIVE · ${Number(h.queued_count || 0)} Queue`;
      pill.className = "pill pill-ok";
    }

    const stopBtn = $("btn-stop");
    const stopped = isGlobalStopped();
    stopBtn.textContent = stopped ? "▶ Weiter" : "⏸ Pause";
    stopBtn.classList.toggle("active", stopped);
  }

  /* Single Card Format (ARCHITECTURE.md Principle 3) — zero legacy layout branches, zero Snooze */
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
      el.innerHTML = `<div class="card"><div class="muted">Alles erledigt — keine offenen Karten.</div></div>`;
      return;
    }
    el.innerHTML =
      active.map(renderCard).join("") +
      (recent.length ? `<div class="muted">Zuletzt erledigt</div>` + recent.map(renderCard).join("") : "");
  }

  function goalScheduleLabel(g) {
    if (g.daily_at) return `Täglich ${g.daily_at}`;
    if (g.interval_s) return Number(g.interval_s) >= 3600 ? `Alle ${Math.round(Number(g.interval_s) / 3600)} Std` : `Alle ${Math.max(1, Math.round(Number(g.interval_s) / 60))} Min`;
    return "Manuell";
  }

  function renderGoals() {
    const el = $("panel-goals-list") || $("panel-goals");
    if (!el) return;
    const goals = state.data.goals || [];
    const redGoals = goals.filter((g) => g && g.paused !== true && String(g.last_status || "").toUpperCase() === "RED");
    const cnt = $("cnt-goals");
    if (cnt) {
      cnt.textContent = String(redGoals.length > 0 ? redGoals.length : goals.length);
      cnt.classList.toggle("badge-red", redGoals.length > 0);
    }
    const bar = `<div class="goal-bar"><span class="muted">${goals.length} Goals · ${redGoals.length} RED</span><button type="button" id="btn-new-goal" class="btn btn-sm">+ Per Chat planen</button></div>`;
    if (!goals.length) {
      el.innerHTML = bar + `<article class="card"><div class="muted">Noch keine Goals aktiv. Lege unten ein Klartext-Goal an oder nutze den Chat.</div></article>`;
      return;
    }
    const stopped = isGlobalStopped();
    el.innerHTML = bar + goals.map((g) => {
      const paused = g.paused === true;
      const st = paused ? "PAUSED" : String(g.last_status || "NEW").toUpperCase();
      const pillCls = st === "GREEN" ? "pill-ok" : st === "RED" ? "pill-danger" : st === "NEEDS_OWNER" ? "pill-warn" : "pill-muted";
      const pillTxt = st === "GREEN" ? "🟢 GREEN" : st === "RED" ? "🔴 RED" : st === "NEEDS_OWNER" ? "🟡 NEEDS_OWNER" : st === "PAUSED" ? "⏸ PAUSIERT" : "⚪ NEU";
      const hasCmd = Array.isArray(g.cmd) && g.cmd.length > 0;
      const hasPrompt = typeof g.prompt === "string" && g.prompt.trim().length > 0;
      const mcps = Array.isArray(g.mcps) ? g.mcps : [];
      const diag = g.heal_summary || g.last_summary || "";
      const healBanner = st === "RED" && diag ? `<div class="goal-diag">${esc(diag)}</div>` : g.heal_status === "auto_fixed" && g.heal_summary ? `<div class="goal-healed">Auto-gefixt: ${esc(g.heal_summary)}</div>` : "";
      const summaryLine = st !== "RED" && g.last_summary ? `<div class="muted">Letzter Lauf: ${esc(g.last_summary)}</div>` : "";
      const discussCls = st === "RED" || st === "NEEDS_OWNER" ? "btn btn-primary btn-sm" : "btn btn-ghost btn-sm";
      return `<article class="card" data-goal-id="${esc(g.id)}">
        <div class="card-head">
          <div>
            <span class="pill ${pillCls}">${pillTxt}</span>
            <span class="pill pill-muted">${hasPrompt && !hasCmd ? "Klartext" : esc(g.scope || "all")}</span>
            <span class="pill pill-muted">${esc(goalScheduleLabel(g))}</span>
            ${g.heal_enabled ? `<span class="pill pill-muted">Self-Heal</span>` : ""}
          </div>
          <span class="muted">${esc(g.last_run_at || "")}</span>
        </div>
        <div class="card-title">${esc(g.name || g.id)}</div>
        ${hasPrompt ? `<div class="card-action">${esc(g.prompt)}</div>` : ""}
        ${mcps.length ? `<div class="inv-scopes">${mcps.map((m) => `<span class="chip">MCP: ${esc(m)}</span>`).join("")}</div>` : ""}
        ${g.green_criterion ? `<div><strong>GRÜN:</strong> ${esc(g.green_criterion)}</div>` : ""}
        ${g.proof ? `<div class="muted">Beleg: ${esc(g.proof)}</div>` : ""}
        ${healBanner}${summaryLine}
        <div class="card-btns">
          ${hasCmd || hasPrompt ? `<button type="button" class="btn btn-sm" data-goal-run="${esc(g.id)}" ${paused || stopped ? "disabled" : ""}>Jetzt laufen</button>` : ""}
          <button type="button" class="btn btn-sm" data-goal-toggle="${esc(g.id)}" data-next-paused="${!paused}">${paused ? "Aktivieren" : "Pausieren"}</button>
          <button type="button" class="${discussCls}" data-goal-discuss="${esc(g.id)}">${st === "RED" || st === "NEEDS_OWNER" ? "Im Chat besprechen" : "Chat"}</button>
          ${!hasCmd ? `<button type="button" class="btn btn-sm btn-danger" data-goal-del="${esc(g.id)}">Entfernen</button>` : ""}
        </div>
      </article>`;
    }).join("");
  }

  function renderInventory() {
    const el = $("panel-inventory");
    if (!el) return;
    const inv = state.data.inventory || { updated_at: "", items: [] };
    const upd = $("inv-updated");
    if (upd) upd.textContent = inv.updated_at ? `Stand: ${inv.updated_at}` : "Noch kein VM-Scan";
    const items = Array.isArray(inv.items) ? inv.items : [];
    if (!items.length) {
      el.innerHTML = `<div class="card"><div class="muted">Noch kein Live-Inventar von der VM gemeldet. Starte <code>octo_worker.py</code> oder <code>octo_setup.py inventory --publish</code>.</div></div>`;
      return;
    }
    el.innerHTML = items.map((it) => {
      const st = String(it.status || "connected").toLowerCase();
      const stCls = st === "connected" ? "pill-ok" : st === "red" ? "pill-danger" : "pill-muted";
      const stTxt = st === "connected" ? "🟢 Aktiv" : st === "red" ? "🔴 Fehler" : "⏸ Aus";
      const href = safeHref(it.target);
      const scopes = Array.isArray(it.scopes) ? it.scopes : [];
      const accLine = it.account ? `<div><strong>Account:</strong> <code>${esc(it.account)}</code></div>` : it.kind === "oauth" ? `<div class="muted">🚩 Account nicht aufgelöst</div>` : "";
      return `<article class="card">
        <div class="card-head">
          <div><span class="pill pill-muted">${esc(String(it.kind || "sys").toUpperCase())}</span> <span class="pill ${stCls}">${stTxt}</span></div>
          <span class="muted">${href ? `<a href="${esc(href)}" target="_blank" rel="noopener noreferrer">${esc(href)}</a>` : esc(it.target || "")}</span>
        </div>
        <div class="card-title">${esc(it.name || it.id)}</div>
        ${accLine}
        ${scopes.length ? `<div class="inv-scopes">${scopes.map((s) => `<span class="chip">${esc(s)}</span>`).join("")}</div>` : ""}
        ${it.detail ? `<div class="${st === "red" ? "goal-diag" : "muted"}">${esc(it.detail)}</div>` : ""}
        ${st === "red" ? `<div class="card-btns"><button type="button" class="btn btn-primary btn-sm" data-inv-discuss="${esc(it.id)}">Im Chat besprechen</button></div>` : ""}
      </article>`;
    }).join("");
  }

  function renderSystems() {
    const el = $("panel-systems");
    if (!el) return;
    const rows = state.data.systems || [];
    if (!rows.length) {
      el.innerHTML = `<div class="card"><div class="muted">Noch keine externen Systeme hinterlegt (Webseiten, APIs, MCPs, OAuth).</div></div>`;
      return;
    }
    el.innerHTML = rows.map((s) => {
      const st = String(s.status || "unchecked").toLowerCase();
      const stCls = st === "connected" ? "pill-ok" : st === "red" ? "pill-danger" : "pill-muted";
      const stTxt = st === "connected" ? "🟢 Verbunden" : st === "red" ? "🔴 Fehler" : "⚪ Ungeprüft";
      const href = safeHref(s.target);
      return `<article class="card">
        <div class="card-head">
          <div>
            <span class="pill pill-muted">${esc(String(s.kind || "api").toUpperCase())}</span>
            <span class="pill ${stCls}">${stTxt}</span>
            ${s.secret_env ? `<span class="pill pill-muted">Env: ${esc(s.secret_env)}</span>` : ""}
          </div>
          <span class="muted">${esc(s.updated_at || "")}</span>
        </div>
        <div class="card-title">${esc(s.name || s.id)}</div>
        <div>${href ? `<a href="${esc(href)}" target="_blank" rel="noopener noreferrer">${esc(href)}</a>` : `<code>${esc(s.target || "")}</code>`}</div>
        ${s.note ? `<div class="muted">${esc(s.note)}</div>` : ""}
        <div class="card-btns">
          ${st === "red" ? `<button type="button" class="btn btn-primary btn-sm" data-sys-discuss="${esc(s.id)}">Im Chat besprechen</button>` : ""}
          <button type="button" class="btn btn-sm btn-danger" data-sys-del="${esc(s.id)}">Entfernen</button>
        </div>
      </article>`;
    }).join("");
  }

  function renderApps() {
    const el = $("panel-apps");
    if (!el) return;
    const apps = state.data.apps || [];
    if (!apps.length) {
      el.innerHTML = `<div class="card"><div class="muted">Keine Apps verfügbar.</div></div>`;
      return;
    }
    el.innerHTML = apps.map((a) => {
      const on = a.enabled === true;
      const href = safeHref(a.url);
      return `<article class="card">
        <div class="card-head">
          <div>
            <span class="pill ${on ? "pill-ok" : "pill-muted"}">${on ? "Aktiv" : "Inaktiv"}</span>
            <span class="pill pill-muted">${a.builtin ? "Octo App" : "Eigene App"}</span>
          </div>
          ${on && href ? `<a href="${esc(href)}" target="_blank" rel="noopener noreferrer">Öffnen ↗</a>` : ""}
        </div>
        <div class="card-title">${esc(a.name || a.id)}</div>
        ${a.description ? `<div class="muted">${esc(a.description)}</div>` : ""}
        <div class="card-btns">
          <button type="button" class="btn btn-sm ${on ? "" : "btn-primary"}" data-app-toggle="${esc(a.id)}" data-next-enabled="${!on}">${on ? "Deaktivieren" : "Installieren"}</button>
          ${a.builtin ? "" : `<button type="button" class="btn btn-sm btn-danger" data-app-del="${esc(a.id)}">Entfernen</button>`}
        </div>
      </article>`;
    }).join("");
  }

  function renderRules() {
    const rules = state.data.rules || [];
    $("cnt-rules").textContent = String(rules.filter((r) => r.active !== false && r.auto === true).length);
    const el = $("panel-rules");
    if (!rules.length) {
      el.innerHTML = `<div class="muted">Keine Auto-Regeln aktiv.</div>`;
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
    const cnt = $("cnt-activity");
    if (cnt) cnt.textContent = String(rows.length);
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

  let chatCtrl = null;

  function renderAll() {
    renderBannerAndHealth();
    renderCards();
    renderGoals();
    renderInventory();
    renderSystems();
    renderApps();
    renderRules();
    renderActivity();
    if (chatCtrl) chatCtrl.render(state.data);
  }

  function nextPollMs() {
    const pending = (state.data.chat || []).some((m) => m.archived !== true && (m.status === "open" || m.status === "streaming"));
    return pending ? 1000 : 15000;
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
      $("error-banner-text").textContent = `Verbindungsfehler: ${err.message}`;
      $("btn-discuss-error").classList.add("hidden");
      $("error-banner").classList.remove("hidden");
    } finally {
      schedulePoll();
    }
  }

  function setTab(name) {
    state.tab = name;
    document.querySelectorAll(".tab").forEach((b) => b.classList.toggle("active", b.dataset.tab === name));
    ["cards", "goals", "system"].forEach((t) => $(`panel-${t}`).classList.toggle("hidden", t !== name));
  }

  chatCtrl = window.OctoChat.createChatController({
    api,
    poll,
    getData: () => state.data,
    formatActionPreview,
  });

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
      } else if (t.id === "btn-discuss-error" && state.lastErrorSummary) {
        chatCtrl.openDiscussError(state.lastErrorSummary);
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
        chatCtrl.openCardChat(t.dataset.cid);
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
      } else if (t.id === "btn-new-goal") {
        chatCtrl.openPrompt("Ich möchte ein neues Goal anlegen:\n- Name & Bereich:\n- GRÜN-Kriterium & Beleg:\n- Takt / Zeitplan:\n");
      } else if (t.dataset.goalRun) {
        t.disabled = true;
        await api(`/api/goals/${encodeURIComponent(t.dataset.goalRun)}/run`, { method: "POST", body: "{}" });
        await poll(true);
      } else if (t.dataset.goalToggle) {
        t.disabled = true;
        await api(`/api/goals/${encodeURIComponent(t.dataset.goalToggle)}/toggle`, {
          method: "POST",
          body: JSON.stringify({ paused: t.dataset.nextPaused === "true" }),
        });
        await poll(true);
      } else if (t.dataset.goalDiscuss) {
        const g = (state.data.goals || []).find((x) => x.id === t.dataset.goalDiscuss) || { id: t.dataset.goalDiscuss };
        const note = g.heal_summary || g.last_summary || "Kein Fehlertext vorhanden.";
        chatCtrl.openPrompt(`Goal '${g.name || g.id}' (${g.id}) — Status: ${g.last_status || "NEU"}\nDiagnose/Stand: ${note}\n\nBitte prüfe das Goal und schlage die Lösung vor.`);
      } else if (t.dataset.goalDel) {
        t.disabled = true;
        await api(`/api/goals/${encodeURIComponent(t.dataset.goalDel)}`, { method: "DELETE" });
        await poll(true);
      } else if (t.dataset.invDiscuss) {
        const it = ((state.data.inventory && state.data.inventory.items) || []).find((x) => x.id === t.dataset.invDiscuss) || { id: t.dataset.invDiscuss };
        chatCtrl.openPrompt(`VM-Verbindung '${it.name || it.id}' (${it.kind || "sys"}, Account: ${it.account || "unbekannt"}) meldet Fehler: ${it.detail || "RED"}. Bitte prüfe das.`);
      } else if (t.dataset.sysDiscuss) {
        const s = (state.data.systems || []).find((x) => x.id === t.dataset.sysDiscuss) || { id: t.dataset.sysDiscuss };
        chatCtrl.openPrompt(`System '${s.name || s.id}' (${s.kind || "api"}, Ziel: ${s.target || "-"}) meldet RED. Bitte prüfe die Verbindung.`);
      } else if (t.dataset.sysDel) {
        t.disabled = true;
        await api(`/api/systems/${encodeURIComponent(t.dataset.sysDel)}`, { method: "DELETE" });
        await poll(true);
      } else if (t.dataset.appToggle) {
        t.disabled = true;
        await api(`/api/apps/${encodeURIComponent(t.dataset.appToggle)}/toggle`, {
          method: "POST",
          body: JSON.stringify({ enabled: t.dataset.nextEnabled === "true" }),
        });
        await poll(true);
      } else if (t.dataset.appDel) {
        t.disabled = true;
        await api(`/api/apps/${encodeURIComponent(t.dataset.appDel)}`, { method: "DELETE" });
        await poll(true);
      }
    } catch (err) {
      alert(`Fehler: ${err.message}`);
      await poll(true);
    }
  });

  $("form-add-goal")?.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const f = ev.target;
    const btn = f.querySelector("button[type='submit']");
    if (btn) btn.disabled = true;
    try {
      const fd = new FormData(f);
      await api("/api/goals", {
        method: "POST",
        body: JSON.stringify({
          name: String(fd.get("name") || "").trim(),
          prompt: String(fd.get("prompt") || "").trim(),
          green_criterion: String(fd.get("green_criterion") || "").trim(),
          daily_at: String(fd.get("daily_at") || "").trim(),
          mcps: String(fd.get("mcps") || "").trim(),
        }),
      });
      f.reset();
      const det = $("sec-add-goal");
      if (det) det.open = false;
      await poll(true);
    } catch (err) {
      alert(`Goal-Fehler: ${err.message}`);
    } finally {
      if (btn) btn.disabled = false;
    }
  });

  $("form-add-system")?.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const f = ev.target;
    const btn = f.querySelector("button[type='submit']");
    if (btn) btn.disabled = true;
    try {
      const fd = new FormData(f);
      await api("/api/systems", {
        method: "POST",
        body: JSON.stringify({
          name: String(fd.get("name") || "").trim(),
          kind: String(fd.get("kind") || "mcp").trim(),
          target: String(fd.get("target") || "").trim(),
          secret_env: String(fd.get("secret_env") || "").trim(),
          note: String(fd.get("note") || "").trim(),
        }),
      });
      f.reset();
      const det = $("sec-add-system");
      if (det) det.open = false;
      await poll(true);
    } catch (err) {
      alert(`System-Fehler: ${err.message}`);
    } finally {
      if (btn) btn.disabled = false;
    }
  });

  $("form-add-app")?.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const f = ev.target;
    const btn = f.querySelector("button[type='submit']");
    if (btn) btn.disabled = true;
    try {
      const fd = new FormData(f);
      await api("/api/apps", {
        method: "POST",
        body: JSON.stringify({
          name: String(fd.get("name") || "").trim(),
          description: String(fd.get("description") || "").trim(),
          url: String(fd.get("url") || "").trim(),
          enabled: true,
        }),
      });
      f.reset();
      const det = $("sec-add-app");
      if (det) det.open = false;
      await poll(true);
    } catch (err) {
      alert(`App-Fehler: ${err.message}`);
    } finally {
      if (btn) btn.disabled = false;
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
