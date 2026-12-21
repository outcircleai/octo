/* Octo Slim Central 14-Day Calendar (Goals + Scheduled 1-Click Actions, 100% generic OSS). */
window.OctoCal = (() => {
  "use strict";
  const WDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
  const pad2 = (n) => String(n).padStart(2, "0");
  const dayKey = (d) => `${d.getFullYear()}-${pad2(d.getMonth() + 1)}-${pad2(d.getDate())}`;
  const pyWeekday = (d) => (d.getDay() + 6) % 7;

  function formatWeekdays(days) {
    if (!Array.isArray(days) || !days.length || days.length >= 7) return "Daily";
    const s = [...new Set(days.filter((x) => Number.isInteger(x) && x >= 0 && x <= 6))].sort((a, b) => a - b);
    if (!s.length || s.length >= 7) return "Daily";
    if (s.join(",") === "0,1,2,3,4") return "Mon–Fri";
    if (s.join(",") === "5,6") return "Sat–Sun";
    return s.map((i) => WDAYS[i]).join(", ");
  }

  function formatLocalTs(iso) {
    const ms = Date.parse(iso || "");
    if (!Number.isFinite(ms)) return "";
    const d = new Date(ms);
    return `${WDAYS[pyWeekday(d)]} ${pad2(d.getMonth() + 1)}/${pad2(d.getDate())} ${pad2(d.getHours())}:${pad2(d.getMinutes())}`;
  }

  function safeHref(raw) {
    const s = String(raw || "").trim();
    return /^https?:\/\//i.test(s) ? s : "";
  }

  function goalTodayState(g, todayKey) {
    const ms = Date.parse((g && g.last_run_at) || "");
    if (!Number.isFinite(ms) || dayKey(new Date(ms)) !== todayKey) return "";
    const st = String(g.last_status || "").toUpperCase();
    return st === "GREEN" || st === "NEEDS_OWNER" || st === "RED" ? st : "";
  }

  function statusMeta(st) {
    if (st === "GREEN" || st === "done") return { cls: "cal-row-ok", pill: "pill-ok", lbl: "✅ Verified" };
    if (st === "NEEDS_OWNER") return { cls: "cal-row-warn", pill: "pill-warn", lbl: "🟡 Needs Owner" };
    if (st === "RED" || st === "failed") return { cls: "cal-row-err", pill: "pill-danger", lbl: "🔴 Failed" };
    return null;
  }

  function render(data, esc) {
    const el = document.getElementById("panel-calendar");
    const cnt = document.getElementById("cnt-cal");
    if (!el) return;
    const goals = (data.goals || []).filter((g) => g && g.paused !== true);
    const now = new Date();
    const todayKey = dayKey(now);
    const allCards = (data.cards || []).filter(Boolean);
    const days = [];
    const byDay = new Map();
    for (let i = 0; i < 14; i++) {
      const d = new Date(now.getFullYear(), now.getMonth(), now.getDate() + i);
      const wd = pyWeekday(d);
      const bucket = { key: dayKey(d), lbl: `${i === 0 ? "Today · " : i === 1 ? "Tomorrow · " : ""}${WDAYS[wd]} ${pad2(d.getMonth() + 1)}/${pad2(d.getDate())}`, items: [] };
      days.push(bucket);
      byDay.set(bucket.key, bucket);
      for (const g of goals) {
        if (!g.daily_at || (Array.isArray(g.weekdays) && g.weekdays.length && !g.weekdays.includes(wd))) continue;
        const pt = g.planned_titles && typeof g.planned_titles === "object" ? String(g.planned_titles[bucket.key] || "").trim() : "";
        const st = i === 0 ? goalTodayState(g, todayKey) : "";
        bucket.items.push({ kind: "goal", time: String(g.daily_at), title: g.name || g.id, detail: pt, scope: g.scope || "all", status: st, id: g.id });
      }
    }
    let plannedCount = 0;
    for (const c of allCards) {
      const st = String(c.status || "");
      if ((st === "open" || st === "executing") && c.run_after && Number.isFinite(Date.parse(c.run_after))) {
        const d = new Date(Date.parse(c.run_after));
        const bucket = byDay.get(dayKey(d));
        if (!bucket) continue;
        plannedCount++;
        bucket.items.push({ kind: "card", time: `${pad2(d.getHours())}:${pad2(d.getMinutes())}`, title: c.title || c.id, status: st, receipt: "", id: c.id });
      } else if (st === "done" || st === "failed") {
        const tsMs = Date.parse(c.run_after || c.updated_at || c.created_at || "");
        if (!Number.isFinite(tsMs) || dayKey(new Date(tsMs)) !== todayKey) continue;
        const d = new Date(tsMs);
        const bucket = byDay.get(todayKey);
        if (bucket) bucket.items.push({ kind: "card", time: `${pad2(d.getHours())}:${pad2(d.getMinutes())}`, title: c.title || c.id, status: st, receipt: safeHref(c.receipt_url), id: c.id });
      }
    }
    if (cnt) cnt.textContent = String(plannedCount);
    const ivs = goals.filter((g) => g.interval_s && !g.daily_at);
    const ivHtml = ivs.length ? `<article class="card"><div class="cal-head"><strong>Recurring Intervals</strong><span class="muted">${ivs.length} active</span></div>${ivs.map((g) => {
      const iv = Number(g.interval_s) >= 3600 ? `Every ${Math.round(Number(g.interval_s) / 3600)}h` : `Every ${Math.max(1, Math.round(Number(g.interval_s) / 60))}m`;
      const wd = Array.isArray(g.weekdays) && g.weekdays.length ? ` (${formatWeekdays(g.weekdays)})` : "";
      const sm = statusMeta(goalTodayState(g, todayKey));
      return `<div class="cal-row${sm ? " " + sm.cls : ""}"><span class="cal-time">${esc(iv + wd)}</span><span class="cal-title">${esc(g.name || g.id)}</span>${sm ? `<span class="pill ${sm.pill}">${sm.lbl}</span>` : `<span class="pill pill-muted">${esc(g.scope || "all")}</span>`}</div>`;
    }).join("")}</article>` : "";
    const bar = `<div class="goal-bar"><span class="muted">Next 14 days · ${plannedCount} scheduled action(s) · ${goals.length} active goals</span><button type="button" id="btn-cal-chat" class="btn btn-sm">+ Schedule via Chat</button></div>`;
    const listHtml = days.filter((b) => b.items.length > 0).map((b) => {
      b.items.sort((a, x) => a.time.localeCompare(x.time));
      const rows = b.items.map((it) => {
        const sm = statusMeta(it.status);
        if (it.kind === "card") {
          const rowCls = sm ? sm.cls : "cal-row-card";
          const pillHtml = sm ? `<span class="pill ${sm.pill}">${sm.lbl}</span>` : `<span class="pill ${it.status === "executing" ? "pill-ok" : "pill-warn"}">${it.status === "executing" ? "🟢 Scheduled" : "🟡 Draft"}</span>`;
          const recHtml = it.receipt ? `<a class="btn btn-ghost btn-sm" href="${esc(it.receipt)}" target="_blank" rel="noopener noreferrer">Receipt ↗</a>` : "";
          return `<div class="cal-row ${rowCls}"><span class="cal-time">${esc(it.time)}</span><span class="cal-title"><strong>${esc(it.title)}</strong></span>${pillHtml}${recHtml}<button type="button" class="btn btn-ghost btn-sm" data-act="chat" data-cid="${esc(it.id)}">Chat</button></div>`;
        }
        return `<div class="cal-row${sm ? " " + sm.cls : ""}"><span class="cal-time">${esc(it.time)}</span><span class="cal-title">${it.detail ? `<strong>${esc(it.detail)}</strong> <span class="muted">· ${esc(it.title)}</span>` : esc(it.title)}</span>${sm ? `<span class="pill ${sm.pill}">${sm.lbl}</span>` : `<span class="pill pill-muted">${esc(it.scope)}</span>`}</div>`;
      }).join("");
      return `<article class="card"><div class="cal-head"><strong>${esc(b.lbl)}</strong><span class="muted">${b.items.length} item(s)</span></div>${rows}</article>`;
    }).join("");
    el.innerHTML = bar + ivHtml + (listHtml || `<article class="card"><div class="muted">No scheduled runs or actions in the next 14 days.</div></article>`);
  }

  return { formatWeekdays, formatLocalTs, render };
})();
