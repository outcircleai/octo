/* Octo Board — Live Chat, Parallel Threads, Markdown, Delegation, STT & Boot */
let activeChatCtx = null;
function selectChatCtx(id, thema, details, el, focusChat){
  activeChatCtx = {card_id: id, card_thema: thema, card_details: details || ""};
  document.querySelectorAll(".ctx-selected").forEach(n => n.classList.remove("ctx-selected"));
  if(el) el.classList.add("ctx-selected");
  const bar = $("#chat-ctx-bar");
  $("#chat-ctx-label").textContent = "📎 Thema: " + thema;
  bar.hidden = false;
  if(focusChat){
    if(window.innerWidth < 1024){
      const chatTabBtn = document.querySelector('nav.tabs button[data-tab="chat"]');
      if(chatTabBtn) chatTabBtn.click();
    }
    $("#chat-input").focus();
  }
}
function discussCard(id){
  const el = document.querySelector(`[data-ctx-id="${CSS.escape(id)}"]`);
  const titleEl = el ? el.querySelector("h2") : null;
  const thema = titleEl ? titleEl.textContent.trim() : id;
  const tid = "card_" + String(id).replace(/[^a-zA-Z0-9_-]/g, "").slice(0, 48);
  ensureThread(tid, "📌 " + thema.slice(0, 26), id);
  switchThread(tid);
  selectChatCtx(id, thema, "", el, true);
}
function openCtxAsThread(){
  if(!activeChatCtx) return;
  const tid = "card_" + String(activeChatCtx.card_id).replace(/[^a-zA-Z0-9_-]/g, "").slice(0, 48);
  ensureThread(tid, "📌 " + (activeChatCtx.card_thema || tid).slice(0, 26), activeChatCtx.card_id);
  switchThread(tid);
  $("#chat-input")?.focus();
}
function clearChatCtx(){
  activeChatCtx = null;
  document.querySelectorAll(".ctx-selected").forEach(n => n.classList.remove("ctx-selected"));
  $("#chat-ctx-bar").hidden = true;
}
document.addEventListener("click", (ev) => {
  const copyBtn = ev.target.closest("button.chat-copy-btn");
  if(copyBtn){
    const codeEl = copyBtn.closest(".chat-code-wrap")?.querySelector("pre code");
    const txt = codeEl ? codeEl.textContent : "";
    if(txt){
      const done = () => {
        const orig = copyBtn.textContent;
        copyBtn.textContent = curLang === "en" ? "✓ Copied" : "✓ Kopiert";
        setTimeout(() => { copyBtn.textContent = orig; }, 1600);
      };
      if(navigator.clipboard && navigator.clipboard.writeText){
        navigator.clipboard.writeText(txt).then(done).catch(() => {});
      } else {
        const ta = document.createElement("textarea");
        ta.value = txt; ta.style.position = "fixed"; ta.style.opacity = "0";
        document.body.appendChild(ta); ta.select();
        try { document.execCommand("copy"); done(); } catch(_) {}
        ta.remove();
      }
    }
    return;
  }
  const lb = ev.target.closest("img[data-lightbox],img[data-lightbox-src]");
  if(lb){ openLightbox(lb.getAttribute("data-lightbox") || lb.getAttribute("data-lightbox-src")); return; }
});
let activeThreadId = localStorage.getItem("octo_thread_id") || ("t-" + Date.now());
localStorage.setItem("octo_thread_id", activeThreadId);
let chatThreads = (() => {
  try {
    const arr = JSON.parse(localStorage.getItem("octo_chat_threads") || "[]");
    if(Array.isArray(arr) && arr.length) return arr;
  } catch(e){}
  return [{id: activeThreadId, title: "Hauptchat", autoTitle: false}];
})();
if(!chatThreads.some(t => t.id === activeThreadId)){
  chatThreads.unshift({id: activeThreadId, title: "Hauptchat", autoTitle: false});
}
function saveChatThreads(){
  try { localStorage.setItem("octo_chat_threads", JSON.stringify(chatThreads.slice(0, 80))); } catch(e){}
}
saveChatThreads();
let pendingAttachments = [];
const inFlightByThread = {};
const unreadThreads = new Set();
const threadMsgsCache = {};
const serverRunningThreads = new Set();

