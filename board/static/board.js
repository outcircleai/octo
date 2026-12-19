/* Octo Slim Board UI: 1 single card format, 4 clean tabs (Aktionen/Kalender/Goals/System), ETag/304 + hidden-tab pause. */
(() => {
  "use strict";
  const state = {
    tab: "cards",
    etag: "",
    pushSyncedEndpoint: "",
    lastErrorSummary: "",
    pollSeq: 0,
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
  function cardCopyText(c) {
    if (!c || !c.action || c.action.op !== "mcp.call") return "";
    const a = c.action.params && c.action.params.arguments && typeof c.action.params.arguments === "object" ? c.action.params.arguments : {};
    const raw = typeof a.text === "string" ? a.text : typeof a.body === "string" ? a.body : "";
    return raw.trim();
  }
  async function copyToClipboard(txt) {
    if (navigator.clipboard && window.isSecureContext) { try { await navigator.clipboard.writeText(txt); return true; } catch (_) {} }
    const ta = Object.assign(document.createElement("textarea"), { value: txt, style: "position:fixed;left:-9999px" });
    document.body.appendChild(ta); ta.select(); const ok = document.execCommand("copy"); ta.remove(); return !!ok;
  }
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
      clearTimeout(state.timer);
      window.location.reload();
      return new Promise(() => {});
    }
    if (res.status === 304) return { status: 304 };
    const body = await res.json().catch(() => ({}));
    if (!res.ok) {
      const err = new Error(body.error || `HTTP ${res.status}`);
      err.detail = String(body.detail || "");
      err.body = body;
      throw err;
    }
    return { status: res.status, body, etag: res.headers.get("ETag") || "" };
  }
  function formatSummary(s) {
    return String(s || "").split(/(https:\/\/[^\s"'<>]+)/gi).map((p, i) => {
      const u = i % 2 ? safeHref(p.replace(/[.,);]+$/, "")) : "";
      return u ? `<a href="${esc(u)}" target="_blank" rel="noopener noreferrer">${esc(u)}</a>${esc(p.slice(u.length))}` : esc(p);
    }).join("");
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
      discussBtn.classList.toggle("hidden", redCount === 0 || isGlobalStopped());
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
  function cardMediaInfo(c) {
    if (!c || !c.action || c.action.op !== "mcp.call") return null;
    const a = c.action.params && c.action.params.arguments && typeof c.action.params.arguments === "object" ? c.action.params.arguments : {};
    const raw = typeof a.media_path === "string" ? a.media_path.trim() : "";
    if (!raw) return null;
    const name = raw.split(/[\\/]/).pop() || raw;
    const m = name.toLowerCase().match(/(\.[a-z0-9]+)$/);
    const ext = m ? m[1] : "";
    const kind = [".jpg", ".jpeg", ".png", ".webp", ".gif"].includes(ext) ? "image" : ext === ".pdf" ? "pdf" : ext === ".mp4" ? "video" : "file";
    const url = `/api/cards/${encodeURIComponent(c.id)}/media?v=${encodeURIComponent(c.action_version || "1")}`;
    return { name, ext, kind, url };
  }
  function describeCardAction(c, schedLbl, isFuture) {
    const act = c && c.action && typeof c.action === "object" ? c.action : {};
    const op = String(act.op || "");
    const p = act.params && typeof act.params === "object" ? act.params : {};
    const when = isFuture && schedLbl ? ` am ${schedLbl}` : " sofort";
    if (op === "rule.upsert") {
      const target = String(p.allowed_target || p.action_type || "").trim();
      const auto = p.auto === true;
      return { tone: auto ? "live" : "info", text: `${auto ? "Speichert Auto-Regel" : "Speichert 1-Klick-Regel"}${target ? ` für ${target}` : ""}.` };
    }
    if (op !== "mcp.call") return { tone: "info", text: op ? `Führt Aktion ${op}${when} aus.` : "Keine ausführbare Aktion definiert." };
    const srv = String(p.server || "mcp");
    const tool = String(p.tool || "tool");
    const a = p.arguments && typeof p.arguments === "object" ? p.arguments : {};
    const media = cardMediaInfo(c);
    const mediaTag = media ? (media.kind === "pdf" ? ` + PDF (${media.name})` : media.kind === "image" ? ` + Bild (${media.name})` : media.kind === "video" ? ` + Video (${media.name})` : ` + Anhang (${media.name})`) : "";
    if (tool === "social_publish_post") {
      const ch = String(a.channel || "Social").toUpperCase();
      const mode = String(a.mode || "draft").toLowerCase();
      if (mode === "draft") {
        return { tone: "warn", text: `Speichert${when} nur einen lokalen Draft für ${ch}${mediaTag} — postet NICHT live.` };
      }
      return { tone: "live", text: `Veröffentlicht${when} live auf ${ch}${mediaTag}.` };
    }
    const targetBits = [a.channel, a.to, a.subreddit ? `r/${a.subreddit}` : "", a.execution_mode, a.mode].filter(Boolean).map(String);
    const suffix = targetBits.length ? ` (${targetBits.join(" · ")})` : "";
    return { tone: Number(c.action_class || act.action_class || 3) === 3 ? "live" : "info", text: `Ruft${when} ${srv}:${tool}${suffix}${mediaTag} auf.` };
  }
  function renderCardMedia(c) {
    const m = cardMediaInfo(c);
    if (!m) return "";
    if (m.kind === "image") {
      return `<div class="card-media"><img class="card-media-img chat-img" src="${esc(m.url)}" alt="${esc(m.name)}" loading="lazy"><div class="card-media-cap"><span class="muted">🖼 ${esc(m.name)}</span><a href="${esc(m.url)}" target="_blank" rel="noopener noreferrer">Vollbild</a></div></div>`;
    }
    if (m.kind === "pdf") {
      return `<div class="card-media card-media-file"><span class="muted">📄 PDF-Anhang: <strong>${esc(m.name)}</strong></span><a class="btn btn-sm btn-ghost" href="${esc(m.url)}" target="_blank" rel="noopener noreferrer">PDF ansehen</a></div>`;
    }
    if (m.kind === "video") {
      return `<div class="card-media"><video class="card-media-video" controls preload="none" src="${esc(m.url)}"></video><div class="card-media-cap"><span class="muted">🎬 ${esc(m.name)}</span><a href="${esc(m.url)}" target="_blank" rel="noopener noreferrer">Öffnen</a></div></div>`;
    }
    return `<div class="card-media card-media-file"><span class="muted">📎 ${esc(m.name)}</span><a href="${esc(m.url)}" target="_blank" rel="noopener noreferrer">Öffnen</a></div>`;
  }
  /* Single Card Format (ARCHITECTURE.md Principle 3) — zero legacy layout branches, zero Snooze */
  function renderCard(c) {
    const op = String((c.action && c.action.op) || "");
    const cls = Number(c.action_class || (c.action && c.action.action_class) || 3);
    const reasonStr = String(c.card_reason || "");
    const isAirbag = reasonStr.startsWith("airbag:");
    const pillCls = cls === 3 || op === "rule.upsert" || isAirbag ? "pill-warn" : "pill-ok";
    const pillTxt = cls === 3 ? "1-Klick extern" : op === "rule.upsert" ? "1-Klick Regel" : isAirbag ? "1-Klick Airbag" : "1-Klick";
    const status = String(c.status || "open");
    const isOpen = status === "open";
    const runAfterMs = c.run_after ? Date.parse(c.run_after) : NaN;
    const isFuture = Number.isFinite(runAfterMs) && runAfterMs > Date.now();
    const schedLbl = Number.isFinite(runAfterMs) && window.OctoCal ? window.OctoCal.formatLocalTs(c.run_after) : "";
    const statusBadge = isOpen ? "" : `<span class="pill ${isFuture && status === "executing" ? "pill-ok" : "pill-muted"}">${esc(isFuture && status === "executing" ? "geplant" : status)}</span>`;
    const schedBadge = schedLbl ? `<span class="pill pill-muted">📅 ${esc(schedLbl)}</span>` : "";
    const receipt = safeHref(c.receipt_url);
    const intent = describeCardAction(c, schedLbl, isFuture);
    const mediaHtml = renderCardMedia(c);
    return `
      <article class="card" data-card-id="${esc(c.id)}">
        <div class="card-head">
          <div>
            <span class="pill pill-muted">${esc(c.source || c.scope || "Octo")}</span>
            <span class="pill ${pillCls}">${pillTxt}</span>
            ${schedBadge}${statusBadge}
          </div>
          <span class="muted">v:${esc(c.action_version || "-")}</span>
        </div>
        <div class="card-title">${esc(c.title || c.id)}</div>
        <div class="card-intent card-intent-${esc(intent.tone)}"><strong>Bei Freigabe:</strong> ${esc(intent.text)}</div>
        ${mediaHtml}
        ${c.summary ? `<div class="card-summary">${formatSummary(c.summary)}</div>` : ""}
        <details class="card-tech"><summary class="muted">Technik-Details (${esc(op || "aktion")})</summary><div class="card-action">${esc(formatActionPreview(c.action))}${c.card_reason ? `\nGrund: ${esc(c.card_reason)}` : ""}</div></details>
        ${c.result_note ? `<div class="muted">${esc(c.result_note)}</div>` : ""}
        ${receipt ? `<a href="${esc(receipt)}" target="_blank" rel="noopener noreferrer">Beleg öffnen</a>` : ""}
        <div class="card-btns">
          ${isOpen ? `<button type="button" class="btn btn-primary" data-act="approve" data-cid="${esc(c.id)}" data-ver="${esc(c.action_version || "")}" ${isGlobalStopped() ? "disabled" : ""}>${isFuture ? "Für Termin freigeben" : "Ausführen"}</button>
          <button type="button" class="btn" data-act="reject" data-cid="${esc(c.id)}">Ablehnen</button>` : ""}
          ${cardCopyText(c) ? `<button type="button" class="btn btn-ghost" data-act="copy" data-cid="${esc(c.id)}">Text kopieren</button>` : ""}
          <button type="button" class="btn btn-ghost" data-act="chat" data-cid="${esc(c.id)}">Chat</button>
        </div>
      </article>`;
  }
  function renderCards() {
    const cards = state.data.cards || [];
    const active = cards.filter((c) => c.status === "open" || c.status === "executing");
    const recent = cards.filter((c) => c.status !== "open" && c.status !== "executing").slice(0, 10);
    const cnt = $("cnt-cards");
    cnt.textContent = String(active.length);
    cnt.classList.toggle("badge-red", active.length > 0);
    const el = $("panel-cards");
    const histOpen = !!el.querySelector("details[data-card-history][open]");
    const emptyBox = !active.length ? `<div class="card"><div class="muted">Alles erledigt — keine offenen Karten.</div></div>` : "";
    const histBox = recent.length
      ? `<details data-card-history${histOpen ? " open" : ""}><summary class="muted" style="cursor:pointer;padding:6px 2px">Verlauf (${recent.length} erledigt)</summary>${recent.map(renderCard).join("")}</details>`
      : "";
    el.innerHTML = (active.length ? active.map(renderCard).join("") : emptyBox) + histBox;
  }
  function goalScheduleLabel(g) {
    const wd = window.OctoCal ? window.OctoCal.formatWeekdays(g.weekdays) : "Täglich";
    if (g.daily_at) return `${wd} ${g.daily_at}`;
    if (g.interval_s) {
      const iv = Number(g.interval_s) >= 3600 ? `Alle ${Math.round(Number(g.interval_s) / 3600)} Std` : `Alle ${Math.max(1, Math.round(Number(g.interval_s) / 60))} Min`;
      return Array.isArray(g.weekdays) && g.weekdays.length ? `${iv} (${wd})` : iv;
    }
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
      el.innerHTML = bar + `<article class="card"><div class="muted">Noch keine Goals aktiv. Plane dein erstes Goal direkt im Brain-Chat rechts.</div></article>`;
      return;
    }
    const stopped = isGlobalStopped();
    el.innerHTML = bar + goals.map((g) => {
      const paused = g.paused === true;
      const st = paused ? "PAUSED" : String(g.last_status || "NEW").toUpperCase();
      const pillCls = st === "GREEN" ? "pill-ok" : st === "RED" ? "pill-danger" : st === "NEEDS_OWNER" ? "pill-warn" : "pill-muted";
      const pillTxt = st === "GREEN" ? "🟢 GREEN" : st === "RED" ? "🔴 RED" : st === "NEEDS_OWNER" ? "🟡 NEEDS_OWNER" : st === "PAUSED" ? "⏸ PAUSIERT" : "⚪ NEU";
      const hasCmd = Array.isArray(g.cmd) && g.cmd.length > 0;
      const diag = g.heal_summary || g.last_summary || "";
      const healBanner = st === "RED" && diag ? `<div class="goal-diag">${esc(diag)}</div>` : g.heal_status === "auto_fixed" && g.heal_summary ? `<div class="goal-healed">Auto-gefixt: ${esc(g.heal_summary)}</div>` : "";
      const summaryLine = st !== "RED" && g.last_summary ? `<div class="muted">Letzter Lauf: ${esc(g.last_summary)}</div>` : "";
      const discussCls = st === "RED" || st === "NEEDS_OWNER" ? "btn btn-primary btn-sm" : "btn btn-ghost btn-sm";
      return `<article class="card" data-goal-id="${esc(g.id)}">
        <div class="card-head">
          <div>
            <span class="pill ${pillCls}">${pillTxt}</span>
            <span class="pill pill-muted">${esc(g.scope || "all")}</span>
            <span class="pill pill-muted">${esc(goalScheduleLabel(g))}</span>
            ${g.heal_enabled ? `<span class="pill pill-muted">Self-Heal</span>` : ""}
          </div>
          <span class="muted">${esc(g.last_run_at || "")}</span>
        </div>
        <div class="card-title">${esc(g.name || g.id)}</div>
        ${g.green_criterion ? `<div><strong>GRÜN:</strong> ${esc(g.green_criterion)}</div>` : ""}
        ${g.proof ? `<div class="muted">Beleg: ${esc(g.proof)}</div>` : ""}
        ${healBanner}${summaryLine}
        <div class="card-btns">
          ${hasCmd ? `<button type="button" class="btn btn-sm" data-goal-run="${esc(g.id)}" ${paused || stopped ? "disabled" : ""}>Jetzt laufen</button>` : ""}
          <button type="button" class="btn btn-sm" data-goal-toggle="${esc(g.id)}" data-next-paused="${!paused}">${paused ? "Aktivieren" : "Pausieren"}</button>
          <button type="button" class="${discussCls}" data-goal-discuss="${esc(g.id)}">${st === "RED" || st === "NEEDS_OWNER" ? "Im Chat besprechen" : "Chat"}</button>
          <button type="button" class="btn btn-sm btn-danger" data-goal-del="${esc(g.id)}">Entfernen</button>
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
                <span class="pill ${active && auto ? "pill-ok" : "pill-muted"}">${!active ? "⏸ Aus" : auto ? "Auto" : "1-Klick"}</span>
                <span class="pill pill-muted">${esc(r.action_type || "-")}</span>
              </div>
              <span class="muted">Hits: ${Number(r.hits || 0)}</span>
            </div>
            <div>${esc(r.text || "")}</div>
            ${r.allowed_target ? `<div class="muted">Ziel: ${esc(r.allowed_target)}</div>` : ""}
            <div class="card-btns">
              ${active ? `<button type="button" class="btn btn-sm" data-rule-toggle="${esc(r.id)}" data-field="auto" data-next="${!auto}">${auto ? "Auf 1-Klick" : "Auf Auto"}</button>` : ""}
              ${active ? `<button type="button" class="btn btn-sm" data-rule-toggle="${esc(r.id)}" data-field="active" data-next="false">Deaktivieren</button>` : `<button type="button" class="btn btn-sm" data-rule-toggle="${esc(r.id)}" data-field="active" data-next="true">Aktivieren</button>`}
              <button type="button" class="btn btn-ghost btn-sm" data-rule-offboard="${esc(r.id)}">Offboarding / Chat</button>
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
            <div class="card-summary">${esc(a.summary || "")}</div>
            ${href ? `<a href="${esc(href)}" target="_blank" rel="noopener noreferrer">Beleg öffnen</a>` : ""}
          </article>`;
      })
      .join("");
  }

  let chatCtrl = null;
  let mcpCtrl = null;

  function renderAll() {
    renderBannerAndHealth();
    renderCards();
    if (window.OctoCal) window.OctoCal.render(state.data, esc);
    renderGoals();
    if (mcpCtrl) mcpCtrl.renderSystem(state.data);
    renderRules();
    renderActivity();
    if (chatCtrl) chatCtrl.render(state.data);
  }

  function nextPollMs() {
    const pendingChat = (state.data.chat || []).some((m) => m.archived !== true && (m.status === "open" || m.status === "streaming"));
    if (pendingChat) return 1000;
    const execCards = (state.data.cards || []).some((c) => c.status === "executing" && !(c.run_after && Date.parse(c.run_after) > Date.now()));
    const queued = Number((state.data.health && state.data.health.queued_count) || 0) + Number((state.data.health && state.data.health.running_count) || 0);
    return execCards || queued > 0 ? 1500 : 15000;
  }

  function schedulePoll() {
    clearTimeout(state.timer);
    if (document.hidden) return;
    state.timer = setTimeout(poll, nextPollMs());
  }

  async function poll(force = false) {
    if (document.hidden && !force) return;
    const seq = ++state.pollSeq;
    try {
      const headers = force || !state.etag ? {} : { "If-None-Match": state.etag };
      const res = await api("/api/bootstrap", { headers });
      if (seq !== state.pollSeq) return;
      if (res.status === 200) {
        state.data = res.body;
        state.etag = res.etag;
        renderAll();
        ensurePushSubscribed(false).catch(() => {});
      } else if (res.status === 304) {
        renderBannerAndHealth();
      }
    } catch (err) {
      if (seq !== state.pollSeq) return;
      const pill = $("health-pill");
      if (pill) { pill.textContent = "OFFLINE"; pill.className = "pill pill-danger"; }
      $("error-banner-text").textContent = `Verbindungsfehler: ${err.message}`;
      $("btn-discuss-error").classList.add("hidden");
      $("error-banner").classList.remove("hidden");
    } finally {
      if (seq === state.pollSeq) schedulePoll();
    }
  }

  function setTab(name) {
    state.tab = name;
    document.querySelectorAll(".tab").forEach((b) => b.classList.toggle("active", b.dataset.tab === name));
    ["cards", "calendar", "goals", "system"].forEach((t) => $(`panel-${t}`).classList.toggle("hidden", t !== name));
    if (name === "system" && mcpCtrl) mcpCtrl.refresh();
  }

  chatCtrl = window.OctoChat.createChatController({
    api,
    poll,
    getData: () => state.data,
    formatActionPreview,
    onMcpUpdated: () => mcpCtrl && mcpCtrl.refresh(),
  });
  mcpCtrl = window.OctoMcp
    ? window.OctoMcp.createMcpController({
        api, poll, setTab, esc, safeHref,
        getData: () => state.data,
        openConnectChat: (ready) => chatCtrl.openConnectChat(ready),
        openOffboardChat: (item) => chatCtrl.openOffboardChat(item),
      })
    : null;

  function explainUpdateErr(code, detail = "") {
    const c = String(code || "update_failed");
    if (c === "working_tree_dirty") return "Lokale uncommittete Änderungen im Repo — Update abgebrochen (nichts überschrieben).";
    if (c === "branch_diverged_ff_only_required") return "Branch hat eigene lokale Commits — nur Fast-Forward-Updates sind sicher erlaubt.";
    if (c === "blocked_by_not_aus") return "Pause / NOT-AUS ist aktiv — erst oben rechts fortsetzen, dann updaten.";
    if (c === "no_upstream_configured") return "Kein Git-Upstream-Branch konfiguriert — bitte einmalig Branch-Tracking setzen.";
    if (c === "detached_head") return "Repo steht auf Detached HEAD — Update benötigt einen regulären Branch.";
    if (c === "git_fetch_failed") return `Git-Fetch fehlgeschlagen${detail ? ": " + detail : ""}.`;
    if (c === "git_status_failed") return `Git-Status nicht lesbar (fail-closed)${detail ? ": " + detail : ""}.`;
    if (c === "service_restart_failed") return `Code aktualisiert, aber Dienst-Neustart fehlgeschlagen${detail ? ": " + detail : ""}.`;
    if (c === "update_verification_failed_rolled_back") return `Update-Prüfung fehlgeschlagen — automatisch auf alten Stand zurückgerollt${detail ? " (" + detail + ")" : ""}.`;
    return `${c}${detail ? ": " + detail : ""}`;
  }

  function renderUpdateBox(info, errMsg = "") {
    const box = $("sys-update-box");
    if (!box) return;
    if (!info && !errMsg) {
      box.classList.add("hidden");
      box.innerHTML = "";
      return;
    }
    box.classList.remove("hidden");
    const closeBtn = '<button type="button" id="btn-sys-update-close" class="btn-x" title="Schließen">×</button>';
    if (errMsg) {
      box.innerHTML = `<div class="card-head"><strong>🔴 Update</strong>${closeBtn}</div><div class="muted">${esc(errMsg)}</div>`;
      return;
    }
    const br = `${info.branch || "?"} · ${info.head || "?"}`;
    if (info.up_to_date) {
      box.innerHTML = `<div class="card-head"><strong>🟢 Octo Slim ist aktuell (${esc(br)})</strong>${closeBtn}</div>`;
      return;
    }
    const behind = Number(info.behind || 0);
    const commits = Array.isArray(info.commits) ? info.commits : [];
    const listHtml = commits.length
      ? `<ul class="upd-commits">${commits.map((c) => `<li>${esc(c)}</li>`).join("")}</ul>`
      : "";
    let warn = "";
    if (info.dirty) warn = "⚠️ Lokale Änderungen vorhanden — erst sauber committen/verwerfen.";
    else if (Number(info.ahead || 0) > 0) warn = `⚠️ ${info.ahead} lokale(r) Commit(s) voraus — kein Fast-Forward möglich.`;
    else if (isGlobalStopped()) warn = "⏸ Pause / NOT-AUS aktiv — vor dem Update oben rechts fortsetzen.";
    const canApply = Boolean(info.can_update) && !isGlobalStopped();
    box.innerHTML = `<div class="card-head"><strong>🟡 ${behind} neue(s) Update(s) (${esc(info.branch || "?")} · ${esc(info.head || "?")} → ${esc(info.upstream_head || "?")})</strong>${closeBtn}</div>`
      + listHtml
      + (warn ? `<div class="muted">${esc(warn)}</div>` : "")
      + `<div class="card-btns"><button type="button" id="btn-sys-update-apply" class="btn btn-primary btn-sm"${canApply ? "" : " disabled"}>⬇ Update installieren</button></div>`;
  }

  async function waitForBoardReload(oldBootId = "") {
    clearTimeout(state.timer);
    await new Promise((r) => setTimeout(r, 1800));
    for (let i = 0; i < 30; i++) {
      try {
        const res = await fetch("/healthz", { cache: "no-store" });
        const curBoot = res.headers.get("x-octo-boot") || "";
        const isFresh = oldBootId && curBoot ? curBoot !== oldBootId : i >= 3;
        if (res.ok && isFresh) {
          if ("caches" in window) await caches.delete("octo-v1").catch(() => {});
          window.location.reload();
          return;
        }
      } catch (_) {}
      await new Promise((r) => setTimeout(r, 1000));
    }
    const box = $("sys-update-box");
    if (box) {
      box.classList.remove("hidden");
      box.innerHTML = '<div class="card-head"><strong>🟡 Neustart dauert etwas länger</strong></div>'
        + '<div class="card-btns"><button type="button" id="btn-sys-reload-now" class="btn btn-primary btn-sm">Seite neu laden</button></div>';
    }
  }

  async function runUpdateCheck(btn) {
    btn.disabled = true;
    const prev = btn.textContent;
    btn.textContent = "Prüfe …";
    try {
      const res = await api("/api/system/update/check", { method: "POST", body: "{}" });
      renderUpdateBox(res.body || {});
    } catch (err) {
      renderUpdateBox(null, explainUpdateErr(err.message, err.detail));
    } finally {
      btn.textContent = prev;
      btn.disabled = false;
    }
  }

  async function runUpdateApply(btn) {
    btn.disabled = true;
    btn.textContent = "⏳ Installiere & starte neu …";
    let oldBoot = "";
    try {
      const h = await fetch("/healthz", { cache: "no-store" });
      oldBoot = h.headers.get("x-octo-boot") || "";
    } catch (_) {}
    try {
      const res = await api("/api/system/update/apply", { method: "POST", body: "{}" });
      const b = res.body || {};
      const box = $("sys-update-box");
      if (!b.updated) {
        renderUpdateBox({ ...b, up_to_date: true });
        return;
      }
      if (box) {
        box.classList.remove("hidden");
        box.innerHTML = `<div class="card-head"><strong>🟢 Update installiert (${esc(b.old_sha || "?")} → ${esc(b.new_sha || "?")})</strong></div>`
          + `<div class="muted">${b.board_restarting ? "Board & Dienste starten kurz neu — Seite lädt automatisch …" : "Code aktualisiert."}</div>`;
      }
      if (b.board_restarting) await waitForBoardReload(oldBoot);
      else await poll(true);
    } catch (err) {
      const b = (err && err.body) || {};
      if (err.message === "service_restart_failed" && b.updated) {
        const box = $("sys-update-box");
        const failedList = Array.isArray(b.restart_failed) ? b.restart_failed.join(", ") : (err.detail || "");
        if (box) {
          box.classList.remove("hidden");
          box.innerHTML = `<div class="card-head"><strong>🟡 Update installiert (${esc(b.old_sha || "?")} → ${esc(b.new_sha || "?")}), aber Neustart unvollständig</strong></div>`
            + `<div class="muted">Fehlgeschlagene Dienste: ${esc(failedList || "unbekannt")}. Bitte im Chat prüfen.</div>`
            + '<div class="card-btns"><button type="button" id="btn-sys-reload-now" class="btn btn-sm">Seite neu laden</button></div>';
        }
        return;
      }
      renderUpdateBox(null, explainUpdateErr(err.message, err.detail));
    }
  }

  document.addEventListener("click", async (ev) => {
    const t = ev.target.closest("button");
    if (!t) return;
    try {
      if (mcpCtrl && await mcpCtrl.handleClick(t)) return;
      if (t.dataset.tab) {
        setTab(t.dataset.tab);
      } else if (t.id === "btn-push") {
        await ensurePushSubscribed(true);
      } else if (t.id === "btn-stop") {
        await api("/api/stopps", { method: "POST", body: JSON.stringify({ scope: "all", active: !isGlobalStopped() }) });
        await poll(true);
      } else if (t.id === "btn-logout") {
        await api("/logout", { method: "POST" });
        if ("caches" in window) caches.delete("octo-v1").catch(() => {});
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
      } else if (t.dataset.act === "copy") {
        const card = (state.data.cards || []).find((x) => x && x.id === t.dataset.cid);
        const txt = cardCopyText(card);
        if (txt && await copyToClipboard(txt)) { t.textContent = "Kopiert ✓"; setTimeout(() => { t.textContent = "Text kopieren"; }, 1500); }
      } else if (t.dataset.act === "chat") {
        chatCtrl.openCardChat(t.dataset.cid);
      } else if (t.dataset.applyPatch) {
        t.disabled = true;
        await api(`/api/chat/${encodeURIComponent(t.dataset.applyPatch)}/apply-patch`, { method: "POST", body: "{}" });
        await poll(true);
      } else if (t.id === "btn-sys-update-check") {
        await runUpdateCheck(t);
      } else if (t.id === "btn-sys-update-apply") {
        await runUpdateApply(t);
      } else if (t.id === "btn-sys-update-close") {
        renderUpdateBox(null);
      } else if (t.id === "btn-sys-reload-now") {
        window.location.reload();
      } else if (t.dataset.sysOffboardChat) {
        chatCtrl.openOffboardChat(null);
      } else if (t.dataset.ruleToggle) {
        await api(`/api/rules/${encodeURIComponent(t.dataset.ruleToggle)}/toggle`, {
          method: "POST",
          body: JSON.stringify({ [t.dataset.field]: t.dataset.next === "true" }),
        });
        await poll(true);
      } else if (t.dataset.ruleOffboard) {
        const r = (state.data.rules || []).find((x) => x.id === t.dataset.ruleOffboard) || { id: t.dataset.ruleOffboard };
        chatCtrl.openOffboardChat({ kind: "Auto-Regel", id: r.id, name: r.text || r.id, detail: r.action_type || "" });
      } else if (t.id === "btn-new-goal") {
        chatCtrl.openPrompt("Ich möchte ein neues Goal anlegen. Bitte prüfe es sofort live auf der VM (check-goal) und sag mir direkt, welche Freigaben (A, B, C …) du dafür von mir brauchst:\n- Ziel:\n");
      } else if (t.id === "btn-cal-chat") {
        chatCtrl.openPrompt("Ich möchte eine neue Aktion oder einen neuen Termin im Kalender planen:\n- Wann:\n- Was:\n");
      } else if (t.dataset.goalRun) {
        t.disabled = true;
        t.textContent = "Gestartet …";
        await api(`/api/goals/${encodeURIComponent(t.dataset.goalRun)}/run`, { method: "POST", body: "{}" });
        await poll(true);
        setTimeout(() => poll(true), 2500);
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
        chatCtrl.openPrompt(`Goal '${g.name || g.id}' (${g.id}) — Status: ${g.last_status || "NEU"}\nDiagnose/Stand: ${note}\n\nBitte prüfe das Goal live (check-goal) und sag mir sofort, welche Freigaben (A, B, C …) fehlen oder nötig sind.`);
      } else if (t.dataset.goalDel) {
        t.disabled = true;
        await api(`/api/goals/${encodeURIComponent(t.dataset.goalDel)}`, { method: "DELETE" });
        await poll(true);
      } else if (t.dataset.invOnboard) {
        const it = ((state.data.inventory && state.data.inventory.items) || []).find((x) => x.id === t.dataset.invOnboard) || { id: t.dataset.invOnboard };
        chatCtrl.openOffboardChat({ kind: "Vorschlag", id: it.id, name: it.name || it.id, detail: it.detail || it.target || "", action: "onboard" });
      } else if (t.dataset.invDiscuss) {
        const it = ((state.data.inventory && state.data.inventory.items) || []).find((x) => x.id === t.dataset.invDiscuss) || { id: t.dataset.invDiscuss };
        chatCtrl.openPrompt(`VM-Verbindung '${it.name || it.id}' (${it.kind || "sys"}, Account: ${it.account || "unbekannt"}) meldet Fehler: ${it.detail || "RED"}. Bitte prüfe das.`);
      } else if (t.dataset.invOffboard) {
        const it = ((state.data.inventory && state.data.inventory.items) || []).find((x) => x.id === t.dataset.invOffboard) || { id: t.dataset.invOffboard };
        chatCtrl.openOffboardChat({ kind: `VM-Verbindung (${it.kind || "sys"})`, id: it.id, name: it.name || it.id, detail: it.account || it.target || "" });
      } else if (t.dataset.sysDiscuss) {
        const s = (state.data.systems || []).find((x) => x.id === t.dataset.sysDiscuss) || { id: t.dataset.sysDiscuss };
        chatCtrl.openPrompt(`System '${s.name || s.id}' (${s.kind || "api"}, Ziel: ${s.target || "-"}) meldet RED. Bitte prüfe die Verbindung.`);
      } else if (t.dataset.sysOffboard) {
        const s = (state.data.systems || []).find((x) => x.id === t.dataset.sysOffboard) || { id: t.dataset.sysOffboard };
        chatCtrl.openOffboardChat({ kind: `System (${s.kind || "api"})`, id: s.id, name: s.name || s.id, detail: s.target || "" });
      } else if (t.dataset.appChat) {
        const a = (state.data.apps || []).find((x) => x.id === t.dataset.appChat) || { id: t.dataset.appChat };
        chatCtrl.openOffboardChat({ kind: "App", id: a.id, name: a.name || a.id, detail: a.url || "", action: t.dataset.appMode || "offboard" });
      }
    } catch (err) {
      t.disabled = false;
      alert(`Fehler: ${err.message}`);
      await poll(true);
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
