/* Octo Board — Core UI, Actions, Goals, System & Live Browser */
const $ = s => document.querySelector(s);
const I18N = {
  de: {
    stop: "NOT-AUS", tab1: "AKTIONEN", tab2: "GOALS", tab3: "CHAT", tab4: "SYSTEM",
    open: "Offen", jobs: "Goals", fixed: "Fixkosten", doneLog: "Erledigt (Log)",
    inboxTitle: "✓ INBOX ZERO — ALLE BEREICHE GRÜN",
    inboxSub: n => `Aktuell wartet keine Aktion auf dich. Alle ${n} Aufgaben-Bereiche laufen im Deckel.`,
    zeroBadge: "0 OFFEN", draftCheck: "Entwurfs-Prüfung", decision: "Entscheidung",
    preview: "Vorschlag / Inhalt", checkLine: "✓ Regel-Check aktiv · Du behältst den letzten Klick",
    approve: "✓ Freigeben", done: "✓ Erledigt", reject: "✕ Ablehnen", skip: "✕ Überspringen",
    passkeyBtn: "🔑 Mit Passkey freigeben", openCard: "Offene Karte", details: "Details öffnen",
    chatPlaceholder: "Nachricht an Octo…", send: "Senden", logout: "Abmelden",
    rev: "Umsatz (Monat)", revPrev: "Vorm.", noData: "Keine Daten", replies: "Gespräch / Mo", repliesPl: "Gespräche / Mo", costMo: "Fixkosten / Mo", agentCost7d: "Agenten-Kosten (7d)",
    savedMo: "Ersparnis / Monat", trackedJobs: "Bereiche",
    secAutonomy: "Laufende Goals & Bereiche (live von VM)",
    secBiz: "Projekte & Kennzahlen",
    stages: { active:"Aktiv", allein:"Autonom", probe:"1-Klick", schatten:"Shadow", bei_dir:"Manuell", aus:"Pausiert", ungestuft:"Offen" },
  },
  en: {
    stop: "KILL SWITCH", tab1: "ACTIONS", tab2: "GOALS", tab3: "CHAT", tab4: "SYSTEM",
    open: "Open", jobs: "Goals", fixed: "Fixed", doneLog: "Done (Log)",
    inboxTitle: "✓ INBOX ZERO — ALL AREAS GREEN",
    inboxSub: n => `No action waiting on you right now. All ${n} areas are running within cap.`,
    zeroBadge: "0 OPEN", draftCheck: "Draft review", decision: "Action",
    preview: "Proposal / Draft", checkLine: "✓ Rule check active · You keep the final click",
    approve: "✓ Approve", done: "✓ Done", reject: "✕ Reject", skip: "✕ Skip",
    passkeyBtn: "🔑 Approve with Passkey", openCard: "Open card", details: "Open details",
    chatPlaceholder: "Message to Octo…", send: "Send", logout: "Sign out",
    rev: "Revenue (MTD)", revPrev: "Prev.", noData: "No data", replies: "Reply / mo", repliesPl: "Replies / mo", costMo: "Fixed / mo", agentCost7d: "Agent spend (7d)",
    savedMo: "Saved / month", trackedJobs: "Areas",
    secAutonomy: "Running Goals & Areas (live from VM)",
    secBiz: "Projects & Metrics",
    stages: { active:"Active", allein:"Autonomous", probe:"1-Click", schatten:"Shadow", bei_dir:"Manual", aus:"Paused", ungestuft:"Open" },
  }
};
let curLang = localStorage.getItem("octo_lang") || "de";
const T = () => I18N[curLang] || I18N.de;

function applyLang(l){
  curLang = (l === "en" || l === "de") ? l : "de";
  localStorage.setItem("octo_lang", curLang);
  document.documentElement.lang = curLang;
  const t = T();
  if($("#hdr-meta")) $("#hdr-meta").textContent = t.meta || "";
  $("#stop-btn").textContent = t.stop;
  $("#t-tab-1").textContent = t.tab1;
  $("#t-tab-2").textContent = t.tab2;
  $("#t-tab-3").textContent = t.tab3;
  $("#t-tab-4").textContent = t.tab4;
  $("#chat-input").placeholder = t.chatPlaceholder;
  $("#chat-form button[type='submit']").textContent = t.send;
  $("#t-logout").textContent = t.logout;
  if($("#t-sec-autonomy")) $("#t-sec-autonomy").textContent = t.secAutonomy;
  if($("#t-sec-biz")) $("#t-sec-biz").textContent = t.secBiz;
  document.querySelectorAll("[data-set-lang]").forEach(b => b.classList.toggle("active", b.dataset.setLang === curLang));
}
document.querySelectorAll("[data-set-lang]").forEach(b => b.addEventListener("click", () => { applyLang(b.dataset.setLang); loadAll(); }));
applyLang(curLang);
const THEMES = ["swiss", "cyberpunk", "dark"];
const THEME_COLOR = {swiss:"#f5f4f0", cyberpunk:"#06080f", dark:"#0d0f12"};

function applyTheme(t){
  const th = THEMES.includes(t) ? t : "swiss";
  document.documentElement.setAttribute("data-theme", th);
  localStorage.setItem("octo_theme_v2", th);
  const meta = document.querySelector('meta[name="theme-color"]');
  if(meta) meta.setAttribute("content", THEME_COLOR[th]);
  document.querySelectorAll(".theme-opt").forEach(b => b.classList.toggle("active", b.dataset.setTheme === th));
}
applyTheme(localStorage.getItem("octo_theme_v2") || "swiss");
document.querySelectorAll(".theme-opt").forEach(b => b.addEventListener("click", () => applyTheme(b.dataset.setTheme)));

