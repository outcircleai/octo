/* Octo Slim Brain-Chat UI: Safe Markdown + Copy Blocks, Threads, Model/Effort, Image Paste & Live STT. */
((root) => {
  "use strict";

  const DEFAULT_MODELS = [
    { id: "gemini-4-neon", label: "Gemini 4 Neon (Standard)", default_effort: "medium" },
    { id: "claude-opus-5-5", label: "Claude Opus 5.5", default_effort: "high" },
    { id: "gemini-4-hydrogen", label: "Gemini 4 Hydrogen", default_effort: "medium" },
    { id: "gemini-4-carbon", label: "⚡ Gemini 4 Carbon", default_effort: "low" },
  ];
  const DEFAULT_EFFORTS = ["low", "medium", "high", "xhigh"];

  const esc = (v) =>
    String(v ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");

  const safeHref = (u) => (typeof u === "string" && /^https:\/\/[^\s"'<>]+$/i.test(u) ? u : "");
  const safeDataImg = (u) => (typeof u === "string" && /^data:image\/(?:png|jpeg|webp);base64,[A-Za-z0-9+/=]+$/.test(u) ? u : "");

  function extractMcpActions(raw) {
    const actions = [];
    const seen = new Set();
    const clean = String(raw || "").replace(/<MCP_CONNECT>\s*([^<]{1,240})\s*<\/MCP_CONNECT>/gi, (_, inner) => {
      for (const tok of inner.split(/[\s,]+/)) {
        const cleanTok = tok.trim().toLowerCase();
        const m = cleanTok.match(/^([a-z0-9][a-z0-9_-]{0,39})(?::(token|cli))?$/);
        if (!m || seen.has(m[1]) || actions.length >= 6) continue;
        seen.add(m[1]);
        actions.push({ slug: m[1], mode: m[2] || "oauth" });
      }
      return "";
    }).trim();
    return { clean, actions };
  }

  function renderInline(raw) {
    let s = esc(raw);
    const saved = [];
    const stash = (html) => {
      saved.push(html);
      return `\u0000S${saved.length - 1}\u0000`;
    };
    s = s.replace(/`([^`\n]+)`/g, (_, c) => stash(`<code>${c}</code>`));
    s = s.replace(/\*\*([^*\n]+)\*\*/g, "<strong>$1</strong>");
    s = s.replace(/\*([^*\n]+)\*/g, "<em>$1</em>");
    s = s.replace(/\[([^\]]+)\]\((https:\/\/[^\s)]+)\)/g, (_, lbl, url) => {
      const clean = safeHref(url.replace(/&amp;/g, "&").replace(/&#39;/g, "'"));
      return clean ? stash(`<a href="${esc(clean)}" target="_blank" rel="noopener noreferrer">${lbl}</a>`) : lbl;
    });
    for (let pass = 0; pass < 4 && s.includes("\u0000S"); pass++) {
      s = s.replace(/\u0000S(\d+)\u0000/g, (_, i) => saved[Number(i)] || "");
    }
    return s;
  }

  function renderTable(lines) {
    const parseRow = (ln) => ln.replace(/^\|/, "").replace(/\|$/, "").split("|").map((c) => c.trim());
    const head = parseRow(lines[0]);
    const body = lines.slice(2).map(parseRow);
    const th = head.map((c) => `<th>${renderInline(c)}</th>`).join("");
    const trs = body.map((r) => `<tr>${r.map((c) => `<td>${renderInline(c)}</td>`).join("")}</tr>`).join("");
    return `<div class="chat-tbl-wrap"><table><thead><tr>${th}</tr></thead><tbody>${trs}</tbody></table></div>`;
  }

  function renderMarkdown(raw) {
    const src = String(raw || "").replace(/\r\n/g, "\n");
    const blocks = [];
    const fenced = src.replace(/```([A-Za-z0-9_.+-]*)[^\n]*\n([\s\S]*?)```/g, (_, lang, body) => {
      const l = (lang || "text").toLowerCase();
      const idx = blocks.length;
      const cls = l === "text" ? "chat-code-wrap is-text" : "chat-code-wrap";
      blocks.push(
        `<div class="${cls}"><div class="chat-code-bar"><span>${esc(l)}</span>` +
        `<button type="button" class="chat-copy-btn" data-copy-block="1">Kopieren</button></div>` +
        `<pre><code>${esc(body.replace(/\n$/, ""))}</code></pre></div>`
      );
      return `\n\u0000B${idx}\u0000\n`;
    });

    const lines = fenced.split("\n");
    const out = [];
    let i = 0;
    while (i < lines.length) {
      const ln = lines[i];
      const trim = ln.trim();
      if (!trim) { i++; continue; }
      const bm = trim.match(/^\u0000B(\d+)\u0000$/);
      if (bm) { out.push(blocks[Number(bm[1])]); i++; continue; }
      if (/^---+$/.test(trim)) { out.push("<hr>"); i++; continue; }
      const hm = trim.match(/^(#{1,4})\s+(.+)$/);
      if (hm) { out.push(`<h4>${renderInline(hm[2])}</h4>`); i++; continue; }
      if (trim.startsWith("|") && i + 1 < lines.length && /^\|?[\s:-]+\|[\s|:-]+$/.test(lines[i + 1].trim())) {
        const tbl = [trim, lines[i + 1].trim()];
        i += 2;
        while (i < lines.length && lines[i].trim().startsWith("|")) { tbl.push(lines[i].trim()); i++; }
        out.push(renderTable(tbl));
        continue;
      }
      if (trim.startsWith("> ")) {
        const q = [];
        while (i < lines.length && lines[i].trim().startsWith("> ")) { q.push(renderInline(lines[i].trim().slice(2))); i++; }
        out.push(`<blockquote>${q.join("<br>")}</blockquote>`);
        continue;
      }
      if (/^[-*]\s+/.test(trim)) {
        const items = [];
        while (i < lines.length && /^[-*]\s+/.test(lines[i].trim())) { items.push(`<li>${renderInline(lines[i].trim().replace(/^[-*]\s+/, ""))}</li>`); i++; }
        out.push(`<ul>${items.join("")}</ul>`);
        continue;
      }
      if (/^\d+\.\s+/.test(trim)) {
        const items = [];
        while (i < lines.length && /^\d+\.\s+/.test(lines[i].trim())) { items.push(`<li>${renderInline(lines[i].trim().replace(/^\d+\.\s+/, ""))}</li>`); i++; }
        out.push(`<ol>${items.join("")}</ol>`);
        continue;
      }
      const para = [];
      while (i < lines.length) {
        const t = lines[i].trim();
        if (!t) break;
        if (para.length && (/^\u0000B\d+\u0000$/.test(t) || /^#{1,4}\s/.test(t) || /^[-*]\s+/.test(t) || /^\d+\.\s+/.test(t) || t.startsWith("> ") || /^---+$/.test(t) || t.startsWith("|"))) break;
        para.push(renderInline(lines[i]));
        i++;
      }
      out.push(`<p>${para.join("<br>")}</p>`);
    }
    return `<div class="chat-md">${out.join("")}</div>`;
  }

  async function compressImageFile(file) {
    const bitmap = await createImageBitmap(file);
    let maxDim = 1280;
    let dataUrl = "";
    for (let step = 0; step < 3; step++) {
      const scale = Math.min(1, maxDim / Math.max(bitmap.width, bitmap.height));
      const w = Math.max(1, Math.round(bitmap.width * scale));
      const h = Math.max(1, Math.round(bitmap.height * scale));
      const canvas = document.createElement("canvas");
      canvas.width = w;
      canvas.height = h;
      const ctx = canvas.getContext("2d");
      ctx.fillStyle = "#ffffff";
      ctx.fillRect(0, 0, w, h);
      ctx.drawImage(bitmap, 0, 0, w, h);
      for (const q of [0.82, 0.62, 0.45]) {
        dataUrl = canvas.toDataURL("image/jpeg", q);
        if (dataUrl.length <= 190_000) break;
      }
      if (dataUrl.length <= 190_000) break;
      maxDim = Math.round(maxDim * 0.7);
    }
    if (bitmap.close) bitmap.close();
    return { name: String(file.name || "screenshot.jpg").slice(0, 80), data_url: dataUrl };
  }

  function createChatController(deps) {
    const $ = (id) => document.getElementById(id);
    const st = {
      threadId: localStorage.getItem("octo_thread") || "default",
      customThreads: [],
      connectHints: new Map(),
      cardId: "",
      attachments: [],
      configRendered: false,
      lastLogSig: "",
    };

    let dictation = null;

    function syncConfig(cfg) {
      const mSel = $("chat-model");
      const eSel = $("chat-effort");
      if (!mSel || !eSel) return;
      const hasRemote = Boolean(cfg && Array.isArray(cfg.models) && cfg.models.length);
      if (st.configRendered && !hasRemote) return;
      const sig = JSON.stringify([hasRemote ? cfg.models.map((m) => m.id) : [], hasRemote ? cfg.efforts : []]);
      if (st.configRendered === sig) return;
      const models = hasRemote ? cfg.models : DEFAULT_MODELS;
      const efforts = Array.isArray(cfg && cfg.efforts) && cfg.efforts.length ? cfg.efforts : DEFAULT_EFFORTS;
      const savedM = localStorage.getItem("octo_model") || (cfg && cfg.default_model) || models[0].id;
      const savedE = localStorage.getItem("octo_effort") || (cfg && cfg.default_effort) || "medium";
      mSel.innerHTML = models.map((m) => `<option value="${esc(m.id)}">${esc(m.label || m.id)}</option>`).join("");
      eSel.innerHTML = efforts.map((e) => `<option value="${esc(e)}">Thinking: ${esc(e)}</option>`).join("");
      mSel.value = models.some((m) => m.id === savedM) ? savedM : models[0].id;
      eSel.value = efforts.includes(savedE) ? savedE : efforts[0];
      st.configRendered = hasRemote ? sig : "default";
    }

    function collectThreads(chatRows) {
      const map = new Map();
      map.set("default", { id: "default", label: "Allgemein", running: false, lastTs: "" });
      for (const tid of st.customThreads) {
        const lbl = tid.startsWith("th-connect-") ? "🔗 Onboarding" : tid.startsWith("th-offboard-") ? "🧹 Offboarding" : tid.replace(/^th-/, "Tab ");
        if (!map.has(tid)) map.set(tid, { id: tid, label: lbl, running: false, lastTs: "" });
      }
      for (const m of chatRows || []) {
        if (m.archived === true || m.card_id) continue;
        const tid = String(m.thread_id || "default").trim() || "default";
        const firstLbl = String(m.question || "").trim().slice(0, 22) || (Array.isArray(m.attachments) && m.attachments.length ? "📷 Bild" : tid);
        const cur = map.get(tid) || { id: tid, label: firstLbl, running: false, lastTs: "" };
        if (tid !== "default" && (cur.label.startsWith("Tab ") || cur.label === "🔗 Onboarding" || cur.label === "🧹 Offboarding") && firstLbl !== tid) cur.label = firstLbl;
        if (m.status === "open" || m.status === "streaming") cur.running = true;
        if (String(m.created_at || "") > cur.lastTs) cur.lastTs = String(m.created_at || "");
        map.set(tid, cur);
      }
      if (!map.has(st.threadId)) st.threadId = "default";
      return Array.from(map.values());
    }

    function renderThreads(chatRows) {
      const wrap = $("chat-threads");
      if (!wrap) return;
      const list = collectThreads(chatRows);
      wrap.innerHTML =
        list
          .map((t) => {
            const active = !st.cardId && st.threadId === t.id;
            const dot = t.running ? `<span class="th-dot run"></span>` : "";
            const closeBtn = t.id !== "default" ? `<span class="th-x" data-archive-thread="${esc(t.id)}" title="Thread archivieren">×</span>` : "";
            return `<button type="button" class="th-tab${active ? " active" : ""}" data-thread-id="${esc(t.id)}">${dot}<span class="th-lbl">${esc(t.label)}</span>${closeBtn}</button>`;
          })
          .join("") +
        `<button type="button" class="th-add" id="btn-new-thread" title="Neuen parallelen Thread öffnen">+ Neu</button>`;
    }

    function renderAttachments() {
      const bar = $("chat-att-bar");
      if (!bar) return;
      if (!st.attachments.length) {
        bar.classList.add("hidden");
        bar.innerHTML = "";
        return;
      }
      bar.classList.remove("hidden");
      bar.innerHTML = st.attachments
        .map(
          (a, idx) =>
            `<span class="chat-att-chip"><img src="${esc(a.data_url)}" alt=""><span>${esc(a.name)}</span>` +
            `<button type="button" class="btn-x" data-rm-att="${idx}">×</button></span>`
        )
        .join("");
    }

    function render(data) {
      syncConfig(data.chat_config);
      const allChat = (data.chat || []).filter((m) => m.archived !== true);
      renderThreads(allChat);

      const ctxBar = $("chat-ctx-bar");
      if (ctxBar) {
        ctxBar.classList.toggle("hidden", !st.cardId);
        if (st.cardId) {
          const cardObj = (data.cards || []).find((c) => c && c.id === st.cardId);
          $("chat-ctx-label").textContent = `Karten-Kontext: ${(cardObj && cardObj.title) || st.cardId}`;
        }
      }

      const msgs = allChat.filter((m) =>
        st.cardId ? m.card_id === st.cardId : !m.card_id && (String(m.thread_id || "default") === st.threadId)
      );
      const sig = JSON.stringify([st.cardId, st.threadId, msgs.map((m) => [m.id, m.status, m.updated_at, m.stream_status, m.cancel_requested, (m.answer || "").length, m.patch_applied])]);
      if (sig === st.lastLogSig) return;
      const forceScroll = !st.lastLogSig;
      st.lastLogSig = sig;

      const el = $("chat-log");
      const nearBottom = forceScroll || (el.scrollHeight - el.scrollTop - el.clientHeight < 60);
      if (!msgs.length) {
        if (!st.cardId && st.threadId.startsWith("th-connect-")) {
          const gReady = st.connectHints.get(st.threadId) === true;
          const intro = gReady
            ? "**Onboarding — was möchtest du verbinden oder aktivieren?**\n\nSchreib einfach **Gmail**, **Google Drive**, **Google Calendar**, eine **API/Webseite**, einen eigenen **MCP-Dienst** oder eine **App** — deine Google Agent-OAuth-App ist schon hinterlegt. Ich richte alles direkt ein und zeige es live im `SYSTEM`-Monitoring."
            : "**Onboarding — was möchtest du verbinden oder aktivieren?**\n\nSchreib z. B. **Gmail**, **Google Drive**, **Google Calendar**, eine **API/Webseite**, einen **MCP-Dienst** oder eine **App**.\n\nFür Google MCP kannst du deine **OAuth-JSON einfach direkt hier ins Chat-Feld einfügen** (oder die `.json`-Datei per 📎 / Drag & Drop reinziehen) — sie wird vor Datenbank & LLM abgefangen und `0600` lokal gespeichert.";
          el.innerHTML = `<div class="chat-welcome">${renderMarkdown(intro)}</div>`;
          return;
        }
        if (!st.cardId && st.threadId.startsWith("th-offboard-")) {
          const intro = "**Offboarding — was möchtest du sauber trennen oder zurückbauen?**\n\nNenne einfach den **MCP-Dienst**, das **System**, die **App** oder **Auto-Regel**.\n\nIch prüfe zuerst live alle abhängigen Goals, Regeln und lokalen Tokens und zeige dir kurz, was entfernt wird, bevor ich aufräume.";
          el.innerHTML = `<div class="chat-welcome">${renderMarkdown(intro)}</div>`;
          return;
        }
        el.innerHTML = `<div class="muted">${st.cardId ? "Noch keine Fragen zu dieser Karte." : "Schreib eine Nachricht, diktiere mit 🎤 oder füge ein Bild / eine OAuth-JSON per Strg+V ein."}</div>`;
        return;
      }

      el.innerHTML = msgs
        .map((m) => {
          const isLive = m.status === "open" || m.status === "streaming";
          const safeAtts = Array.isArray(m.attachments) ? m.attachments.filter((a) => a && safeDataImg(a.data_url)) : [];
          const atts = safeAtts.length
            ? `<div class="msg-atts">${safeAtts.map((a) => `<img class="chat-img" src="${esc(safeDataImg(a.data_url))}" alt="${esc(a.name || "Bild")}">`).join("")}</div>`
            : "";
          const hasPatch = m.proposed_patch && !m.patch_applied && m.base_action_version;
          const patchHtml = hasPatch
            ? `<div class="patch-box">
                 <div class="muted">Vorgeschlagene Karten-Änderung (v:${esc(m.preview_action_version || "")}):</div>
                 <div class="card-action">${esc(deps.formatActionPreview(m.preview_action || m.proposed_patch))}</div>
                 <button type="button" class="btn btn-primary btn-sm" data-apply-patch="${esc(m.id)}">Änderung übernehmen</button>
               </div>`
            : m.patch_applied
              ? `<div class="muted">Änderung übernommen (v:${esc(m.applied_action_version || "")}).</div>`
              : "";
          const cancelling = m.cancel_requested === true;
          const liveHead = isLive
            ? `<div class="live-head"><span class="muted live-st"><span class="th-dot run"></span>${esc(cancelling ? "Bricht ab …" : (m.stream_status || "🟣 Denkt nach …"))}</span>` +
              `<button type="button" class="btn btn-sm btn-danger" data-cancel-chat="${esc(m.id)}" ${cancelling ? "disabled" : ""}>${cancelling ? "Bricht ab …" : "Stopp"}</button></div>`
            : (Array.isArray(m.stream_steps) && m.stream_steps.length ? `<div class="msg-steps">${m.stream_steps.map((s) => esc(s)).join(" → ")}</div>` : "");
          const { clean: ansClean, actions: mcpActions } = extractMcpActions(m.answer || "");
          const ansBody = ansClean ? renderMarkdown(ansClean) : isLive ? "" : (mcpActions.length ? "" : `<div class="muted">(Keine Antwort)</div>`);
          const mcpBtns = mcpActions.length
            ? `<div class="mcp-chat-btns">${mcpActions.map((a) =>
                a.mode === "token"
                  ? `<form method="post" class="mcp-tok-form" data-mcp-token-form="${esc(a.slug)}"><input type="password" name="token" placeholder="API-Key für ${esc(a.slug)} (0600 lokal)" autocomplete="off" required><button type="submit" class="btn btn-primary btn-sm">🔑 Speichern</button><span class="muted mcp-tok-status"></span></form>`
                  : a.mode === "cli"
                    ? `<button type="button" class="btn btn-primary btn-sm" data-cli-login="${esc(a.slug)}">🔗 ${esc(a.slug)} jetzt verbinden →</button>`
                    : `<button type="button" class="btn btn-primary btn-sm" data-mcp-oauth="${esc(a.slug)}">🔗 ${esc(a.slug)} jetzt verbinden →</button>`
              ).join("")}</div>`
            : "";
          return `<div class="msg">
            <div class="msg-q">${esc(m.question || "")}${atts}</div>
            <div class="msg-a">${liveHead}${ansBody}</div>
            ${mcpBtns}
            ${patchHtml}
          </div>`;
        })
        .join("");
      if (nearBottom) el.scrollTop = el.scrollHeight;
    }

    async function uploadOauthJsonFile(file) {
      try {
        const raw = await file.text();
        if (!raw.trim() || raw.length > 32768) throw new Error("JSON-Datei ist leer oder zu groß (>32 KB).");
        const res = await deps.api("/api/mcp/oauth-client", { method: "POST", body: JSON.stringify({ slot: "google", json: raw }) });
        if (deps.onMcpUpdated) deps.onMcpUpdated();
        const hint = String((res.body && res.body.client_id_hint) || "ok");
        const mSel = $("chat-model");
        const eSel = $("chat-effort");
        const note = `🔒 Google Agent-OAuth-JSON sicher lokal (0600) gespeichert (Client: ${hint}).\n\nBitte richte jetzt meine gewünschten Google MCP-Verbindungen ein (z. B. Gmail, Drive, Calendar) und gib mir den 1-Klick-Login-Button.`;
        await deps.api("/api/chat", {
          method: "POST",
          body: JSON.stringify({
            question: note,
            card_id: st.cardId,
            thread_id: st.cardId ? "default" : st.threadId,
            model: mSel ? mSel.value : "",
            effort: eSel ? eSel.value : "",
          }),
        });
        st.lastLogSig = "";
        await deps.poll(true);
      } catch (err) {
        alert(`OAuth-JSON konnte nicht gespeichert werden: ${err.message}`);
      }
    }

    async function addFiles(files) {
      let skipped = 0;
      for (const f of Array.from(files || [])) {
        const isJson = (f.name && f.name.toLowerCase().endsWith(".json")) || f.type === "application/json";
        if (isJson) { await uploadOauthJsonFile(f); continue; }
        if (!f.type || !f.type.startsWith("image/")) continue;
        if (st.attachments.length >= 3) { skipped++; continue; }
        try {
          st.attachments.push(await compressImageFile(f));
        } catch (err) {
          alert(`Bild konnte nicht gelesen werden: ${err.message}`);
        }
      }
      if (skipped > 0) alert("Maximal 3 Bilder pro Nachricht möglich.");
      renderAttachments();
    }

    function openCardChat(cid) {
      st.cardId = cid;
      st.lastLogSig = "";
      render(deps.getData());
      $("chat-input").focus();
    }

    function openConnectChat(googleReady) {
      const tid = `th-connect-${Date.now().toString(36)}`;
      st.cardId = "";
      st.customThreads.push(tid);
      st.connectHints.set(tid, Boolean(googleReady));
      st.threadId = tid;
      localStorage.setItem("octo_thread", tid);
      st.lastLogSig = "";
      render(deps.getData());
      const inp = $("chat-input");
      inp.value = "";
      inp.focus();
    }

    function openOffboardChat(item) {
      const isOnboard = Boolean(item && item.action === "onboard");
      const tid = `${isOnboard ? "th-connect" : "th-offboard"}-${Date.now().toString(36)}`;
      st.cardId = "";
      st.customThreads.push(tid);
      st.threadId = tid;
      localStorage.setItem("octo_thread", tid);
      st.lastLogSig = "";
      render(deps.getData());
      const inp = $("chat-input");
      if (item && item.id) {
        const label = `${item.kind || "Dienst"} '${item.name || item.id}' (${item.id}${item.detail ? `, ${item.detail}` : ""})`;
        inp.value = isOnboard
          ? `Bitte richte bzw. aktiviere ${label}. Prüfe zuerst live den Stand auf der VM und sag mir, welche Schritte oder Freigaben dafür nötig sind.`
          : `Bitte führe ein sauberes Offboarding (oder Änderung) für ${label} durch. Prüfe zuerst abhängige Goals, Auto-Regeln und lokale Tokens/Secrets und sag mir kurz, was entfernt wird, bevor du es ausführst.`;
      } else {
        inp.value = "";
      }
      inp.focus();
    }

    function openPrompt(text) {
      const tid = `th-${Date.now().toString(36)}`;
      st.cardId = "";
      st.customThreads.push(tid);
      st.threadId = tid;
      localStorage.setItem("octo_thread", tid);
      st.lastLogSig = "";
      render(deps.getData());
      const inp = $("chat-input");
      inp.value = String(text || "");
      inp.focus();
    }

    function openDiscussError(summary) {
      openPrompt(`Bitte analysiere und behebe diesen System-Fehler:\n${summary}`);
    }

    function bindEvents() {
      const mSel = $("chat-model");
      const eSel = $("chat-effort");
      if (mSel) mSel.addEventListener("change", () => localStorage.setItem("octo_model", mSel.value));
      if (eSel) eSel.addEventListener("change", () => localStorage.setItem("octo_effort", eSel.value));

      const attBtn = $("chat-att-btn");
      const fileInp = $("chat-file");
      if (attBtn && fileInp) {
        attBtn.addEventListener("click", () => fileInp.click());
        fileInp.addEventListener("change", () => { addFiles(fileInp.files); fileInp.value = ""; });
      }

      const inp = $("chat-input");
      inp.addEventListener("paste", (ev) => {
        const items = ev.clipboardData && ev.clipboardData.items;
        if (!items) return;
        const imgs = [];
        for (const it of items) {
          if (it.type && it.type.startsWith("image/")) {
            const f = it.getAsFile();
            if (f) imgs.push(f);
          }
        }
        if (imgs.length) { ev.preventDefault(); addFiles(imgs); }
      });
      inp.addEventListener("keydown", (ev) => {
        if (ev.key === "Enter" && !ev.shiftKey) {
          ev.preventDefault();
          $("chat-form").requestSubmit();
        }
      });

      const micBtn = $("chat-mic");
      const micInfo = $("chat-mic-info");
      let micStatusText = "";
      if (micBtn && root.OctoSTT) {
        dictation = root.OctoSTT.createDictation({
          onState: (s) => {
            micBtn.setAttribute("aria-pressed", s === "live" || s === "live-browser" ? "true" : "false");
            if (s === "error") return;
            micStatusText =
              s === "connecting" ? "Verbinde Mikrofon …"
                : s === "live" || s === "live-browser" ? "🎤 Live-Diktat aktiv — klicke zum Beenden"
                  : s === "stopping" ? "Schließe Diktat …" : "";
            if (micInfo) micInfo.textContent = micStatusText;
          },
          onFinal: (txt) => {
            inp.value = inp.value ? `${inp.value.trimEnd()} ${txt}` : txt;
            inp.focus();
          },
          onInterim: (txt) => {
            if (micInfo) micInfo.textContent = txt ? `🎤 … ${txt}` : micStatusText;
          },
          onError: (msg) => {
            micStatusText = "";
            if (micInfo) micInfo.textContent = `⚠ ${msg}`;
          },
        });
        micBtn.addEventListener("click", () => dictation.toggle());
      }

      const chatPane = document.querySelector(".chat-col");
      if (chatPane) {
        chatPane.addEventListener("dragover", (ev) => { ev.preventDefault(); chatPane.classList.add("chat-drop-active"); });
        chatPane.addEventListener("dragleave", () => chatPane.classList.remove("chat-drop-active"));
        chatPane.addEventListener("drop", (ev) => {
          ev.preventDefault();
          chatPane.classList.remove("chat-drop-active");
          if (ev.dataTransfer && ev.dataTransfer.files && ev.dataTransfer.files.length) addFiles(ev.dataTransfer.files);
        });
      }

      $("chat-form").addEventListener("submit", async (ev) => {
        ev.preventDefault();
        if ($("chat-send").disabled) return;
        if (dictation && dictation.isActive()) dictation.stop(true);
        const q = inp.value.trim();
        if (!q && !st.attachments.length) return;
        $("chat-send").disabled = true;
        try {
          const res = await deps.api("/api/chat", {
            method: "POST",
            body: JSON.stringify({
              question: q,
              card_id: st.cardId,
              thread_id: st.cardId ? "default" : st.threadId,
              model: mSel ? mSel.value : "",
              effort: eSel ? eSel.value : "",
              attachments: st.attachments,
            }),
          });
          if (res.body && res.body.oauth_client_saved && deps.onMcpUpdated) deps.onMcpUpdated();
          inp.value = "";
          st.attachments = [];
          st.lastLogSig = "";
          renderAttachments();
          await deps.poll(true);
        } catch (err) {
          alert(`Chat-Fehler: ${err.message}`);
        } finally {
          $("chat-send").disabled = false;
        }
      });

      const lb = $("img-lightbox");
      const closeLb = () => { if (lb) { lb.classList.add("hidden"); $("img-lightbox-src")?.removeAttribute("src"); } };
      if (lb) lb.addEventListener("click", closeLb);
      document.addEventListener("keydown", (ev) => { if (ev.key === "Escape" && lb && !lb.classList.contains("hidden")) closeLb(); });

      document.addEventListener("click", async (ev) => {
        try {
          const img = ev.target.closest("img.chat-img");
          if (img) {
            if (lb) { $("img-lightbox-src").src = img.src; lb.classList.remove("hidden"); }
            return;
          }
          const arch = ev.target.closest("[data-archive-thread]");
          if (arch) {
            ev.stopPropagation();
            const tid = arch.dataset.archiveThread;
            await deps.api(`/api/chat/thread/${encodeURIComponent(tid)}/archive`, { method: "POST", body: "{}" });
            st.customThreads = st.customThreads.filter((x) => x !== tid);
            if (st.threadId === tid) { st.threadId = "default"; localStorage.setItem("octo_thread", "default"); }
            st.lastLogSig = "";
            await deps.poll(true);
            return;
          }
          const t = ev.target.closest("button");
          if (!t) return;
          if (t.id === "btn-new-thread") {
            const tid = `th-${Date.now().toString(36)}`;
            st.cardId = "";
            st.customThreads.push(tid);
            st.threadId = tid;
            localStorage.setItem("octo_thread", tid);
            st.lastLogSig = "";
            render(deps.getData());
            inp.focus();
          } else if (t.dataset.threadId) {
            st.cardId = "";
            st.threadId = t.dataset.threadId;
            localStorage.setItem("octo_thread", st.threadId);
            st.lastLogSig = "";
            render(deps.getData());
          } else if (t.id === "btn-chat-clear-card") {
            st.cardId = "";
            st.lastLogSig = "";
            render(deps.getData());
          } else if (t.dataset.rmAtt !== undefined) {
            st.attachments.splice(Number(t.dataset.rmAtt), 1);
            renderAttachments();
          } else if (t.dataset.copyBlock) {
            const code = t.closest(".chat-code-wrap")?.querySelector("code")?.textContent || "";
            navigator.clipboard?.writeText(code).then(() => {
              t.textContent = "Kopiert ✓";
              setTimeout(() => { t.textContent = "Kopieren"; }, 1200);
            }).catch(() => {});
          } else if (t.dataset.cancelChat) {
            t.disabled = true;
            try {
              await deps.api(`/api/chat/${encodeURIComponent(t.dataset.cancelChat)}/cancel`, { method: "POST", body: "{}" });
            } catch (err) {
              if (!String(err.message || "").startsWith("chat_not_active")) throw err;
            }
            await deps.poll(true);
          }
        } catch (err) {
          alert(`Fehler: ${err.message}`);
          await deps.poll(true);
        }
      });
    }

    bindEvents();
    return { render, openCardChat, openConnectChat, openOffboardChat, openDiscussError, openPrompt };
  }

  root.OctoChat = { createChatController, renderMarkdown, extractMcpActions };
})(window);
