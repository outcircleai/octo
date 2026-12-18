/* Octo Slim Central 14-Day Calendar (Goals + Scheduled 1-Click Actions, 100% generic OSS). */
window.OctoCal = (() => {
  "use strict";
  const WDAYS = ["Mo", "Di", "Mi", "Do", "Fr", "Sa", "So"];
  const pad2 = (n) => String(n).padStart(2, "0");
  const dayKey = (d) => `${d.getFullYear()}-${pad2(d.getMonth() + 1)}-${pad2(d.getDate())}`;
  const pyWeekday = (d) => (d.getDay() + 6) % 7;

  function formatWeekdays(days) {
    if (!Array.isArray(days) || !days.length || days.length >= 7) return "Täglich";
    const s = [...new Set(days.filter((x) => Number.isInteger(x) && x >= 0 && x <= 6))].sort((a, b) => a - b);
    if (!s.length || s.length >= 7) return "Täglich";
    if (s.join(",") === "0,1,2,3,4") return "Mo–Fr";
    if (s.join(",") === "5,6") return "Sa–So";
    return s.map((i) => WDAYS[i]).join(", ");
  }

  function formatLocalTs(iso) {
    const ms = Date.parse(iso || "");
    if (!Number.isFinite(ms)) return "";
    const d = new Date(ms);
    return `${WDAYS[pyWeekday(d)]} ${pad2(d.getDate())}.${pad2(d.getMonth() + 1)}. ${pad2(d.getHours())}:${pad2(d.getMinutes())}`;
  }

  function render(data, esc) {
    const el = document.getElementById("panel-calendar");
    const cnt = document.getElementById("cnt-cal");
    if (!el) return;
    const goals = (data.goals || []).filter((g) => g && g.paused !== true);
    const cards = (data.cards || []).filter((c) => c && (c.status === "open" || c.status === "executing") && c.run_after && Number.isFinite(Date.parse(c.run_after)));
    const now = new Date();
    const days = [];
    const byDay = new Map();
    for (let i = 0; i < 14; i++) {
      const d = new Date(now.getFullYear(), now.getMonth(), now.getDate() + i);
      const wd = pyWeekday(d);
      const bucket = { key: dayKey(d), lbl: `${i === 0 ? "Heute · " : i === 1 ? "Morgen · " : ""}${WDAYS[wd]} ${pad2(d.getDate())}.${pad2(d.getMonth() + 1)}.`, items: [] };
      days.push(bucket);
      byDay.set(bucket.key, bucket);
      for (const g of goals) {
        if (!g.daily_at || (Array.isArray(g.weekdays) && g.weekdays.length && !g.weekdays.includes(wd))) continue;
        bucket.items.push({ kind: "goal", time: String(g.daily_at), title: g.name || g.id, scope: g.scope || "all", id: g.id });
      }
    }
    let plannedCount = 0;
    for (const c of cards) {
      const d = new Date(Date.parse(c.run_after));
      const bucket = byDay.get(dayKey(d));
      if (!bucket) continue;
      plannedCount++;
      bucket.items.push({ kind: "card", time: `${pad2(d.getHours())}:${pad2(d.getMinutes())}`, title: c.title || c.id, status: c.status, id: c.id });
    }
    if (cnt) cnt.textContent = String(plannedCount);
    const ivs = goals.filter((g) => g.interval_s && !g.daily_at);
    const ivHtml = ivs.length ? `<article class="card"><div class="cal-head"><strong>Laufende Intervalle</strong><span class="muted">${ivs.length} aktiv</span></div>${ivs.map((g) => {
      const iv = Number(g.interval_s) >= 3600 ? `Alle ${Math.round(Number(g.interval_s) / 3600)} Std` : `Alle ${Math.max(1, Math.round(Number(g.interval_s) / 60))} Min`;
      const wd = Array.isArray(g.weekdays) && g.weekdays.length ? ` (${formatWeekdays(g.weekdays)})` : "";
      return `<div class="cal-row"><span class="cal-time">${esc(iv + wd)}</span><span class="cal-title">${esc(g.name || g.id)}</span><span class="pill pill-muted">${esc(g.scope || "all")}</span></div>`;
    }).join("")}</article>` : "";
    const bar = `<div class="goal-bar"><span class="muted">Nächste 14 Tage · ${plannedCount} geplante Aktion(en) · ${goals.length} aktive Goals</span><button type="button" id="btn-cal-chat" class="btn btn-sm">+ Per Chat planen</button></div>`;
    const listHtml = days.filter((b) => b.items.length > 0).map((b) => {
      b.items.sort((a, x) => a.time.localeCompare(x.time));
      const rows = b.items.map((it) => it.kind === "card"
        ? `<div class="cal-row cal-row-card"><span class="cal-time">${esc(it.time)}</span><span class="cal-title"><strong>${esc(it.title)}</strong></span><span class="pill ${it.status === "executing" ? "pill-ok" : "pill-warn"}">${it.status === "executing" ? "🟢 Geplant" : "🟡 Entwurf"}</span><button type="button" class="btn btn-ghost btn-sm" data-act="chat" data-cid="${esc(it.id)}">Chat</button></div>`
        : `<div class="cal-row"><span class="cal-time">${esc(it.time)}</span><span class="cal-title">${esc(it.title)}</span><span class="pill pill-muted">${esc(it.scope)}</span></div>`
      ).join("");
      return `<article class="card"><div class="cal-head"><strong>${esc(b.lbl)}</strong><span class="muted">${b.items.length} Einträge</span></div>${rows}</article>`;
    }).join("");
    el.innerHTML = bar + ivHtml + (listHtml || `<article class="card"><div class="muted">Keine geplanten Takte oder Termine in den nächsten 14 Tagen.</div></article>`);
  }

  return { formatWeekdays, formatLocalTs, render };
})();
