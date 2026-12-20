/* Octo Slim Board UI: 1 single card format, 4 clean tabs (Actions/Calendar/Goals/System), ETag/304 + hidden-tab pause. */
(() => {
  "use strict";
  const state = {
    tab: "cards",
    lastMainTab: "cards",
    etag: "",
    pushSyncedEndpoint: "",
    lastErrorSummary: "",
    editingCardId: "",
    schedulingCardId: "",
    cardErrors: {},
    toastTimer: null,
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
  function toLocalInputVal(iso) {
    let d = iso && Number.isFinite(Date.parse(iso)) ? new Date(Date.parse(iso)) : null;
    if (!d || d.getTime() <= Date.now()) { d = new Date(Date.now() + 86400000); d.setHours(9, 0, 0, 0); }
    const p = (n) => String(n).padStart(2, "0");
    return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}T${p(d.getHours())}:${p(d.getMinutes())}`;
  }
  function explainCardErr(err) {
    const code = String((err && err.message) || "Error");
    const b = (err && err.body) || {};
    if (code === "queue_job_exists") {
      const st = String(b.existing_status || "unknown");
      const canReplace = !!b.can_replace;
      const msg = canReplace
        ? `A prior failed job (${st}) already exists for this card in the queue. You can replace and restart it — or reschedule the card.`
        : `An active job (${st}) already exists for this card in the queue.`;
      return { msg, canReplace, reason: String(b.existing_reason || "").slice(0, 180) };
    }
    const map = {
      action_version_mismatch: "This card was updated in the meantime — please review and click again.",
      not_aus_active: "Pause / E-STOP is active. Resume at the top right first.",
      run_after_must_be_future: "Please choose a time in the future.",
      invalid_run_after: "Invalid date/time.",
      card_already_running: "This job is already running and can no longer be rescheduled.",
    };
    return { msg: map[code] || `Action failed (${code}).`, canReplace: false, reason: "" };
  }
  function showNotice(msg) {
    let el = $("board-toast");
    if (!el) { el = Object.assign(document.createElement("div"), { id: "board-toast", className: "board-toast", role: "status" }); document.body.appendChild(el); }
    el.textContent = String(msg || "");
    el.classList.remove("hidden");
    clearTimeout(state.toastTimer);
    state.toastTimer = setTimeout(() => el.classList.add("hidden"), 6000);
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
    if (!act || typeof act !== "object") return "(no action)";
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
      msgs.push(`Paused (${activeStops.map((s) => s.scope || s.id).join(", ")})`);
    }
    if (redCount > 0) {
      const items = (h.red_items || []).map((i) => `${i.id}: ${i.reason || "RED"}`).join(" · ");
      const redMsg = `${redCount} System Error(s) (RED)${items ? " — " + items : ""}`;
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
      pill.textContent = "PAUSED";
      pill.className = "pill pill-danger";
    } else if (redCount > 0) {
      pill.textContent = `${redCount} RED`;
      pill.className = "pill pill-danger";
    } else if (hStale) {
      pill.textContent = "Worker status stale";
      pill.className = "pill pill-warn";
    } else {
      pill.textContent = `LIVE · ${Number(h.queued_count || 0)} Queue`;
      pill.className = "pill pill-ok";
    }
    const stopBtn = $("btn-stop");
    const stopped = isGlobalStopped();
    stopBtn.textContent = stopped ? "▶ Resume" : "⏸ Pause";
    stopBtn.classList.toggle("active", stopped);
  }
  function cardEditableInfo(c) {
    if (!c || c.status !== "open" || !c.action || c.action.op !== "mcp.call") return null;
    const a = c.action.params && c.action.params.arguments && typeof c.action.params.arguments === "object" ? c.action.params.arguments : {};
    const field = typeof a.text === "string" ? "text" : typeof a.body === "string" ? "body" : "";
    if (!field) return null;
    return { field, text: a[field], hasTitle: typeof a.title === "string", title: typeof a.title === "string" ? a.title : "" };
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
    const when = isFuture && schedLbl ? ` on ${schedLbl}` : " immediately";
    if (op === "rule.upsert") {
      const target = String(p.allowed_target || p.action_type || "").trim();
      const auto = p.auto === true;
      return { tone: auto ? "live" : "info", text: `${auto ? "Saves Auto rule" : "Saves 1-click rule"}${target ? ` for ${target}` : ""}.` };
    }
    if (op !== "mcp.call") return { tone: "info", text: op ? `Executes action ${op}${when}.` : "No executable action defined." };
    const srv = String(p.server || "mcp");
    const tool = String(p.tool || "tool");
    const a = p.arguments && typeof p.arguments === "object" ? p.arguments : {};
    const media = cardMediaInfo(c);
    const mediaTag = media ? (media.kind === "pdf" ? ` + PDF (${media.name})` : media.kind === "image" ? ` + Image (${media.name})` : media.kind === "video" ? ` + Video (${media.name})` : ` + Attachment (${media.name})`) : "";
    if (srv === "gmail") {
      const rem = Array.isArray(a.removeLabelIds) ? a.removeLabelIds : (tool === "unlabel_thread" && Array.isArray(a.labelIds) ? a.labelIds : []);
      if ((tool === "update_message_labels" || tool === "unlabel_thread") && rem.includes("INBOX")) {
        return { tone: "info", text: `Archives the email from Inbox${when} (kept in "All Mail" — NOT deleted).` };
      }
      if (tool === "create_draft") {
        const to = Array.isArray(a.to) ? a.to.join(", ") : String(a.to || "");
        return { tone: "warn", text: `Creates a Gmail draft only${to ? ` to ${to}` : ""}${when} — does NOT send automatically.` };
      }
    }
    if (tool === "social_publish_post") {
      const ch = String(a.channel || "Social").toUpperCase();
      const mode = String(a.mode || "draft").toLowerCase();
      if (mode === "draft") {
        return { tone: "warn", text: `Saves a local draft for ${ch}${mediaTag}${when} — does NOT publish live.` };
      }
      if (mode === "x_draft") {
        const acct = a.account ? ` (@${String(a.account).replace(/^@/, "")})` : "";
        return { tone: "warn", text: `Saves a draft directly in X${acct}${mediaTag}${when} — does NOT publish live.` };
      }
      return { tone: "live", text: `Publishes live to ${ch}${mediaTag}${when}.` };
    }
    if (tool === "youtube_publish_video") {
      const priv = String(a.privacy || "private").toLowerCase();
      const ch = a.channel ? ` (@${a.channel})` : "";
      return priv === "public"
        ? { tone: "live", text: `Publishes live on YouTube${ch}${mediaTag}${when}.` }
        : { tone: "warn", text: `Uploads to YouTube${ch}${mediaTag} as "${priv}"${when} (not public yet).` };
    }
    const targetBits = [a.channel, a.to, a.subreddit ? `r/${a.subreddit}` : "", a.execution_mode, a.mode].filter(Boolean).map(String);
    const suffix = targetBits.length ? ` (${targetBits.join(" · ")})` : "";
    return { tone: Number(c.action_class || act.action_class || 3) === 3 ? "live" : "info", text: `Calls ${srv}:${tool}${suffix}${mediaTag}${when}.` };
  }
  function renderCardMedia(c) {
    const m = cardMediaInfo(c);
    if (!m) return "";
    if (m.kind === "image") {
      return `<div class="card-media"><img class="card-media-img chat-img" src="${esc(m.url)}" alt="${esc(m.name)}" loading="lazy"><div class="card-media-cap"><span class="muted">🖼 ${esc(m.name)}</span><a href="${esc(m.url)}" target="_blank" rel="noopener noreferrer">Full size</a></div></div>`;
    }
    if (m.kind === "pdf") {
      return `<div class="card-media card-media-file"><span class="muted">📄 PDF attachment: <strong>${esc(m.name)}</strong></span><a class="btn btn-sm btn-ghost" href="${esc(m.url)}" target="_blank" rel="noopener noreferrer">View PDF</a></div>`;
    }
    if (m.kind === "video") {
      return `<div class="card-media"><video class="card-media-video" controls preload="none" src="${esc(m.url)}"></video><div class="card-media-cap"><span class="muted">🎬 ${esc(m.name)}</span><a href="${esc(m.url)}" target="_blank" rel="noopener noreferrer">Open</a></div></div>`;
    }
    return `<div class="card-media card-media-file"><span class="muted">📎 ${esc(m.name)}</span><a href="${esc(m.url)}" target="_blank" rel="noopener noreferrer">Open</a></div>`;
  }
  /* Single Card Format (ARCHITECTURE.md Principle 3) — zero legacy layout branches, zero Snooze */
  function renderCard(c) {
    const op = String((c.action && c.action.op) || "");
    const cls = Number(c.action_class || (c.action && c.action.action_class) || 3);
    const reasonStr = String(c.card_reason || "");
    const isAirbag = reasonStr.startsWith("airbag:");
    const pillCls = cls === 3 || op === "rule.upsert" || isAirbag ? "pill-warn" : "pill-ok";
    const pillTxt = cls === 3 ? "1-Click External" : op === "rule.upsert" ? "1-Click Rule" : isAirbag ? "1-Click Airbag" : "1-Click";
    const status = String(c.status || "open");
    const isOpen = status === "open";
    const runAfterMs = c.run_after ? Date.parse(c.run_after) : NaN;
    const isFuture = Number.isFinite(runAfterMs) && runAfterMs > Date.now();
    const schedLbl = Number.isFinite(runAfterMs) && window.OctoCal ? window.OctoCal.formatLocalTs(c.run_after) : "";
    const statusBadge = isOpen ? "" : `<span class="pill ${isFuture && status === "executing" ? "pill-ok" : "pill-muted"}">${esc(isFuture && status === "executing" ? "scheduled" : status)}</span>`;
    const schedBadge = schedLbl ? `<span class="pill pill-muted">📅 ${esc(schedLbl)}</span>` : "";
    const receipt = safeHref(c.receipt_url);
    const intent = describeCardAction(c, schedLbl, isFuture);
    const mediaHtml = renderCardMedia(c);
    const editInfo = cardEditableInfo(c);
    const isEditing = !!(editInfo && state.editingCardId === c.id);
    const canSched = isOpen || (isFuture && status === "executing");
    const isSched = !!(canSched && !isEditing && state.schedulingCardId === c.id);
    const cerr = state.cardErrors[c.id] || null;
    const errBox = cerr
      ? `<div class="card-err" role="alert">
          <div><strong>Notice:</strong> ${esc(cerr.msg)}</div>
          ${cerr.reason ? `<div class="muted" style="font-size:11px;margin-top:3px">Reason: ${esc(cerr.reason)}</div>` : ""}
          <div class="card-btns" style="margin-top:6px">
            ${cerr.canReplace && isOpen ? `<button type="button" class="btn btn-primary btn-sm" data-act="approve-replace" data-cid="${esc(c.id)}" data-ver="${esc(c.action_version || "")}">Replace old job &amp; run</button>` : ""}
            ${canSched ? `<button type="button" class="btn btn-sm" data-act="schedule" data-cid="${esc(c.id)}">Reschedule</button>` : ""}
            <button type="button" class="btn btn-ghost btn-sm" data-act="dismiss-err" data-cid="${esc(c.id)}">Dismiss</button>
          </div>
        </div>`
      : "";
    const schedBox = isSched
      ? `<div class="card-sched-box">
          <div class="card-sched-row">
            <input type="datetime-local" class="card-sched-in" data-sched-in="${esc(c.id)}" value="${esc(toLocalInputVal(c.run_after))}">
            <button type="button" class="btn btn-sm" data-sched-preset="1h" data-cid="${esc(c.id)}">+1h</button>
            <button type="button" class="btn btn-sm" data-sched-preset="tom9" data-cid="${esc(c.id)}">Tomorrow 09:00</button>
          </div>
          <div class="card-btns">
            ${isOpen ? `<button type="button" class="btn btn-primary btn-sm" data-act="approve-sched" data-cid="${esc(c.id)}" data-ver="${esc(c.action_version || "")}" ${isGlobalStopped() ? "disabled" : ""}>Approve for schedule</button>
            <button type="button" class="btn btn-sm" data-act="save-sched" data-cid="${esc(c.id)}">Save time only</button>` : `<button type="button" class="btn btn-primary btn-sm" data-act="save-sched" data-cid="${esc(c.id)}" ${isGlobalStopped() ? "disabled" : ""}>Save new time</button>`}
            <button type="button" class="btn btn-ghost btn-sm" data-act="cancel-sched" data-cid="${esc(c.id)}">Cancel</button>
          </div>
        </div>`
      : "";
    const editBox = isEditing
      ? `<div class="card-edit-box">
          ${editInfo.hasTitle ? `<label class="card-edit-lbl"><span class="muted">Document / Post Title</span><input type="text" class="card-edit-title" data-edit-title="${esc(c.id)}" maxlength="300" value="${esc(editInfo.title)}"></label>` : ""}
          <textarea class="card-edit-ta" rows="11" data-edit-ta="${esc(c.id)}">${esc(editInfo.text)}</textarea>
          <div class="card-edit-bar">
            <span class="muted" data-edit-cnt="${esc(c.id)}">${editInfo.text.length} chars</span>
            <div class="card-btns">
              <button type="button" class="btn btn-primary btn-sm" data-act="save-edit" data-cid="${esc(c.id)}" data-ver="${esc(c.action_version || "")}">Save</button>
              <button type="button" class="btn btn-sm" data-act="cancel-edit" data-cid="${esc(c.id)}">Cancel</button>
            </div>
          </div>
        </div>`
      : "";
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
        <div class="card-intent card-intent-${esc(intent.tone)}"><strong>On approval:</strong> ${esc(intent.text)}</div>
        ${errBox}
        ${schedBox}
        ${mediaHtml}
        ${isEditing ? editBox : (c.summary ? `<div class="card-summary">${formatSummary(c.summary)}</div>` : "")}
        <details class="card-tech"><summary class="muted">Technical details (${esc(op || "action")})</summary><div class="card-action">${esc(formatActionPreview(c.action))}${c.card_reason ? `\nReason: ${esc(c.card_reason)}` : ""}</div></details>
        ${c.result_note ? `<div class="muted">${esc(c.result_note)}</div>` : ""}
        ${receipt ? `<a href="${esc(receipt)}" target="_blank" rel="noopener noreferrer">Open receipt</a>` : ""}
        <div class="card-btns">
          ${isOpen && !isEditing ? `<button type="button" class="btn btn-primary" data-act="approve" data-cid="${esc(c.id)}" data-ver="${esc(c.action_version || "")}" ${isGlobalStopped() ? "disabled" : ""}>${isFuture ? "Approve for schedule" : "Execute"}</button>
          <button type="button" class="btn" data-act="schedule" data-cid="${esc(c.id)}">${isFuture ? "Reschedule" : "Schedule"}</button>
          ${editInfo ? `<button type="button" class="btn" data-act="edit" data-cid="${esc(c.id)}">Edit</button>` : ""}
          <button type="button" class="btn" data-act="reject" data-cid="${esc(c.id)}">Reject</button>` : ""}
          ${!isOpen && isFuture && status === "executing" && !isSched ? `<button type="button" class="btn" data-act="schedule" data-cid="${esc(c.id)}">Reschedule</button>` : ""}
          ${cardCopyText(c) && !isEditing ? `<button type="button" class="btn btn-ghost" data-act="copy" data-cid="${esc(c.id)}">Copy text</button>` : ""}
          <button type="button" class="btn btn-ghost" data-act="chat" data-cid="${esc(c.id)}">Chat</button>
        </div>
      </article>`;
  }
  function renderCards(force = false) {
    const cards = state.data.cards || [];
    const nowMs = Date.now();
    const isScheduledFuture = (c) => c.status === "executing" && Number.isFinite(Date.parse(c.run_after || "")) && Date.parse(c.run_after) > nowMs;
    const active = cards.filter((c) => c.status === "open" || (c.status === "executing" && !isScheduledFuture(c)));
    const planned = cards.filter(isScheduledFuture);
    const recent = cards.filter((c) => c.status !== "open" && c.status !== "executing").slice(0, 10);
    const cnt = $("cnt-cards");
    cnt.textContent = String(active.length);
    cnt.classList.toggle("badge-red", active.length > 0);
    const el = $("panel-cards");
    const editSel = state.editingCardId ? `textarea[data-edit-ta="${state.editingCardId.replace(/"/g, '\\"')}"]` : "";
    const schedSel = state.schedulingCardId ? `input[data-sched-in="${state.schedulingCardId.replace(/"/g, '\\"')}"]` : "";
    const prevEditTa = editSel ? el.querySelector(editSel) : null;
    const prevEditTitle = state.editingCardId ? el.querySelector(`input[data-edit-title="${state.editingCardId.replace(/"/g, '\\"')}"]`) : null;
    const prevSchedIn = schedSel ? el.querySelector(schedSel) : null;
    if (state.editingCardId) {
      const stillOpen = active.some((c) => c.id === state.editingCardId && c.status === "open");
      if (!force && stillOpen && prevEditTa) return;
      if (!stillOpen) state.editingCardId = "";
    }
    if (state.schedulingCardId) {
      const stillSched = active.some((c) => c.id === state.schedulingCardId && c.status === "open") || planned.some((c) => c.id === state.schedulingCardId);
      if (!force && stillSched && prevSchedIn) return;
      if (!stillSched) state.schedulingCardId = "";
    }
    const plannedOpen = !!el.querySelector("details[data-card-planned][open]");
    const histOpen = !!el.querySelector("details[data-card-history][open]");
    const emptyBox = !active.length ? `<div class="card"><div class="muted">All clear — no pending cards.${planned.length ? ` (${planned.length} scheduled in Calendar)` : ""}</div></div>` : "";
    const plannedBox = planned.length
      ? `<details data-card-planned${plannedOpen ? " open" : ""}><summary class="muted" style="cursor:pointer;padding:6px 2px">Scheduled (${planned.length} approved for later)</summary>${planned.map(renderCard).join("")}</details>`
      : "";
    const histBox = recent.length
      ? `<details data-card-history${histOpen ? " open" : ""}><summary class="muted" style="cursor:pointer;padding:6px 2px">History (${recent.length} recent)</summary>${recent.map(renderCard).join("")}</details>`
      : "";
    el.innerHTML = (active.length ? active.map(renderCard).join("") : emptyBox) + plannedBox + histBox;
    if (force && prevEditTa && editSel) { const n = el.querySelector(editSel); if (n) n.value = prevEditTa.value; }
    if (force && prevEditTitle && state.editingCardId) { const n = el.querySelector(`input[data-edit-title="${state.editingCardId.replace(/"/g, '\\"')}"]`); if (n) n.value = prevEditTitle.value; }
    if (force && prevSchedIn && schedSel) { const n = el.querySelector(schedSel); if (n) n.value = prevSchedIn.value; }
  }
  function goalScheduleLabel(g) {
    const wd = window.OctoCal ? window.OctoCal.formatWeekdays(g.weekdays) : "Daily";
    if (g.daily_at) return `${wd} ${g.daily_at}`;
    if (g.interval_s) {
      const iv = Number(g.interval_s) >= 3600 ? `Every ${Math.round(Number(g.interval_s) / 3600)}h` : `Every ${Math.max(1, Math.round(Number(g.interval_s) / 60))}m`;
      return Array.isArray(g.weekdays) && g.weekdays.length ? `${iv} (${wd})` : iv;
    }
    return "Manual";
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
    const bar = `<div class="goal-bar"><span class="muted">${goals.length} Goals · ${redGoals.length} RED</span><button type="button" id="btn-new-goal" class="btn btn-sm">+ Plan via Chat</button></div>`;
    if (!goals.length) {
      el.innerHTML = bar + `<article class="card"><div class="muted">No active goals yet. Plan your first goal in Brain Chat on the right.</div></article>`;
      return;
    }
    const stopped = isGlobalStopped();
    el.innerHTML = bar + goals.map((g) => {
      const paused = g.paused === true;
      const st = paused ? "PAUSED" : String(g.last_status || "NEW").toUpperCase();
      const pillCls = st === "GREEN" ? "pill-ok" : st === "RED" ? "pill-danger" : st === "NEEDS_OWNER" ? "pill-warn" : "pill-muted";
      const pillTxt = st === "GREEN" ? "🟢 GREEN" : st === "RED" ? "🔴 RED" : st === "NEEDS_OWNER" ? "🟡 NEEDS_OWNER" : st === "PAUSED" ? "⏸ PAUSED" : "⚪ NEW";
      const hasCmd = Array.isArray(g.cmd) && g.cmd.length > 0;
      const diag = g.heal_summary || g.last_summary || "";
      const healBanner = st === "RED" && diag ? `<div class="goal-diag">${esc(diag)}</div>` : g.heal_status === "auto_fixed" && g.heal_summary ? `<div class="goal-healed">Auto-fixed: ${esc(g.heal_summary)}</div>` : "";
      const summaryLine = st !== "RED" && g.last_summary ? `<div class="muted">Last run: ${esc(g.last_summary)}</div>` : "";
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
        ${g.green_criterion ? `<div><strong>GREEN:</strong> ${esc(g.green_criterion)}</div>` : ""}
        ${g.proof ? `<div class="muted">Proof: ${esc(g.proof)}</div>` : ""}
        ${healBanner}${summaryLine}
        <div class="card-btns">
          ${hasCmd ? `<button type="button" class="btn btn-sm" data-goal-run="${esc(g.id)}" ${paused || stopped ? "disabled" : ""}>Run now</button>` : ""}
          <button type="button" class="btn btn-sm" data-goal-toggle="${esc(g.id)}" data-next-paused="${!paused}">${paused ? "Resume" : "Pause"}</button>
          <button type="button" class="${discussCls}" data-goal-discuss="${esc(g.id)}">${st === "RED" || st === "NEEDS_OWNER" ? "Discuss in Chat" : "Chat"}</button>
          <button type="button" class="btn btn-sm btn-danger" data-goal-del="${esc(g.id)}">Remove</button>
        </div>
      </article>`;
    }).join("");
  }
  function renderRules() {
    const rules = state.data.rules || [];
    $("cnt-rules").textContent = String(rules.filter((r) => r.active !== false && r.auto === true).length);
    const el = $("panel-rules");
    if (!rules.length) {
      el.innerHTML = `<div class="muted">No active auto rules.</div>`;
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
                <span class="pill ${active && auto ? "pill-ok" : "pill-muted"}">${!active ? "⏸ Off" : auto ? "Auto" : "1-Click"}</span>
                <span class="pill pill-muted">${esc(r.action_type || "-")}</span>
              </div>
              <span class="muted">Hits: ${Number(r.hits || 0)}</span>
            </div>
            <div>${esc(r.text || "")}</div>
            ${r.allowed_target ? `<div class="muted">Target: ${esc(r.allowed_target)}</div>` : ""}
            <div class="card-btns">
              ${active ? `<button type="button" class="btn btn-sm" data-rule-toggle="${esc(r.id)}" data-field="auto" data-next="${!auto}">${auto ? "Set 1-Click" : "Set Auto"}</button>` : ""}
              ${active ? `<button type="button" class="btn btn-sm" data-rule-toggle="${esc(r.id)}" data-field="active" data-next="false">Disable</button>` : `<button type="button" class="btn btn-sm" data-rule-toggle="${esc(r.id)}" data-field="active" data-next="true">Enable</button>`}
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
      el.innerHTML = `<div class="card"><div class="muted">No activity recorded yet.</div></div>`;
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
            ${href ? `<a href="${esc(href)}" target="_blank" rel="noopener noreferrer">Open receipt</a>` : ""}
          </article>`;
      })
      .join("");
  }

  function renderSkills() {
    const doc = state.data.skills || {};
    const items = Array.isArray(doc.items) ? doc.items : [];
    const cnt = $("cnt-skills");
    if (cnt) {
      if (!items.length) cnt.textContent = "0";
      else {
        const g = items.filter((x) => x.health === "GREEN").length;
        const y = items.filter((x) => x.health === "YELLOW").length;
        const r = items.filter((x) => x.health === "RED").length;
        cnt.textContent = `${items.length}` + (g ? ` · ${g} 🟢` : "") + (y ? ` · ${y} 🟡` : "") + (r ? ` · ${r} 🔴` : "");
      }
    }
    const el = $("panel-skills");
    if (!el) return;
    if (!items.length) {
      el.innerHTML = `<div class="muted">No skills published yet (<code>apps/skills/probe.py --publish</code>).</div>`;
      return;
    }
    const rank = { RED: 0, YELLOW: 1, GREEN: 2 };
    const sorted = [...items].sort((a, b) => (rank[a.health] ?? 3) - (rank[b.health] ?? 3) || String(a.name || "").localeCompare(String(b.name || "")));
    const upd = doc.updated_at ? `<div class="muted">Updated: ${esc(doc.updated_at)}</div>` : "";
    el.innerHTML = upd + sorted.map((s) => {
      const h = s.health || "YELLOW";
      const pillCls = h === "GREEN" ? "pill-ok" : h === "RED" ? "pill-danger" : "pill-warn";
      const pillTxt = h === "GREEN" ? "🟢 GREEN" : h === "RED" ? "🔴 RED" : "🟡 YELLOW";
      const vtypes = (s.verifier_types || []).join(", ");
      const goals = (s.used_by_goals || []).join(", ");
      const mods = (s.verified_models || []).join(", ");
      const iss = (s.issues || []).length ? `<div class="goal-diag">Issues: ${esc(s.issues.join(" · "))}</div>` : "";
      const warn = (s.warnings || []).length ? `<div class="mcp-warn">Warnings: ${esc(s.warnings.join(" · "))}</div>` : "";
      return `<article class="card">
        <div class="card-head">
          <strong>${esc(s.name || "")}</strong>
          <div class="card-btns">
            <span class="pill ${pillCls}">${pillTxt}</span>
            ${s.declared_status ? `<span class="pill pill-muted">${esc(s.declared_status)}</span>` : ""}
            ${s.runtime ? `<span class="pill pill-muted">${esc(s.runtime)}</span>` : ""}
          </div>
        </div>
        ${vtypes || mods ? `<div class="muted">${vtypes ? `Verifier: ${esc(vtypes)}` : ""}${vtypes && mods ? " · " : ""}${mods ? `Proofs: ${esc(mods)}` : ""}</div>` : ""}
        ${goals ? `<div class="muted">Goals: ${esc(goals)}</div>` : `<div class="muted">Goals: unused (catalog)</div>`}
        ${iss}${warn}
        <div class="card-btns"><button type="button" class="btn btn-ghost btn-sm" data-skill-discuss="${esc(s.name || "")}">Discuss in Chat</button></div>
      </article>`;
    }).join("");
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
    renderSkills();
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
      $("error-banner-text").textContent = `Connection error: ${err.message}`;
      $("btn-discuss-error").classList.add("hidden");
      $("error-banner").classList.remove("hidden");
    } finally {
      if (seq === state.pollSeq) schedulePoll();
    }
  }

  const mobileMq = window.matchMedia ? window.matchMedia("(max-width: 960px)") : null;
  const isMobile = () => Boolean(mobileMq && mobileMq.matches);

  function setTab(name) {
    const isChat = name === "chat";
    if (!isChat) state.lastMainTab = name;
    state.tab = isChat && !isMobile() ? state.lastMainTab : name;
    const chatActive = state.tab === "chat";
    const layout = document.querySelector(".layout");
    if (layout) layout.classList.toggle("mobile-chat-active", chatActive);
    document.querySelectorAll(".tab").forEach((b) => b.classList.toggle("active", b.dataset.tab === state.tab));
    const visibleMain = chatActive ? state.lastMainTab : state.tab;
    ["cards", "calendar", "goals", "system"].forEach((t) => $(`panel-${t}`).classList.toggle("hidden", t !== visibleMain));
    if (chatActive) {
      const log = $("chat-log");
      if (log) log.scrollTop = log.scrollHeight;
    }
    if (state.tab === "system" && mcpCtrl) mcpCtrl.refresh();
  }

  if (mobileMq && mobileMq.addEventListener) {
    mobileMq.addEventListener("change", (ev) => {
      if (!ev.matches && state.tab === "chat") setTab(state.lastMainTab);
    });
  }

  chatCtrl = window.OctoChat.createChatController({
    api,
    poll,
    getData: () => state.data,
    formatActionPreview,
    onMcpUpdated: () => mcpCtrl && mcpCtrl.refresh(),
    onOpenChat: () => { if (isMobile()) setTab("chat"); },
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
    if (c === "working_tree_dirty") return "Uncommitted local changes in repo — update aborted (nothing overwritten).";
    if (c === "branch_diverged_ff_only_required") return "Branch has local commits — only fast-forward updates are safely allowed.";
    if (c === "blocked_by_not_aus") return "Pause / E-STOP is active — resume at the top right before updating.";
    if (c === "no_upstream_configured") return "No Git upstream branch configured — please set branch tracking once.";
    if (c === "detached_head") return "Repo is in detached HEAD state — updates require a regular branch.";
    if (c === "git_fetch_failed") return `Git fetch failed${detail ? ": " + detail : ""}.`;
    if (c === "git_status_failed") return `Git status unreadable (fail-closed)${detail ? ": " + detail : ""}.`;
    if (c === "service_restart_failed") return `Code updated, but service restart failed${detail ? ": " + detail : ""}.`;
    if (c === "update_verification_failed_rolled_back") return `Update verification failed — automatically rolled back${detail ? " (" + detail + ")" : ""}.`;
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
    const closeBtn = '<button type="button" id="btn-sys-update-close" class="btn-x" title="Close">×</button>';
    if (errMsg) {
      box.innerHTML = `<div class="card-head"><strong>🔴 Update</strong>${closeBtn}</div><div class="muted">${esc(errMsg)}</div>`;
      return;
    }
    const br = `${info.branch || "?"} · ${info.head || "?"}`;
    if (info.up_to_date) {
      box.innerHTML = `<div class="card-head"><strong>🟢 Octo Slim is up to date (${esc(br)})</strong>${closeBtn}</div>`;
      return;
    }
    const behind = Number(info.behind || 0);
    const commits = Array.isArray(info.commits) ? info.commits : [];
    const listHtml = commits.length
      ? `<ul class="upd-commits">${commits.map((c) => `<li>${esc(c)}</li>`).join("")}</ul>`
      : "";
    let warn = "";
    if (info.dirty) warn = "⚠️ Local uncommitted changes present — commit or discard first.";
    else if (Number(info.ahead || 0) > 0) warn = `⚠️ ${info.ahead} local commit(s) ahead — fast-forward not possible.`;
    else if (isGlobalStopped()) warn = "⏸ Pause / E-STOP active — resume at the top right before updating.";
    const canApply = Boolean(info.can_update) && !isGlobalStopped();
    box.innerHTML = `<div class="card-head"><strong>🟡 ${behind} new update(s) (${esc(info.branch || "?")} · ${esc(info.head || "?")} → ${esc(info.upstream_head || "?")})</strong>${closeBtn}</div>`
      + listHtml
      + (warn ? `<div class="muted">${esc(warn)}</div>` : "")
      + `<div class="card-btns"><button type="button" id="btn-sys-update-apply" class="btn btn-primary btn-sm"${canApply ? "" : " disabled"}>⬇ Install update</button></div>`;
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
      box.innerHTML = '<div class="card-head"><strong>🟡 Restart is taking longer than expected</strong></div>'
        + '<div class="card-btns"><button type="button" id="btn-sys-reload-now" class="btn btn-primary btn-sm">Reload page</button></div>';
    }
  }

  async function runUpdateCheck(btn) {
    btn.disabled = true;
    const prev = btn.textContent;
    btn.textContent = "Checking …";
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
    btn.textContent = "⏳ Installing & restarting …";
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
        box.innerHTML = `<div class="card-head"><strong>🟢 Update installed (${esc(b.old_sha || "?")} → ${esc(b.new_sha || "?")})</strong></div>`
          + `<div class="muted">${b.board_restarting ? "Board & services are restarting — page will reload automatically …" : "Code updated."}</div>`;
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
          box.innerHTML = `<div class="card-head"><strong>🟡 Update installed (${esc(b.old_sha || "?")} → ${esc(b.new_sha || "?")}), but restart incomplete</strong></div>`
            + `<div class="muted">Failed services: ${esc(failedList || "unknown")}. Please inspect in Chat.</div>`
            + '<div class="card-btns"><button type="button" id="btn-sys-reload-now" class="btn btn-sm">Reload page</button></div>';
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
      } else if (t.dataset.act === "approve" || t.dataset.act === "approve-replace") {
        t.disabled = true;
        delete state.cardErrors[t.dataset.cid];
        const body = { action_version: t.dataset.ver };
        if (t.dataset.act === "approve-replace") body.replace_failed = true;
        await api(`/api/cards/${encodeURIComponent(t.dataset.cid)}/approve`, { method: "POST", body: JSON.stringify(body) });
        state.schedulingCardId = "";
        await poll(true);
      } else if (t.dataset.act === "dismiss-err") {
        delete state.cardErrors[t.dataset.cid];
        renderCards(true);
      } else if (t.dataset.act === "schedule") {
        state.editingCardId = "";
        state.schedulingCardId = state.schedulingCardId === t.dataset.cid ? "" : (t.dataset.cid || "");
        renderCards(true);
      } else if (t.dataset.act === "cancel-sched") {
        state.schedulingCardId = "";
        renderCards(true);
      } else if (t.dataset.schedPreset) {
        const inp = document.querySelector(`input[data-sched-in="${(t.dataset.cid || "").replace(/"/g, '\\"')}"]`);
        if (inp) {
          const d = t.dataset.schedPreset === "1h" ? new Date(Date.now() + 3600000) : (() => { const x = new Date(Date.now() + 86400000); x.setHours(9, 0, 0, 0); return x; })();
          inp.value = toLocalInputVal(d.toISOString());
        }
      } else if (t.dataset.act === "save-sched" || t.dataset.act === "approve-sched") {
        const cid = t.dataset.cid || "";
        const inp = document.querySelector(`input[data-sched-in="${cid.replace(/"/g, '\\"')}"]`);
        const dt = inp && inp.value ? new Date(inp.value) : null;
        if (!dt || !Number.isFinite(dt.getTime())) throw new Error("invalid_run_after");
        const prev = state.cardErrors[cid];
        t.disabled = true;
        delete state.cardErrors[cid];
        const runAfter = dt.toISOString().replace(/\.\d{3}Z$/, "Z");
        if (t.dataset.act === "approve-sched") {
          await api(`/api/cards/${encodeURIComponent(cid)}/approve`, {
            method: "POST",
            body: JSON.stringify({ action_version: t.dataset.ver, run_after: runAfter, replace_failed: !!(prev && prev.canReplace) }),
          });
        } else {
          await api(`/api/cards/${encodeURIComponent(cid)}/reschedule`, { method: "POST", body: JSON.stringify({ run_after: runAfter }) });
        }
        state.schedulingCardId = "";
        await poll(true);
      } else if (t.dataset.act === "edit") {
        state.schedulingCardId = "";
        state.editingCardId = t.dataset.cid || "";
        renderCards(true);
        const ta = document.querySelector(`textarea[data-edit-ta="${state.editingCardId.replace(/"/g, '\\"')}"]`);
        if (ta) { ta.focus(); ta.setSelectionRange(ta.value.length, ta.value.length); }
      } else if (t.dataset.act === "cancel-edit") {
        state.editingCardId = "";
        renderCards(true);
      } else if (t.dataset.act === "save-edit") {
        const cid = t.dataset.cid || "";
        const cardEl = t.closest("article.card");
        const ta = cardEl ? cardEl.querySelector("textarea.card-edit-ta") : null;
        const ti = cardEl ? cardEl.querySelector("input.card-edit-title") : null;
        if (!ta) return;
        const payload = { action_version: t.dataset.ver || "", text: ta.value };
        if (ti) payload.title = ti.value;
        t.disabled = true;
        try {
          await api(`/api/cards/${encodeURIComponent(cid)}/edit`, { method: "POST", body: JSON.stringify(payload) });
          state.editingCardId = "";
          await poll(true);
        } finally {
          t.disabled = false;
        }
      } else if (t.dataset.act === "reject") {
        t.disabled = true;
        await api(`/api/cards/${encodeURIComponent(t.dataset.cid)}/reject`, {
          method: "POST",
          body: JSON.stringify({ note: "Rejected by owner" }),
        });
        await poll(true);
      } else if (t.dataset.act === "copy") {
        const card = (state.data.cards || []).find((x) => x && x.id === t.dataset.cid);
        const txt = cardCopyText(card);
        if (txt && await copyToClipboard(txt)) { t.textContent = "Copied ✓"; setTimeout(() => { t.textContent = "Copy text"; }, 1500); }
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
        chatCtrl.openOffboardChat({ kind: "Auto Rule", id: r.id, name: r.text || r.id, detail: r.action_type || "" });
      } else if (t.dataset.skillDiscuss) {
        const s = ((state.data.skills && state.data.skills.items) || []).find((x) => x.name === t.dataset.skillDiscuss) || { name: t.dataset.skillDiscuss };
        const notes = [...(s.issues || []), ...(s.warnings || [])].join("; ");
        chatCtrl.openPrompt(`Skill '${s.name}' (${s.health || "YELLOW"}, ${s.declared_status || "-"}, runtime: ${s.runtime || "-"})\nGoals: ${(s.used_by_goals || []).join(", ") || "none"}${notes ? `\nFindings: ${notes}` : ""}\n\nPlease inspect this skill.`);
      } else if (t.id === "btn-new-goal") {
        chatCtrl.openPrompt("I want to create a new goal. Please run a live preflight check on the VM (check-goal) and list the exact approvals (A, B, C …) you need from me:\n- Goal:\n");
      } else if (t.id === "btn-cal-chat") {
        chatCtrl.openPrompt("I want to schedule a new action or calendar slot:\n- When:\n- What:\n");
      } else if (t.dataset.goalRun) {
        t.disabled = true;
        t.textContent = "Started …";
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
        const note = g.heal_summary || g.last_summary || "No diagnostic message available.";
        chatCtrl.openPrompt(`Goal '${g.name || g.id}' (${g.id}) — Status: ${g.last_status || "NEW"}\nDiagnosis/Status: ${note}\n\nPlease check this goal live (check-goal) and tell me which approvals (A, B, C …) are missing or needed.`);
      } else if (t.dataset.goalDel) {
        t.disabled = true;
        await api(`/api/goals/${encodeURIComponent(t.dataset.goalDel)}`, { method: "DELETE" });
        await poll(true);
      } else if (t.dataset.invOnboard) {
        const it = ((state.data.inventory && state.data.inventory.items) || []).find((x) => x.id === t.dataset.invOnboard) || { id: t.dataset.invOnboard };
        chatCtrl.openOffboardChat({ kind: "Suggestion", id: it.id, name: it.name || it.id, detail: it.detail || it.target || "", action: "onboard" });
      } else if (t.dataset.invDiscuss) {
        const it = ((state.data.inventory && state.data.inventory.items) || []).find((x) => x.id === t.dataset.invDiscuss) || { id: t.dataset.invDiscuss };
        chatCtrl.openPrompt(`VM connection '${it.name || it.id}' (${it.kind || "sys"}, account: ${it.account || "unknown"}) reports an issue: ${it.detail || "RED"}. Please check.`);
      } else if (t.dataset.invOffboard) {
        const it = ((state.data.inventory && state.data.inventory.items) || []).find((x) => x.id === t.dataset.invOffboard) || { id: t.dataset.invOffboard };
        chatCtrl.openOffboardChat({ kind: `VM connection (${it.kind || "sys"})`, id: it.id, name: it.name || it.id, detail: it.account || it.target || "" });
      } else if (t.dataset.sysDiscuss) {
        const s = (state.data.systems || []).find((x) => x.id === t.dataset.sysDiscuss) || { id: t.dataset.sysDiscuss };
        chatCtrl.openPrompt(`System '${s.name || s.id}' (${s.kind || "api"}, target: ${s.target || "-"}) reports RED. Please check the connection.`);
      } else if (t.dataset.sysOffboard) {
        const s = (state.data.systems || []).find((x) => x.id === t.dataset.sysOffboard) || { id: t.dataset.sysOffboard };
        chatCtrl.openOffboardChat({ kind: `System (${s.kind || "api"})`, id: s.id, name: s.name || s.id, detail: s.target || "" });
      } else if (t.dataset.appChat) {
        const a = (state.data.apps || []).find((x) => x.id === t.dataset.appChat) || { id: t.dataset.appChat };
        chatCtrl.openOffboardChat({ kind: "App", id: a.id, name: a.name || a.id, detail: a.url || "", action: t.dataset.appMode || "offboard" });
      }
    } catch (err) {
      t.disabled = false;
      const cardEl = t.closest ? t.closest("article.card") : null;
      const cid = t.dataset.cid || (cardEl && cardEl.dataset.cardId) || "";
      const info = explainCardErr(err);
      if (cid) {
        state.cardErrors[cid] = info;
        renderCards(true);
      } else {
        showNotice(info.msg);
      }
      await poll(true);
    }
  });

  document.addEventListener("input", (ev) => {
    const ta = ev.target && ev.target.closest ? ev.target.closest("textarea[data-edit-ta]") : null;
    if (!ta) return;
    const cid = ta.dataset.editTa || "";
    const cntEl = document.querySelector(`[data-edit-cnt="${cid.replace(/"/g, '\\"')}"]`);
    if (cntEl) cntEl.textContent = `${ta.value.length} chars`;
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
