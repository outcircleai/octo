/* Octo Slim Unified System Catalog & Chat-First MCP Controller (deduplicated, filterable, monitoring-only). */
(() => {
  "use strict";

  const FILTER_DEFS = [
    { key: "all", label: "Alle" },
    { key: "mcp", label: "MCP" },
    { key: "vm", label: "VM & CLI" },
    { key: "system", label: "Systeme" },
    { key: "app", label: "Apps" },
    { key: "attention", label: "Handlungsbedarf", warn: true },
  ];

  function explainErr(slug, code) {
    const c = String(code || "fehler");
    if (c.includes("mcp_http_401")) {
      return `Token für ${slug} gespeichert, aber der Server meldet 401. Bei Google MCP muss die OAuth-App mit „☑ Use this client for an AI-powered agent“ erstellt sein — füge ggf. die neue JSON im Chat ein und klicke erneut „Verbinden“.`;
    }
    if (c.includes("oauth_requires_localhost_or_https")) {
      return "OAuth-Rücksprung braucht http://127.0.0.1:8787, http://localhost:8787 oder https:// im Browser.";
    }
    if (c.includes("mcp_oauth_client_missing")) {
      return "Noch keine Google Agent-OAuth-JSON hinterlegt — füge sie einfach direkt in den Chat ein.";
    }
    if (c.includes("oauth_state_expired")) return "OAuth-Sitzung abgelaufen (>15 Min). Bitte erneut auf „Verbinden“ klicken.";
    if (c.includes("oauth_state_mismatch")) return "OAuth-Sicherheitsprüfung fehlgeschlagen. Bitte erneut auf „Verbinden“ klicken.";
    return `${slug}: ${c}`;
  }

  function normKey(v) {
    return String(v || "").trim().toLowerCase();
  }

  function normUrl(v) {
    const s = String(v || "").trim().toLowerCase();
    return /^https?:\/\//.test(s) ? s.replace(/\/+$/, "") : "";
  }

  function addKeys(byKey, keys, item) {
    for (const k of keys) {
      if (k && !byKey.has(k)) byKey.set(k, item);
    }
  }

  function findByKeys(byKey, keys) {
    for (const k of keys) {
      if (k && byKey.has(k)) return byKey.get(k);
    }
    return null;
  }

  function makeSearchText(parts) {
    return parts.filter(Boolean).join(" ").toLowerCase();
  }

  function buildUnifiedSystemItems({ mcpServers = [], inventoryItems = [], systems = [], apps = [] } = {}) {
    const out = [];
    const byKey = new Map();

    for (const s of Array.isArray(mcpServers) ? mcpServers : []) {
      if (!s || typeof s !== "object") continue;
      const slug = normKey(s.name);
      if (!slug) continue;
      const urlKey = normUrl(s.url);
      const keys = [`mcp:${slug}`, `id:mcp-${slug}`, `id:${slug}`, urlKey ? `url:${urlKey}` : ""];
      if (findByKeys(byKey, keys)) continue;
      const ready = s.ready === true;
      const tools = Array.isArray(s.safe_auto_tools) ? s.safe_auto_tools : [];
      const blocked = Array.isArray(s.blocked_tools) ? s.blocked_tools : [];
      const scopes = Array.isArray(s.scopes) ? s.scopes : [];
      const item = {
        source: "mcp",
        category: "mcp",
        id: String(s.name),
        name: String(s.name),
        kind: "mcp",
        statusGroup: ready ? "ok" : "warn",
        needsAttention: !ready,
        target: String(s.url || ""),
        detail: String(s.detail || ""),
        account: "",
        chips: tools,
        raw: s,
      };
      item.searchText = makeSearchText([
        "mcp", s.auth_type, s.name, s.url, s.detail, ready ? "bereit aktiv" : "login nötig", ...tools, ...blocked, ...scopes,
      ]);
      out.push(item);
      addKeys(byKey, keys, item);
    }

    for (const it of Array.isArray(inventoryItems) ? inventoryItems : []) {
      if (!it || typeof it !== "object") continue;
      const kind = normKey(it.kind || "sys");
      const isMcp = kind === "mcp";
      const idSlug = normKey(it.id).replace(/^mcp-/, "");
      const nameSlug = normKey(it.name).replace(/^mcp-/, "");
      const urlKey = normUrl(it.target);
      const keys = isMcp
        ? [
            idSlug ? `mcp:${idSlug}` : "",
            nameSlug ? `mcp:${nameSlug}` : "",
            idSlug ? `id:mcp-${idSlug}` : "",
            idSlug ? `id:${idSlug}` : "",
            urlKey ? `url:${urlKey}` : "",
          ]
        : [
            normKey(it.id) ? `id:${normKey(it.id)}` : "",
            normKey(it.name) ? `inv:${kind}:${normKey(it.name)}` : "",
            urlKey ? `url:${urlKey}` : "",
          ];
      const existing = findByKeys(byKey, keys);
      if (existing) {
        if (!existing.account && it.account) {
          existing.account = String(it.account);
          existing.searchText = makeSearchText([existing.searchText, existing.account]);
        }
        addKeys(byKey, keys, existing);
        continue;
      }
      const st = normKey(it.status || "connected");
      const statusGroup = st === "connected" ? "ok" : st === "red" ? "red" : "off";
      const scopes = Array.isArray(it.scopes) ? it.scopes : [];
      const item = {
        source: "inventory",
        category: isMcp ? "mcp" : "vm",
        id: String(it.id || it.name || ""),
        name: String(it.name || it.id || ""),
        kind,
        statusGroup,
        needsAttention: statusGroup === "red",
        target: String(it.target || ""),
        detail: String(it.detail || ""),
        account: String(it.account || ""),
        chips: scopes,
        raw: it,
      };
      item.searchText = makeSearchText([
        kind, item.category, item.id, item.name, item.target, item.account, item.detail,
        statusGroup === "ok" ? "aktiv" : statusGroup === "red" ? "fehler red" : "aus", ...scopes,
      ]);
      out.push(item);
      addKeys(byKey, keys, item);
    }

    for (const s of Array.isArray(systems) ? systems : []) {
      if (!s || typeof s !== "object") continue;
      const urlKey = normUrl(s.target);
      const keys = [
        normKey(s.id) ? `id:${normKey(s.id)}` : "",
        normKey(s.name) ? `sys:${normKey(s.name)}` : "",
        urlKey ? `url:${urlKey}` : "",
      ];
      if (findByKeys(byKey, keys)) continue;
      const st = normKey(s.status || "unchecked");
      const statusGroup = st === "connected" ? "ok" : st === "red" ? "red" : "warn";
      const item = {
        source: "system",
        category: "system",
        id: String(s.id || s.name || ""),
        name: String(s.name || s.id || ""),
        kind: normKey(s.kind || "api"),
        statusGroup,
        needsAttention: statusGroup === "red" || statusGroup === "warn",
        target: String(s.target || ""),
        detail: String(s.note || ""),
        account: "",
        chips: s.secret_env ? [`Env: ${s.secret_env}`] : [],
        raw: s,
      };
      item.searchText = makeSearchText([
        "system", item.kind, item.id, item.name, item.target, item.detail, s.secret_env,
        statusGroup === "ok" ? "verbunden aktiv" : statusGroup === "red" ? "fehler red" : "ungeprüft",
      ]);
      out.push(item);
      addKeys(byKey, keys, item);
    }

    for (const a of Array.isArray(apps) ? apps : []) {
      if (!a || typeof a !== "object") continue;
      const urlKey = normUrl(a.url);
      const keys = [
        normKey(a.id) ? `app:${normKey(a.id)}` : "",
        urlKey ? `url:${urlKey}` : "",
      ];
      if (findByKeys(byKey, keys)) continue;
      const on = a.enabled === true;
      const item = {
        source: "app",
        category: "app",
        id: String(a.id || a.name || ""),
        name: String(a.name || a.id || ""),
        kind: "app",
        statusGroup: on ? "ok" : "off",
        needsAttention: false,
        target: String(a.url || ""),
        detail: String(a.description || ""),
        account: "",
        chips: [],
        raw: a,
      };
      item.searchText = makeSearchText([
        "app", item.id, item.name, item.target, item.detail, on ? "aktiv" : "inaktiv",
      ]);
      out.push(item);
      addKeys(byKey, keys, item);
    }

    return out;
  }

  function computeFilterCounts(items) {
    const counts = { all: 0, mcp: 0, vm: 0, system: 0, app: 0, attention: 0 };
    for (const it of Array.isArray(items) ? items : []) {
      counts.all += 1;
      if (it.category in counts) counts[it.category] += 1;
      if (it.needsAttention) counts.attention += 1;
    }
    return counts;
  }

  function filterSystemItems(items, { filter = "all", query = "" } = {}) {
    const f = String(filter || "all");
    const q = String(query || "").trim().toLowerCase();
    return (Array.isArray(items) ? items : []).filter((it) => {
      if (f === "attention" && !it.needsAttention) return false;
      if (f !== "all" && f !== "attention" && it.category !== f) return false;
      if (q && !String(it.searchText || "").includes(q)) return false;
      return true;
    });
  }

  function describeMcpScope(scopes, authType) {
    const clean = (Array.isArray(scopes) ? scopes : []).map((x) => String(x || "").trim()).filter(Boolean);
    if (!clean.length) {
      if (authType === "bearer") return "🔑 Zugang: Bearer-Token (Rechte beim Anbieter)";
      if (authType === "none") return "🌐 Zugang: Ohne Login";
      return "🔑 Zugang: OAuth aktiv";
    }
    const shorts = clean.map((s) => s.split("/").pop() || s);
    const allRead = shorts.every((s) => /\.readonly$/i.test(s));
    return allRead
      ? `🔒 Zugang: Nur Lesen (${shorts.join(", ")})`
      : `🔓 Zugang: Lesen & Ändern (${shorts.join(", ")})`;
  }

  function renderMcpPermissions(s, liveTools, esc) {
    const auto = Array.isArray(s.safe_auto_tools) ? s.safe_auto_tools : [];
    const blocked = Array.isArray(s.blocked_tools) ? s.blocked_tools : [];
    const autoSet = new Set(auto);
    const blockedSet = new Set(blocked);
    const scopeLine = `<div class="mcp-perm-row">${esc(describeMcpScope(s.scopes, s.auth_type))}</div>`;
    const autoBlock = auto.length
      ? `<div class="mcp-perm-lbl">⚡ Auto-fähig (nur mit Auto-Regel · Klick = abwählen → 1-Klick):</div>` +
        `<div class="inv-scopes">${auto.map((t) => `<button type="button" class="chip chip-btn chip-auto" data-mcp-perm="remove_auto" data-mcp-server="${esc(s.name)}" data-mcp-tool="${esc(t)}" title="Abwählen (danach immer 1-Klick)">✓ ${esc(t)} ×</button>`).join("")}</div>` +
        `<div class="muted">🛡️ Alles andere (Senden, Ändern, Löschen): immer 1-Klick-Freigabe</div>`
      : `<div class="muted">🛡️ Policy: Alle Aktionen brauchen 1-Klick-Freigabe (0 Auto-Tools)</div>`;
    const blockedBlock = blocked.length
      ? `<div class="mcp-perm-lbl">🚫 Gesperrt (serverseitig blockiert · Klick = wieder 1-Klick):</div>` +
        `<div class="inv-scopes">${blocked.map((t) => `<button type="button" class="chip chip-btn chip-blocked" data-mcp-perm="unblock" data-mcp-server="${esc(s.name)}" data-mcp-tool="${esc(t)}" title="Sperre aufheben (wird wieder 1-Klick)">🚫 ${esc(t)} ↺</button>`).join("")}</div>`
      : "";
    let liveBlock = "";
    if (Array.isArray(liveTools) && liveTools.length) {
      const clickTools = liveTools.filter((t) => !autoSet.has(t) && !blockedSet.has(t));
      liveBlock = `<details class="mcp-tools-box" open><summary>Alle ${liveTools.length} Server-Tools (${clickTools.length} × 1-Klick · Klick = sperren)</summary>` +
        (clickTools.length
          ? `<div class="inv-scopes" style="margin-top:6px">${clickTools.map((t) => `<button type="button" class="chip chip-btn" data-mcp-perm="block" data-mcp-server="${esc(s.name)}" data-mcp-tool="${esc(t)}" title="Tool komplett sperren">🛡️ ${esc(t)} 🚫</button>`).join("")}</div>`
          : `<div class="muted" style="margin-top:4px">Alle Server-Tools sind oben zugeordnet.</div>`) +
        `</details>`;
    }
    return `<div class="mcp-perms">${scopeLine}${autoBlock}${blockedBlock}${liveBlock}</div>`;
  }

  function renderUnifiedCard(it, { esc, safeHref, liveTools }) {
    if (it.source === "mcp") {
      const s = it.raw;
      const ready = s.ready === true;
      const href = safeHref(s.url);
      const loginBtn = !ready && s.auth_type === "oauth"
        ? `<button type="button" class="btn btn-primary btn-sm" data-mcp-oauth="${esc(s.name)}">Mit Google verbinden</button>`
        : "";
      const accLine = it.account ? `<div><strong>Account:</strong> <code>${esc(it.account)}</code></div>` : "";
      const srvTools = liveTools && liveTools[s.name];
      return `<article class="card">
        <div class="card-head">
          <div>
            <span class="pill pill-muted">MCP · ${esc(String(s.auth_type || "none").toUpperCase())}</span>
            <span class="pill ${ready ? "pill-ok" : "pill-warn"}">${ready ? "🟢 Bereit" : "🟡 Login nötig"}</span>
          </div>
          <span class="muted">${href ? `<a href="${esc(href)}" target="_blank" rel="noopener noreferrer">${esc(href)}</a>` : esc(s.url || "")}</span>
        </div>
        <div class="card-title">${esc(s.name)}</div>
        ${accLine}
        ${s.detail ? `<div class="muted">${esc(s.detail)}</div>` : ""}
        ${renderMcpPermissions(s, srvTools, esc)}
        <div class="card-btns">
          ${loginBtn}
          <button type="button" class="btn btn-sm" data-mcp-test="${esc(s.name)}">${srvTools ? "Tools aktualisieren" : "Tools & Test"}</button>
          <button type="button" class="btn btn-ghost btn-sm" data-mcp-offboard="${esc(s.name)}">Offboarding / Chat</button>
        </div>
      </article>`;
    }

    if (it.source === "inventory") {
      const raw = it.raw;
      const st = normKey(raw.status || "connected");
      const stCls = st === "connected" ? "pill-ok" : st === "red" ? "pill-danger" : "pill-muted";
      const stTxt = st === "connected" ? "🟢 Aktiv" : st === "red" ? "🔴 Fehler" : "⏸ Aus";
      const href = safeHref(raw.target);
      const scopes = it.chips || [];
      const accLine = raw.account
        ? `<div><strong>Account:</strong> <code>${esc(raw.account)}</code></div>`
        : it.kind === "oauth"
          ? `<div class="muted">🚩 Account nicht aufgelöst</div>`
          : "";
      return `<article class="card">
        <div class="card-head">
          <div><span class="pill pill-muted">${esc(String(raw.kind || "sys").toUpperCase())}</span> <span class="pill ${stCls}">${stTxt}</span></div>
          <span class="muted">${href ? `<a href="${esc(href)}" target="_blank" rel="noopener noreferrer">${esc(href)}</a>` : esc(raw.target || "")}</span>
        </div>
        <div class="card-title">${esc(raw.name || raw.id)}</div>
        ${accLine}
        ${scopes.length ? `<div class="inv-scopes">${scopes.map((sc) => `<span class="chip">${esc(sc)}</span>`).join("")}</div>` : ""}
        ${raw.detail ? `<div class="${st === "red" ? "goal-diag" : "muted"}">${esc(raw.detail)}</div>` : ""}
        <div class="card-btns">
          ${st === "red"
            ? `<button type="button" class="btn btn-primary btn-sm" data-inv-discuss="${esc(raw.id)}">Im Chat klären</button>`
            : `<button type="button" class="btn btn-ghost btn-sm" data-inv-offboard="${esc(raw.id)}">Offboarding / Chat</button>`}
        </div>
      </article>`;
    }

    if (it.source === "system") {
      const s = it.raw;
      const st = normKey(s.status || "unchecked");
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
          ${st === "red" ? `<button type="button" class="btn btn-primary btn-sm" data-sys-discuss="${esc(s.id)}">Im Chat klären</button>` : ""}
          <button type="button" class="btn btn-ghost btn-sm" data-sys-offboard="${esc(s.id)}">Offboarding / Chat</button>
        </div>
      </article>`;
    }

    const a = it.raw;
    const on = a.enabled === true;
    const href = safeHref(a.url);
    return `<article class="card">
      <div class="card-head">
        <div>
          <span class="pill pill-muted">APP</span>
          <span class="pill ${on ? "pill-ok" : "pill-muted"}">${on ? "🟢 Aktiv" : "⏸ Inaktiv"}</span>
          <span class="pill pill-muted">${a.builtin ? "Octo App" : "Eigene App"}</span>
        </div>
        ${on && href ? `<a href="${esc(href)}" target="_blank" rel="noopener noreferrer">Öffnen ↗</a>` : ""}
      </div>
      <div class="card-title">${esc(a.name || a.id)}</div>
      ${a.description ? `<div class="muted">${esc(a.description)}</div>` : ""}
      <div class="card-btns">
        <button type="button" class="btn btn-ghost btn-sm" data-app-chat="${esc(a.id)}" data-app-mode="${on ? "offboard" : "onboard"}">${on ? "Offboarding / Chat" : "Onboarding / Chat"}</button>
      </div>
    </article>`;
  }

  function createMcpController({ api, poll, setTab, esc, safeHref, getData, openConnectChat, openOffboardChat }) {
    const $ = (id) => document.getElementById(id);
    const st = { servers: [], googleReady: false, filter: "all", query: "", liveTools: Object.create(null) };

    function flash(kind, text) {
      const box = $("mcp-flash");
      if (!box) return;
      if (!text) { box.className = "hidden"; box.textContent = ""; return; }
      box.className = kind === "ok" ? "goal-healed" : kind === "warn" ? "mcp-warn" : "goal-diag";
      box.textContent = text;
    }

    function reportErr(msg) {
      flash("err", msg);
      const sysPanel = $("panel-system");
      if (sysPanel && sysPanel.classList.contains("hidden")) alert(msg);
    }

    function renderSystem(bootData) {
      const data = bootData || (getData ? getData() : {}) || {};
      const pill = $("mcp-client-pill");
      if (pill) {
        pill.textContent = st.googleReady ? "🟢 OAuth-App bereit" : "🟡 OAuth-JSON fehlt";
        pill.className = `pill ${st.googleReady ? "pill-ok" : "pill-warn"}`;
      }
      const inv = data.inventory || { updated_at: "", items: [] };
      const upd = $("inv-updated");
      if (upd) upd.textContent = inv.updated_at ? `VM-Stand: ${inv.updated_at}` : "MCP · CLI · Browser · Systeme · Apps";

      const items = buildUnifiedSystemItems({
        mcpServers: st.servers,
        inventoryItems: inv.items,
        systems: data.systems,
        apps: data.apps,
      });
      const counts = computeFilterCounts(items);
      if (st.filter !== "all" && !counts[st.filter]) st.filter = "all";

      const fltEl = $("sys-filters");
      if (fltEl) {
        fltEl.innerHTML = FILTER_DEFS
          .filter((d) => d.key === "all" || counts[d.key] > 0)
          .map((d) => {
            const cls = `flt-btn${d.warn ? " flt-warn" : ""}${st.filter === d.key ? " active" : ""}`;
            return `<button type="button" class="${cls}" data-sys-filter="${d.key}" aria-pressed="${st.filter === d.key}">${esc(d.label)} <span>(${counts[d.key]})</span></button>`;
          })
          .join("");
      }

      const listEl = $("panel-system-list");
      if (!listEl) return;
      if (!items.length) {
        listEl.innerHTML = `<div class="card mcp-empty"><div class="muted">Noch keine Verbindungen, VM-Tools oder Apps aktiv.</div>` +
          `<button type="button" class="btn btn-primary btn-sm" data-mcp-connect-chat="1">+ Onboarding im Chat</button></div>`;
        return;
      }
      const visible = filterSystemItems(items, { filter: st.filter, query: st.query });
      if (!visible.length) {
        listEl.innerHTML = `<div class="card mcp-empty"><div class="muted">Keine Einträge für diesen Filter.</div>` +
          `<button type="button" class="btn btn-sm" data-sys-filter-reset="1">Filter zurücksetzen</button></div>`;
        return;
      }
      listEl.innerHTML = visible.map((it) => renderUnifiedCard(it, { esc, safeHref, liveTools: st.liveTools })).join("");
    }

    async function refresh() {
      try {
        const res = await api("/api/mcp/servers");
        if (res.status === 200 && res.body) {
          st.servers = Array.isArray(res.body.servers) ? res.body.servers : [];
          st.googleReady = res.body.google_client_ready === true;
          renderSystem();
        }
      } catch (err) {
        flash("err", `MCP-Status nicht ladbar: ${err.message}`);
      }
    }

    function handleReturnHash() {
      const h = String(window.location.hash || "");
      if (!h.startsWith("#mcp=")) return;
      const parts = h.slice(5).split(":");
      const kind = parts[0] || "err";
      const slug = parts[1] || "mcp";
      const detail = parts.slice(2).join(":");
      try { window.history.replaceState(null, "", window.location.pathname + window.location.search); } catch (_) {}
      setTab("system");
      if (kind === "ok") {
        flash("ok", `🟢 ${slug} erfolgreich verbunden & live getestet (${detail || "0"} Tools verfügbar).`);
      } else if (kind === "warn") {
        flash("warn", `🟡 ${explainErr(slug, detail)}`);
      } else {
        flash("err", `🔴 Verbindung fehlgeschlagen — ${explainErr(slug, detail)}`);
      }
    }

    async function handleClick(t) {
      if (t.dataset.sysFilter) {
        st.filter = t.dataset.sysFilter;
        renderSystem();
        return true;
      }
      if (t.dataset.sysFilterReset) {
        st.filter = "all";
        st.query = "";
        const inp = $("sys-search");
        if (inp) inp.value = "";
        renderSystem();
        return true;
      }
      if (t.dataset.mcpConnectChat) {
        if (openConnectChat) openConnectChat(st.googleReady);
        return true;
      }
      if (t.dataset.mcpOffboard) {
        const slug = t.dataset.mcpOffboard;
        const srv = st.servers.find((x) => x && x.name === slug) || { name: slug };
        if (openOffboardChat) {
          openOffboardChat({ kind: "MCP-Server", id: slug, name: slug, detail: srv.url || "" });
        }
        return true;
      }
      if (t.dataset.mcpOauth) {
        const slug = t.dataset.mcpOauth;
        t.disabled = true;
        try {
          const res = await api(`/api/mcp/${encodeURIComponent(slug)}/oauth/start`, { method: "POST", body: "{}" });
          const authUrl = String((res.body && res.body.auth_url) || "");
          if (!authUrl.startsWith("https://")) throw new Error("Ungültige OAuth-URL");
          window.location.assign(authUrl);
        } catch (err) {
          t.disabled = false;
          reportErr(explainErr(slug, err.message));
        }
        return true;
      }
      if (t.dataset.mcpPerm) {
        const srv = t.dataset.mcpServer;
        const tool = t.dataset.mcpTool;
        const action = t.dataset.mcpPerm;
        if (!srv || !tool) return true;
        t.disabled = true;
        try {
          await api(`/api/mcp/${encodeURIComponent(srv)}/permissions`, {
            method: "POST",
            body: JSON.stringify({ action, tool }),
          });
          const msg = action === "remove_auto"
            ? `🛡️ ${srv}:${tool} abgewählt — ab sofort immer 1-Klick-Freigabe.`
            : action === "block"
              ? `🚫 ${srv}:${tool} dauerhaft gesperrt (serverseitig blockiert).`
              : `🛡️ ${srv}:${tool} entsperrt — wieder als 1-Klick-Freigabe nutzbar.`;
          flash(action === "block" ? "warn" : "ok", msg);
          await refresh();
          await poll(true);
        } catch (err) {
          t.disabled = false;
          reportErr(explainErr(srv, err.message));
        }
        return true;
      }
      if (t.dataset.mcpTest) {
        const slug = t.dataset.mcpTest;
        t.disabled = true;
        const prev = t.textContent;
        t.textContent = "Lade Tools …";
        try {
          const res = await api(`/api/mcp/${encodeURIComponent(slug)}/test`, { method: "POST", body: "{}" });
          const tools = Array.isArray(res.body && res.body.tools) ? res.body.tools : [];
          st.liveTools[slug] = tools;
          flash("ok", `🟢 ${slug} live erreichbar (${(res.body && res.body.tool_count) || tools.length} Tools geladen).`);
          await refresh();
          await poll(true);
        } catch (err) {
          reportErr(explainErr(slug, err.message));
        } finally {
          t.textContent = prev;
          t.disabled = false;
        }
        return true;
      }
      return false;
    }

    const searchInp = $("sys-search");
    if (searchInp) {
      searchInp.addEventListener("input", () => {
        st.query = String(searchInp.value || "");
        renderSystem();
      });
    }

    document.addEventListener("submit", async (ev) => {
      const form = ev.target && ev.target.closest ? ev.target.closest("form[data-mcp-token-form]") : null;
      if (!form) return;
      ev.preventDefault();
      const slug = form.dataset.mcpTokenForm;
      const inp = form.querySelector("input[name='token']");
      const btn = form.querySelector("button[type='submit']");
      const tok = String((inp && inp.value) || "").trim();
      if (!slug || !tok) return;
      if (inp) inp.value = "";
      if (btn) btn.disabled = true;
      const statusEl = form.querySelector(".mcp-tok-status");
      if (statusEl) statusEl.textContent = "";
      try {
        const res = await api(`/api/mcp/${encodeURIComponent(slug)}/token`, {
          method: "POST", body: JSON.stringify({ token: tok }),
        });
        const ok = Boolean(res.body && res.body.test_ok);
        const msg = ok
          ? `🟢 ${slug} verbunden (${(res.body.test && res.body.test.tool_count) || 0} Tools live geprüft).`
          : `🟡 Token für ${slug} gespeichert (0600 lokal), Live-Test meldet: ${(res.body && res.body.test && res.body.test.error) || "Fehler"}`;
        flash(ok ? "ok" : "warn", msg);
        if (statusEl) statusEl.textContent = ok ? "🟢 Gespeichert & getestet" : "🟡 Gespeichert (Test prüfen)";
        await refresh();
        await poll(true);
      } catch (err) {
        if (statusEl) statusEl.textContent = "🔴 Fehler";
        reportErr(explainErr(slug, err.message));
      } finally {
        if (btn) btn.disabled = false;
      }
    });

    handleReturnHash();
    refresh();
    return { refresh, renderSystem, handleClick, isGoogleReady: () => st.googleReady };
  }

  window.OctoMcp = { createMcpController, buildUnifiedSystemItems, filterSystemItems, computeFilterCounts };
})();