function esc(s){return String(s??"").replace(/[&<>"']/g,m=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[m]))}
function linkify(s){return esc(s).replace(/(https?:\/\/[^\s<>"']+)/g, u => `<a href="${u}" target="_blank" rel="noopener noreferrer" style="color:var(--red);text-decoration:underline;font-weight:700;word-break:break-all">${u}</a>`)}
function fmtCardTime(iso){
  if(!iso) return curLang==="en" ? "Today" : "Heute";
  const d = new Date(iso);
  if(isNaN(d.getTime())) return String(iso).slice(0,16).replace("T"," ");
  const now = new Date();
  const sameDay = d.toDateString() === now.toDateString();
  const yest = new Date(now); yest.setDate(now.getDate()-1);
  const hhmm = d.toLocaleTimeString("de-DE", {hour:"2-digit", minute:"2-digit"});
  if(sameDay) return `${curLang==="en"?"Today":"Heute"} ${hhmm}`;
  if(d.toDateString() === yest.toDateString()) return `${curLang==="en"?"Yesterday":"Gestern"} ${hhmm}`;
  return `${d.toLocaleDateString("de-DE",{day:"2-digit",month:"2-digit"})} ${hhmm}`;
}
function btnLabel(code, isManual){
  const c = String(code||"").toLowerCase();
  const en = curLang === "en";
  if(c==="retry") return en ? "↻ Retry now" : "↻ Neu starten";
  if(c==="ignore") return en ? "✕ Ignore" : "✕ Ignorieren";
  if(c==="ok") return en ? "✓ Got it" : "✓ Gelesen / OK";
  if(c==="done") return en ? "✓ Done" : "✓ Erledigt";
  if(c==="skip") return en ? "✕ Skip" : "✕ Überspringen";
  if(c==="nein" || c==="reject") return en ? "✕ Reject" : "✕ Ablehnen";
  if(c==="pause_goal") return en ? "⏸ Pause goal" : "⏸ Goal pausieren";
  if(c==="ja" || c==="approve") return isManual ? (en ? "✓ Done" : "✓ Erledigt") : (en ? "✓ Approve" : "✓ Freigeben");
  return code;
}

let authRedirected = false;
const _etagCache = new Map();
async function getJson(url){
  try {
    const cached = _etagCache.get(url);
    const headers = (cached && cached.etag) ? {"If-None-Match": cached.etag} : {};
    const r = await fetch(url, {headers});
    if(r.status === 401){
      if(!authRedirected){
        authRedirected = true;
        showInstantToast("🔒 Sitzung abgelaufen", "Bitte kurz neu mit Google anmelden…", "error");
        setTimeout(() => { window.location.reload(); }, 600);
      }
      return null;
    }
    if(r.status === 304 && cached){
      const j = cached.data;
      if(j && typeof j === "object" && "exists" in j && "data" in j) return j.exists ? j.data : null;
      return j;
    }
    if(!r.ok) return null;
    const j = await r.json();
    const etag = r.headers.get("ETag");
    if(etag) _etagCache.set(url, {etag, data: j});
    if(j && typeof j === "object" && "exists" in j && "data" in j) return j.exists ? j.data : null;
    return j;
  } catch(e) {
    return null;
  }
}
function unwrapList(raw){
  const arr = Array.isArray(raw) ? raw : (raw?.docs || raw?.items || []);
  return arr.map(x => (x && typeof x === "object" && x.data && typeof x.data === "object") ? {id: x.id, ...x.data} : x);
}

let lastQueueStatus = null;
let lastAutonomy = null;
let schedFilter = "all";
let lastSchedule = null;

function renderInboxEmptyHtml(areaCount){
  const t = T();
  const entries = Array.isArray(lastSchedule?.eintraege) ? lastSchedule.eintraege : [];
  const goals = entries.filter(e => e.typ === "goal");
  const goalErr = goals.filter(e => e.status === "fehler").length;
  const goalWait = goals.filter(e => e.status === "wartet").length;
  const sysErr = entries.filter(e => e.typ !== "goal" && e.status === "fehler").length;
  const goalNotGreen = goalErr + goalWait;
  if(goalNotGreen > 0 || sysErr > 0){
    const isErr = (goalErr + sysErr) > 0;
    const borderCol = isErr ? "var(--red)" : "var(--amber,#b45309)";
    const bgCol = isErr ? "var(--red-bg,#fef2f2)" : "var(--amber-bg,#fffbeb)";
    const title = goalNotGreen > 0
      ? (curLang === "en"
          ? `⚠️ 0 OPEN CARDS — ${goalNotGreen} GOAL${goalNotGreen===1?"":"S"} NOT GREEN`
          : `⚠️ 0 OFFENE KARTEN — ${goalNotGreen} GOAL${goalNotGreen===1?"":"S"} NICHT GRÜN`)
      : (curLang === "en"
          ? `⚠️ 0 OPEN CARDS — ${sysErr} SYSTEM ERROR${sysErr===1?"":"S"}`
          : `⚠️ 0 OFFENE KARTEN — ${sysErr} SYSTEM-FEHLER`);
    const parts = [];
    if(goalErr) parts.push(curLang === "en" ? `${goalErr} goal error${goalErr===1?"":"s"}` : `${goalErr} Goal-Fehler`);
    if(goalWait) parts.push(curLang === "en" ? `${goalWait} waiting` : `${goalWait} wartet`);
    if(sysErr) parts.push(curLang === "en" ? `${sysErr} system error${sysErr===1?"":"s"}` : `${sysErr} System-Fehler`);
    const sub = parts.join(" · ") + (curLang === "en" ? " (see status below)." : " (Details direkt unten im Status).");
    const badgeCls = isErr ? "rot" : "gelb";
    return `<div class="empty" style="border-color:${borderCol};background:${bgCol}"><div><b style="color:${borderCol}">${esc(title)}</b><span>${esc(sub)}</span></div><span class="zone ${badgeCls}">${esc(t.zeroBadge)}</span></div>`;
  }
  return `<div class="empty"><div><b>${esc(t.inboxTitle)}</b><span>${esc(t.inboxSub(areaCount))}</span></div><span class="zone gruen">${esc(t.zeroBadge)}</span></div>`;
}

function renderSchedule(){
  const sc = lastSchedule;
  if(!sc || !Array.isArray(sc.eintraege)){
    if($("#feedback-wrap")) $("#feedback-wrap").innerHTML = `<div style="color:var(--muted);font-size:13px">${curLang==="en"?"Loading latest feedback…":"Lade letztes Feedback…"}</div>`;
    return;
  }
  const all = sc.eintraege;
  const goals = all.filter(e => e.typ === "goal");
  const daemons = all.filter(e => e.typ === "daemon");
  const workers = all.filter(e => e.typ !== "goal" && e.typ !== "daemon");
  const kiCnt = workers.filter(e => e.typ === "agy").length;
  const errCnt = all.filter(e => e.status === "fehler").length;
  const waitCnt = all.filter(e => e.status === "wartet").length;
  const now = new Date();
  const todayStr = `${now.getFullYear()}-${String(now.getMonth()+1).padStart(2,"0")}-${String(now.getDate()).padStart(2,"0")}`;
  const fmtNextShort = (s) => {
    const raw = String(s || "").trim();
    if(raw.length < 16) return raw;
    return raw.slice(0, 10) === todayStr ? raw.slice(11, 16) : raw.slice(5, 16);
  };
  const scheduled = [...workers, ...goals]
    .filter(e => e.next)
    .sort((a, b) => {
      const ta = Number(a.next_ts) || 0;
      const tb = Number(b.next_ts) || 0;
      if(ta > 0 && tb > 0 && ta !== tb) return ta - tb;
      return String(a.next).localeCompare(String(b.next));
    });
  const nextJob = scheduled[0] || null;
  const ms = sc.mail_status;

  // Compact human feedback card on Tab 1 (AKTIONEN) — zero clutter!
  const mailTime = ms?.updated_at ? new Date(ms.updated_at).toLocaleTimeString("de-DE", {hour:"2-digit", minute:"2-digit"}) : "—";
  const mailHtml = ms
    ? (ms.ok
        ? `<div style="display:flex;align-items:center;justify-content:space-between;gap:8px;font-size:12px;min-width:0">
             <span title="${esc(ms.note || "Keine neuen Mails.")}" style="flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:var(--muted)">✉️ <b>${curLang==="en"?"Inbox":"Postfach"}</b> (${esc(mailTime)}): ${esc(ms.note || (curLang==="en"?"No new emails.":"Keine neuen Mails."))}</span>
             <span class="zone gruen" style="flex:none;font-size:9.5px;padding:1px 5px">OK</span>
           </div>`
        : `<div style="display:flex;flex-direction:column;gap:4px;min-width:0">
             <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;min-width:0">
               <span style="min-width:0;overflow-wrap:anywhere"><span class="badge-solid" style="font-size:10px;padding:1px 6px;margin-right:6px">MAIL</span><b>${curLang==="en"?"Inbox triage":"Postfach-Prüfung"}</b> <span class="role-meta">(${esc(mailTime)})</span></span>
               <span class="zone rot" style="flex:none">${curLang==="en"?"CHECK":"PRÜFEN"}</span>
             </div>
             <div style="font-size:13px;color:var(--fg);overflow-wrap:anywhere">${esc(ms.note || "")}</div>
           </div>`)
    : `<div style="font-size:12px;color:var(--muted)">${curLang==="en"?"No mail check recorded yet.":"Noch kein Mail-Lauf protokolliert."}</div>`;

  const sysErrRows = [...workers, ...daemons].filter(e => e.status === "fehler");
  const sysErrHtml = sysErrRows.length
    ? `<div style="border-top:1px solid var(--line);padding-top:8px;display:flex;flex-direction:column;gap:4px;min-width:0">
        ${sysErrRows.map(e => {
          const fullText = `${e.titel || e.id}: ${e.zweck || e.rolle || (curLang==="en"?"Error":"Fehler")}`;
          return `<div style="display:flex;align-items:center;justify-content:space-between;gap:8px;font-size:12px;min-width:0">
            <span title="${esc(fullText)}" style="flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:var(--red)"><b>⚠️ ${esc(e.titel || e.id)}:</b> ${esc(e.zweck || e.rolle || "")}</span>
            <span class="zone rot" style="flex:none;font-size:9.5px;padding:1px 5px">${curLang==="en"?"SYSTEM ERROR":"SYSTEM-FEHLER"}</span>
          </div>`;
        }).join("")}
      </div>`
    : "";

  const fbEl = $("#feedback-wrap");
  const wasGreenGoalsOpen = Boolean(fbEl && typeof fbEl.querySelector === "function" && fbEl.querySelector('details[data-fb-key="green-goals"][open]'));
  const renderGoalRow = (g) => {
    const ph = String(g.phase || "").toLowerCase();
    const en = curLang === "en";
    let stCls = "gruen", stLbl = "OK";
    if(g.status === "fehler" && ph === "working"){
      stCls = "rot"; stLbl = en ? "RED · WORKING" : "RED · ARBEITET";
    } else if(g.status === "fehler" && ph === "scheduled"){
      const hhmm = g.next ? fmtNextShort(g.next) : "";
      stCls = "rot"; stLbl = (en ? "RED · QUEUED" : "RED · GEPLANT") + (hhmm ? ` ${hhmm}` : "");
    } else if(ph === "stuck" || ph === "escalated" || g.status === "fehler"){
      stCls = "rot"; stLbl = "STUCK";
    } else if(ph === "working"){
      stCls = "blau"; stLbl = en ? "WORKING" : "ARBEITET";
    } else if(ph === "scheduled"){
      const hhmm = g.next ? fmtNextShort(g.next) : "";
      stCls = "gelb"; stLbl = (en ? "QUEUED" : "GEPLANT") + (hhmm ? ` ${hhmm}` : "");
    } else if(ph === "needs_owner"){
      stCls = "gelb"; stLbl = en ? "YOUR TURN" : "DU BIST DRAN";
    } else if(g.status === "wartet"){
      stCls = "gelb"; stLbl = en ? "WAITING" : "WARTET";
    }
    const showNextHint = Boolean(g.next && ph !== "scheduled");
    const nextHintHtml = showNextHint
      ? `<span class="role-meta" style="flex:none;font-family:var(--mono);font-size:10.5px" title="${esc((en?"Next run":"Nächster Lauf")+": "+g.next)}">↻ ${esc(fmtNextShort(g.next))}</span>`
      : "";
    const fullText = `${g.rolle || ""}: ${g.zweck || g.titel || ""}`;
    return `<div style="display:flex;align-items:center;justify-content:space-between;gap:8px;font-size:12px;min-width:0">
      <span title="${esc(fullText)}" style="flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap"><b>${esc(g.rolle || "")}:</b> ${esc(g.zweck || g.titel || "")}</span>
      <span style="display:inline-flex;align-items:center;gap:6px;flex:none">${nextHintHtml}<span class="zone ${stCls}" style="font-size:9.5px;padding:1px 5px">${esc(stLbl)}</span></span>
    </div>`;
  };
  const activeOrRedGoals = goals.filter(g => {
    const ph = String(g.phase || "").toLowerCase();
    return g.status === "fehler" || g.status === "wartet" || ["working", "scheduled", "needs_owner", "stuck", "escalated", "retrying"].includes(ph);
  });
  const greenGoals = goals.filter(g => !activeOrRedGoals.includes(g));
  const goalsBarHtml = goals.length
    ? `<div style="border-top:1px solid var(--line);padding-top:8px;display:flex;flex-direction:column;gap:5px;min-width:0">
        ${activeOrRedGoals.map(renderGoalRow).join("")}
        ${greenGoals.length ? `<details data-fb-key="green-goals" ${wasGreenGoalsOpen ? "open" : ""} style="font-size:12px">
          <summary style="cursor:pointer;color:var(--green);font-family:var(--mono);font-size:11.5px;font-weight:700">🟢 ${greenGoals.length}/${goals.length} ${curLang==="en"?"goals green":"Goals grün"}</summary>
          <div style="display:flex;flex-direction:column;gap:4px;margin-top:6px;min-width:0">${greenGoals.map(renderGoalRow).join("")}</div>
        </details>` : ""}
      </div>`
    : "";

  let nextLine = "";
  if(nextJob && nextJob.next){
    const nextDt = new Date(String(nextJob.next).replace(" ", "T"));
    const overdue = !isNaN(nextDt.getTime()) && (Date.now() - nextDt.getTime() > 90000);
    const tLabel = fmtNextShort(nextJob.next);
    const jobLabel = nextJob.typ === "goal"
      ? (nextJob.rolle || String(nextJob.titel || nextJob.id).replace(/^[^\w]*ZIEL:\s*/i, ""))
      : (nextJob.titel || nextJob.id);
    nextLine = overdue
      ? `<span class="zone gelb">${curLang==="en"?"OVERDUE":"ÜBERFÄLLIG"} (${esc(tLabel)})</span> · ${esc(jobLabel)}`
      : `${curLang==="en"?"Next run":"Nächster Lauf"}: <b>${esc(tLabel)}</b> · ${esc(jobLabel)}`;
  }
  $("#feedback-wrap").innerHTML = `
    ${mailHtml}
    ${sysErrHtml}
    ${goalsBarHtml}
    <div style="border-top:1px solid var(--line);padding-top:8px;display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:6px;font-size:12.5px;color:var(--muted)">
      <span><b>${goals.length}</b> ${curLang==="en"?"goals":"Ziele"} · <span style="opacity:.85">${workers.length} Worker · ${daemons.length} Daemon${daemons.length===1?"":"s"}${waitCnt?` · ${waitCnt} wartet`:""} · ${errCnt} ${curLang==="en"?"errors":"Fehler"}</span></span>
      <span>${nextLine}</span>
    </div>
  `;

  // Full technical schedule tucked cleanly inside Tab 4 (RADAR) with human titles & explanations
  if($("#sched-summary")) $("#sched-summary").textContent = curLang==="en"
    ? `Show full schedule (${goals.length} goals · ${workers.length} workers · ${errCnt} errors)`
    : `Kompletten Zeitplan anzeigen (${goals.length} Ziele · ${workers.length} Worker · ${errCnt} Fehler)`;

  $("#sched-filters").innerHTML = [
    {k:"all", label: curLang==="en"?`All (${all.length})`:`Alle (${all.length})`},
    {k:"goal", label: curLang==="en"?`Goals (${goals.length})`:`Ziele (${goals.length})`},
    {k:"agy", label: curLang==="en"?`AI agents (${kiCnt})`:`KI-Agenten (${kiCnt})`},
    {k:"script", label: curLang==="en"?`Scripts (${workers.length-kiCnt})`:`Skripte (${workers.length-kiCnt})`},
    {k:"daemon", label: `Daemons (${daemons.length})`},
  ].map(f => `
    <button type="button" class="job-chip" style="cursor:pointer;${schedFilter===f.k?'background:var(--ink);color:var(--card);border-color:var(--ink);font-weight:800':''}" onclick="setSchedFilter('${f.k}')">${esc(f.label)}</button>
  `).join("");

  const items = all.filter(e => schedFilter === "all" ? true : e.typ === schedFilter);
  $("#sched-list").innerHTML = items.map(e => {
    const nxt = e.next ? e.next.slice(5) : "—";
    const lst = e.last ? e.last.slice(11) : "—";
    const typBadge = e.typ === "goal" ? "🎯 Goal"
      : (e.typ === "daemon" ? "🟢 Daemon"
      : (e.typ === "agy" ? "🤖 KI" : "⚙️ Skript"));
    const stCls = e.status === "ok" ? "gruen" : (e.status === "wartet" ? "gelb" : "rot");
    return `
      <div style="align-items:flex-start;justify-content:space-between;flex-wrap:wrap;gap:6px">
        <div style="min-width:0">
          <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
            <span class="t" style="font-weight:800;color:var(--fg)">${esc(nxt)}</span>
            <span class="badge-solid" style="font-size:10px;padding:1px 6px">${esc(typBadge)}</span>
            <b>${esc(e.titel || e.id)}</b>
          </div>
          <div style="font-size:12px;color:var(--muted);margin-top:2px">${esc(e.zweck || e.rolle || "")}</div>
        </div>
        <div style="display:flex;align-items:center;gap:6px">
          <span class="role-meta">${curLang==="en"?"last":"zuletzt"}: ${esc(lst)}</span>
          <span class="zone ${stCls}">${esc((e.status||"ok").toUpperCase())}</span>
        </div>
      </div>`;
  }).join("") || `<div style="border-top:0;color:var(--muted)">—</div>`;
}
function setSchedFilter(k){ schedFilter = k; renderSchedule(); }

function liveAreas(){
  const entries = Array.isArray(lastSchedule?.eintraege) ? lastSchedule.eintraege : [];
  const map = new Map();
  entries.forEach(e => {
    const r = (e.rolle || "System").trim();
    if(!map.has(r)) map.set(r, []);
    map.get(r).push(e);
  });
  return Array.from(map.entries())
    .map(([rolle, jobs]) => {
      const goal = jobs.find(j => j.typ === "goal") || null;
      const workers = jobs.filter(j => j.typ !== "goal");
      return {
        rolle,
        goal,
        workers,
        jobs,
        errCount: jobs.filter(j => j.status === "fehler").length,
        waitCount: jobs.filter(j => j.status === "wartet").length,
        nextRun: jobs.filter(j => j.typ !== "daemon").map(j => j.next).filter(Boolean).sort()[0] || "",
      };
    })
    .sort((a, b) => (b.errCount - a.errCount) || (b.waitCount - a.waitCount) || a.rolle.localeCompare(b.rolle));
}

function renderRegister(){
  const qStat = lastQueueStatus || {};
  const runningJobs = Array.isArray(qStat.running) ? qStat.running : [];
  const areas = liveAreas();
  const totalGoals = areas.filter(a => a.goal).length;
  const totalWorkers = areas.reduce((s, a) => s + a.workers.filter(w => w.typ !== "daemon").length, 0);
  const totalDaemons = areas.reduce((s, a) => s + a.workers.filter(w => w.typ === "daemon").length, 0);
  const runChipHtml = runningJobs.length
    ? `<span class="job-chip" style="border-color:var(--ink)" title="${esc(runningJobs.map(j => `${j.id} (${j.lane || "fast"})`).join(" · "))}">⚙️ ${curLang==="en"?"Running":"Läuft gerade"}: <b>${runningJobs.length}</b> (${esc(runningJobs[0].id)})</span>`
    : "";
  const qErrStyle = qStat.fehler ? 'border-color:var(--red);color:var(--red)' : '';
  const qTip = qStat.fehler
    ? (curLang==="en" ? `${qStat.fehler} failed queue jobs recorded in system/queue_status` : `${qStat.fehler} fehlgeschlagene Queue-Jobs in system/queue_status`)
    : "Queue-Worker Status";
  $("#stage-filters").innerHTML = `
    <span class="job-chip" style="background:var(--ink);color:var(--card);border-color:var(--ink);font-weight:800">${totalGoals} ${curLang==="en"?"Goals":"Goals"} · ${totalWorkers} Worker · ${totalDaemons} Daemon${totalDaemons===1?"":"s"}</span>
    ${runChipHtml}
    <span class="job-chip" style="${qErrStyle}" title="${esc(qTip)}">Queue: <b>${qStat.fehler ? `${esc(qStat.fehler)} RED` : "OK"}</b>${qStat.aktualisiert ? ` (${esc(fmtCardTime(qStat.aktualisiert))})` : ""}</span>
  `;

  const onboardingHtml = totalGoals === 0 ? `
      <div style="padding:14px;background:var(--bg);border:1px dashed var(--ink);display:grid;gap:8px">
        <div style="font-size:15px;font-weight:800">${curLang==="en" ? "🚀 Welcome to your Octo System" : "🚀 Willkommen in deinem Octo-System"}</div>
        <div style="font-size:13px;color:var(--muted);line-height:1.5">
          ${curLang==="en"
            ? "No goals or modules are wired yet. Start a short onboarding talk in chat — Octo will ask about your setup (personal, company, projects…) and propose a tailored starter system."
            : "Noch keine Goals oder Module fest verdrahtet. Starte kurz den Onboarding-Talk im Chat — Octo fragt nach deinem Einsatzbereich (Privat, Firma, Projekte …) und schlägt dir ein passendes Start-System vor."}
        </div>
        <div style="display:flex;gap:8px;flex-wrap:wrap;margin-top:2px">
          <button class="btn small primary" type="button" onclick="startOnboardingTalk()">💬 ${curLang==="en" ? "Start Onboarding Talk" : "Onboarding-Talk starten"}</button>
          <button class="btn small" type="button" onclick="startNewJobChat()">🎯 ${curLang==="en" ? "Add a Goal directly" : "Direkt ein Goal anlegen"}</button>
        </div>
      </div>` : "";

  const visibleAreas = totalGoals > 0
    ? areas.filter(a => !(a.rolle === "General" && !a.goal && a.workers.every(w => w.typ === "daemon")))
    : areas;

  const regEl = $("#register-list");
  const openRegKeys = new Set(
    (regEl && typeof regEl.querySelectorAll === "function")
      ? Array.from(regEl.querySelectorAll("details[open][data-ctx-id]")).map(d => d.dataset.ctxId)
      : []
  );

  if(!visibleAreas.length){
    regEl.innerHTML = onboardingHtml;
    return;
  }

  regEl.innerHTML = onboardingHtml + visibleAreas.map(a => {
    const badgeCls = a.errCount ? "rot" : (a.waitCount ? "gelb" : "gruen");
    const workerCnt = a.workers.filter(w => w.typ !== "daemon").length;
    const daemonCnt = a.workers.filter(w => w.typ === "daemon").length;
    const statusTxt = a.errCount ? `${a.errCount} ${curLang==="en"?"ERROR":"FEHLER"}`
      : (a.waitCount ? `${a.waitCount} ${curLang==="en"?"WAITING":"WARTET"}`
      : (workerCnt > 0 ? `${workerCnt} WORKER` : (a.goal ? (curLang==="en"?"OK":"GRÜN") : (daemonCnt > 0 ? `${daemonCnt} DAEMON${daemonCnt===1?"":"S"}` : "0 WORKER"))));
    const nextLbl = a.nextRun ? a.nextRun.slice(5, 16) : "—";
    const gKey = a.goal ? String(a.goal.job_key || "") : "";
    const areaRunning = gKey ? runningJobs.filter(j => String(j.scope || "") === gKey) : [];
    const runningBadgeHtml = areaRunning.length
      ? `<span class="zone gelb" style="font-size:10px;padding:1px 6px;margin-left:6px" title="${esc(areaRunning.map(j => `${j.id} (${j.lane || "fast"}${j.started_at ? ` · seit ${fmtCardTime(j.started_at)}` : ""})`).join(" · "))}">⚙️ ${curLang==="en"?"Running":"Läuft"}: ${esc(areaRunning[0].id)}${areaRunning.length > 1 ? ` +${areaRunning.length - 1}` : ""}</span>`
      : "";
    const aStat = (gKey && lastAutonomy && lastAutonomy[gKey]) || null;
    const gPol = (gKey && window.__jobRulesMap && window.__jobRulesMap[gKey]) || null;
    const autoBadgeHtml = (() => {
      if(!aStat && !gPol) return "";
      const lRules = (gPol && Array.isArray(gPol.learned_rules)) ? gPol.learned_rules : [];
      const tip = curLang==="en"
        ? "Internal/reversible checks & prep run automatically · External sends, credits & deletions are always 1-Click"
        : "Internes/Rückgängigmachbares läuft automatisch · Externes, Credits & Löschen bleiben immer 1-Klick";
      const ruleChip = lRules.length > 0
        ? ` <span class="zone gruen" style="font-size:10px;padding:1px 5px" title="${esc(curLang==="en"?`${lRules.length} active rules`:`${lRules.length} aktive Regeln`)}">📘 ${lRules.length}</span>`
        : "";
      return `<span class="job-chip" style="font-size:10px;padding:1px 5px" title="${esc(tip)}">🟢 Auto · 🟡 1-Klick</span>${ruleChip}`;
    })();
    const goalPolicyHtml = (() => {
      if(!gPol && !aStat) return "";
      const lRules = (gPol && Array.isArray(gPol.learned_rules)) ? gPol.learned_rules : [];
      const humanClean = Number(aStat?.human_clean ?? 0);
      const modeTxt = curLang==="en"
        ? "Internal & reversible = automatic · External, credits, delete or unclear = always 1-Click"
        : "Intern & rückgängigmachbar = automatisch · Extern, Credits, Löschen oder unklar = immer 1-Klick";
      return `<div style="padding:8px 10px;background:var(--card);border:1px solid var(--line);font-size:12px;display:grid;gap:4px">
        <div><b>GRUNDREGEL:</b> ${esc(modeTxt)}${humanClean ? ` · <span class="role-meta">${humanClean} bestätigte Karten</span>` : ""}</div>
        ${gPol?.auto ? `<div><b>🟢 Läuft automatisch:</b> ${esc(gPol.auto)}</div>` : ""}
        ${gPol?.click ? `<div><b>🟡 Immer 1-Klick:</b> ${esc(gPol.click)}</div>` : ""}
        ${(gPol?.sources && gPol.sources.length) ? `<div><b>Quellen:</b> <code>${esc(gPol.sources.join(" · "))}</code></div>` : ""}
        ${lRules.length ? `<div><b>Aktive Regeln (${lRules.length}):</b><ul style="margin:3px 0 0 16px;padding:0">${lRules.map(r => `<li><b>WENN:</b> ${esc(r.when)} → <b>DANN:</b> ${esc(r.then)}</li>`).join("")}</ul></div>` : ""}
      </div>`;
    })();
    const goalLine = a.goal
      ? `<div style="margin-top:4px;font-size:12.5px;color:var(--fg)"><b>${esc(a.goal.titel || "")}</b> <span style="color:var(--muted)">— ${esc(a.goal.zweck || "")}</span></div>`
      : "";
    const failedWorkers = a.workers.filter(w => w.status === "fehler");
    const workerErrSummaryHtml = failedWorkers.length
      ? failedWorkers.map(w => `<div style="margin-top:3px;font-size:12px;color:var(--red)"><b>⚠️ ${esc(w.titel || w.id)}</b>${w.zweck ? ` — ${esc(w.zweck)}` : ""}</div>`).join("")
      : "";
    const goalTraceHtml = (() => {
      if(!a.goal) return "";
      const g = a.goal;
      const ph = String(g.phase || "idle_green");
      const phaseMap = {
        setup_pending: "🛠️ Einrichtung offen",
        idle_green: "🟢 GRÜN (ruht)",
        checking: "🔍 Prüft Verifier…",
        thinking: "🧠 Denkt nach…",
        searching: "🌐 Sucht Infos…",
        editing: "✏️ Ändert Code…",
        testing: "🧪 Führt Test aus…",
        working: "🔵 Arbeitet…",
        scheduled: "⏳ Geplant in Queue",
        needs_owner: "🟡 Wartet auf 1-Klick",
        retrying: "🔴 Retry läuft",
        stuck: "🔴 STUCK · Klärung nötig",
        escalated: "🔴 Eskaliert (1-Klick)",
        done: "✅ Ziel erreicht",
      };
      const phLbl = phaseMap[ph] || ph;
      const iterLbl = g.iteration ? ` · Iteration ${Number(g.iteration)}` : "";
      const files = Array.isArray(g.changed_files) ? g.changed_files : [];
      const testSt = String(g.test_status || "none");
      const codePill = (g.code_changed || files.length || testSt !== "none")
        ? `<div style="font-size:11.5px;display:flex;flex-wrap:wrap;gap:6px;margin-top:4px">`
          + (g.code_changed || files.length ? `<span class="job-chip">✏️ Code geändert${files.length?` (${esc(files.join(", "))})`:""}</span>` : "")
          + (testSt !== "none" ? `<span class="job-chip">🧪 Test: <b>${esc(testSt)}</b></span>` : "")
          + `</div>`
        : "";
      const tr = Array.isArray(g.trace) ? g.trace.slice(-5).reverse() : [];
      const trRows = tr.length
        ? `<div style="margin-top:6px;display:grid;gap:3px;font-family:var(--mono);font-size:11px;color:var(--muted)">`
          + tr.map(s => `<div><span>${esc(fmtCardTime(s.ts))}</span> · <b>${esc(phaseMap[s.phase] || s.phase || "step")}</b> — ${esc(s.msg || "")}</div>`).join("")
          + `</div>`
        : `<div style="margin-top:4px;font-size:11.5px;color:var(--muted)">Live-Verlauf startet beim nächsten Goal-Tick.</div>`;
      return `<div style="padding:8px 10px;background:var(--card);border:1px solid var(--line);font-size:12px">
        <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
          <b>LIVE-GOAL-STATUS: ${esc(phLbl)}${esc(iterLbl)}</b>
          <span class="role-meta">zuletzt: ${esc(g.last ? g.last.slice(11,16) : "—")} · nächster: ${esc(g.next ? g.next.slice(11,16) : "—")}</span>
        </div>
        ${codePill}
        ${trRows}
      </div>`;
    })();
    const rowsHtml = a.workers.map(e => {
      const typ = e.typ === "daemon" ? "🟢 Daemon" : (e.typ === "agy" ? "🤖 KI" : "⚙️ Worker");
      const stCls = e.status === "fehler" ? "rot" : (e.status === "wartet" ? "gelb" : "gruen");
      const timeLbl = e.typ === "daemon" ? `heartbeat: ${esc(e.next ? e.next.slice(11,16) : "—")}` : `nächster: ${esc(e.next ? e.next.slice(11,16) : "—")}`;
      return `<div style="display:flex;align-items:flex-start;justify-content:space-between;gap:8px;border-top:1px solid var(--line);padding-top:6px;font-size:12.5px">
        <div style="min-width:0">
          <div><span class="badge-solid" style="font-size:9.5px;padding:1px 5px;margin-right:4px">${typ}</span><b>${esc(e.titel || e.id)}</b></div>
          ${e.zweck ? `<div style="color:var(--muted);font-size:11.5px;margin-top:2px">${esc(e.zweck)}</div>` : ""}
        </div>
        <div style="text-align:right;flex:none;font-family:var(--mono);font-size:11px;color:var(--muted)">
          <span class="zone ${stCls}" style="font-size:10px;padding:1px 5px">${esc((e.status||"ok").toUpperCase())}</span>
          <div style="margin-top:2px">${timeLbl}</div>
        </div>
      </div>`;
    }).join("");
    const detCtxId = `area-${a.rolle}`;
    return `
      <details class="ctx-clickable" data-ctx-id="${esc(detCtxId)}" ${openRegKeys.has(detCtxId) ? "open" : ""} style="border-top:1px solid var(--line);padding-top:10px">
        <summary style="cursor:pointer;list-style:none">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap">
            <div style="display:flex;align-items:center;gap:6px;min-width:0;flex-wrap:wrap">
              <b style="font-size:14px">${esc(a.rolle)}</b>
              ${autoBadgeHtml}
              ${runningBadgeHtml}
            </div>
            <div style="display:inline-flex;align-items:center;gap:8px;flex:none">
              <span class="role-meta" style="font-size:11px">${curLang==="en"?"next run":"nächster Lauf"}: ${esc(nextLbl)}</span>
              <span class="zone ${badgeCls}">${esc(statusTxt)} ▾</span>
            </div>
          </div>
          ${goalLine}
          ${workerErrSummaryHtml}
        </summary>
        <div style="margin-top:8px;padding:10px 12px;background:var(--bg);border-left:3px solid var(--ink);display:grid;gap:6px">
          ${goalTraceHtml}
          ${goalPolicyHtml}
          ${rowsHtml}
        </div>
      </details>`;
  }).join("");
}

function computeBizKpis(kamp, t){
  const allNums = [];
  (Array.isArray(kamp) ? kamp : []).forEach(c => (c.zahlen||[]).forEach(z => allNums.push({camp: c.name, ...z})));
  const isNum = v => typeof v === "number" && Number.isFinite(v);
  const fmtEur = v => `€${Number(v).toFixed(2).replace(".", ",")}`;
  const revItems = allNums.filter(z => /revenue|umsatz/i.test(z.key||z.label||""));
  const revValid = revItems.filter(z => isNum(z.wert));
  const rev = revValid.length ? fmtEur(revValid.reduce((s, z) => s + z.wert, 0)) : "—";
  const revPrevValid = revItems.filter(z => isNum(z.wert_vormonat));
  const revSub = revPrevValid.length
    ? `${t.rev} · ${t.revPrev || "Vorm."} ${fmtEur(revPrevValid.reduce((s, z) => s + z.wert_vormonat, 0))}`
    : t.rev;
  const revTitle = revValid.length
    ? revValid.map(z => `${z.camp}: ${fmtEur(z.wert)}${z.stand ? ` (${z.stand.slice(0,10)})` : ""}`).join(" · ")
    : (revItems.map(z => z.grund).filter(Boolean).join(" · ") || t.noData || "Keine Daten");
  const convAll = allNums.filter(z => /conversation|repl|gespr/i.test(z.key||z.label||""));
  const convMonthly = convAll.filter(z => /month|monat/i.test(z.zeitraum||""));
  const convPool = convMonthly.length ? convMonthly : convAll;
  const convValid = convPool.filter(z => isNum(z.wert));
  const replies = convValid.length ? String(convValid.reduce((s, z) => s + z.wert, 0)) : "—";
  const repLabel = replies === "1" ? t.replies : t.repliesPl;
  const repTitle = convValid.length
    ? convValid.map(z => `${z.camp}: ${z.wert}${z.stand ? ` (${z.stand.slice(0,10)})` : ""}`).join(" · ")
    : (convPool.map(z => z.grund).filter(Boolean).join(" · ") || t.noData || "Keine Daten");
  return { rev, revSub, revTitle, replies, repLabel, repTitle };
}

async function toggleOctoApp(appId, enable){
  try{
    const r = await fetch("/api/apps/toggle", {
      method: "POST",
      credentials: "same-origin",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({app: appId, enable: !!enable}),
    });
    if(!r.ok){
      const err = await r.json().catch(() => ({}));
      showInstantToast("⚠️ App-Fehler", err.error || ("HTTP " + r.status), "error");
      return;
    }
    await loadAll();
  }catch(e){
    showInstantToast("⚠️ Netzwerkfehler", String(e), "error");
  }
}

async function triggerSystemUpdate(btn){
  if(btn) btn.disabled = true;
  try{
    const r = await fetch("/api/system/update", {
      method: "POST",
      credentials: "same-origin",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({}),
    });
    const data = await r.json().catch(() => ({}));
    if(!r.ok){
      showInstantToast("⚠️ Octo-Update", data.error || ("HTTP " + r.status), "error");
      await loadAll();
      return;
    }
    showInstantToast("⬆️ Octo-Update gestartet", curLang==="en" ? "Pulling core, deploying board & restarting daemons (~1–2 min)…" : "Zieht Core, deployed Board & startet Daemons neu (ca. 1–2 Min.)…", "running");
    await loadAll();
  }catch(e){
    if(btn) btn.disabled = false;
    showInstantToast("⚠️ Netzwerkfehler", String(e), "error");
  }
}

async function loadAll(){
  const normMod = s => String(s || "").toLowerCase().replace(/-/g, "_");
  const boot = await getJson("/api/bootstrap?thread=" + encodeURIComponent(activeThreadId));
  if(!boot || typeof boot !== "object") return;
  const sys = (boot.system && typeof boot.system === "object") ? boot.system : {};
  const meldRaw = boot.meldungen || [];
  const stoppsRaw = boot.stopps || [];
  const boardCfg = boot.board_config || null;
  const threadsDoc = boot.chat_threads || null;
  const activeThreadDoc = boot.active_thread || null;
  const gesch = sys.geschaeft || null;
  const evalsDoc = sys.evals_status || null;
  const schedDoc = sys.zeitplan || null;
  const queueDoc = sys.queue_status || null;
  const autoDoc = sys.autonomy || null;
  const toastDoc = sys.live_toast || null;
  const crmDoc = sys.crm_pipeline || null;
  const svcDoc = sys.services_costs || null;
  const calDoc = sys.content_calendar || null;
  const chatCfg = sys.chat_config || null;
  const rulesDoc = sys.learned_rules || null;
  const jobRulesDoc = sys.job_rules || null;
  const usageDoc = sys.usage || null;
  const usageLimitsDoc = sys.usage_limits || null;
  const connectorsDoc = sys.connectors || null;
  const appsDoc = sys.apps || null;
  const updateDoc = sys.update_status || null;
  if(boardCfg && Array.isArray(boardCfg.enabled_modules)){
    window.__enabledMods = new Set(boardCfg.enabled_modules.map(normMod));
    const mtgBtn = $("#nav-meeting-btn");
    if(mtgBtn) mtgBtn.hidden = !window.__enabledMods.has("meeting");
  }
  if(boardCfg && Array.isArray(boardCfg.stopps) && boardCfg.stopps.length){
    const kd = $("#kill-drawer-btns");
    if(kd){
      kd.innerHTML = boardCfg.stopps.map(s => `<button class="btn small ${s.name==='all'?'danger':''}" type="button" data-stop-name="${esc(s.name)}" data-stop-label="${esc(s.label)}">🛑 ${esc(s.label)}</button>`).join("")
        + `<button class="btn small" type="button" data-close-kill="1">✕</button>`;
    }
  }
  const activeStopps = unwrapList(stoppsRaw).filter(s =>
    s && !s.aufgehoben && s.aktiv !== false && !["aufgehoben", "inactive", "done"].includes(String(s.status || "").toLowerCase())
  );
  const stopBtn = $("#stop-btn");
  if(stopBtn){
    if(activeStopps.length){
      stopBtn.textContent = curLang === "en" ? `⛔ STOPPED (${activeStopps.length})` : `⛔ NOT-AUS AKTIV (${activeStopps.length})`;
      stopBtn.style.background = "var(--red)";
      stopBtn.style.color = "#fff";
    } else {
      stopBtn.textContent = T().stop;
      stopBtn.style.background = "";
      stopBtn.style.color = "";
    }
  }
  const kdAct = $("#kill-drawer-active");
  if(kdAct){
    kdAct.hidden = activeStopps.length === 0;
    kdAct.innerHTML = activeStopps.map(s =>
      `<span class="zone rot" style="font-size:11px">⛔ ${esc(s.name || s.id)}</span>` +
      `<button class="btn small" type="button" style="border-color:var(--green);color:var(--green);font-weight:700" data-release-stop-id="${esc(String(s.id || ""))}" data-release-stop-name="${esc(String(s.name || "all"))}">▶ ${curLang==="en"?"Resume":"Not-Aus aufheben"}</button>`
    ).join("");
  }
  syncChatConfig(chatCfg);
  renderLiveToast(toastDoc);
  lastQueueStatus = queueDoc;
  lastAutonomy = autoDoc;
  window.__jobRulesMap = (jobRulesDoc && jobRulesDoc.jobs) || {};
  lastSchedule = schedDoc;
  window.__usageDoc = usageDoc;
  window.__usageLimitsDoc = usageLimitsDoc || {};
  renderRegister();
  renderSchedule();
  renderUsageSection();

  const meld = unwrapList(meldRaw);
  const openMeld = meld.filter(m => (m.status || "offen") === "offen" && !pendingDismissed.has(m.id));
  const doneMeld = meld
    .filter(m => (m.status && m.status !== "offen") || pendingDismissed.has(m.id))
    .sort((a, b) => String(b.entschieden || b.erstellt || "").localeCompare(String(a.entschieden || a.erstellt || "")))
    .slice(0, 15);

  const totalOpen = openMeld.length;
  $("#open-count").textContent = totalOpen;
  $("#open-count").hidden = totalOpen === 0;

  const activeJobsCount = liveAreas().length;
  const nowStr = new Date().toLocaleTimeString("de-DE", {hour:"2-digit", minute:"2-digit"});
  const t = T();
  $("#last-sync").textContent = `Sync: ${nowStr}`;
  const uHl = usageDoc?.headline;
  const uZone = usageDoc?.zone || "green";
  const uDot = uZone === "red" ? "🔴" : (uZone === "yellow" ? "🟡" : "🟢");
  const uEl = $("#hdr-usage");
  if(uEl){
    uEl.className = "sub-chip" + (uZone === "red" ? " accent" : "");
    const emptyLbl = curLang === "en" ? "empty in" : "leer in";
    uEl.innerHTML = uHl
      ? (uZone === "red" && uHl.hours_to_empty != null
          ? `${uDot} <b>${emptyLbl} ${esc(fmtHoursLeft(uHl.hours_to_empty))}</b>`
          : `${uDot} <b>${Math.round(Number(uHl.remaining_pct || 0))}%</b>`)
      : `🟢 <b>—</b>`;
  }
  const liveRunning = Array.isArray(queueDoc?.running) ? queueDoc.running : [];
  const runEl = $("#hdr-running");
  if(runEl){
    runEl.hidden = liveRunning.length === 0;
    if(liveRunning.length){
      runEl.title = liveRunning.map(j => `${j.id} [${j.scope || j.lane || "fast"}]`).join(" · ");
      runEl.innerHTML = `<span>⚙️ <b>${liveRunning.length}</b></span><span style="min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(liveRunning[0].id)}</span>`;
    }
  }

  // TAB 1: AKTIONEN / ACTIONS
  if(!totalOpen){
    $("#cards-wrap").innerHTML = renderInboxEmptyHtml(activeJobsCount);
  } else {
    const htmlMeld = openMeld.map(m => {
      const kObj = m.karte || {};
      const txt = kObj.text || m.details || m.text || m.inhalt || "";
      const vorschlag = m.vorschlag && m.vorschlag !== txt ? m.vorschlag : "";
      const warum = kObj.warum || "";
      const haengt = kObj.haengt_daran || "";
      const k = Array.isArray(kObj.knoepfe) && kObj.knoepfe.length ? kObj.knoepfe : ["ja", "nein"];
      const isPromo = m.quelle === "autonomy-promo" && String(m.id || "").startsWith("promo-");
      const needsPasskey = !isPromo && Boolean(kObj.signiert || m.signiert);
      const isAlarm = m.quelle === "dead-mans-switch" || /^ALARM\b/i.test(m.thema || "");
      const isManual = !isAlarm && (m.braucht === "owner_action" || m.braucht === "hand" || String(m.braucht || "").endsWith("_tut") || /kannst nur du|nur du kannst/i.test(txt + " " + warum));
      const ts = fmtCardTime(m.erstellt);
      const draftTxt = (kObj.draft || "").trim();
      const bildUrl = kObj.bild_url || kObj.bild || "";
      const videoUrl = kObj.video_url || kObj.video || (/\.(mp4|webm|mov)(\?.*)?$/i.test(bildUrl) ? bildUrl : "");
      const safeMediaUrl = u => (/^(https:\/\/|\/(?!\/))/i.test(String(u || "").trim()) ? String(u).trim() : "");
      const bilderList = Array.isArray(kObj.bilder) && kObj.bilder.length
        ? kObj.bilder.map(b => (typeof b === "string" ? {url: b, filename: ""} : (b && typeof b === "object" ? {url: b.url || "", filename: b.filename || ""} : null)))
            .filter(b => b && safeMediaUrl(b.url))
        : (safeMediaUrl(bildUrl) ? [{url: safeMediaUrl(bildUrl), filename: ""}] : []);
      const mediaPreviewHtml = videoUrl
        ? `<div class="preview-box" style="padding:8px;text-align:center;max-height:none;overflow:visible"><video controls playsinline preload="metadata" onclick="event.stopPropagation()" ${bildUrl && bildUrl !== videoUrl ? `poster="${esc(bildUrl)}"` : ""} src="${esc(videoUrl)}" style="max-width:100%;max-height:420px;border:1px solid var(--line);border-radius:4px;background:#000"></video></div>`
        : (bilderList.length
            ? `<div class="preview-box" style="padding:8px;display:flex;flex-wrap:wrap;gap:8px;justify-content:center;max-height:none;overflow:visible">${bilderList.map(b => `<img src="${esc(safeMediaUrl(b.url))}" alt="${esc(b.filename || "Visual")}" title="${esc(b.filename || "")}" style="max-width:100%;max-height:340px;object-fit:contain;border:1px solid var(--line);border-radius:4px">`).join("")}</div>`
            : "");
      const customLabels = kObj.button_labels || {};
      const e2e = cardE2EInfo(m, isManual, isAlarm);
      const baObj = (kObj.button_actions && typeof kObj.button_actions === "object")
        ? kObj.button_actions
        : (m.button_actions && typeof m.button_actions === "object" ? m.button_actions : null);
      const hasButtonActions = Boolean(baObj && Object.keys(baObj).length);
      const discussLabel = hasButtonActions
        ? (curLang==="en" ? "💬 Discuss / other plan" : "💬 Im Chat besprechen (anderer Plan)")
        : (curLang==="en" ? "💬 Chat" : "💬 Im Chat besprechen");
      const discussBtn = `<button type="button" class="btn" data-discuss-id="${esc(m.id)}">${discussLabel}</button>`;
      const hasExplicitRule = Boolean(m.save_rule === true || kObj.rule_when || m.rule_when);
      const isTriage = !isAlarm && !draftTxt && !hasButtonActions && ((m.id || "").startsWith("mail-train-") || (m.arm || "").toLowerCase() === "mail") && (m.save_rule !== false || hasExplicitRule);
      const isDraft = !isAlarm && Boolean(draftTxt);
      const proofObj = (kObj.proof && typeof kObj.proof === "object") ? kObj.proof : null;
      const safeProofUrl = u => (/^(https:\/\/|\/)/i.test(String(u || "").trim()) ? String(u).trim() : "");
      const proofHtml = proofObj ? (() => {
        const pType = String(proofObj.type || "summary").toUpperCase();
        const pCmd = String(proofObj.command || proofObj.check || "").trim();
        const pBefore = String(proofObj.before || "").trim();
        const pAfter = String(proofObj.after || "").trim();
        const pOut = String(proofObj.output || proofObj.summary || proofObj.text || "").trim();
        const pImg = safeProofUrl(proofObj.bild || (/\.(png|jpe?g|webp|gif)(\?.*)?$/i.test(String(proofObj.artifact_url || "")) ? proofObj.artifact_url : ""));
        const pLink = safeProofUrl(proofObj.link || proofObj.artifact_url || "");
        const pOk = proofObj.passed === false ? "🔴" : "🟢";
        return `
          <details class="preview-box" style="margin:6px 0;padding:8px 10px;border-left:3px solid var(--green)" onclick="event.stopPropagation()">
            <summary style="cursor:pointer;font-family:var(--mono);font-size:11.5px;font-weight:700">${pOk} Beweis / Proof (${esc(pType)})${pCmd ? ` · ${esc(pCmd.slice(0, 60))}` : ""}</summary>
            <div style="margin-top:8px;display:flex;flex-direction:column;gap:6px;font-size:12px">
              ${pCmd ? `<div style="font-family:var(--mono);color:var(--muted)"><b>Check:</b> ${esc(pCmd)}</div>` : ""}
              ${(pBefore || pAfter) ? `<div style="display:grid;grid-template-columns:1fr 1fr;gap:8px;font-family:var(--mono);font-size:11.5px"><div><b>Vorher:</b><pre style="margin:4px 0 0;white-space:pre-wrap;background:var(--bg);padding:6px;border:1px solid var(--line)">${esc(pBefore || "—")}</pre></div><div><b>Nachher:</b><pre style="margin:4px 0 0;white-space:pre-wrap;background:var(--bg);padding:6px;border:1px solid var(--line)">${esc(pAfter || "—")}</pre></div></div>` : ""}
              ${pOut ? `<pre style="margin:0;white-space:pre-wrap;font-family:var(--mono);font-size:11.5px;background:var(--bg);padding:6px;border:1px solid var(--line)">${esc(pOut.slice(0, 1200))}</pre>` : ""}
              ${pImg ? `<img src="${esc(pImg)}" alt="Proof" style="max-width:100%;max-height:260px;object-fit:contain;border:1px solid var(--line);border-radius:4px">` : ""}
              ${pLink ? `<a href="${esc(pLink)}" target="_blank" rel="noopener noreferrer" style="font-family:var(--mono);font-size:11.5px">🔗 Artefakt öffnen</a>` : ""}
            </div>
          </details>`;
      })() : "";
      const criticObj = (m.gate_critic && typeof m.gate_critic === "object") ? m.gate_critic : null;
      const criticHtml = criticObj ? (() => {
        const cv = String(criticObj.verdict || "SKIP").toUpperCase();
        const cCls = cv === "PASS" ? "gruen" : (cv === "BLOCK" ? "rot" : "gelb");
        const cIcon = cv === "PASS" ? "🟢" : (cv === "BLOCK" ? "🔴" : "🟡");
        return `<div style="font-family:var(--mono);font-size:11px;display:flex;align-items:center;gap:6px;flex-wrap:wrap"><span class="zone ${cCls}">${cIcon} Critic (${esc(criticObj.critic_model || "2nd-model")}): ${esc(cv)}</span><span style="color:var(--muted)">${esc(String(criticObj.reason || "").slice(0, 140))}</span></div>`;
      })() : "";
      const clarityStripHtml = (() => {
        const en = curLang === "en";
        const notes = [];
        const atts = Array.isArray(m.mail_attachments) ? m.mail_attachments : [];
        const pdfStatusMap = {
          read: en ? "read" : "gelesen",
          unreadable_scan: en ? "unreadable (scan/image)" : "nicht lesbar (Scan/Bild)",
          too_large: en ? "skipped (>5 MB)" : "übersprungen (>5 MB)",
          pages_truncated: en ? "partially read (>5 pages)" : "nur teilweise gelesen (>5 Seiten)",
          truncated: en ? "partially read (long text)" : "nur teilweise gelesen (langer Text)",
          limit_exceeded: en ? "skipped (limit)" : "übersprungen (Limit)",
          download_failed: en ? "download failed" : "Download fehlgeschlagen",
          pdftotext_unavailable: en ? "pdftotext missing" : "pdftotext fehlt",
          extract_error: en ? "could not extract" : "Auslesen fehlgeschlagen",
        };
        const pdfs = atts.filter(a => a && typeof a === "object" && (/\.pdf$/i.test(String(a.filename || "")) || /pdf/i.test(String(a.mimeType || ""))));
        pdfs.forEach(p => {
          const st = String(p.pdf_status || "").trim();
          const fn = String(p.filename || "PDF").slice(0, 60);
          if(st === "read"){
            notes.push(`<span class="zone gruen" style="font-size:10.5px">📎 PDF ${esc(pdfStatusMap.read)}: ${esc(fn)}</span>`);
          } else {
            const reasonTxt = Object.prototype.hasOwnProperty.call(pdfStatusMap, st)
              ? pdfStatusMap[st]
              : (en ? "not extracted" : "nicht ausgelesen");
            notes.push(`<span class="zone gelb" style="font-size:10.5px">⚠️ PDF ${esc(reasonTxt)}: ${esc(fn)}</span>`);
          }
        });
        const cleanWarum = String(warum || "").trim();
        if(cleanWarum){
          notes.push(`<span style="font-family:var(--mono);font-size:11px;color:var(--muted)"><b>${en ? "Why 1-Click:" : "Grund für Karte:"}</b> ${esc(cleanWarum.slice(0, 180))}</span>`);
        }
        if(!notes.length) return "";
        return `<div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;padding:5px 8px;background:var(--bg);border-left:3px solid var(--line)">${notes.join("")}</div>`;
      })();

      // TYPE 1: CLEAN MAIL-TRIAGE / RULE CARD (WENN -> DANN directly editable, zero contradictions)
      if(isTriage){
        const mIn = txt.match(/Eingang:\s*([^\n]+)/i);
        const mKern = txt.match(/Kernaussage:\s*([^\n]+)/i);
        const mVor = txt.match(/Mein Vorschlag:\s*([^\n]+)/i);
        const senderLine = mIn ? mIn[1].trim() : "";
        const summaryLine = mKern ? mKern[1].trim() : (!mIn ? txt.slice(0, 220) : "");
        let defaultThen = (kObj.rule_then || (mVor ? mVor[1].trim() : "") || vorschlag || "").replace(/\s*Soll ich solche Mails.*$/i, "").trim();
        if(!defaultThen) defaultThen = "In Inbox lassen & melden";
        const defaultWhen = kObj.rule_when || m.thema || "Ähnliche E-Mail";
        const confirmCode = k[0] || "ja";
        const rejectCode = k[1] || "nein";
        const isNewSit = /unbekannt|neu|erstmalig|first time/i.test(warum + " " + (m.thema || ""));
        const streakBadge = isNewSit
          ? `<span class="zone gelb">🚩 Neu — ab Klick #1 aktiv</span>`
          : `<span class="zone gruen">📘 1-Klick-Regel (sofort aktiv)</span>`;
        return `
        <article class="card ctx-clickable" data-ctx-id="${esc(m.id)}" data-ctx-thema="${esc(m.thema||m.id)}" data-card-kind="triage" data-new-situation="${isNewSit?'1':'0'}" data-autonomy-key="${esc(e2e.key)}" data-autonomy-label="${esc(e2e.label)}">
          <div class="card-head">
            <div class="card-meta-left">
              <span class="badge-solid">MAIL-TRIAGE</span>
              ${streakBadge}
              <span class="role-meta">${esc(ts)}</span>
            </div>
            <span class="zone">${isNewSit?'Neue Situation':'1-Klick-Regel'}</span>
          </div>
          <h2>${esc(m.thema || m.id)}</h2>
          ${clarityStripHtml}
          ${senderLine ? `<div style="font-family:var(--mono);font-size:12px;color:var(--muted)">✉️ ${esc(senderLine)}</div>` : ""}
          ${summaryLine ? `<div class="chat-md card-md">${renderChatMd(summaryLine)}</div>` : ""}
          <div class="rule-box">
            <div class="rule-row"><span class="rule-tag">WENN</span><span style="font-weight:700">${esc(defaultWhen)}</span></div>
            <div class="rule-row" style="align-items:flex-start">
              <span class="rule-tag then" style="margin-top:6px">DANN</span>
              <textarea rows="2" class="rule-input" id="rule-${esc(m.id)}" data-rule-when="${esc(defaultWhen)}" data-orig="${esc(defaultThen)}" data-dirty="0" data-ok-btn="ok-${esc(m.id)}" placeholder="Was soll ab dem nächsten Mal passieren?">${esc(defaultThen)}</textarea>
            </div>
          </div>
          <div class="actions">
            <button type="button" class="btn confirm" id="ok-${esc(m.id)}" data-decide-id="${esc(m.id)}" data-decide-code="${esc(confirmCode)}">✓ So machen &amp; Regel merken</button>
            <button type="button" class="btn" data-decide-id="${esc(m.id)}" data-decide-code="${esc(rejectCode)}">✗ Ablehnen</button>
            ${discussBtn}
          </div>
        </article>`;
      }

      // TYPE 2: EDITABLE DRAFT CARD (Sales mail, LinkedIn DM/post — style feedback ONLY here)
      if(isDraft){
        const draftLabel = curLang==="en" ? "✍️ Editable Draft (edits train your voice)" : "✍️ Entwurf (direkt editierbar — Änderungen trainieren deinen Stil)";
        const copyDraftBtn = `<button type="button" class="btn" style="padding:3px 8px;font-size:11.5px" data-copy-draft="${esc(m.id)}">${curLang==="en"?"📋 Copy":"📋 Kopieren"}</button>`;
      const isNoDismiss = Boolean(m.no_dismiss || kObj.no_dismiss || m.stuck_goal);
      const isExecPlanCard = Boolean(baObj && baObj.ja && String(baObj.ja.type || "").toLowerCase() === "execute_plan");
      const hasDismissCode = k.some(c => ["verwerfen", "dismiss", "nein", "skip"].includes(String(c || "").toLowerCase()));
      const dismissFallbackBtn = (isExecPlanCard && !hasDismissCode && !isNoDismiss)
        ? `<button type="button" class="btn" data-decide-id="${esc(m.id)}" data-decide-code="verwerfen">${curLang==="en" ? "✕ Dismiss / Done" : "✕ Verwerfen / Erledigt"}</button>`
        : "";
      const baseCodes = isNoDismiss ? k.filter(c => !["verwerfen", "dismiss", "quittieren", "nein", "skip", "reject", "ignore", "ablehnen", "cancel", "no", "verstanden", "ok", "gesehen"].includes(String(c || "").toLowerCase())) : k;
      const effCodes = needsPasskey ? baseCodes.filter(c => ["nein", "skip", "ignore", "ablehnen", "cancel", "no", "verwerfen", "dismiss"].includes(String(c || "").toLowerCase())) : baseCodes;
      const actionBtns = effCodes.map((code, idx) => `<button type="button" class="btn ${(!needsPasskey && idx===0)?'confirm':''}" data-decide-id="${esc(m.id)}" data-decide-code="${esc(code)}">${esc(customLabels[code] || btnLabel(code, isManual))}</button>`).join("") + dismissFallbackBtn + discussBtn;
        const draftRows = Math.min(32, Math.max(7, draftTxt.split("\n").reduce((acc, ln) => acc + Math.max(1, Math.ceil(ln.length / 72)), 0) + 1));
        return `
        <article class="card ctx-clickable" data-ctx-id="${esc(m.id)}" data-ctx-thema="${esc(m.thema||m.id)}" data-card-kind="draft" data-autonomy-key="${esc(e2e.key)}" data-autonomy-label="${esc(e2e.label)}">
          <div class="card-head">
            <div class="card-meta-left">
              <span class="badge-solid">${esc(m.arm || "OCTO")}</span>
              <span class="zone gruen">✍️ ENTWURF</span>
              <span class="role-meta">${esc(ts)}</span>
            </div>
            <span class="zone ${needsPasskey?'gelb':'gruen'}">${needsPasskey?'🔒 Signiert (CLI)':'Text prüfen'}</span>
          </div>
          <h2>${esc(m.thema || m.id)}</h2>
          ${clarityStripHtml}
          ${mediaPreviewHtml}
          ${txt ? `<div class="chat-md card-md-muted">${renderChatMd(txt)}</div>` : ""}
          ${proofHtml}
          ${criticHtml}
          <div class="preview-box" style="border-color:var(--fg);max-height:none;overflow:visible"><div class="preview-label" style="display:flex;justify-content:space-between;align-items:center;gap:8px"><span>${draftLabel}</span>${copyDraftBtn}</div><textarea id="draft-${esc(m.id)}" data-dirty="0" oninput="this.dataset.dirty='1'" rows="${draftRows}" style="width:100%;box-sizing:border-box;border:1px solid var(--line);background:var(--card);color:var(--fg);padding:10px;font-family:inherit;font-size:13.5px;line-height:1.5;resize:vertical">${esc(draftTxt)}</textarea></div>
          <div style="font-family:var(--mono);font-size:11.5px;padding:6px 9px;background:var(--bg);border-left:3px solid ${cardEffectSummary(m).hasAction?'var(--green)':'var(--yellow)'}"><b>Wirkung bei Klick:</b> ${esc(cardEffectSummary(m).text)}</div>
          <input type="text" id="note-${esc(m.id)}" data-dirty="0" oninput="this.dataset.dirty='1'" placeholder="Optional: Stil-Feedback (z. B. kürzer, direkter)…" style="width:100%;border:1px solid var(--line);background:var(--bg);color:var(--fg);padding:8px 10px;font-size:13px">
          <div class="actions">${actionBtns}</div>
        </article>`;
      }

      // TYPE 3: ONE-OFF DECISION / ALARM CARD (crisp, zero style-rule noise)
      const isStuckCard = Boolean(m.stuck_goal || m.no_dismiss || kObj.no_dismiss);
      const whoBadge = isStuckCard
        ? (curLang==="en" ? "🔴 STUCK · ACTION NEEDED" : "🔴 STUCK · KLÄRUNG NÖTIG")
        : isAlarm
          ? (curLang==="en" ? "⚠️ SYSTEM ALERT" : "⚠️ ALARM")
          : isManual
            ? (curLang==="en" ? "👤 MANUAL STEP" : "👤 DU HANDELST")
            : (curLang==="en" ? "🤖 AGENT EXECUTES" : "🤖 AGENT FÜHRT AUS");
      const badgeCls = (isStuckCard || isAlarm) ? "rot" : (isManual ? "gelb" : "gruen");
      const baRuleSpec = baObj ? Object.values(baObj).find(s => s && typeof s === "object" && s.learn_rule) : null;
      const lrObj = (baRuleSpec && typeof baRuleSpec.learn_rule === "object") ? baRuleSpec.learn_rule : {};
      const hasRuleBox = !isAlarm && Boolean(kObj.rule_when || kObj.rule_then || baRuleSpec);
      const decRuleWhen = String(kObj.rule_when || lrObj.when || m.thema || "Ähnlicher Fall").trim();
      const decRuleThen = String(kObj.rule_then || lrObj.then || vorschlag || "").trim();
      const ruleBoxHtml = hasRuleBox ? `
          <div class="rule-box">
            <div class="rule-row"><span class="rule-tag">WENN</span><span style="font-weight:700">${esc(decRuleWhen)}</span></div>
            <div class="rule-row" style="align-items:flex-start">
              <span class="rule-tag then" style="margin-top:6px">DANN</span>
              <textarea rows="2" class="rule-input" id="rule-${esc(m.id)}" data-rule-when="${esc(decRuleWhen)}" data-orig="${esc(decRuleThen)}" data-dirty="0" placeholder="Regel gilt sofort ab Klick #1…">${esc(decRuleThen)}</textarea>
            </div>
          </div>` : "";
      const isNoDismiss = Boolean(m.no_dismiss || kObj.no_dismiss || m.stuck_goal);
      const isExecPlanCard = Boolean(baObj && baObj.ja && String(baObj.ja.type || "").toLowerCase() === "execute_plan");
      const hasDismissCode = k.some(c => ["verwerfen", "dismiss", "nein", "skip"].includes(String(c || "").toLowerCase()));
      const dismissFallbackBtn = (isExecPlanCard && !hasDismissCode && !isNoDismiss)
        ? `<button type="button" class="btn" data-decide-id="${esc(m.id)}" data-decide-code="verwerfen">${curLang==="en" ? "✕ Dismiss / Done" : "✕ Verwerfen / Erledigt"}</button>`
        : "";
      const baseCodes = isNoDismiss ? k.filter(c => !["verwerfen", "dismiss", "quittieren", "nein", "skip", "reject", "ignore", "ablehnen", "cancel", "no", "verstanden", "ok", "gesehen"].includes(String(c || "").toLowerCase())) : k;
      const effCodes = needsPasskey ? baseCodes.filter(c => ["nein", "skip", "ignore", "ablehnen", "cancel", "no", "verwerfen", "dismiss"].includes(String(c || "").toLowerCase())) : baseCodes;
      const actionBtns = effCodes.map((code, idx) => `<button type="button" class="btn ${(!needsPasskey && idx===0)?'confirm':''}" data-decide-id="${esc(m.id)}" data-decide-code="${esc(code)}">${esc(customLabels[code] || btnLabel(code, isManual))}</button>`).join("") + dismissFallbackBtn + discussBtn;
      return `
        <article class="card ctx-clickable ${isAlarm?'alarm':''}" data-ctx-id="${esc(m.id)}" data-ctx-thema="${esc(m.thema||m.id)}" data-card-kind="${isAlarm?'alarm':'decision'}" data-autonomy-key="${esc(e2e.key)}" data-autonomy-label="${esc(e2e.label)}">
          <div class="card-head">
            <div class="card-meta-left">
              <span class="badge-solid">${esc(m.arm || "OCTO")}</span>
              <span class="zone ${badgeCls}">${esc(whoBadge)}</span>
              ${hasRuleBox ? `<span class="zone gruen">📘 Ab Klick #1</span>` : ""}
              <span class="role-meta">${esc(ts)}</span>
            </div>
            <span class="zone ${needsPasskey?'gelb':(isAlarm?'rot':'gruen')}">${needsPasskey?'🔒 Signiert (CLI)':(isAlarm?'Alarm':'Entscheidung')}</span>
          </div>
          <h2>${esc(m.thema || m.id)}</h2>
          ${clarityStripHtml}
          ${vorschlag ? `<div class="chat-md card-md-vorschlag">${renderChatMd(vorschlag)}</div>` : ""}
          ${mediaPreviewHtml}
          ${txt ? `<div class="preview-box chat-md">${renderChatMd(txt)}</div>` : ""}
          ${proofHtml}
          ${criticHtml}
          ${ruleBoxHtml}
          <div style="font-family:var(--mono);font-size:11.5px;padding:6px 9px;background:var(--bg);border-left:3px solid ${cardEffectSummary(m).hasAction?'var(--green)':'var(--yellow)'}"><b>Wirkung bei Klick:</b> ${esc(cardEffectSummary(m).text)}</div>
          ${(hasButtonActions || hasRuleBox) ? "" : `<input type="text" id="note-${esc(m.id)}" data-dirty="0" oninput="this.dataset.dirty='1'" placeholder="Optional: kurze Notiz…" style="width:100%;border:1px solid var(--line);background:var(--bg);color:var(--fg);padding:8px 10px;font-size:13px">`}
          <div class="actions">${actionBtns}</div>
        </article>`;
    });
    const savedDirty = {};
    document.querySelectorAll('[data-dirty="1"]').forEach(el => { if(el.id) savedDirty[el.id] = el.value; });
    window.__savedDirtySnapshot = savedDirty;
    $("#cards-wrap").innerHTML = renderCardFilterBar(htmlMeld.length) + htmlMeld.join("");
    applyCardKindFilter();
    Object.entries(savedDirty).forEach(([id, val]) => {
      const el = document.getElementById(id);
      if(el){ el.value = val; el.dataset.dirty = "1"; }
    });
  }

  $("#done-count").textContent = doneMeld.length;
  $("#done-list").innerHTML = doneMeld.map(d => {
    const ar = String(d.applied_result || "");
    const receipt = !d.applied
      ? `<span class="zone" style="font-size:10px">⏳ wartet auf Worker</span>`
      : (/err|fail|block|reject/i.test(ar)
        ? `<span class="zone rot" style="font-size:10px">❌ ${esc(ar.slice(0, 55))}</span>`
        : ((ar === "logged" || ar.includes("noop_no_action"))
          ? `<span class="zone gelb" style="font-size:10px">⚠️ Keine Aktion (${esc(ar.slice(0, 40))})</span>`
          : `<span class="zone gruen" style="font-size:10px">✓ ${esc(ar.slice(0, 55))}</span>`));
    return `<div class="ctx-clickable" data-ctx-id="done-${esc(d.id)}" data-ctx-thema="Erledigt (${esc(d.arm||"")}): ${esc(d.thema||d.id)}" data-ctx-details="Ergebnis: ${esc(d.ergebnis||d.status)} | Quittung: ${esc(ar||"offen")} | Notiz: ${esc(d.notiz||"")}"><span class="t">${esc((d.entschieden||d.erstellt||"").slice(5,16).replace("T"," "))}</span><span><b>${esc(d.arm||"")}:</b> ${esc(d.thema||d.id)} (${esc(d.ergebnis||d.status)}) ${receipt}</span></div>`;
  }).join("") || "<div>Noch keine Einträge.</div>";

  // TAB 2: GOALS & OPTIONAL MODULES (opt-in via enabled_modules — default empty on fresh OSS instances)
  const enabledMods = new Set(Array.isArray(boardCfg?.enabled_modules) ? boardCfg.enabled_modules : []);
  const kamp = gesch?.kampagnen || [];
  const { rev, revSub, revTitle, replies, repLabel, repTitle } = computeBizKpis(kamp, t);
  const fixMatch = svcDoc && typeof svcDoc.total_net_mo === "string" ? svcDoc.total_net_mo.match(/€[\d.,]+/) : null;
  const realFixMo = (svcDoc && svcDoc.total_monthly_net != null)
    ? `€${Number(svcDoc.total_monthly_net).toFixed(2).replace(".", ",")}`
    : (fixMatch ? fixMatch[0] : "—");
  const u7 = usageDoc?.totals?.["7d"];
  const agentBilled7 = u7 ? Number(u7.usd_billed || 0) : 0;
  const agentEquiv7 = u7 ? Number(u7.usd_equiv || 0) : 0;
  const agentCostTxt = agentBilled7 > 0 ? `$${agentBilled7.toFixed(2)}` : "$0";
  const agentCostSub = agentBilled7 > 0
    ? t.agentCost7d
    : (curLang==="en" ? `${t.agentCost7d} · plan incl.` : `${t.agentCost7d} · im Abo`);
  const agentCostTip = u7
    ? `${curLang==="en"?"Click for model breakdown & quota forecast":"Klick für Modell-Aufschlüsselung & Kontingent"} · API-Wert: $${agentEquiv7.toFixed(0)}`
    : "";

  const hasAnyBizData = enabledMods.has("kpis") && Boolean(kamp.length || (svcDoc && svcDoc.services && svcDoc.services.length) || u7);
  if($("#biz-kpis")){
    $("#biz-kpis").hidden = !hasAnyBizData;
    $("#biz-kpis").innerHTML = hasAnyBizData ? `
      <div class="kpi-box" title="${esc(revTitle)}"><b>${esc(rev)}</b><small>${esc(revSub)}</small></div>
      <div class="kpi-box" onclick="openUsageRadar()" title="${esc(agentCostTip)}"><b>${esc(agentCostTxt)}</b><small>${esc(agentCostSub)}</small></div>
      <div class="kpi-box"><b>${esc(realFixMo)}</b><small>${esc(t.costMo)}</small></div>
      <div class="kpi-box" title="${esc(repTitle)}"><b>${esc(replies)}</b><small>${esc(repLabel)}</small></div>
    ` : "";
  }

  const bizCards = enabledMods.has("campaigns") ? kamp.map((c, ci) => {
    const metrics = (c.zahlen||[]).map(z => `${z.kurz||z.label}: ${z.wert!=null?z.wert:"—"}${z.ziel!=null?'/'+z.ziel:''}`).join(", ");
    return `
    <div class="role-card ctx-clickable" data-ctx-id="camp-${ci}" data-ctx-thema="${esc("Projekt: " + (c.name||""))}" data-ctx-details="${esc("Owner: " + (c.owner||"") + " | Zahlen: " + metrics)}">
      <div class="role-top"><b>${esc(c.name)}</b><span class="role-meta">${esc(c.owner||"")}</span></div>
      <div class="jobs-list">
        ${(c.zahlen||[]).map(z => {
          const valTxt = z.wert != null ? String(z.wert) : "—";
          const tip = z.grund || (z.stand ? `Stand: ${z.stand.slice(0,10)}` : "");
          return `<span class="job-chip" title="${esc(tip)}">${esc(z.kurz||z.label)}: <b>${esc(valTxt)}</b>${z.ziel!=null?`/${esc(z.ziel)}`:""}</span>`;
        }).join("")}
      </div>
    </div>`;
  }) : [];
  if($("#sec-campaigns")) $("#sec-campaigns").hidden = bizCards.length === 0;
  if($("#sum-campaigns")) $("#sum-campaigns").textContent = bizCards.length ? `· ${bizCards.length}` : "";
  $("#campaigns-wrap").innerHTML = bizCards.join("");

  // Optional Module: Content Calendar (enabled_modules: ["content-calendar"])
  window.__calDoc = calDoc;
  const calWrap = $("#content-cal-wrap");
  if(calWrap){
    const posts = (enabledMods.has("content-calendar") && calDoc && Array.isArray(calDoc.posts)) ? calDoc.posts : [];
    const activePosts = posts.filter(p => (p.status || "") !== "withdrawn");
    if($("#sec-cal")) $("#sec-cal").hidden = activePosts.length === 0;
    if($("#sum-cal")) $("#sum-cal").textContent = activePosts.length ? `· ${activePosts.length} geplant` : "";
    if(!activePosts.length){
      calWrap.innerHTML = "";
    } else {
      const openCalKeys = new Set(Array.from(calWrap.querySelectorAll("details[open][data-det-key]")).map(d => d.dataset.detKey));
      const calDirty = {};
      calWrap.querySelectorAll('[data-dirty="1"]').forEach(el => { if(el.id) calDirty[el.id] = el.value; });
      const cRows = activePosts.map(p => {
        const cls = p.status==="ready"||p.status==="buffer" ? "gruen" : (p.status==="review" ? "gelb" : "");
        const detKey = `cal-${p.id}`;
        return `<details data-det-key="${esc(detKey)}" ${openCalKeys.has(detKey) ? "open" : ""} style="border-top:1px solid var(--line);padding:8px 2px">
          <summary style="cursor:pointer;display:flex;align-items:center;justify-content:space-between;gap:8px;font-size:12.5px;list-style:none">
            <span><b style="font-family:var(--mono)">${esc(p.date||"—")}</b> · <span class="badge-solid" style="font-size:10px">${esc((p.channel||"post").toUpperCase())}</span> <b>${esc(p.title||p.id)}</b></span>
            <span class="zone ${cls}" style="font-size:10.5px">${esc(p.status||"review")}</span>
          </summary>
          <div style="margin-top:8px;display:grid;gap:8px">
            ${p.image_url ? `<div style="text-align:center;background:var(--bg);border:1px solid var(--line);padding:8px"><img src="${esc(p.image_url)}" alt="Post-Visual" style="max-width:100%;max-height:280px;object-fit:contain;border-radius:4px"></div>` : ""}
            <textarea id="cal-body-${esc(p.id)}" data-dirty="0" oninput="this.dataset.dirty='1'" rows="8" style="width:100%;box-sizing:border-box;border:1px solid var(--ink);background:var(--card);color:var(--fg);padding:9px;font-family:inherit;font-size:13px;line-height:1.45;resize:vertical">${esc(p.body||"")}</textarea>
            <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap">
              <select id="cal-st-${esc(p.id)}" data-dirty="0" onchange="this.dataset.dirty='1'" style="border:1px solid var(--line);background:var(--bg);color:var(--fg);padding:5px 8px;font-size:12px">
                <option value="review" ${p.status==="review"?"selected":""}>review (Entwurf)</option>
                <option value="ready" ${p.status==="ready"?"selected":""}>ready (Freigegeben)</option>
                <option value="hold" ${p.status==="hold"?"selected":""}>hold (Pausiert)</option>
              </select>
              <div style="display:flex;gap:6px">
                <button type="button" class="btn small" data-copy-cal="${esc(p.id)}">📋 Kopieren</button>
                <button type="button" class="btn small primary" data-save-cal="${esc(p.id)}">💾 Entwurf speichern</button>
              </div>
            </div>
          </div>
        </details>`;
      }).join("");
      calWrap.innerHTML = `
        <div class="role-top"><b>Geplante Beiträge (${activePosts.length})</b><span class="role-meta">Geplant: ${esc(calDoc.in_buffer ?? 0)} · Klick zum Aufklappen &amp; Bearbeiten</span></div>
        <div>${cRows}</div>`;
      Object.entries(calDirty).forEach(([id, val]) => {
        const el = document.getElementById(id);
        if(el){ el.value = val; el.dataset.dirty = "1"; }
      });
    }
  }

  // Optional Module: Paid Services & Fixed Costs (enabled_modules: ["services"])
  const svcWrap = $("#services-wrap");
  if(svcWrap){
    const items = enabledMods.has("services") ? (svcDoc?.services || []) : [];
    if($("#sec-services")) $("#sec-services").hidden = items.length === 0;
    if($("#sum-services")) $("#sum-services").textContent = items.length ? `· ${realFixMo}/Mo (${items.length})` : "";
    if(!items.length){
      svcWrap.innerHTML = "";
    } else {
      const creditsHtml = svcDoc.gcp_credits_note
        ? `<div style="font-size:12px;color:var(--green);background:var(--green-bg);border:1px solid var(--green-border);padding:7px 10px;margin-bottom:6px">${esc(svcDoc.gcp_credits_note)}</div>`
        : "";
      const sRows = items.map((s, si) => {
        const cls = s.status==="aktiv" ? "gruen" : (s.status==="gekündigt" ? "" : "gelb");
        return `<div class="ctx-clickable" data-ctx-id="svc-${si}" style="display:grid;grid-template-columns:1.25fr .65fr .7fr 1.15fr;gap:6px;align-items:center;padding:7px 4px;border-top:1px solid var(--line);font-size:12.5px">
          <div><b>${esc(s.name)}</b><div style="font-size:11px;color:var(--muted)">${esc(s.purpose||"")}</div></div>
          <div><span class="zone ${cls}" style="font-size:10.5px">${esc(s.status||"aktiv")}</span></div>
          <div style="font-family:var(--mono);font-weight:700">${esc(s.cost_mo||"—")}</div>
          <div style="font-size:11.5px;color:var(--muted)">${esc(s.cancellation||"—")}</div>
        </div>`;
      }).join("");
      svcWrap.innerHTML = `
        <div class="role-top"><b>Bezahlte Dienste &amp; Abos</b><span class="role-meta">Stand: ${esc((svcDoc.updated_at||"").slice(0,10))} · Netto-Ziel: ${esc(svcDoc.total_net_mo||"—")}</span></div>
        ${creditsHtml}
        <div>${sRows}</div>`;
    }
  }

  // Optional Module: CRM Pipeline & Contact Timeline (enabled_modules: ["crm"])
  const crmWrap = $("#crm-wrap");
  if(crmWrap){
    const hasCrm = enabledMods.has("crm") && Boolean(crmDoc && Array.isArray(crmDoc.active) && crmDoc.active.length);
    if($("#sec-crm")) $("#sec-crm").hidden = !hasCrm;
    if($("#sum-crm")) $("#sum-crm").textContent = hasCrm
      ? `· ${crmDoc.total_leads||0} Leads${(crmDoc.counts?.Replied > 0) ? ` (${crmDoc.counts.Replied} Antworten)` : ""}`
      : "";
    if(!hasCrm){
      crmWrap.innerHTML = "";
    } else {
      const cnt = crmDoc.counts || {};
      const chips = ["Replied","Messaged","Accepted","Drafted","Invite_Sent","Uncontacted"]
        .filter(k => cnt[k] != null)
        .map(k => `<span class="job-chip">${esc(k)}: <b>${esc(cnt[k])}</b></span>`).join("");
      const fmtD = s => s ? esc(String(s).slice(5,16).replace("T"," ")) : "—";
      const safeUrl = u => {
        const s = String(u || "").trim();
        return (/^https?:\/\//i.test(s) || s.startsWith("/api/blob/")) ? s : "";
      };
      const rows = crmDoc.active.slice(0, 20).map(r => {
        const cls = r.status==="Replied" ? "gruen" : (r.status==="Messaged"||r.status==="Accepted" ? "gelb" : "");
        const su = safeUrl(r.share_url);
        const lnk = su ? ` <a href="${esc(su)}" target="_blank" rel="noopener">🔗 /share</a>` : "";
        return `<div class="ctx-clickable" data-ctx-id="crm-${esc(r.id)}" style="display:grid;grid-template-columns:1.3fr .8fr .85fr .85fr;gap:6px;align-items:center;padding:7px 4px;border-top:1px solid var(--line);font-size:12.5px">
          <div><b>${esc(r.name)}</b> <span style="color:var(--muted)">(${esc(r.company)})</span>${lnk}</div>
          <div><span class="zone ${cls}" style="font-size:10.5px">${esc(r.status)}</span></div>
          <div style="font-family:var(--mono);font-size:11px;color:var(--muted)" title="Kontaktiert">↗ ${fmtD(r.last_outbound_at)}</div>
          <div style="font-family:var(--mono);font-size:11px;color:var(--green)" title="Zurückgemeldet">↙ ${fmtD(r.last_inbound_at)}</div>
        </div>`;
      }).join("");
      crmWrap.innerHTML = `
        <div class="role-top"><b>CRM (${esc(crmDoc.total_leads||0)} Leads)</b><span class="role-meta">↗ Kontaktiert · ↙ Zurückgemeldet</span></div>
        <div class="jobs-list">${chips}</div>
        <div style="margin-top:6px">${rows}</div>`;
    }
  }

  // TAB 3 / SIDEBAR: PARALLEL TASK THREADS + CHAT (server-synced, per-thread fetch)
  const serverThreads = Array.isArray(threadsDoc?.threads) ? threadsDoc.threads : [];
  syncThreadsFromServer(serverThreads);
  const threadMsgs = Array.isArray(activeThreadDoc?.docs) ? activeThreadDoc.docs : [];
  if(activeThreadDoc?.thread_id === activeThreadId){
    threadMsgsCache[activeThreadId] = threadMsgs;
    window.__lastChatMsgs = threadMsgs;
  } else {
    window.__lastChatMsgs = threadMsgsCache[activeThreadId] || [];
  }
  renderThreadBar();
  renderChatLog();
  const archivedBubbles = [];
  (Array.isArray(threadsDoc?.archived) ? threadsDoc.archived : []).forEach(m => {
    const ts = (m.zeit || "").slice(5, 16).replace("T", " ");
    if(m.frage) archivedBubbles.push(`<div class="msg owner"><small>${curLang==="en"?"You":"Du"}${ts?` · ${esc(ts)}`:""}</small>${esc(m.frage)}</div>`);
    if(m.antwort) archivedBubbles.push(`<div class="msg brain"><small>${esc(m.arm||"Brain")}${ts?` · ${esc(ts)}`:""}</small><div class="chat-md">${renderChatMd(m.antwort)}</div></div>`);
  });
  const archEl = $("#radar-chat-archive");
  if(archEl){
    const wasArchOpen = Boolean(archEl.querySelector("details[open]"));
    const archiveHtml = archivedBubbles.length
      ? `<details class="box" ${wasArchOpen ? "open" : ""}><summary style="font-size:12px">🗂️ Archivierte Topic-Chats anzeigen (${archivedBubbles.length})</summary><div style="display:flex;flex-direction:column;gap:8px;margin-top:8px;opacity:.9">${archivedBubbles.join("")}</div></details>`
      : `<div class="role-card" style="font-size:12.5px;color:var(--muted)">Keine archivierten Topic-Chats.</div>`;
    archEl.innerHTML = archiveHtml;
  }

  // TAB 4: SYSTEM & INSIGHTS (3 honest system KPIs — zero duplicates from GOALS!)
  const allTimers = Array.isArray(schedDoc?.eintraege) ? schedDoc.eintraege : [];
  // Exclude goal rows (`typ === "goal"`) already represented in `system/queue_status.fehler` to prevent double-counting.
  const errTimers = allTimers.filter(e => e.status === "fehler" && e.typ !== "goal").length;
  const evalChecks = Array.isArray(evalsDoc?.checks) ? evalsDoc.checks : [];
  const evalPassed = evalsDoc?.passed ?? evalChecks.filter(c => c.pass).length;
  const evalTotal = evalsDoc?.total ?? evalChecks.length;
  const evalOk = evalTotal > 0 && evalPassed === evalTotal && evalsDoc?.status === "pass";
  const qErr = Number(queueDoc?.fehler || 0);
  const allHealthOk = evalOk && errTimers === 0 && qErr === 0;
  const quotaVal = uHl
    ? (uZone === "red" && uHl.hours_to_empty != null
        ? fmtHoursLeft(uHl.hours_to_empty)
        : `${Math.round(Number(uHl.remaining_pct || 0))}%`)
    : "—";
  const quotaSub = uZone === "red"
    ? (curLang==="en" ? "Quota empty in" : "Kontingent leer in")
    : (curLang==="en" ? "AI quota remaining" : "KI-Kontingent übrig");
  const quotaCol = uZone === "red" ? "color:var(--red)" : (uZone === "yellow" ? "color:var(--yellow)" : "color:var(--green)");
  const totalErr = errTimers + qErr;
  const errTip = curLang==="en"
    ? `${errTimers} failing entries in system/zeitplan · ${qErr} failed queue jobs`
    : `${errTimers} fehlerhafte Einträge im Zeitplan · ${qErr} fehlgeschlagene Queue-Jobs`;

  $("#radar-kpis").innerHTML = `
    <div class="kpi-box" title="${esc(curLang==="en" ? "Live from system/evals_status" : "Live aus system/evals_status: automatische System-Prüfungen")}">
      <b style="${evalTotal && !evalOk ? 'color:var(--red)' : ''}">${evalTotal ? `${evalPassed}/${evalTotal}` : "—"}</b>
      <small>${curLang==="en" ? "System checks OK" : "System-Checks OK"}</small>
    </div>
    <div class="kpi-box" title="${esc(errTip)}">
      <b style="${totalErr ? 'color:var(--red)' : 'color:var(--green)'}">${totalErr}</b>
      <small>${curLang==="en" ? `Active errors (${errTimers} live · ${qErr} queue)` : `Fehler (${errTimers} aktiv · ${qErr} Queue)`}</small>
    </div>
    <div class="kpi-box" title="${esc(curLang==="en" ? "Live AI quota across active pools" : "Live KI-Kontingent über aktive Pools")}">
      <b style="${quotaCol}">${esc(quotaVal)}</b>
      <small>${esc(quotaSub)}</small>
    </div>
  `;

  const checksHtml = evalChecks.length
    ? evalChecks.map(c => `
        <div style="display:flex;align-items:flex-start;justify-content:space-between;gap:8px;border-top:1px solid var(--line);padding-top:7px;font-size:12.5px">
          <div style="min-width:0">
            <b>${esc(c.name || c.id)}</b>
            <div style="color:var(--muted);font-size:12px">${esc(c.detail || "")}</div>
          </div>
          <span class="zone ${c.pass ? 'gruen' : 'rot'}" style="flex:none">${c.pass ? 'OK' : 'FEHLER'}</span>
        </div>`).join("")
    : `<div style="font-size:12.5px;color:var(--muted)">Keine Live-Prüfdaten in <code>system/evals_status</code> vorhanden.</div>`;

  const runnerTxt = chatCfg?.runner
    ? `${chatCfg.runner} · ${chatCfg.default_model || "Standard"}`
    : "Keine Config";
  const healthBadgeCls = !evalTotal ? "gelb" : (allHealthOk ? "gruen" : "rot");
  const healthBadgeTxt = !evalTotal ? (curLang==="en" ? "NO CHECKS" : "KEINE CHECKS") : (allHealthOk ? `${evalPassed}/${evalTotal} OK` : "PRÜFEN");
  const qRunList = Array.isArray(queueDoc?.running) ? queueDoc.running : [];
  const qRunChip = qRunList.length
    ? `<span class="job-chip" style="border-color:var(--ink)">⚙️ Läuft: <b>${esc(qRunList.map(j => `${j.id} (${j.lane || "fast"})`).join(", "))}</b></span>`
    : `<span class="job-chip">Queue-Aktiv: <b>leer</b> (${Number(queueDoc?.queued_count || 0)} wartend)</span>`;
  const updSt = String(updateDoc?.status || "").toLowerCase();
  const updTsMs = updateDoc?.updated_at ? Date.parse(updateDoc.updated_at) : 0;
  const updFresh = updTsMs > 0 && (Date.now() - updTsMs) < 15 * 60 * 1000;
  const updBusy = (updSt === "queued" || updSt === "running") && updFresh;
  const updStale = (updSt === "queued" || updSt === "running") && !updFresh;
  const updBtnLabel = updBusy
    ? (curLang==="en" ? "⏳ Updating…" : "⏳ Update läuft…")
    : (curLang==="en" ? "⬆️ Update Octo" : "⬆️ Octo updaten");
  const updIcon = updBusy ? "⏳" : (updSt === "ok" ? "🟢" : (updSt === "error" ? "🔴" : "🟡"));
  const updDetail = updStale
    ? (curLang==="en" ? "Last update timed out or did not finish — retry allowed" : "Letztes Update abgebrochen/veraltet — erneuter Start möglich")
    : (updateDoc?.detail || updSt);
  const updChip = updateDoc?.status
    ? `<span class="job-chip" style="${updSt === 'error' ? 'border-color:var(--red)' : ''}">${updIcon} Core${updateDoc.commit ? ` <b>${esc(updateDoc.commit)}</b>` : ""}: <b>${esc(updDetail)}</b>${updateDoc.updated_at ? ` (${esc(fmtCardTime(updateDoc.updated_at))})` : ""}</span>`
    : "";
  $("#radar-health").innerHTML = `
    <div class="role-top">
      <b>${curLang==="en" ? "Live System Checks" : "Live System-Checks"}</b>
      <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
        <button type="button" class="btn small ${updBusy ? '' : 'primary'}" data-system-update="1" ${updBusy ? "disabled" : ""}>${updBtnLabel}</button>
        <span class="zone ${healthBadgeCls}">${healthBadgeTxt}</span>
      </div>
    </div>
    <div class="jobs-list">
      <span class="job-chip">Checks: <b>${evalsDoc?.updated_at ? esc(fmtCardTime(evalsDoc.updated_at)) : "—"}</b></span>
      <span class="job-chip">Queue-Worker: <b>${queueDoc?.aktualisiert ? esc(fmtCardTime(queueDoc.aktualisiert)) : "—"}</b> (${qErr} RED)</span>
      ${qRunChip}
      ${updChip}
      <span class="job-chip">Zeitplan: <b>${schedDoc?.aktualisiert ? esc(fmtCardTime(schedDoc.aktualisiert)) : "—"}</b></span>
      <span class="job-chip">Runner: <b>${esc(runnerTxt)}</b></span>
    </div>
    <div style="display:grid;gap:7px;margin-top:4px">${checksHtml}</div>
  `;

  // Apps section (1-click opt-in apps in SYSTEM)
  const appsRows = $("#apps-rows");
  if(appsRows){
    const catalog = Array.isArray(boardCfg?.available_apps) ? boardCfg.available_apps : [];
    const appStates = (appsDoc && typeof appsDoc.states === "object") ? appsDoc.states : {};
    const activeAppsCnt = catalog.filter(a => enabledMods.has(String(a.id || ""))).length;
    if($("#apps-summary")) $("#apps-summary").textContent = curLang==="en"
      ? `🧩 Apps (${activeAppsCnt}/${catalog.length} active)`
      : `🧩 Apps (${activeAppsCnt}/${catalog.length} aktiv)`;
    if(!catalog.length){
      appsRows.innerHTML = `<div style="color:var(--muted)">Keine optionalen Apps verfügbar.</div>`;
    } else {
      appsRows.innerHTML = catalog.map((app, idx) => {
        const aid = String(app.id || "");
        const stObj = appStates[aid] || {};
        const isEnabled = enabledMods.has(aid);
        const st = String(stObj.status || (isEnabled ? "ready" : "off"));
        const isBusy = st === "enabling" || st === "disabling";
        const badge = isBusy
          ? `<span class="zone gelb">⏳ ${st === "enabling" ? "Wird aktiviert…" : "Wird deaktiviert…"}</span>`
          : (isEnabled
              ? `<span class="zone gruen">🟢 Aktiv</span>`
              : `<span class="zone" style="background:var(--bg);color:var(--muted);border:1px solid var(--line)">⚪ Aus</span>`);
        const openBtn = (isEnabled && !isBusy && app.route)
          ? `<a class="btn small primary" href="${esc(app.route)}" style="text-decoration:none">${esc(app.icon || "🚀")} Öffnen</a>`
          : "";
        const toggleBtn = isBusy
          ? `<button type="button" class="btn small" disabled>Läuft…</button>`
          : (isEnabled
              ? `<button type="button" class="btn small" data-toggle-app="${esc(aid)}" data-toggle-enable="0">Deaktivieren</button>`
              : `<button type="button" class="btn small primary" data-toggle-app="${esc(aid)}" data-toggle-enable="1">⚡ Aktivieren</button>`);
        const detail = stObj.detail ? `<div style="font-size:11.5px;color:var(--muted);margin-top:2px">${esc(stObj.detail)}</div>` : "";
        return `<div style="display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap;${idx ? "border-top:1px solid var(--line);padding-top:8px" : ""}">
          <div style="min-width:0;flex:1">
            <b>${esc(app.icon || "🧩")} ${esc(app.name || aid)}</b>
            <div style="font-size:12px;color:var(--muted);margin-top:2px">${esc(app.description || "")}</div>
            ${detail}
          </div>
          <span style="display:inline-flex;align-items:center;gap:6px;flex:none">
            ${badge}${openBtn}${toggleBtn}
          </span>
        </div>`;
      }).join("");
    }
  }

  // Live connectors traffic-light (0-token health check from system/connectors)
  const connRows = $("#conn-rows");
  if(connRows){
    const rows = [];
    const runnerBadge = chatCfg?.runner
      ? `<span class="zone gruen">${esc(chatCfg.runner)} · ${esc(chatCfg.default_model || "Standard")}</span>`
      : `<span class="zone gelb">Nicht verbunden</span>`;
    rows.push(`<div style="display:flex;justify-content:space-between;gap:8px;flex-wrap:wrap"><span><b>KI-Runner</b> (Chat &amp; Queue)</span>${runnerBadge}</div>`);
    const connList = Array.isArray(connectorsDoc?.connectors) ? connectorsDoc.connectors : [];
    if(connList.length){
      const cCnt = connectorsDoc.counts || {};
      const cTs = connectorsDoc.updated_at ? fmtCardTime(connectorsDoc.updated_at) : "—";
      rows.push(`<div style="display:flex;justify-content:space-between;align-items:center;gap:8px;border-top:1px solid var(--line);padding-top:6px;flex-wrap:wrap;font-size:12px;color:var(--muted)">
        <span><b>API-First Ampel</b> · Stand: ${esc(cTs)}</span>
        <span style="font-family:var(--mono);font-weight:800">🟢 ${cCnt.green||0} · 🟡 ${cCnt.yellow||0} · 🔴 ${cCnt.red||0}</span>
      </div>`);
      connList.forEach(c => {
        const st = String(c.status || "yellow").toLowerCase();
        const cls = st === "green" ? "gruen" : (st === "red" ? "rot" : "gelb");
        const dot = st === "green" ? "🟢" : (st === "red" ? "🔴" : "🟡");
        const modeTag = String(c.mode || "api").toUpperCase();
        const schedEntries = Array.isArray(schedDoc?.eintraege) ? schedDoc.eintraege : (Array.isArray(schedDoc?.jobs) ? schedDoc.jobs : []);
        const browserDaemonAlive = schedEntries.some(j => j.id === "octo-browser-daemon" && j.status === "ok");
        const openBtn = (modeTag === "BROWSER" && browserDaemonAlive)
          ? `<button type="button" class="btn small primary" style="flex:none" data-live-browser-id="${esc(c.id)}" data-live-browser-name="${esc(c.name||c.id)}" onclick="event.stopPropagation();openLiveBrowser(this.dataset.liveBrowserId,this.dataset.liveBrowserName)">🔑 Im Board öffnen</button>`
          : "";
        rows.push(`<div style="display:flex;justify-content:space-between;align-items:center;gap:8px;border-top:1px solid var(--line);padding-top:6px;flex-wrap:wrap">
          <div style="min-width:0;flex:1">
            <b>${dot} ${esc(c.name || c.id)}</b>
            <span class="job-chip" style="margin-left:5px;font-size:10px;padding:1px 5px">${esc(modeTag)}</span>
            <div style="font-size:11.5px;color:var(--muted);margin-top:2px">${esc(c.detail || "")}</div>
          </div>
          <span style="display:inline-flex;align-items:center;gap:6px;flex:none">
            ${openBtn}
            <span class="zone ${cls}">${st === "green" ? "OK" : (st === "red" ? "PRÜFEN" : "HINWEIS")}</span>
          </span>
        </div>`);
      });
    } else if(schedDoc?.mail_status?.updated_at || schedDoc?.mail_status?.at){
      const mailTs = schedDoc.mail_status.updated_at || schedDoc.mail_status.at;
      rows.push(`<div style="display:flex;justify-content:space-between;gap:8px;border-top:1px solid var(--line);padding-top:6px;flex-wrap:wrap"><span><b>Mail-Sync</b> <span class="role-meta">(Sync: ${esc(fmtCardTime(mailTs))})</span></span><span class="zone gruen">Aktiv (Lesen · Labels · Entwürfe)</span></div>`);
    } else {
      rows.push(`<div style="font-size:12px;color:var(--muted);border-top:1px solid var(--line);padding-top:6px">Noch keine externen Connector-Checks in <code>system/connectors</code> (starte <code>octo-connector-check</code>).</div>`);
    }
    const addBtn = $("#add-conn-btn");
    if(addBtn){
      const schedEntries = Array.isArray(schedDoc?.eintraege) ? schedDoc.eintraege : (Array.isArray(schedDoc?.jobs) ? schedDoc.jobs : []);
      const bdAlive = schedEntries.some(j => j.id === "octo-browser-daemon" && j.status === "ok");
      addBtn.hidden = !bdAlive;
    }
    if($("#conn-summary")){
      const cCnt = connectorsDoc?.counts || {};
      const cMeta = connList.length ? ` (🟢 ${cCnt.green||0} · 🟡 ${cCnt.yellow||0} · 🔴 ${cCnt.red||0})` : "";
      $("#conn-summary").textContent = curLang==="en"
        ? `🔌 Connectors & Chrome Bridge${cMeta}`
        : `🔌 Angeschlossene Systeme & Chrome Bridge${cMeta}`;
    }
    connRows.innerHTML = rows.join("");
  }

  // Learned Rules memory (concise collapsible section — Autonomy lives directly on each Goal under GOALS)
  const learnedList = Array.isArray(rulesDoc?.rules) ? rulesDoc.rules : [];
  const goldenCnt = queueDoc?.golden_tests != null ? Number(queueDoc.golden_tests) : null;
  if($("#rules-summary")){
    const gTxt = goldenCnt != null ? ` · ${goldenCnt} ${curLang==="en"?"examples":"Beispiele"}` : "";
    $("#rules-summary").textContent = curLang==="en"
      ? `📘 Learned Rules (${learnedList.length}${gTxt})`
      : `📘 Gelernte Regeln (${learnedList.length}${gTxt})`;
  }
  const rulesHtml = learnedList.length
    ? `<div style="display:grid;gap:5px">${learnedList.map(r => `<div style="font-size:12.5px;padding:6px 8px;background:var(--bg);border-left:3px solid #14532d">${r.job ? `<span class="zone gruen" style="font-size:10px;padding:1px 5px;margin-right:6px">${esc(r.job)}</span>` : ""}<b>WENN:</b> ${esc(r.when)} → <b>DANN:</b> ${esc(r.then)}</div>`).join("")}</div>`
    : `<div style="font-size:12.5px;color:var(--muted)">${curLang==="en" ? "No learned rules yet." : "Noch keine gelernten Regeln."}</div>`;

  $("#radar-autonomy").innerHTML = rulesHtml;
}

let usagePeriod = "7d";
function setUsagePeriod(p){
  usagePeriod = p;
  renderUsageSection();
}

function openUsageRadar(){
  const btn = document.querySelector('nav.tabs button[data-tab="radar"]');
  if(btn) btn.click();
  setTimeout(() => {
    const el = document.getElementById("radar-usage");
    if(el) el.scrollIntoView({behavior:"smooth", block:"start"});
  }, 60);
}

function fmtDuration(hrs){
  if(hrs == null || !isFinite(hrs)) return "—";
  if(hrs <= 0.05) return "0m";
  if(hrs < 1) return `${Math.max(1, Math.round(hrs * 60))}m`;
  if(hrs < 48){
    const h = Math.floor(hrs);
    const m = Math.round((hrs - h) * 60);
    return m > 0 ? `${h}h ${m}m` : `${h}h`;
  }
  return `${(hrs / 24).toFixed(1).replace(".", ",")} Tage`;
}

function fmtHoursLeft(hrs){
  return hrs == null ? "∞" : fmtDuration(hrs);
}

function fmtExhaustDate(iso){
  if(!iso) return "";
  try{
    const d = new Date(iso);
    return d.toLocaleString("de-DE", {weekday:"short", day:"2-digit", month:"2-digit", hour:"2-digit", minute:"2-digit"});
  } catch(_){ return ""; }
}

function fmtMtok(tok){
  const n = Number(tok || 0);
  if(n >= 1e9) return (n / 1e9).toFixed(2) + "B";
  if(n >= 1e6) return (n / 1e6).toFixed(1) + "M";
  if(n >= 1e3) return (n / 1e3).toFixed(0) + "k";
  return String(n);
}

async function savePoolCalibration(poolId){
  const wp = parseFloat(document.getElementById(`pcal-${poolId}-wp`)?.value || "");
  const wr = parseFloat(document.getElementById(`pcal-${poolId}-wr`)?.value || "");
  const sp = parseFloat(document.getElementById(`pcal-${poolId}-sp`)?.value || "");
  const sr = parseFloat(document.getElementById(`pcal-${poolId}-sr`)?.value || "");
  const now = new Date();
  const cur = (window.__usageLimitsDoc && typeof window.__usageLimitsDoc === "object") ? JSON.parse(JSON.stringify(window.__usageLimitsDoc)) : {};
  cur.pools = cur.pools || {};
  const entry = { captured_at: now.toISOString() };
  if(isFinite(wp) && wp >= 0 && wp <= 100) entry.weekly_remaining_pct = wp;
  if(isFinite(wr) && wr > 0) entry.weekly_reset_at = new Date(now.getTime() + wr * 3600000).toISOString();
  if(isFinite(sp) && sp >= 0 && sp <= 100) entry.short_remaining_pct = sp;
  if(isFinite(sr) && sr > 0) entry.short_reset_at = new Date(now.getTime() + sr * 3600000).toISOString();
  cur.pools[poolId] = Object.assign({}, cur.pools[poolId] || {}, entry);
  const r = await fetch("/api/d/system/usage_limits", {
    method: "PUT",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify(cur),
  });
  if(r.ok){
    window.__usageLimitsDoc = cur;
    showInstantToast("💾 Stand gespeichert", "Abgleich greift beim nächsten Sync", "ok");
  } else {
    showInstantToast("⚠️ Fehler", "Stand konnte nicht gespeichert werden", "error");
  }
}

function renderUsageSection(){
  const wrap = $("#radar-usage");
  if(!wrap) return;
  const u = window.__usageDoc;
  if(!u || !u.totals){
    wrap.hidden = true;
    const prevTitle = wrap.previousElementSibling;
    if(prevTitle && prevTitle.classList && prevTitle.classList.contains("section-title")) prevTitle.hidden = true;
    return;
  }
  wrap.hidden = false;
  const prevTitle = wrap.previousElementSibling;
  if(prevTitle && prevTitle.classList && prevTitle.classList.contains("section-title")) prevTitle.hidden = false;
  const win = u.totals[usagePeriod] || u.totals["7d"] || {};
  const winLabel = usagePeriod === "today" ? "Heute" : (usagePeriod === "30d" ? "30 Tage" : "7 Tage");
  const updStr = u.updated_at ? fmtCardTime(u.updated_at) : "—";
  const zOverall = u.zone || "green";
  const zColor = z => z === "red" ? "#dc2626" : (z === "yellow" ? "#d97706" : "#16a34a");
  const zBadge = z => z === "red"
    ? `<span class="zone rot">🔴 ROTER BEREICH</span>`
    : (z === "yellow" ? `<span class="zone gelb">🟡 WIRD KNAPP</span>` : `<span class="zone gruen">🟢 GRÜNER BEREICH</span>`);

  function renderBar(title, q){
    if(!q) return "";
    const pct = Math.max(0, Math.min(100, Number(q.remaining_pct || 0)));
    const col = (q.zone === "red" || pct < 20) ? "#dc2626" : (pct < 50 ? "#d97706" : "#16a34a");
    const resetTxt = q.hours_to_reset != null ? `Reset in ${fmtDuration(q.hours_to_reset)}` : "Frei verfügbar";
    let verdict = "";
    if(q.zone === "red"){
      const when = q.exhausts_at ? ` (${fmtExhaustDate(q.exhausts_at)})` : "";
      verdict = `<span style="color:#dc2626;font-weight:700">⚠️ Bei aktuellem Tempo in ${esc(fmtDuration(q.hours_to_empty))} leer${esc(when)} — vor Reset!</span>`;
    } else if(q.zone === "yellow"){
      const buf = (q.hours_to_empty != null && q.hours_to_reset != null && q.hours_to_empty > q.hours_to_reset)
        ? ` (+${fmtDuration(q.hours_to_empty - q.hours_to_reset)} Puffer)` : "";
      verdict = `<span style="color:#d97706;font-weight:700">⚡ Knapp: reicht noch ~${esc(fmtDuration(q.hours_to_empty))}${esc(buf)}</span>`;
    } else if(q.hours_to_empty != null && q.hours_to_empty <= 720){
      verdict = `<span style="color:#16a34a;font-weight:600">✅ Reicht bis Reset (bei aktuellem Tempo erst in ~${esc(fmtDuration(q.hours_to_empty))} leer)</span>`;
    } else {
      verdict = `<span style="color:#16a34a;font-weight:600">✅ Reicht locker bis Reset (kaum genutzt)</span>`;
    }
    return `
      <div style="display:grid;gap:4px">
        <div style="display:flex;justify-content:space-between;align-items:baseline;gap:8px;font-size:12.5px">
          <span>${esc(title)}</span>
          <b style="font-family:var(--mono);font-size:13px;color:${col}">${pct.toFixed(1).replace(".", ",")} % übrig</b>
        </div>
        <div style="height:10px;background:rgba(127,127,127,.22);border-radius:3px;overflow:hidden">
          <div style="height:100%;width:${pct}%;background:${col};transition:width .3s"></div>
        </div>
        <div style="font-size:11.5px;color:var(--muted);display:flex;justify-content:space-between;gap:8px;flex-wrap:wrap">
          <span>${esc(resetTxt)}</span>
          <span>${verdict}</span>
        </div>
      </div>`;
  }

  const openUsageKeys = new Set(
    typeof wrap.querySelectorAll === "function"
      ? Array.from(wrap.querySelectorAll("details[open][data-usage-det]")).map(d => d.dataset.usageDet)
      : []
  );
  const pools = Array.isArray(u.pools) ? u.pools : [];
  const poolsHtml = pools.map((p, idx) => {
    const pid = String(p.id ?? "");
    return `
    <div style="${idx > 0 ? 'border-top:1px solid var(--line);padding-top:12px;margin-top:8px;' : ''}display:grid;gap:10px">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
        <div>
          <b style="font-size:13.5px;letter-spacing:.02em">${esc(p.label)}</b>
          <div style="font-size:11.5px;color:var(--muted)">${esc(p.subtitle || "")}</div>
        </div>
        ${zBadge(p.zone)}
      </div>
      ${renderBar("Wochen-Limit übrig", p.weekly)}
      ${p.short ? renderBar("5-Stunden-Limit übrig", p.short) : ""}
      <details data-usage-det="cal-${esc(pid)}" ${openUsageKeys.has(`cal-${pid}`) ? "open" : ""} style="font-size:11.5px;color:var(--muted)">
        <summary style="cursor:pointer">🔄 Stand aus CLI abgleichen</summary>
        <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center;margin-top:6px">
          <label>Woche %: <input id="pcal-${esc(pid)}-wp" type="number" step="0.1" min="0" max="100" value="${p.weekly?.remaining_pct ?? ""}" style="width:66px;padding:3px 5px;border:1px solid var(--line);background:var(--bg);color:var(--fg);font-family:var(--mono)"></label>
          <label>Reset (h): <input id="pcal-${esc(pid)}-wr" type="number" step="1" min="1" value="${p.weekly?.hours_to_reset != null ? Math.round(p.weekly.hours_to_reset) : ""}" style="width:62px;padding:3px 5px;border:1px solid var(--line);background:var(--bg);color:var(--fg);font-family:var(--mono)"></label>
          <label>5h %: <input id="pcal-${esc(pid)}-sp" type="number" step="0.1" min="0" max="100" value="${p.short?.remaining_pct ?? ""}" style="width:66px;padding:3px 5px;border:1px solid var(--line);background:var(--bg);color:var(--fg);font-family:var(--mono)"></label>
          <label>Reset (h): <input id="pcal-${esc(pid)}-sr" type="number" step="0.5" min="0.5" value="${p.short?.hours_to_reset != null ? Number(p.short.hours_to_reset).toFixed(1) : ""}" style="width:56px;padding:3px 5px;border:1px solid var(--line);background:var(--bg);color:var(--fg);font-family:var(--mono)"></label>
          <button type="button" class="btn small primary" data-save-pool="${esc(pid)}">💾 Übernehmen</button>
        </div>
      </details>
    </div>`;
  }).join("");

  // Simple 2-tile cost overview + period toggle right above the cost tiles
  const models = (u.by_model && u.by_model[usagePeriod]) || [];
  const mRows = models.length
    ? models.map(m => `
        <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;padding:6px 2px;border-top:1px solid var(--line);font-size:12.5px">
          <div style="min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap"><b>${esc(m.model)}</b> <span style="font-size:11px;color:var(--muted)">(${esc(m.harness)} · ${esc(fmtMtok(m.tokens))})</span></div>
          <div style="font-family:var(--mono);white-space:nowrap"><b>$${Number(m.usd_equiv || 0).toFixed(2)}</b> <span style="color:var(--muted);font-size:11px">(${Number(m.share_pct || 0).toFixed(0)}%)</span></div>
        </div>`).join("")
    : `<div style="font-size:12px;color:var(--muted);padding-top:6px">Keine Nutzung in „${esc(winLabel)}“.</div>`;

  const costHtml = `
    <div style="border-top:1.5px solid var(--line);padding-top:12px;margin-top:12px;display:grid;gap:10px">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
        <span style="font-family:var(--mono);font-size:11px;font-weight:800;color:var(--muted);text-transform:uppercase">Kosten &amp; Verbrauch</span>
        <span style="display:flex;gap:4px">
          <button type="button" class="btn small ${usagePeriod==='today'?'primary':''}" data-usage-win="today" onclick="setUsagePeriod('today')">Heute</button>
          <button type="button" class="btn small ${usagePeriod==='7d'?'primary':''}" data-usage-win="7d" onclick="setUsagePeriod('7d')">7 Tage</button>
          <button type="button" class="btn small ${usagePeriod==='30d'?'primary':''}" data-usage-win="30d" onclick="setUsagePeriod('30d')">30 Tage</button>
        </span>
      </div>
      <div style="display:grid;grid-template-columns:1fr 1fr;gap:8px">
        <div style="padding:10px 12px;background:var(--bg);border:1px solid var(--line)">
          <div style="font-family:var(--mono);font-size:18px;font-weight:900">$${Number(win.usd_billed || 0).toFixed(2)}</div>
          <div style="font-size:11.5px;color:var(--muted)">Echt bezahlt (${esc(winLabel)} · Abo-Inklusiv)</div>
        </div>
        <div style="padding:10px 12px;background:var(--bg);border:1px solid var(--line)">
          <div style="font-family:var(--mono);font-size:18px;font-weight:900">$${Number(win.usd_equiv || 0).toFixed(2)}</div>
          <div style="font-size:11.5px;color:var(--muted)">Wert ohne Abo (${esc(winLabel)} · API-Listenpreis)</div>
        </div>
      </div>
      <details data-usage-det="models" ${openUsageKeys.has("models") ? "open" : ""}>
        <summary style="cursor:pointer;font-size:12.5px;font-weight:700">Wofür ging es drauf? (${models.length} Modelle · ${esc(winLabel)})</summary>
        <div style="margin-top:6px">${mRows}</div>
      </details>
      <div style="font-family:var(--mono);font-size:10.5px;color:var(--muted)">Stand: ${esc(updStr)} · automatisches Update alle ${esc(u.refresh_interval_min || 15)} Min</div>
    </div>`;

  wrap.innerHTML = poolsHtml + costHtml;
}

function startOnboardingTalk(){
  const tid = "onboarding_" + Date.now();
  if(typeof ensureThread === "function" && typeof switchThread === "function"){
    ensureThread(tid, "🚀 Onboarding");
    switchThread(tid);
  }
  const inp = $("#chat-input");
  if(window.innerWidth < 1024){
    const chatTabBtn = document.querySelector('nav.tabs button[data-tab="chat"]');
    if(chatTabBtn) chatTabBtn.click();
  }
  if(inp){
    inp.value = curLang === "en"
      ? "Let's do a quick onboarding talk! Ask me what I use this Octo instance for (personal, company, projects, folders/tools) and propose a tailored starter system of Goals and connectors."
      : "Starten wir den Onboarding-Talk! Frag mich kurz, wofür ich diese Octo-Instanz nutze (Privat, Firma/GmbH, Projekte, Ordner/Konten) und schlage mir daraufhin ein passendes Start-System aus Goals & Connectors vor.";
    inp.focus();
    inp.setSelectionRange(inp.value.length, inp.value.length);
    inp.dispatchEvent(new Event("input"));
  }
  showInstantToast("🚀 Onboarding-Talk bereit", "Absenden oder direkt mit 🎤 starten", "ok");
}

function startNewJobChat(){
  const tid = "goal_" + Date.now();
  if(typeof ensureThread === "function" && typeof switchThread === "function"){
    ensureThread(tid, "🎯 Neues Goal");
    switchThread(tid);
  }
  const inp = $("#chat-input");
  if(window.innerWidth < 1024){
    const chatTabBtn = document.querySelector('nav.tabs button[data-tab="chat"]');
    if(chatTabBtn) chatTabBtn.click();
  }
  if(inp){
    inp.value = curLang === "en"
      ? "I want to add a new Goal — please guide me through the 4 questions (Goal, GREEN check, Auto vs. 1-Click, Reversible routine)."
      : "Ich möchte ein neues Goal anlegen — führe mich bitte kurz durch die 4 Fragen (Ziel, GRÜN-Kriterium, Auto vs. 1-Klick, reversible Routine).";
    inp.focus();
    inp.setSelectionRange(inp.value.length, inp.value.length);
    inp.dispatchEvent(new Event("input"));
  }
  showInstantToast("🎯 Geführter Goal-Wizard im Chat", "Absenden oder direkt mit 🎤 starten", "ok");
}

async function saveCalPost(postId){
  const ta = document.getElementById("cal-body-" + postId);
  const st = document.getElementById("cal-st-" + postId);
  if(!ta || !window.__calDoc || !Array.isArray(window.__calDoc.posts)) return;
  const posts = window.__calDoc.posts.map(p => p.id === postId
    ? Object.assign({}, p, {body: ta.value, status: st ? st.value : p.status, edited_at: new Date().toISOString()})
    : p);
  try {
    const r = await fetch("/api/d/system/content_calendar", {
      method: "PATCH", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({posts, updated_at: new Date().toISOString()})
    });
    if(!r.ok) throw new Error("HTTP " + r.status);
    ta.dataset.dirty = "0";
    if(st) st.dataset.dirty = "0";
    window.__calDoc.posts = posts;
    showInstantToast("💾 Beitrag gespeichert", postId + " (" + (st ? st.value : "") + ")", "ok");
  } catch(e){
    showInstantToast("⚠️ Speichern fehlgeschlagen", String(e && e.message || e), "error");
  }
}

async function copyDraft(id, btn){
  const el = document.getElementById("draft-" + id);
  if(!el) return;
  try { await navigator.clipboard.writeText(el.value); const old = btn.textContent; btn.textContent = "✓ Kopiert"; setTimeout(()=>btn.textContent=old, 1500); } catch(e){}
}
function cardEffectSummary(m){
  const id = String(m.id || "").toLowerCase();
  const q = String(m.quelle || "").toLowerCase();
  const parts = [];
  const ba = (m.karte && m.karte.button_actions && typeof m.karte.button_actions === "object")
    ? m.karte.button_actions
    : (m.button_actions && typeof m.button_actions === "object" ? m.button_actions : null);
  if(ba){
    for(const [code, spec] of Object.entries(ba)){
      if(!spec || typeof spec !== "object") continue;
      const t = String(spec.type || "").toLowerCase();
      if(t === "snooze"){
        const d = String(spec.due || spec.run_at || "").slice(0, 10) || "Termin";
        parts.push(`⏰ Archiviert Thread & legt Wiedervorlage am ${d} an`);
      } else if(t === "run_check" || t === "execute_plan"){
        parts.push(`🔍 Startet automatische Prüfung/Ausführung (${spec.arm || m.arm || "Agent"}) & legt Ergebnis-Karte an`);
      } else if(t === "pause_goal"){
        parts.push(`⏸ Pausiert Goal (${spec.scope || m.stuck_goal || m.arm || "Goal"}) bewusst bis du es wieder aktivierst`);
      } else if(t === "archive"){
        parts.push("📁 Archiviert den gesamten E-Mail-Thread");
      } else if(t === "dismiss" || t === "noop"){
        parts.push("✕ Schließt die Karte");
      }
    }
    if(parts.length) return { hasAction: true, text: parts.join(" · ") };
  }
  if(m.karte && m.karte.click_effect) parts.push(String(m.karte.click_effect));
  if(!parts.length && m.queue_job_id && !m.no_approve){
    const kn = Array.isArray(m.karte && m.karte.knoepfe) ? m.karte.knoepfe.map(k => String(k || "").toLowerCase()) : [];
    const canApprove = !kn.length || kn.some(k => k === "ja" || k === "approve" || k === "freigeben");
    if(canApprove) parts.push("⚙️ Freigeben führt den Queue-Auftrag aus · Ablehnen bricht ihn ab");
  }
  if(m.draft_to) parts.push(`✉️ Gmail-Entwurf an ${m.draft_to} speichern (sendet nicht automatisch)`);
  if(m.buffer_push) parts.push("📅 Beitrag direkt in Buffer einplanen");
  if(q === "marketing-draft") parts.push("🗓️ Beitrag in GOALS → Geplante Beiträge eintragen");
  if(q === "chat-task-proposal") parts.push("⚙️ Automatischen Queue-Auftrag starten");
  if(id.startsWith("mail-train-")) parts.push("📥 E-Mail in Gmail archivieren/labeln");
  if(id.startsWith("li-invite-")) parts.push("✓ Lead im CRM als 'Invited' verbuchen");
  if(q === "dead-mans-switch" && m.unit) parts.push(`🔄 Dienst ${m.unit} neu starten`);
  if(q === "autonomy-promo") parts.push("🚀 Nächste Autonomie-Stufe freischalten");
  if(q === "goal-loop") parts.push("🎯 Pausiertes Goal nach 15 Min. fortsetzen");
  if(parts.length) return { hasAction: true, text: parts.join(" · ") };
  return { hasAction: false, text: "⚠️ Nur Quittung/Notiz — löst ohne Kommentar keine automatische Aktion aus." };
}

function cardE2EInfo(m, isManual, isAlarm){
  const arm = String(m.arm || "").toLowerCase();
  const key = String(m.job_key || m.goal_id || (arm || "ops").replace(/[^a-z0-9]+/g, "-")).replace(/^-|-$/g, "") || "ops";
  const pol = (window.__jobRulesMap && window.__jobRulesMap[key]) || null;
  const label = m.arm || (pol && pol.label) || key;
  const action = (pol && pol.click)
    ? `🤖 ${pol.click}`
    : (m.draft_to
      ? "🤖 Agent bereitet den Entwurf vor (sendet nicht automatisch)."
      : (isManual
        ? "👤 Manueller Schritt — Klick quittiert die Erledigung & trainiert deinen Stil."
        : "🤖 Agent führt den beschriebenen Schritt nach deiner Freigabe aus."));
  const goal = (pol && pol.auto)
    ? pol.auto
    : (isAlarm ? "Dead-Man's Switch überwacht Fehler." : "Intern & rückgängigmachbar = Auto · Extern, Credits & Löschen = immer 1-Klick.");
  return { key, label, action, goal };
}

var instantToastUntil = 0;
function showInstantToast(title, summary, st){
  const el = document.getElementById("live-toast");
  if(!el) return;
  instantToastUntil = Date.now() + 7000;
  el.className = "live-toast" + (st === "error" ? " err" : (st === "ok" ? " ok" : ""));
  el.innerHTML = `<span style="flex:1"><b>${esc(title)}</b>${summary ? ` · ${esc(summary)}` : ""}</span><button type="button" onclick="this.parentElement.hidden=true" style="border:0;background:transparent;color:inherit;font-weight:800;cursor:pointer">✕</button>`;
  el.hidden = false;
  if(toastTimer) clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.hidden = true; }, 7000);
}

const pendingDismissed = new Set();
let cardKindFilter = "all";
function renderCardFilterBar(total){
  if(total <= 2){ cardKindFilter = "all"; return ""; }
  const en = curLang === "en";
  const opts = [
    ["all", en ? "All" : "Alle"],
    ["triage", "📬 Triage"],
    ["draft", en ? "✍️ Drafts" : "✍️ Entwürfe"],
    ["alarm", en ? "⚠️ Alerts" : "⚠️ Alarme"],
    ["decision", en ? "✓ Decisions" : "✓ Entscheidungen"]
  ];
  return `<div class="card-filter-bar" role="group" aria-label="Filter">${opts.map(([k, lbl]) =>
    `<button type="button" class="card-filter-pill ${cardKindFilter===k?'active':''}" data-card-filter="${k}">${lbl}</button>`
  ).join("")}</div>`;
}
function applyCardKindFilter(){
  const cards = Array.from(document.querySelectorAll("#cards-wrap > article.card"));
  if(!cards.length) return;
  let shown = 0;
  cards.forEach(c => {
    const match = cardKindFilter === "all" || (c.dataset.cardKind || "decision") === cardKindFilter;
    c.hidden = !match;
    if(match) shown++;
  });
  if(shown === 0 && cardKindFilter !== "all"){
    cardKindFilter = "all";
    cards.forEach(c => { c.hidden = false; });
  }
  document.querySelectorAll(".card-filter-pill").forEach(b => b.classList.toggle("active", b.dataset.cardFilter === cardKindFilter));
}
async function decideMeld(id, choice){
  const noteEl = document.getElementById("note-" + id);
  const draftEl = document.getElementById("draft-" + id);
  const ruleEl = document.getElementById("rule-" + id);
  const cardEl = document.querySelector(`article.card[data-ctx-id="${CSS.escape(id)}"]`);
  const aKey = cardEl ? cardEl.dataset.autonomyKey : "";
  const aLabel = cardEl ? cardEl.dataset.autonomyLabel : "";
  const ruleChanged = Boolean(ruleEl && ruleEl.dataset.dirty === "1");
  const ruleVal = ruleEl ? ruleEl.value.trim() : "";
  const ruleWhenVal = ruleEl && ruleEl.dataset.ruleWhen ? ruleEl.dataset.ruleWhen.trim() : "";
  const isApprove = !["nein", "skip", "ignore", "ablehnen", "cancel", "no", "verwerfen", "dismiss"].includes(String(choice || "").toLowerCase());
  const notiz = (isApprove && ruleVal)
    ? ("REGEL: " + ruleVal)
    : (ruleChanged ? ("REGEL: " + ruleVal) : (noteEl ? noteEl.value.trim() : ""));
  const edited = Boolean((draftEl && draftEl.dataset.dirty === "1") || ruleChanged || (noteEl && noteEl.value.trim()));
  const payload = {status:"erledigt", ergebnis:choice, entschieden:new Date().toISOString()};
  if(notiz) payload.notiz = notiz;
  if(isApprove){
    if(ruleVal) payload.rule_then = ruleVal;
    if(ruleWhenVal) payload.rule_when = ruleWhenVal;
    if(ruleVal) payload.save_rule = true;
    if(draftEl) payload.text_neu = draftEl.value;
  }

  // Instant optimistic UI: Karte smooth ausblenden + Zähler & Autonomie-Feedback
  pendingDismissed.add(id);
  if(cardEl){
    cardEl.classList.add("card-leaving");
    setTimeout(() => { cardEl.remove(); }, 150);
  }
  if(activeChatCtx && activeChatCtx.card_id === id) clearChatCtx();
  const rem = Math.max(0, document.querySelectorAll("#cards-wrap > article.card:not(.card-leaving)").length);
  const oc = $("#open-count");
  if(oc){ oc.textContent = rem; oc.hidden = rem === 0; }
  if(rem === 0){
    setTimeout(() => {
      if(document.querySelectorAll("#cards-wrap > article.card").length === 0){
        $("#cards-wrap").innerHTML = renderInboxEmptyHtml(liveAreas().length);
      }
    }, 160);
  }

  // Honest instant feedback (single writer: backend octo-queue-worker updates system/autonomy)
  if(aKey && !String(id).startsWith("goal-ask-")){
    const isRuleSave = Boolean(isApprove && ruleVal);
    if(isRuleSave){
      showInstantToast(`📘 Regel gespeichert & sofort aktiv`, `${aLabel}: gilt ab Klick #1`, "ok");
    } else if(isApprove && !edited){
      showInstantToast(`✓ Erledigt`, `${aLabel}: bestätigt — wird vom Worker ausgeführt`, "ok");
    } else if(isApprove && edited){
      showInstantToast(`✍️ Anpassung übernommen`, `${aLabel}: Stil-/Text-Änderung gespeichert`, "ok");
    } else {
      showInstantToast(`✗ Abgelehnt / Später`, `${aLabel}: bleibt unverändert`, "running");
    }
  }

  try {
    const res = await fetch(`/api/d/meldungen/${encodeURIComponent(id)}`, {
      method:"PATCH", headers:{"Content-Type":"application/json"},
      body: JSON.stringify(payload)
    });
    if(!res.ok) throw new Error("HTTP " + res.status);
    if(!aKey || !lastAutonomy || !lastAutonomy[aKey]){
      showInstantToast("✓ Entscheidung gespeichert", curLang==="en" ? "Queued for worker processing…" : "Wird vom Worker verarbeitet…", "ok");
    }
    setTimeout(() => { loadAll().then(() => pendingDismissed.delete(id)).catch(()=>{}); }, 400);
  } catch(err) {
    pendingDismissed.delete(id);
    showInstantToast("⚠️ Speichern fehlgeschlagen", (err && err.message || String(err)) + " — Karte wiederhergestellt", "error");
    await loadAll();
  }
}
async function triggerStop(name, label){
  if(!confirm(`${label} wirklich sofort stoppen?`)) return;
  const at = new Date().toISOString().replace(/\.\d{3}Z$/, "Z");
  const docId = `${name}-${at.replace(/[:]/g, "-")}`;
  try {
    const res = await fetch(`/api/d/stopps/${encodeURIComponent(docId)}`, {
      method:"PUT", headers:{"Content-Type":"application/json"},
      body: JSON.stringify({name, at, by:"board", aktiv:true, grund:"Not-Aus via Octo Board"})
    });
    if(!res.ok){
      showInstantToast("⚠️ Not-Aus fehlgeschlagen", `${label} konnte NICHT gestoppt werden (HTTP ${res.status})`, "error");
      return;
    }
    showInstantToast("🛑 Not-Aus aktiviert", `${label} gestoppt (${at})`, "error");
    await loadAll();
  } catch(err){
    showInstantToast("⚠️ Netzwerkfehler", `${label} konnte NICHT gestoppt werden (${err && err.message || err})`, "error");
  }
}
async function releaseStop(docId, name){
  if(!confirm(`Not-Aus (${name}) wirklich wieder aufheben?`)) return;
  const at = new Date().toISOString().replace(/\.\d{3}Z$/, "Z");
  try {
    const res = await fetch(`/api/d/stopps/${encodeURIComponent(docId)}`, {
      method: "PATCH", headers: {"Content-Type":"application/json"},
      body: JSON.stringify({aufgehoben: true, aktiv: false, status: "aufgehoben", aufgehoben_at: at})
    });
    if(!res.ok){
      showInstantToast("⚠️ Fehler", `Not-Aus konnte nicht aufgehoben werden (HTTP ${res.status})`, "error");
      return;
    }
    showInstantToast("▶ Not-Aus aufgehoben", `${name} läuft wieder`, "ok");
    await loadAll();
  } catch(err){
    showInstantToast("⚠️ Netzwerkfehler", `Aufheben fehlgeschlagen (${err && err.message || err})`, "error");
  }
}

// Octo Chrome Bridge pairing code generator (15-min ephemeral token)
let lastExtPairCode = "";
async function createExtPairCode(){
  const box = document.getElementById("ext-pair-box");
  const codeEl = document.getElementById("ext-pair-code");
  if(!box || !codeEl) return;
  codeEl.textContent = "Erzeuge 15-Min.-Code…";
  box.hidden = false;
  try{
    const r = await fetch("/api/ext/pair", {method: "POST", credentials: "same-origin"});
    const d = await r.json();
    if(!r.ok || !d.pair_code) throw new Error(d.error || ("HTTP " + r.status));
    lastExtPairCode = d.pair_code;
    codeEl.textContent = d.pair_code;
  }catch(e){
    codeEl.textContent = "Fehler: " + e.message;
  }
}
function copyExtPairCode(){
  if(!lastExtPairCode) return;
  navigator.clipboard?.writeText(lastExtPairCode).catch(() => {});
}

// Add new portal connector from Radar UI
function toggleAddConnForm(){
  const f = document.getElementById("add-conn-form");
  if(!f) return;
  f.hidden = !f.hidden;
  if(!f.hidden) document.getElementById("add-conn-name")?.focus();
}
async function submitAddConn(ev){
  ev.preventDefault();
  const name = (document.getElementById("add-conn-name")?.value || "").trim();
  const url = (document.getElementById("add-conn-url")?.value || "").trim();
  const msg = document.getElementById("add-conn-msg");
  if(!name || !url) return;
  if(msg) msg.textContent = "⏳ Lege isoliertes Portal-Profil an…";
  try{
    const r = await fetch("/api/connectors/add", {
      method: "POST", credentials: "same-origin",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({name, login_url: url})
    });
    const d = await r.json();
    if(!r.ok) throw new Error(d.error || ("HTTP " + r.status));
    if(msg) msg.textContent = "✓ Angelegt — erscheint in ~2 Sek. mit „🔑 Im Board öffnen“ in der Ampel.";
    document.getElementById("add-conn-name").value = "";
    document.getElementById("add-conn-url").value = "";
    setTimeout(() => { toggleAddConnForm(); loadAll(); }, 2200);
  }catch(e){
    if(msg) msg.textContent = "Fehler: " + e.message;
  }
}

// Live Embedded Browser Modal (Long-Poll + Realtime on_snapshot via core/octo-browser-daemon)
let brSid = "", brLoopActive = false, brW = 1024, brH = 640, brSeq = 0;
let brWheelSum = 0, brWheelTimer = null;
async function openLiveBrowser(portalId, portalName){
  const m = document.getElementById("browser-modal");
  if(!m) return;
  brSeq = 0; brWheelSum = 0; brLoopActive = true;
  document.getElementById("br-title").textContent = portalName || portalId;
  document.getElementById("br-url").textContent = "Starte isoliertes Chrome-Profil auf VM…";
  document.getElementById("br-status").textContent = "STARTET";
  document.getElementById("br-status").className = "zone gelb";
  document.getElementById("br-notice").hidden = true;
  document.getElementById("br-vault-btn").hidden = true;
  document.getElementById("br-frame").style.display = "none";
  document.getElementById("br-placeholder").style.display = "flex";
  document.getElementById("br-placeholder").textContent = "⏳ Isolierter Browser startet (~2 Sek.)…";
  m.hidden = false;
  try{
    const r = await fetch("/api/browser/start", {
      method: "POST", credentials: "same-origin",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({portal_id: portalId})
    });
    const d = await r.json();
    if(!r.ok || !d.session_id) throw new Error(d.error || ("HTTP " + r.status));
    brSid = d.session_id;
    runBrowserPollLoop();
  }catch(e){
    brLoopActive = false;
    document.getElementById("br-placeholder").textContent = "Fehler: " + e.message;
  }
}
async function runBrowserPollLoop(){
  while(brLoopActive && brSid){
    try{
      const r = await fetch("/api/browser/" + encodeURIComponent(brSid) + "?since=" + brSeq + "&wait=1.8", {cache: "no-store", credentials: "same-origin"});
      if(!brLoopActive || !brSid) break;
      if(r.ok){
        const d = await r.json();
        if(d.status === "closed"){ closeLiveBrowser(false); break; }
        if(d.status === "error"){
          document.getElementById("br-placeholder").style.display = "flex";
          document.getElementById("br-placeholder").textContent = "Fehler: " + (d.error || "Unbekannt");
          await new Promise(res => setTimeout(res, 1000));
          continue;
        }
        if(d.vault_file){
          const vb = document.getElementById("br-vault-btn");
          if(vb){ vb.hidden = false; vb.textContent = "✓ Vault: " + d.vault_file; }
        }
        if(!d.unchanged){
          if(d.frame_seq) brSeq = d.frame_seq;
          if(d.width) brW = d.width;
          if(d.height) brH = d.height;
          if(d.url) document.getElementById("br-url").textContent = d.url;
          if(d.notice){
            const nEl = document.getElementById("br-notice");
            if(nEl){ nEl.textContent = d.notice; nEl.hidden = false; }
          }
          const stEl = document.getElementById("br-status");
          if(d.logged_in_hint){
            stEl.textContent = "✓ EINGELOGGT ERKANNT";
            stEl.className = "zone gruen";
          } else if(d.status === "active"){
            stEl.textContent = "LIVE · ISOLATED";
            stEl.className = "zone gruen";
          }
          if(d.frame_b64){
            const img = document.getElementById("br-frame");
            img.src = "data:image/jpeg;base64," + d.frame_b64;
            img.style.display = "block";
            document.getElementById("br-placeholder").style.display = "none";
          }
        }
      }
    }catch(_){
      await new Promise(res => setTimeout(res, 400));
    }
    await new Promise(res => setTimeout(res, 60));
  }
}
async function sendBrowserInput(payload){
  if(!brSid) return;
  try{
    await fetch("/api/browser/" + encodeURIComponent(brSid) + "/input", {
      method: "POST", credentials: "same-origin",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify(payload)
    });
  }catch(_){}
}
function handleBrowserFile(ev){
  const f = ev.target && ev.target.files && ev.target.files[0];
  if(!f || !brSid) return;
  if(f.size > 500 * 1024){ showInstantToast("⚠️ Datei zu groß", "Maximal 500 KB erlaubt.", "error"); return; }
  const saveVault = !!document.getElementById("br-save-vault")?.checked;
  const reader = new FileReader();
  reader.onload = () => {
    const b64 = String(reader.result || "").split(",")[1] || "";
    if(b64) sendBrowserInput({type: "upload_file", filename: f.name, content_b64: b64, save_vault: saveVault});
    ev.target.value = "";
  };
  reader.readAsDataURL(f);
}
function handleBrowserClick(ev){
  const img = document.getElementById("br-frame");
  if(!img || !brSid) return;
  const rect = img.getBoundingClientRect();
  if(!rect.width || !rect.height) return;
  const x = Math.round(((ev.clientX - rect.left) / rect.width) * brW);
  const y = Math.round(((ev.clientY - rect.top) / rect.height) * brH);
  const dot = document.getElementById("br-ripple");
  if(dot){
    dot.style.left = (ev.clientX - rect.left) + "px";
    dot.style.top = (ev.clientY - rect.top) + "px";
    dot.style.opacity = "1";
    setTimeout(() => { dot.style.opacity = "0"; }, 260);
  }
  sendBrowserInput({type: "click", x, y});
}
function handleBrowserWheel(ev){
  if(!brSid) return;
  ev.preventDefault();
  brWheelSum += ev.deltaY;
  if(!brWheelTimer){
    brWheelTimer = setTimeout(() => {
      const dy = Math.max(-1200, Math.min(1200, Math.round(brWheelSum * 1.4)));
      brWheelSum = 0; brWheelTimer = null;
      if(Math.abs(dy) >= 20) sendBrowserInput({type: "scroll", dy});
    }, 90);
  }
}
function sendBrowserText(ev){
  ev.preventDefault();
  const inp = document.getElementById("br-type-input");
  const txt = inp ? inp.value : "";
  if(!txt) return;
  const enter = !!document.getElementById("br-type-enter")?.checked;
  inp.value = "";
  sendBrowserInput({type: "type", text: txt, enter});
}
function toggleBrowserMask(chk){
  const inp = document.getElementById("br-type-input");
  if(inp) inp.type = chk.checked ? "password" : "text";
}
async function closeLiveBrowser(notify = true){
  const sid = brSid;
  brSid = ""; brLoopActive = false;
  const m = document.getElementById("browser-modal");
  if(m) m.hidden = true;
  if(notify && sid){
    fetch("/api/browser/" + encodeURIComponent(sid) + "/close", {method: "POST", credentials: "same-origin"}).catch(() => {});
  }
  setTimeout(loadAll, 1500);
}