function ensureThread(id, title, cardId){
  let t = chatThreads.find(x => x.id === id);
  if(!t){
    t = {id, title: title || "Aufgabe", cardId: cardId || "", autoTitle: !title, localDraft: true};
    chatThreads.unshift(t);
    saveChatThreads();
  } else if(title && t.autoTitle){
    t.title = title;
    t.autoTitle = false;
    saveChatThreads();
  }
  return t;
}
function getThreadTitle(id){
  const t = chatThreads.find(x => x.id === id);
  return t ? t.title : "Hauptchat";
}
function syncThreadsFromServer(serverThreads){
  if(!Array.isArray(serverThreads)) return;
  serverRunningThreads.clear();
  const serverIds = new Set();
  const next = [];
  serverThreads.forEach(st => {
    serverIds.add(st.id);
    if(st.running) serverRunningThreads.add(st.id);
    next.push({
      id: st.id,
      title: st.title || (st.id === "default" ? "Hauptchat" : st.id.slice(0, 14)),
      cardId: st.cardId || "",
      count: st.count || 0,
      autoTitle: false
    });
  });
  // Keep any locally opened draft/new tabs that have not sent a message yet (or are in-flight)
  chatThreads.forEach(lt => {
    if(!serverIds.has(lt.id) && (lt.localDraft || inFlightByThread[lt.id])){
      next.unshift(lt);
    }
  });
  if(!next.length){
    next.push({id: activeThreadId || ("t-" + Date.now()), title: "Hauptchat", autoTitle: false, localDraft: true});
  }
  chatThreads = next;
  if(!chatThreads.some(t => t.id === activeThreadId)){
    activeThreadId = chatThreads[0].id;
    localStorage.setItem("octo_thread_id", activeThreadId);
    loadThreadMsgs(activeThreadId);
  }
  saveChatThreads();
}
function isThreadRunning(tid){
  if(inFlightByThread[tid]) return true;
  if(serverRunningThreads.has(tid)) return true;
  const msgs = threadMsgsCache[tid] || [];
  return msgs.some(m => !m.archived && (m.status === "offen" || m.status === "streaming"));
}
async function loadThreadMsgs(tid){
  if(!tid) return;
  try {
    const res = await getJson("/api/chat/thread/" + encodeURIComponent(tid));
    if(res && Array.isArray(res.docs)){
      threadMsgsCache[tid] = res.docs;
      if(activeThreadId === tid){
        window.__lastChatMsgs = res.docs;
        renderChatLog(true);
      }
    }
  } catch(e){}
}
function renderThreadBar(){
  const bar = $("#chat-threads");
  if(!bar) return;
  const tabsHtml = chatThreads.map(t => {
    const active = t.id === activeThreadId;
    const running = isThreadRunning(t.id);
    const unread = !active && unreadThreads.has(t.id);
    const dot = running ? `<span class="th-dot run" title="Läuft gerade"></span>`
      : (unread ? `<span class="th-dot unread" title="Neue Antwort"></span>` : "");
    const closeBtn = chatThreads.length > 1
      ? `<button type="button" class="th-x" title="Tab schließen & archivieren" data-close-thread="${esc(t.id)}">×</button>`
      : "";
    return `<div class="th-tab${active?" active":""}" data-switch-thread="${esc(t.id)}" title="${esc(t.title)} (Doppelklick zum Umbenennen)">${dot}<span class="th-lbl">${esc(t.title)}</span>${closeBtn}</div>`;
  }).join("");
  bar.innerHTML = tabsHtml + `<button type="button" class="th-add" onclick="newTaskThread()" title="Neue parallele Aufgabe starten">+ Aufgabe</button>`;
  const inp = $("#chat-input");
  if(inp) inp.placeholder = `Nachricht in „${getThreadTitle(activeThreadId)}“… (Strg+V für Screenshot)`;
}
function switchThread(tid){
  if(!chatThreads.some(t => t.id === tid)) return;
  activeThreadId = tid;
  localStorage.setItem("octo_thread_id", activeThreadId);
  unreadThreads.delete(tid);
  window.__lastChatMsgs = threadMsgsCache[tid] || [];
  renderThreadBar();
  renderChatLog(true);
  loadThreadMsgs(tid);
}
function newTaskThread(){
  const tid = "task-" + Date.now().toString(36);
  const idx = chatThreads.length + 1;
  chatThreads.unshift({id: tid, title: "Aufgabe " + idx, autoTitle: true, localDraft: true});
  threadMsgsCache[tid] = [];
  saveChatThreads();
  clearChatCtx();
  switchThread(tid);
  $("#chat-input")?.focus();
}
async function renameTaskThread(tid){
  const t = chatThreads.find(x => x.id === tid);
  if(!t) return;
  const next = prompt("Name der Aufgabe:", t.title);
  if(next && next.trim()){
    t.title = next.trim().slice(0, 40);
    t.autoTitle = false;
    saveChatThreads();
    renderThreadBar();
    fetch(`/api/chat/thread/${encodeURIComponent(tid)}/rename`, {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({title: t.title})
    }).catch(()=>{});
  }
}
async function closeTaskThread(tid){
  await fetch(`/api/chat/thread/${encodeURIComponent(tid)}/archive`, {
    method: "POST", headers: {"Content-Type": "application/json"}, body: "{}"
  }).catch(()=>{});
  delete threadMsgsCache[tid];
  chatThreads = chatThreads.filter(t => t.id !== tid);
  if(!chatThreads.length){
    const fresh = "t-" + Date.now();
    chatThreads.push({id: fresh, title: "Hauptchat", autoTitle: false, localDraft: true});
  }
  saveChatThreads();
  if(activeThreadId === tid){
    activeThreadId = chatThreads[0].id;
    localStorage.setItem("octo_thread_id", activeThreadId);
  }
  unreadThreads.delete(tid);
  renderThreadBar();
  await loadAll();
}
function _parseIsoMs(iso){
  if(!iso) return 0;
  const t = Date.parse(iso);
  return Number.isFinite(t) ? t : 0;
}
function _fmtElapsed(sec){
  const s = Math.max(0, Math.floor(sec));
  const m = Math.floor(s / 60);
  const r = s % 60;
  return m > 0 ? `${String(m).padStart(2,"0")}:${String(r).padStart(2,"0")}` : `${s}s`;
}
function _fmtSignalAge(sec){
  const s = Math.max(0, Math.floor(sec));
  if(s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  const r = s % 60;
  return r > 0 ? `${m}m ${r}s` : `${m}m`;
}
function _liveAmpelInfo(startMs, actMs, nowMs){
  const elapsedS = Math.max(0, Math.floor((nowMs - startMs) / 1000));
  const idleS = Math.max(0, Math.floor((nowMs - actMs) / 1000));
  const el = _fmtElapsed(elapsedS);
  const ag = _fmtSignalAge(idleS);
  if(idleS < 30) return {stale:false, text:`🟢 Aktiv · ${el} · Signal vor ${ag}`, short:`🟢 aktiv vor ${ag}`};
  if(idleS < 180) return {stale:false, text:`🟡 Wartet auf Tool/Subagent · ${el} · Signal vor ${ag}`, short:`🟡 vor ${ag}`};
  return {stale:true, text:`🔴 Vermutlich fest · ${el} · seit ${ag} kein Signal`, short:`🔴 seit ${ag} kein Signal`};
}
function renderLiveBubble(m, opts){
  opts = opts || {};
  const nowMs = Date.now();
  const cid = opts.cid || m.id || "";
  const tidAttr = opts.threadId ? ` data-live-thread="${esc(opts.threadId)}"` : "";
  const stopBtn = cid ? `<button type="button" class="live-stop" data-cancel-chat="${esc(cid)}">⏹ Stop</button>` : "";
  if(m.status === "offen" && opts.aheadStreaming){
    const ah = opts.aheadStreaming;
    const ahQ = String(ah.frage || "").trim().replace(/\s+/g, " ");
    const ahShort = ahQ.length > 48 ? ahQ.slice(0, 48) + "…" : (ahQ || "laufende Aufgabe");
    const ahStart = _parseIsoMs(ah.started_at) || _parseIsoMs(ah.zeit) || nowMs;
    const ahAct = _parseIsoMs(ah.last_activity_at) || ahStart;
    const ahAmp = _liveAmpelInfo(ahStart, ahAct, nowMs);
    return `<div class="msg brain live" data-live-id="${esc(cid)}"${tidAttr} data-live-queued="1"><div class="live-head"><small>⏳ Warteschlange</small>${stopBtn}</div><div class="live-queue-banner">⏳ In Warteschlange hinter „${esc(ahShort)}“ (${esc(ahAmp.short)})</div></div>`;
  }
  const startMs = _parseIsoMs(m.started_at) || _parseIsoMs(m.zeit) || opts.fallbackStartMs || nowMs;
  const actMs = _parseIsoMs(m.last_activity_at) || startMs;
  const amp = _liveAmpelInfo(startMs, actMs, nowMs);
  const liveTrace = Array.isArray(m.stream_trace) && m.stream_trace.length
    ? m.stream_trace
    : [{k:"thinking", lbl: m.status === "offen" ? "Wartet auf Start…" : "Denkt…", st:"active", dur:0.5}];
  const elapsedS = Math.max(1, (nowMs - startMs) / 1000);
  const stHtml = renderTraceBar(liveTrace, null, true, elapsedS);
  const liveStatus = String(m.live_status || (Array.isArray(m.stream_steps) && m.stream_steps.length ? m.stream_steps[m.stream_steps.length - 1] : "") || "").trim();
  const statusLineHtml = liveStatus ? `<div class="live-status-line" title="${esc(liveStatus)}">${esc(liveStatus)}</div>` : "";
  const bodyHtml = m.stream_text ? `<div class="chat-md">${renderChatMd(m.stream_text)}</div>` : "";
  const cls = amp.stale ? "msg brain live stale" : "msg brain live";
  return `<div class="${cls}" data-live-id="${esc(cid)}"${tidAttr} data-live-start="${startMs}" data-live-act="${actMs}"><div class="live-head"><small class="live-ampel">${esc(amp.text)}</small>${stopBtn}</div>${statusLineHtml}${stHtml}${bodyHtml}</div>`;
}
if(!window.__octoLiveTicker){
  window.__octoLiveTicker = setInterval(() => {
    const els = document.querySelectorAll(".msg.brain.live[data-live-start]");
    if(!els.length) return;
    const nowMs = Date.now();
    els.forEach(el => {
      const startMs = Number(el.getAttribute("data-live-start") || 0);
      const actMs = Number(el.getAttribute("data-live-act") || startMs);
      if(!startMs) return;
      const amp = _liveAmpelInfo(startMs, actMs, nowMs);
      const sm = el.querySelector(".live-ampel");
      if(sm && sm.textContent !== amp.text) sm.textContent = amp.text;
      el.classList.toggle("stale", amp.stale);
    });
  }, 1000);
}
function renderChatLog(forceScroll){
  const chatLogEl = $("#chat-log");
  if(!chatLogEl) return;
  const msgs = window.__lastChatMsgs || [];
  const activeBubbles = [];
  window.__activeChatIds = [];
  window.__chatSuggestions = {};
  window.__chatCardSugs = {};
  const primaryId = chatThreads[0]?.id;
  const flight = inFlightByThread[activeThreadId];
  let sawFlightInMsgs = false;
  let activeStreamingInThread = null;
  msgs.forEach(m => {
    if(m.archived) return;
    const mTid = m.thread_id || "default";
    const belongs = (mTid === activeThreadId) || (mTid === "default" && activeThreadId === primaryId && !chatThreads.some(t => t.id === "default"));
    if(!belongs) return;
    if(m.frage && !m.antwort && m.status === "streaming" && !activeStreamingInThread){
      activeStreamingInThread = m;
    }
  });
  msgs.forEach(m => {
    if(m.archived) return;
    const mTid = m.thread_id || "default";
    const belongs = (mTid === activeThreadId) || (mTid === "default" && activeThreadId === primaryId && !chatThreads.some(t => t.id === "default"));
    if(!belongs) return;
    if(m.id) window.__activeChatIds.push(m.id);
    if(flight && m.id === flight.cid) sawFlightInMsgs = true;
    const ts = (m.zeit || m.antwort_zeit || "").slice(5, 16).replace("T", " ");
    const ctxTag = m.card_thema ? `<div style="font-family:var(--mono);font-size:10.5px;opacity:.75;margin-bottom:4px">📎 ${esc(m.card_thema)}</div>` : "";
    if(m.frage){
      const attHtml = Array.isArray(m.attachments) && m.attachments.length
        ? m.attachments.map(a => `<img class="chat-img" src="${esc(a.url)}" data-lightbox-src="${esc(a.url)}" alt="${esc(a.name||'Bild')}">`).join("")
        : "";
      activeBubbles.push(`<div class="msg owner"><small>${curLang==="en"?"You":"Du"}${ts?` · ${esc(ts)}`:""}</small>${ctxTag}${esc(m.frage)}${attHtml}</div>`);
    }
    if(m.antwort){
      const who = m.arm || m.von || "Brain";
      const imgHtml = m.bild_url ? `<img class="chat-img" src="${esc(m.bild_url)}" data-lightbox-src="${esc(m.bild_url)}" alt="Visual">` : "";
      let sugHtml = "";
      if(m.draft_suggestion && m.card_id){
        const sid = m.id || ("s-" + Math.random().toString(36).slice(2));
        window.__chatSuggestions[sid] = {cardId: m.card_id, text: m.draft_suggestion};
        sugHtml += `<div style="margin-top:8px;padding:8px;background:var(--bg);border:1px dashed var(--ink);font-size:12.5px;white-space:pre-wrap">${esc(m.draft_suggestion)}<div style="margin-top:6px"><button type="button" class="btn small primary" data-apply-sug="${esc(sid)}">↙️ In Entwurf links übernehmen</button></div></div>`;
      }
      if(m.card_suggestion && m.card_suggestion.thema){
        const csid = m.id || ("cs-" + Math.random().toString(36).slice(2));
        window.__chatCardSugs[csid] = m.card_suggestion;
        sugHtml += `<div style="margin-top:8px;padding:8px;background:var(--surface);border:1.5px solid var(--ink);font-size:12.5px"><b>📌 Karten-Vorschlag: ${esc(m.card_suggestion.thema)}</b><div class="chat-md card-md-muted" style="margin-top:4px">${renderChatMd((m.card_suggestion.text||"").slice(0,320))}</div><div style="margin-top:6px"><button type="button" class="btn small primary" data-create-card="${esc(csid)}">📌 Auf AKTIONEN legen</button></div></div>`;
      }
      const traceHtml = renderTraceBar(m.trace, m.checks, false);
      const footHtml = renderMsgFooter(m, false);
      activeBubbles.push(`<div class="msg brain" data-chat-id="${esc(m.id||'')}"><small>${esc(who)}${ts?` · ${esc(ts)}`:""}</small>${traceHtml}<div class="chat-md">${renderChatMd(m.antwort)}</div>${imgHtml}${sugHtml}${footHtml}</div>`);
    } else if(m.frage && (m.status === "offen" || m.status === "streaming")){
      const ahead = (m.status === "offen" && activeStreamingInThread && activeStreamingInThread.id !== m.id) ? activeStreamingInThread : null;
      activeBubbles.push(renderLiveBubble(m, {cid: m.id || "", aheadStreaming: ahead}));
    } else if(!m.frage && (m.text || m.inhalt)){
      const senderLow = (m.von || m.sender || "").toLowerCase();
      const isOwner = m.role === "owner" || ["owner", "user", "ich"].includes(senderLow);
      activeBubbles.push(`<div class="msg ${isOwner?'owner':'brain'}">${!isOwner?`<small>${esc(m.arm || m.von || "Brain")}</small>`:""}${esc(m.text || m.inhalt)}</div>`);
    }
  });
  if(flight && !sawFlightInMsgs){
    activeBubbles.push(flight.ownerHtml || "");
    activeBubbles.push(flight.liveHtml || "");
  }
  if(!activeBubbles.length){
    activeBubbles.push(`<div style="padding:18px 10px;text-align:center;font-family:var(--mono);font-size:11.5px;color:var(--muted)">Neue parallele Aufgabe: <b>${esc(getThreadTitle(activeThreadId))}</b><br>Schreib einfach los — andere Tabs laufen unabhängig weiter.</div>`);
  }
  const prevTop = chatLogEl.scrollTop;
  const wasAtBottom = forceScroll || isNearBottom(chatLogEl);
  const prevLen = chatLogEl.innerHTML.length;
  chatLogEl.innerHTML = activeBubbles.join("");
  if(prevLen === 0 || wasAtBottom) chatLogEl.scrollTop = chatLogEl.scrollHeight;
  else chatLogEl.scrollTop = prevTop;
  updateChatJumpBtn();
}
renderThreadBar();

function openLightbox(url){
  const lb = document.getElementById("img-lightbox");
  const img = document.getElementById("img-lightbox-src");
  if(lb && img){ img.src = url; lb.hidden = false; }
}
function toggleWideChat(){
  const m = document.querySelector("main");
  if(!m) return;
  const wide = m.classList.toggle("chat-wide");
  document.body.classList.toggle("chat-focus", wide);
  localStorage.setItem("octo_chat_wide", wide ? "1" : "0");
}
if(localStorage.getItem("octo_chat_wide") === "1"){
  document.querySelector("main")?.classList.add("chat-wide");
  document.body.classList.add("chat-focus");
}
function syncChatConfig(cfg){
  const mSel = document.getElementById("chat-model");
  const eSel = document.getElementById("chat-effort");
  const badge = document.getElementById("chat-runner-badge");
  if(!mSel || !eSel) return;
  if(cfg && Array.isArray(cfg.models) && cfg.models.length){
    const savedM = localStorage.getItem("octo_chat_model") || cfg.default_model || cfg.models[0].id;
    mSel.innerHTML = cfg.models.map(m => `<option value="${esc(m.id)}">${esc(m.label || m.id)}</option>`).join("");
    if(cfg.models.some(m => m.id === savedM)) mSel.value = savedM;
    if(badge && cfg.runner) badge.textContent = "Runner: " + cfg.runner;
  }
  if(!localStorage.getItem("octo_chat_effort_v2")){
    if(localStorage.getItem("octo_chat_effort") === "high") localStorage.removeItem("octo_chat_effort");
    localStorage.setItem("octo_chat_effort_v2", "1");
  }
  const savedE = localStorage.getItem("octo_chat_effort") || (cfg && cfg.default_effort) || "medium";
  if(Array.from(eSel.options).some(o => o.value === savedE)) eSel.value = savedE;
}
document.getElementById("chat-model")?.addEventListener("change", e => {
  localStorage.setItem("octo_chat_model", e.target.value);
  const eSel = document.getElementById("chat-effort");
  if(eSel && e.target.value.includes("neon-low")){ eSel.value = "low"; localStorage.setItem("octo_chat_effort", "low"); }
});
document.getElementById("chat-effort")?.addEventListener("change", e => localStorage.setItem("octo_chat_effort", e.target.value));

function formatUsageBadge(u){
  if(!u || typeof u !== "object" || (!u.duration_s && !u.total_tokens)) return "";
  const parts = [];
  if(u.model) parts.push(u.model);
  if(u.effort) parts.push(u.effort);
  if(u.total_tokens) parts.push((u.total_tokens >= 1000 ? (u.total_tokens/1000).toFixed(1) + "k" : u.total_tokens) + " tok");
  if(u.duration_s) parts.push(u.duration_s + "s");
  return `<div class="usage-pill">🧠 ${esc(parts.join(" · "))}</div>`;
}

function isNearBottom(el){
  return !el || (el.scrollHeight - el.scrollTop - el.clientHeight) < 80;
}

function renderTraceBar(trace, checks, isLive, elapsedS){
  const items = Array.isArray(trace) ? trace : [];
  const hasChecks = checks && typeof checks === "object";
  if(!items.length && !hasChecks) return "";
  const totalDur = items.reduce((a, it) => a + Math.max(0.25, Number(it.dur) || 0.25), 0);
  const liveScale = isLive ? Math.max(12, totalDur * 1.35, Number(elapsedS) || 0) : totalDur;
  const segs = items.map((it, i) => {
    const k = ["thinking","looking","code","answer"].includes(it.k) ? it.k : "code";
    const isActive = isLive && (it.st === "active" || i === items.length - 1);
    const baseW = Math.max(0.35, Number(it.dur) || 0.35);
    const w = (isActive && elapsedS) ? Math.max(baseW, Math.max(0.5, Number(elapsedS) - (totalDur - baseW))) : baseW;
    const pct = liveScale > 0 ? Math.min(100, (w / liveScale) * 100) : 0;
    const styleStr = isLive ? `width:${pct.toFixed(1)}%;flex:none` : `flex:${baseW.toFixed(2)} 1 0%`;
    const activeCls = isActive ? " active" : "";
    const errCls = it.st === "error" ? " error" : "";
    const tip = `${it.lbl || k}${it.dur ? ` (${it.dur}s)` : ""}`;
    return `<div class="oc-seg ${k}${activeCls}${errCls}" style="${styleStr}" title="${esc(tip)}"></div>`;
  }).join("");
  const cThink = items.filter(x => x.k === "thinking").length;
  const cLook = items.filter(x => x.k === "looking").length;
  const cCode = items.filter(x => x.k === "code").length;
  const cAns = items.filter(x => x.k === "answer").length;
  const last = items[items.length - 1];
  const legendParts = [];
  if(cThink) legendParts.push(`<span><i class="oc-dot thinking"></i>thinking (${cThink})</span>`);
  if(cLook) legendParts.push(`<span><i class="oc-dot looking"></i>looking (${cLook})</span>`);
  if(cCode) legendParts.push(`<span><i class="oc-dot code"></i>code (${cCode})</span>`);
  if(cAns) legendParts.push(`<span><i class="oc-dot answer"></i>answer</span>`);
  if(isLive && last) legendParts.push(`<span>→ ${esc(last.lbl || last.k)}</span>`);
  const badges = [];
  if(hasChecks && Array.isArray(checks.missing_paths) && checks.missing_paths.length){
    badges.push(`<span class="oc-badge-warn" title="${esc(checks.missing_paths.join(', '))}">🚩 Pfad fehlt (${checks.missing_paths.length})</span>`);
  }
  if(hasChecks && checks.no_tool_check){
    badges.push(`<span class="oc-badge-note">ohne Datei-/System-Check</span>`);
  }
  const barHtml = segs ? `<div class="oc-bar">${segs}</div>` : "";
  if(isLive){
    return `<div class="oc-trace">${barHtml}<div class="oc-meta">${legendParts.join("")}</div></div>`;
  }
  const chips = items.map(it => {
    const k = ["thinking","looking","code","answer"].includes(it.k) ? it.k : "code";
    return `<span class="oc-step-chip ${k}">${esc(it.lbl || k)}${it.dur ? ` · ${it.dur}s` : ""}</span>`;
  }).join("");
  const detailHtml = items.length
    ? `<details class="oc-details"><summary>▸ ${items.length} Schritte anzeigen</summary><div class="oc-step-list">${chips}</div></details>`
    : "";
  return `<div class="oc-trace">${barHtml}<div class="oc-meta">${legendParts.join("")}${badges.join("")}</div>${detailHtml}</div>`;
}

function renderMsgFooter(m, isArchived){
  const usageHtml = formatUsageBadge(m.usage);
  const cid = m.id || "";
  let flagHtml = "";
  if(cid && !isArchived){
    if(m.silent_error_flagged && m.silent_error && m.silent_error.note){
      flagHtml = `<span class="flag-pill" title="${esc(m.silent_error.note)}">🚩 Stiller Fehler: ${esc(m.silent_error.note.slice(0, 60))}<button type="button" title="Flag entfernen" data-clear-flag="${esc(cid)}">×</button></span>`;
    } else {
      flagHtml = `<button type="button" class="flag-btn" data-flag-chat="${esc(cid)}">🚩 Stiller Fehler</button>`;
    }
  }
  if(!usageHtml && !flagHtml) return "";
  return `<div class="msg-foot">${usageHtml || "<span></span>"}${flagHtml}</div>`;
}

async function flagChatError(cid, btn){
  const note = window.prompt("Was war still falsch oder geraten? (1 kurzer Satz — landet im Anti-Fehler-Log)");
  if(!note || !note.trim()) return;
  if(btn){ btn.disabled = true; btn.textContent = "Speichert…"; }
  try {
    const r = await fetch("/api/chat/flag", {
      method: "POST", headers: {"Content-Type":"application/json"},
      body: JSON.stringify({id: cid, note: note.trim()})
    });
    if(r.ok){
      showInstantToast("🚩 Gespeichert", "Stiller Fehler geloggt — Brain lernt daraus.", "ok");
      await loadAll();
    } else {
      if(btn){ btn.disabled = false; btn.textContent = "🚩 Stiller Fehler"; }
    }
  } catch(e){
    if(btn){ btn.disabled = false; btn.textContent = "🚩 Stiller Fehler"; }
  }
}

async function clearChatFlag(cid){
  try {
    await fetch("/api/chat/flag", {
      method: "POST", headers: {"Content-Type":"application/json"},
      body: JSON.stringify({id: cid, clear: true})
    });
    await loadAll();
  } catch(e){}
}

function renderChatMd(raw){
  if(!raw) return "";
  const blocks = [];
  const blockLevel = new Set();
  const pushBlock = (html, isBlock = false) => {
    const idx = blocks.length;
    blocks.push(html);
    if(isBlock) blockLevel.add(idx);
    return `\u0000BLOCK${idx}\u0000`;
  };
  const copyLbl = (typeof curLang !== "undefined" && curLang === "en") ? "📋 Copy" : "📋 Kopieren";
  let s = String(raw).replace(/\u0000/g, "").replace(/\r\n?/g, "\n").replace(/```([a-zA-Z0-9_-]*)[ \t]*\n([\s\S]*?)```/g, (_, lang, code) => {
    const cleanLang = (lang || "").trim().toLowerCase();
    const isText = !cleanLang || ["text", "txt", "copy", "plain", "md", "markdown"].includes(cleanLang);
    const barLbl = cleanLang && !["text", "txt", "copy", "plain"].includes(cleanLang) ? esc(cleanLang) : ((typeof curLang !== "undefined" && curLang === "en") ? "Copy & paste" : "Zum Kopieren");
    return `\n\n${pushBlock(
      `<div class="chat-code-wrap${isText ? " is-text" : ""}">` +
      `<div class="chat-code-bar"><span>${barLbl}</span><button type="button" class="chat-copy-btn">${copyLbl}</button></div>` +
      `<pre><code>${esc(code.trimEnd())}</code></pre></div>`,
      true
    )}\n\n`;
  });
  s = esc(s);
  // Inline code -> placeholder first so URLs, pipes, and asterisks inside `...` are never corrupted
  s = s.replace(/`([^`\n]+)`/g, (_, code) => pushBlock(`<code>${code}</code>`));
  // Inline Markdown images ![alt](url) -> keep &amp; escaped, disallow SVG data URIs & placeholder tokens in URL
  s = s.replace(/!\[([^\]]*)\]\(([^)\s\u0000]+)\)/g, (_, alt, url) => {
    if(!/^(https?:\/\/|\/api\/blob\/|data:image\/(?:png|jpe?g|gif|webp|bmp|ico);)/i.test(url)) return alt;
    return pushBlock(`<img class="chat-img" src="${url}" alt="${alt||'Visual'}" data-lightbox="${url}">`);
  });
  // Local file:// Markdown links [label](file:///path) -> clean file chip instead of raw Markdown
  s = s.replace(/\[([^\]]+)\]\(file:\/\/\/([^)\s\u0000]+)\)/g, (_, lbl, fpath) =>
    pushBlock(`<code class="chat-file-ref" title="/${fpath}">📄 ${lbl}</code>`)
  );
  // Markdown links [label](url) -> placeholder so bare-URL pass never corrupts href/label
  s = s.replace(/\[([^\]]+)\]\((https?:\/\/[^)\s\u0000]+)\)/g, (_, lbl, url) =>
    pushBlock(`<a href="${url}" target="_blank" rel="noopener noreferrer">${lbl}</a>`)
  );
  // Bold & italic
  s = s.replace(/\*\*([^*\n]+)\*\*/g, "<b>$1</b>");
  s = s.replace(/(^|[\s(])\*([^*\n]+)\*(?=[\s).,!?:;]|$)/g, "$1<em>$2</em>");
  // Markdown tables (supports alignment, escaped pipes \| and <br> inside cells)
  s = s.replace(/(?:^|\n)(\|[^\n]+\|\n\|[\s:|-]+\|\n(?:\|[^\n]+\|(?:\n|$))+)/g, (_, tbl) => {
    const splitRow = (line) => line.replace(/^\||\|$/g, "").replace(/\\\|/g, "\u0000PIPE\u0000").split("|").map(c =>
      c.trim().replace(/\u0000PIPE\u0000/g, "|").replace(/&lt;br\s*\/?&gt;/gi, "<br>")
    );
    const lines = tbl.trim().split("\n");
    if(lines.length < 3) return tbl;
    const aligns = splitRow(lines[1]).map(c => (c.startsWith(":") && c.endsWith(":")) ? "center" : (c.endsWith(":") ? "right" : "left"));
    const head = "<tr>" + splitRow(lines[0]).map((c, i) => `<th style="text-align:${aligns[i]||'left'}">${c}</th>`).join("") + "</tr>";
    const body = lines.slice(2).map(r => "<tr>" + splitRow(r).map((c, i) => `<td style="text-align:${aligns[i]||'left'}">${c}</td>`).join("") + "</tr>").join("");
    return `\n\n${pushBlock(`<div class="chat-tbl-wrap"><table><thead>${head}</thead><tbody>${body}</tbody></table></div>`, true)}\n\n`;
  });
  // Horizontal rules
  s = s.replace(/^\s*---+\s*$/gm, "\n\n<hr>\n\n");
  // Headings
  s = s.replace(/^###\s+(.+)$/gm, "\n\n<h4>$1</h4>\n\n").replace(/^##\s+(.+)$/gm, "\n\n<h3>$1</h3>\n\n").replace(/^#\s+(.+)$/gm, "\n\n<h3>$1</h3>\n\n");
  // Blockquotes (escaped &gt;)
  s = s.replace(/(?:^|\n)((?:&gt;\s?.*(?:\n|$))+)/g, (_, q) => {
    const inner = q.trim().split("\n").map(l => l.replace(/^&gt;\s?/, "")).join("<br>");
    return `\n\n<blockquote>${inner}</blockquote>\n\n`;
  });
  // Bullet lists (supports -, *, • with optional leading spaces)
  s = s.replace(/(?:^|\n)((?:[ \t]*[-*•]\s+.+(?:\n|$))+)/g, (_, list) => {
    const items = list.trim().split("\n").map(l => `<li>${l.replace(/^[ \t]*[-*•]\s+/, "")}</li>`).join("");
    return `\n\n<ul>${items}</ul>\n\n`;
  });
  // Numbered lists
  s = s.replace(/(?:^|\n)((?:[ \t]*\d+\.\s+.+(?:\n|$))+)/g, (_, list) => {
    const items = list.trim().split("\n").map(l => `<li>${l.replace(/^[ \t]*\d+\.\s+/, "")}</li>`).join("");
    return `\n\n<ol>${items}</ol>\n\n`;
  });
  // Bare URLs (not already inside href/src; trim trailing punctuation without breaking HTML entities)
  s = s.replace(/(^|[\s(])(https?:\/\/[^\s<)\u0000]+)/g, (_, pre, rawUrl) => {
    let url = rawUrl, tail = "";
    while(/[.,;:!?]$/.test(url)){
      if(url.endsWith(";") && /&(amp|lt|gt|quot|#39);$/.test(url)) break;
      tail = url.slice(-1) + tail;
      url = url.slice(0, -1);
    }
    return `${pre}<a href="${url}" target="_blank" rel="noopener noreferrer">${url}</a>${tail}`;
  });
  s = s.trim().replace(/\n{2,}/g, "</p><p>").replace(/\n/g, "<br>");
  s = `<p>${s}</p>`
    .replace(/<p>(?:\s|<br>)*(<(?:ul|ol|h3|h4|pre|blockquote|div)\b[^>]*>[\s\S]*?<\/(?:ul|ol|h3|h4|pre|blockquote|div)>)(?:\s|<br>)*<\/p>/g, "$1")
    .replace(/<p>(?:\s|<br>)*<hr>(?:\s|<br>)*<\/p>/g, "<hr>")
    .replace(/<p>(?:\s|<br>)*\u0000BLOCK(\d+)\u0000(?:\s|<br>)*<\/p>/g, (m, n) => blockLevel.has(Number(n)) ? `\u0000BLOCK${n}\u0000` : m)
    .replace(/<p>(?:\s|<br>)*<\/p>/g, "");
  for(let guard = 0; guard < 16 && /\u0000BLOCK\d+\u0000/.test(s); guard++){
    s = s.replace(/\u0000BLOCK(\d+)\u0000/g, (_, i) => blocks[Number(i)] ?? "");
  }
  return s;
}

function renderAttBar(){
  const bar = document.getElementById("chat-att-bar");
  if(!bar) return;
  if(!pendingAttachments.length){ bar.hidden = true; bar.innerHTML = ""; return; }
  bar.hidden = false;
  bar.innerHTML = pendingAttachments.map((a, i) => `<span class="chat-att-chip"><img src="${esc(a.url)}" alt=""><span>${esc(a.name)}</span><button type="button" onclick="removeAtt(${i})" style="border:0;background:none;color:var(--red);font-weight:800;cursor:pointer">✕</button></span>`).join("");
}
function removeAtt(idx){ pendingAttachments.splice(idx, 1); renderAttBar(); }
async function uploadChatFile(file){
  if(!file) return;
  const fd = new FormData();
  fd.append("file", file, file.name || ("screenshot-" + Date.now() + ".png"));
  showInstantToast("📎 Lädt Bild hoch…", file.name || "Screenshot", "running");
  try {
    const r = await fetch("/api/upload", {method: "POST", body: fd});
    if(!r.ok) throw new Error("HTTP " + r.status);
    const j = await r.json();
    pendingAttachments.push({url: j.url, blob: j.id, name: file.name || "Screenshot", contentType: j.contentType || file.type || "image/png"});
    renderAttBar();
    showInstantToast("✓ Bild angehängt", "Wird mit deiner nächsten Nachricht gesendet", "ok");
  } catch(e){
    showInstantToast("⚠️ Upload fehlgeschlagen", String(e && e.message || e), "error");
  }
}
document.getElementById("chat-att-btn")?.addEventListener("click", () => document.getElementById("chat-file")?.click());
document.getElementById("chat-file")?.addEventListener("change", e => {
  const f = e.target.files && e.target.files[0];
  e.target.value = "";
  if(f) uploadChatFile(f);
});
document.getElementById("chat-input")?.addEventListener("paste", e => {
  const items = e.clipboardData && e.clipboardData.items;
  if(!items) return;
  for(const it of items){
    if(it.type && it.type.startsWith("image/")){
      e.preventDefault();
      uploadChatFile(it.getAsFile());
      return;
    }
  }
});

async function cancelChat(cid){
  try {
    await fetch(`/api/d/chat/${encodeURIComponent(cid)}`, {
      method: "PATCH", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({cancel_requested: true})
    });
    showInstantToast("⏹ Stop gesendet", "Laufender Agent-Schritt wird abgebrochen…", "running");
  } catch(e){}
}

async function createSuggestedCard(csid, btn){
  const c = (window.__chatCardSugs || {})[csid];
  if(!c || !c.thema) return;
  const kid = "chat-card-" + Date.now();
  const armLow = String(c.arm || "").toLowerCase();
  const isMkt = armLow === "marketing" || armLow === "content" || /linkedin|post|artikel/i.test(c.thema || "");
  const payload = {
    thema: c.thema,
    arm: c.arm || "Brain",
    status: "offen",
    braucht: "klick",
    quelle: isMkt ? "marketing-draft" : "chat-task-proposal",
    erstellt: new Date().toISOString(),
    karte: {
      typ: "text",
      text: isMkt ? "LinkedIn-Entwurf aus dem Brain-Chat — bei Freigabe wird er direkt in 'Geplante Beiträge' eingetragen." : (c.text || ""),
      ...(isMkt ? {draft: c.text || ""} : {}),
      knoepfe: c.aktion || ["ja", "nein"],
      warum: c.details || "Vorschlag aus Brain-Chat",
    },
  };
  try {
    const r = await fetch(`/api/d/meldungen/${encodeURIComponent(kid)}`, {
      method: "PUT", headers: {"Content-Type": "application/json"},
      body: JSON.stringify(payload)
    });
    if(!r.ok) throw new Error("HTTP " + r.status);
    if(btn){ btn.textContent = "✓ Auf 1. AKTIONEN angelegt"; btn.disabled = true; }
    showInstantToast("📌 Karte angelegt", c.thema, "ok");
    setTimeout(() => loadAll().catch(()=>{}), 400);
  } catch(e){
    showInstantToast("⚠️ Fehler beim Anlegen", String(e && e.message || e), "error");
  }
}

async function archiveActiveChat(){
  await closeTaskThread(activeThreadId);
  showInstantToast("🗂️ Tab archiviert", "Frische Agent-Session bereit", "ok");
}
function applySuggestion(sid){
  const s = (window.__chatSuggestions || {})[sid];
  if(!s) return;
  const el = document.getElementById("draft-" + s.cardId);
  if(el){
    el.value = s.text;
    el.dataset.dirty = "1";
    el.scrollIntoView({behavior:"smooth", block:"center"});
  }
}
async function sendChat(text){
  const targetThreadId = activeThreadId;
  if(inFlightByThread[targetThreadId]){
    showInstantToast("⏳ Dieser Tab läuft noch", "Wechsle auf einen anderen Tab oder klicke „+ Aufgabe“ für parallel.", "running");
    return;
  }
  const tObj = chatThreads.find(t => t.id === targetThreadId);
  if(tObj){
    tObj.localDraft = false;
    if(tObj.autoTitle){
      const raw = text.replace(/\s+/g, " ").trim();
      const norm = raw.replace(/[^a-zA-Z0-9äöüÄÖÜß ]+/g, "").trim().toLowerCase();
      if(norm.length > 5 && !["ja","jo","ok","okay","go","nein","danke"].includes(norm)){
        const clean = raw.length <= 32 ? raw : (raw.slice(0, 32).replace(/\s+\S*$/, "") || raw.slice(0, 32)) + "…";
        if(clean){ tObj.title = clean; tObj.autoTitle = false; }
      }
    }
    saveChatThreads();
  }
  const model = document.getElementById("chat-model")?.value || "gemini-4-neon";
  const effort = document.getElementById("chat-effort")?.value || "medium";
  const body = {frage:text, thread_id:targetThreadId, model, effort};
  if(pendingAttachments.length){
    body.attachments = pendingAttachments.slice();
    pendingAttachments = [];
    renderAttBar();
  }
  if(activeChatCtx){
    body.card_id = activeChatCtx.card_id;
    body.card_thema = activeChatCtx.card_thema;
    const draftEl = document.getElementById("draft-" + activeChatCtx.card_id);
    if(draftEl) body.card_draft = draftEl.value;
    else if(activeChatCtx.card_details) body.card_draft = activeChatCtx.card_details;
  }
  const ctxTag = body.card_thema ? `<div style="font-family:var(--mono);font-size:10.5px;opacity:.75;margin-bottom:4px">📎 ${esc(body.card_thema)}</div>` : "";
  const attHtml = (body.attachments || []).map(a => `<img class="chat-img" src="${esc(a.url)}" data-lightbox="${esc(a.url)}" alt="${esc(a.name||'Bild')}">`).join("");
  const ownerHtml = `<div class="msg owner"><small>${curLang==="en"?"You":"Du"} · jetzt</small>${ctxTag}${esc(text)}${attHtml}</div>`;
  const liveInitHtml = `<div class="msg brain live" data-live-thread="${esc(targetThreadId)}"><div class="live-head"><small>Brain · live (${esc(model)})</small></div>${renderTraceBar([{k:"thinking",lbl:"Denkt…",st:"active",dur:0.5}], null, true, 1)}</div>`;
  const sendT0 = Date.now();
  inFlightByThread[targetThreadId] = {cid: "", model, sendT0, ownerHtml, liveHtml: liveInitHtml};
  renderThreadBar();
  if(activeThreadId === targetThreadId) renderChatLog(true);

  try {
    const res = await fetch("/api/chat/ask", {
      method:"POST", headers:{"Content-Type":"application/json"},
      body: JSON.stringify(body)
    });
    if(!res.ok){
      const inpEl = $("#chat-input");
      if(inpEl && !inpEl.value.trim()){ inpEl.value = text; autoGrowChatInput(); }
      showInstantToast("⚠️ Senden fehlgeschlagen", `HTTP ${res.status} — Text wiederhergestellt`, "error");
      return;
    }
    const j = await res.json().catch(()=>null);
    const cid = j && j.id;
    if(!cid){
      showInstantToast("⚠️ Senden fehlgeschlagen", "Keine Antwort-ID vom Server erhalten", "error");
      return;
    }
    if(inFlightByThread[targetThreadId]) inFlightByThread[targetThreadId].cid = cid;
    // Live 1.2s streaming poll up to 2h (7200s) — isolated per thread, resilient to transient network blips!
    let pollErrs = 0;
    for(let i = 0; i < 6000; i++){
      await new Promise(r => setTimeout(r, 1200));
      if(!inFlightByThread[targetThreadId]) return;
      let pr, pj;
      try {
        pr = await fetch(`/api/d/chat/${encodeURIComponent(cid)}`, {cache:"no-store"});
        if(!pr.ok){ pollErrs++; if(pollErrs >= 5){ showInstantToast("⚠️ Verbindung unterbrochen", `Chat-Poll HTTP ${pr.status}`, "error"); break; } continue; }
        pj = await pr.json().catch(()=>null);
        pollErrs = 0;
      } catch(_netErr) {
        pollErrs++;
        if(pollErrs >= 5){
          showInstantToast("⚠️ Netzwerkfehler", "Live-Stream unterbrochen — bitte Sync klicken", "error");
          break;
        }
        continue;
      }
      const m = pj && pj.data;
      if(m && (m.status === "streaming" || m.status === "offen")){
        const allMsgs = window.__lastChatMsgs || [];
        const ahead = m.status === "offen"
          ? allMsgs.find(x => !x.archived && x.id !== cid && (x.thread_id || "default") === targetThreadId && x.status === "streaming" && !x.antwort) || null
          : null;
        const liveHtml = renderLiveBubble(m, {cid, threadId: targetThreadId, model, fallbackStartMs: sendT0, aheadStreaming: ahead});
        if(inFlightByThread[targetThreadId]) inFlightByThread[targetThreadId].liveHtml = liveHtml;
        if(activeThreadId === targetThreadId){
          const log = $("#chat-log");
          const th = log && log.querySelector(`[data-live-id="${CSS.escape(cid)}"], [data-live-thread="${CSS.escape(targetThreadId)}"]`);
          if(th){
            const wasAtBottom = isNearBottom(log);
            th.outerHTML = liveHtml;
            if(wasAtBottom) log.scrollTop = log.scrollHeight;
            updateChatJumpBtn();
          } else {
            renderChatLog(false);
          }
        }
        continue;
      }
      if(m && (m.antwort || m.status === "erledigt" || m.status === "abgebrochen")){
        delete inFlightByThread[targetThreadId];
        if(activeThreadId !== targetThreadId){
          unreadThreads.add(targetThreadId);
          showInstantToast("✓ Aufgabe fertig", `„${getThreadTitle(targetThreadId)}“ hat geantwortet`, "ok");
        }
        renderThreadBar();
        await loadAll();
        return;
      }
    }
  } catch(e){
    const inpEl = $("#chat-input");
    if(inpEl && !inpEl.value.trim()){ inpEl.value = text; autoGrowChatInput(); }
    showInstantToast("⚠️ Chat-Fehler", String(e && e.message || "Netzwerkfehler"), "error");
  } finally {
    delete inFlightByThread[targetThreadId];
    renderThreadBar();
    if(activeThreadId === targetThreadId) renderChatLog(false);
  }
  await loadAll();
}

function autoGrowChatInput(){
  const inp = $("#chat-input");
  if(!inp || inp.tagName !== "TEXTAREA") return;
  inp.style.height = "auto";
  inp.style.height = Math.min(160, Math.max(38, inp.scrollHeight)) + "px";
}
function updateChatJumpBtn(){
  const log = $("#chat-log"), btn = $("#chat-jump-btn");
  if(!log || !btn) return;
  btn.hidden = isNearBottom(log);
}
$("#chat-log")?.addEventListener("scroll", updateChatJumpBtn, {passive: true});
$("#chat-jump-btn")?.addEventListener("click", () => {
  const log = $("#chat-log");
  if(log){ log.scrollTop = log.scrollHeight; updateChatJumpBtn(); }
});
$("#chat-input")?.addEventListener("input", autoGrowChatInput);
$("#chat-input")?.addEventListener("keydown", (e) => {
  if(e.key === "Enter" && !e.shiftKey && !e.isComposing){
    e.preventDefault();
    $("#chat-form")?.requestSubmit();
  }
});
const _triggerManualSync = async () => {
  const el = $("#last-sync");
  if(el){ el.classList.add("syncing"); el.textContent = "Sync…"; }
  try { await loadAll(); } finally { if(el) el.classList.remove("syncing"); }
};
$("#last-sync")?.addEventListener("click", _triggerManualSync);
$("#last-sync")?.addEventListener("keydown", (e) => { if(e.key === "Enter" || e.key === " "){ e.preventDefault(); _triggerManualSync(); } });
$("#hdr-usage")?.addEventListener("keydown", (e) => { if(e.key === "Enter" || e.key === " "){ e.preventDefault(); openUsageRadar(); } });
$("#hdr-running")?.addEventListener("keydown", (e) => { if(e.key === "Enter" || e.key === " "){ e.preventDefault(); document.querySelector('nav.tabs button[data-tab="business"]')?.click(); } });
document.addEventListener("keydown", (e) => {
  if((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k"){
    e.preventDefault();
    if(window.innerWidth < 1024){ document.querySelector('nav.tabs button[data-tab="chat"]')?.click(); }
    $("#chat-input")?.focus();
    return;
  }
  if(e.key === "Escape"){
    const lb = $("#img-lightbox");
    if(lb && !lb.hidden){ lb.hidden = true; return; }
    const kd = $("#kill-drawer");
    if(kd && !kd.hidden){ kd.hidden = true; return; }
    if(activeChatCtx){ clearChatCtx(); return; }
  }
  const tag = (document.activeElement && document.activeElement.tagName || "").toUpperCase();
  if(tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || document.activeElement?.isContentEditable) return;
  if(e.metaKey || e.ctrlKey || e.altKey) return;
  if(e.key === "/"){
    e.preventDefault();
    if(window.innerWidth < 1024){ document.querySelector('nav.tabs button[data-tab="chat"]')?.click(); }
    $("#chat-input")?.focus();
    return;
  }
  const chatTabHidden = document.querySelector('nav.tabs button[data-tab="chat"]')?.offsetParent === null;
  const tabMap = chatTabHidden
    ? {"1":"heute", "2":"business", "3":"radar", "4":"radar"}
    : {"1":"heute", "2":"business", "3":"chat", "4":"radar"};
  if(tabMap[e.key]){
    const btn = document.querySelector(`nav.tabs button[data-tab="${tabMap[e.key]}"]`);
    if(btn && btn.offsetParent !== null) btn.click();
  }
});
$("#stop-btn").addEventListener("click", () => { $("#kill-drawer").hidden = !$("#kill-drawer").hidden; });
document.querySelectorAll("nav.tabs button").forEach(btn => {
  btn.addEventListener("click", () => {
    const t = btn.dataset.tab;
    document.querySelectorAll("nav.tabs button").forEach(b => b.setAttribute("aria-selected", String(b===btn)));
    document.querySelectorAll(".panel").forEach(p => p.hidden = p.id !== "tab-" + t);
  });
});
$("#chat-form").addEventListener("submit", async e => {
  e.preventDefault();
  const v = $("#chat-input").value.trim();
  if(!v) return;
  $("#chat-input").value = "";
  autoGrowChatInput();
  await sendChat(v);
});

// Universal click-to-discuss across ALL tabs (1. AKTIONEN, 2. BUSINESS, 4. RADAR)
document.querySelector("main").addEventListener("click", ev => {
  if(ev.target.closest("#tab-chat, button, a, input, textarea, select, label, summary, img[data-lightbox], img[data-lightbox-src]")) return;
  const item = ev.target.closest("article.card, #register-list > details, #campaigns-wrap > .role-card, #done-list > div, #feedback-wrap, .kpi-box, #radar-health, #sched-list > div, #radar-connectors");
  if(!item) return;
  const cid = item.dataset.ctxId || ("ctx-" + Math.abs(Array.from(item.textContent||"").reduce((a,c)=>((a<<5)-a)+c.charCodeAt(0)|0,0)));
  const h = item.querySelector("h2, b, .role-top b, .preview-label");
  const title = (item.dataset.ctxThema || (h ? h.textContent : item.textContent || cid)).replace(/\s+/g, " ").trim().slice(0, 90);
  const details = (item.dataset.ctxDetails || (item.textContent || "")).replace(/\s+/g, " ").trim().slice(0, 1200);
  selectChatCtx(cid, title, details, item, false);
});

var lastToastKey = "", toastTimer = null;
function renderLiveToast(doc){
  try {
    if(Date.now() < instantToastUntil) return;
    const el = document.getElementById("live-toast");
    if(!el || !doc || !doc.job || !doc.ts) return;
    const ageMs = Date.now() - Date.parse(doc.ts);
    if(isNaN(ageMs) || ageMs > 90000) return;
    const key = `${doc.job}|${doc.status}|${doc.ts}`;
    if(key === lastToastKey) return;
    lastToastKey = key;
    const st = (doc.status || "ok").toLowerCase();
    el.className = "live-toast" + (st === "error" ? " err" : (st === "ok" ? " ok" : ""));
    const icon = st === "running" ? "⚙️" : (st === "error" ? "⚠️" : "✓");
    el.innerHTML = `<span style="flex:1"><b>${icon} ${esc(doc.job)}</b>${doc.summary ? ` · ${esc(doc.summary)}` : ""}</span><button type="button" onclick="this.parentElement.hidden=true" style="border:0;background:transparent;color:inherit;font-weight:800;cursor:pointer">✕</button>`;
    el.hidden = false;
    if(toastTimer) clearTimeout(toastTimer);
    if(st === "ok") toastTimer = setTimeout(() => { el.hidden = true; }, 6000);
  } catch(e) {}
}
document.addEventListener("click", (ev) => {
  const closeTh = ev.target.closest("button[data-close-thread]");
  if(closeTh){ ev.stopPropagation(); closeTaskThread(closeTh.dataset.closeThread); return; }
  const thTab = ev.target.closest("[data-switch-thread]");
  if(thTab){ switchThread(thTab.dataset.switchThread); return; }
  const btn = ev.target.closest("button");
  if(!btn) return;
  if(btn.dataset.stopName){ triggerStop(btn.dataset.stopName, btn.dataset.stopLabel || btn.dataset.stopName); return; }
  if(btn.dataset.releaseStopId){ releaseStop(btn.dataset.releaseStopId, btn.dataset.releaseStopName || "all"); return; }
  if(btn.dataset.toggleApp){ ev.stopPropagation(); toggleOctoApp(btn.dataset.toggleApp, btn.dataset.toggleEnable === "1"); return; }
  if(btn.dataset.systemUpdate){ ev.stopPropagation(); triggerSystemUpdate(btn); return; }
  if(btn.dataset.cardFilter){ cardKindFilter = btn.dataset.cardFilter; applyCardKindFilter(); return; }
  if(btn.dataset.closeKill){ const kd = $("#kill-drawer"); if(kd) kd.hidden = true; return; }
  if(btn.dataset.discussId){ discussCard(btn.dataset.discussId); return; }
  if(btn.dataset.decideId){ decideMeld(btn.dataset.decideId, btn.dataset.decideCode || "ja"); return; }
  if(btn.dataset.copyDraft){ copyDraft(btn.dataset.copyDraft, btn); return; }
  if(btn.dataset.copyCal){ const el = document.getElementById("cal-body-" + btn.dataset.copyCal); if(el){ navigator.clipboard.writeText(el.value); showInstantToast("📋 Kopiert", "Beitragstext in Zwischenablage", "ok"); } return; }
  if(btn.dataset.saveCal){ saveCalPost(btn.dataset.saveCal); return; }
  if(btn.dataset.savePool){ savePoolCalibration(btn.dataset.savePool); return; }
  if(btn.dataset.applySug){ applySuggestion(btn.dataset.applySug); return; }
  if(btn.dataset.createCard){ createSuggestedCard(btn.dataset.createCard, btn); return; }
  if(btn.dataset.cancelChat){ cancelChat(btn.dataset.cancelChat); return; }
  if(btn.dataset.clearFlag){ clearChatFlag(btn.dataset.clearFlag, btn); return; }
  if(btn.dataset.flagChat){ flagChatError(btn.dataset.flagChat, btn); return; }
});
document.addEventListener("dblclick", (ev) => {
  const thTab = ev.target.closest("[data-switch-thread]");
  if(thTab) renameTaskThread(thTab.dataset.switchThread);
});
document.addEventListener("input", (ev) => {
  const el = ev.target;
  if(el && el.classList && el.classList.contains("rule-input")){
    el.dataset.dirty = (el.value.trim() !== (el.dataset.orig || "")) ? "1" : "0";
    if(el.dataset.okBtn){
      const b = document.getElementById(el.dataset.okBtn);
      if(b) b.textContent = el.dataset.dirty === "1" ? "✓ Geänderte Regel speichern" : "✓ So machen & Regel merken";
    }
  }
});
function hasActiveUserEdit(){
  const active = document.activeElement;
  const editingCard = active && (active.tagName === "TEXTAREA" || active.tagName === "INPUT" || active.tagName === "SELECT") && active.id !== "chat-input";
  const dirty = document.querySelector('[data-dirty="1"]');
  return Boolean(editingCard || dirty);
}

// Live dictation via shared Octo-OSS STT engine (/stt.js -> Deepgram Nova-3)
(function(){
  const btn = document.getElementById("chat-mic");
  const inp = document.getElementById("chat-input");
  const info = document.getElementById("chat-mic-info");
  const form = document.getElementById("chat-form");
  if(!btn || !inp) return;
  if(!(navigator.mediaDevices && window.MediaRecorder && window.OctoSTT)){ btn.hidden = true; return; }

  const MAX_CHARS = 8000;
  let session = null, drainingSession = null;
  let fest = "", interim = "", basis = "", startedAt = 0, clockTimer = null;
  let uiMode = "idle"; // idle | live | warn | err
  let updatingInput = false;

  const isEn = () => (typeof curLang !== "undefined" && curLang === "en");
  const fmtElapsed = (ms) => {
    const s = Math.max(0, Math.floor(ms / 1000));
    return Math.floor(s / 60) + ":" + String(s % 60).padStart(2, "0");
  };
  const setInfo = (txt, cls, mode) => {
    uiMode = mode || (cls === "mic-err" ? "err" : (cls === "mic-warn" ? "warn" : (cls === "mic-live" ? "live" : "idle")));
    if(!info) return;
    info.textContent = txt || "";
    info.className = cls || "";
  };
  const stopClock = () => {
    if(clockTimer){ clearInterval(clockTimer); clockTimer = null; }
  };
  const commitInterim = () => {
    if(interim.trim()){
      fest += interim.trim() + " ";
      interim = "";
    }
  };
  const renderInput = () => {
    const full = basis + fest + interim;
    const hitLimit = full.length >= MAX_CHARS;
    updatingInput = true;
    try {
      inp.value = hitLimit ? full.slice(0, MAX_CHARS) : full;
      try { if(typeof autoGrowChatInput === "function") autoGrowChatInput(); inp.scrollTop = inp.scrollHeight; } catch(_){}
    } finally {
      updatingInput = false;
    }
    if(hitLimit && session){
      stopManual(false, true);
      const msg = isEn()
        ? `⚠️ Dictation limit reached (${MAX_CHARS} chars) — dictation stopped, text kept.`
        : `⚠️ Zeichenlimit erreicht (${MAX_CHARS} Zeichen) — Diktat gestoppt, Text erhalten.`;
      setInfo(msg, "mic-err", "err");
      if(typeof showInstantToast === "function"){
        showInstantToast(isEn() ? "⚠️ Dictation limit reached" : "⚠️ Zeichenlimit erreicht", `${MAX_CHARS} Zeichen`, "error");
      }
      window.OctoSTT.beepAlert();
    } else if(full.length >= MAX_CHARS - 300 && session){
      const left = Math.max(0, MAX_CHARS - full.length);
      stopClock();
      setInfo(isEn()
        ? `⚠️ Dictation limit almost reached (${left} chars left)`
        : `⚠️ Zeichenlimit fast erreicht (noch ${left} Zeichen)`, "mic-warn", "warn");
    }
  };
  const resetButton = () => {
    stopClock();
    btn.setAttribute("aria-pressed", "false");
    btn.textContent = "🎤";
  };
  const stopManual = (clearText, keepInfo) => {
    if(clearText){
      if(drainingSession){ drainingSession.destroy(); drainingSession = null; }
      if(session){ const s = session; session = null; s.destroy(); }
      resetButton();
      fest = ""; interim = ""; basis = "";
      if(!keepInfo) setInfo("", "", "idle");
      return;
    }
    if(session){
      const s = session;
      session = null;
      drainingSession = s;
      s.stop(); // Graceful stop: allows final CloseStream transcript (~30-150ms) to land in inp
      setTimeout(() => { if(drainingSession === s) drainingSession = null; }, 1500);
    }
    resetButton();
    if(!keepInfo) setInfo("", "", "idle");
  };

  // Preserve manual edits / programmatic updates in #chat-input while dictating (without duplicating open interim)
  inp.addEventListener("input", () => {
    if(updatingInput) return;
    if(session || drainingSession){
      const raw = inp.value;
      if(interim && raw.endsWith(interim)){
        const head = raw.slice(0, raw.length - interim.length);
        basis = head && !/\s$/.test(head) ? head + " " : head;
        fest = "";
      } else {
        basis = raw && !/\s$/.test(raw) ? raw + " " : raw;
        fest = "";
        interim = "";
      }
    }
  });

  if(form){
    form.addEventListener("submit", () => {
      if(session || drainingSession) stopManual(true);
      else { fest = ""; interim = ""; basis = ""; setInfo("", "", "idle"); }
    }, true);
  }

  function startMic(){
    if(session){ stopManual(false); return; }
    if(drainingSession){ drainingSession.destroy(); drainingSession = null; }
    basis = inp.value && !/\s$/.test(inp.value) ? inp.value + " " : inp.value;
    fest = "";
    interim = "";
    startedAt = Date.now();
    btn.setAttribute("aria-pressed", "true");
    btn.textContent = "⏹";
    setInfo(isEn() ? "Opening microphone …" : "Mikrofon wird geöffnet …", "mic-live", "live");

    const cur = window.OctoSTT.createSession({
      tokenUrl: "/api/dg-token",
      diagUrl: "/api/stt-diag",
      page: "board",
      params: {
        model: "nova-3",
        language: "multi",
        smart_format: "true",
        interim_results: "true",
        endpointing: "1600",
        mip_opt_out: "true"
      },
      maxReconnects: 2,
      maxDropsInWindow: 3,
      dropWindowMs: 120000,
      onTranscript({ text, isFinal }){
        if(cur !== session && cur !== drainingSession) return;
        if(isFinal){
          if(text) fest += text + " ";
          interim = "";
        } else if(cur === session) {
          interim = text || "";
        }
        renderInput();
      },
      onState(st, detail){
        if(cur !== session) return;
        const d = detail || {};
        if(st === "connecting"){
          setInfo(isEn() ? "Connecting to dictation …" : "Verbinde Diktat …", "mic-live", "live");
        } else if(st === "listening"){
          if(!startedAt) startedAt = Date.now();
          uiMode = "live";
          stopClock();
          const tick = () => {
            if(cur !== session || uiMode !== "live") return;
            const hostTag = d.host === "eu" ? " · EU" : "";
            setInfo((isEn() ? "🎙️ Listening" : "🎙️ Hört zu") + ` · ${fmtElapsed(Date.now() - startedAt)}${hostTag}`, "mic-live", "live");
          };
          tick();
          clockTimer = setInterval(tick, 1000);
        } else if(st === "warn"){
          stopClock();
          const msg = d.code === "mic_muted"
            ? (isEn() ? "⚠️ Microphone muted / interrupted…" : "⚠️ Mikrofon stummgeschaltet / unterbrochen…")
            : (d.code === "region_downgrade"
              ? (isEn() ? "⚠️ EU endpoint unreachable — switched to global." : "⚠️ EU-Endpunkt nicht erreichbar — Wechsel auf Global.")
              : (isEn() ? "⚠️ Checking microphone signal…" : "⚠️ Prüfe Mikrofon-Signal…"));
          setInfo(msg, "mic-warn", "warn");
        } else if(st === "reconnecting"){
          stopClock();
          commitInterim();
          renderInput();
          const why = d.reason || d.code || "drop";
          setInfo(isEn()
            ? `⚠️ Dictation interrupted (${why}) — reconnecting (${d.attempt || 1}/${d.max || 2})…`
            : `⚠️ Diktat unterbrochen (${why}) — verbinde neu (${d.attempt || 1}/${d.max || 2})…`, "mic-warn", "warn");
        } else if(st === "error"){
          commitInterim();
          renderInput();
          session = null;
          resetButton();
          const reason = d.reason || d.code || "unknown";
          const hasText = Boolean((basis + fest).trim());
          const errText = isEn()
            ? `⚠️ Dictation stopped (${reason})${hasText ? " — text kept. Tap 🎤 to continue." : "."}`
            : `⚠️ Diktat abgebrochen (${reason})${hasText ? " — Text erhalten. Tippe 🎤 zum Weiterdiktieren." : "."}`;
          setInfo(errText, "mic-err", "err");
          if(typeof showInstantToast === "function"){
            showInstantToast(isEn() ? "⚠️ Dictation stopped" : "⚠️ Diktat gestoppt", String(reason), "error");
          }
          window.OctoSTT.beepAlert();
        } else if(st === "stopped"){
          resetButton();
        }
      }
    });
    session = cur;
    cur.start();
  }

  btn.addEventListener("click", () => {
    if(session){
      stopManual(false);
      return;
    }
    startMic();
  });
})();

loadAll();
setInterval(() => {
  if (document.hidden) return;
  if (!hasActiveUserEdit()) loadAll();
}, 60000);
setInterval(async () => {
  if (document.hidden) return;
  renderLiveToast(await getJson("/api/d/system/live_toast"));
}, 15000);
document.addEventListener("visibilitychange", () => {
  if (!document.hidden && !hasActiveUserEdit()) loadAll();
});

