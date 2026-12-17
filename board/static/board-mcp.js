/* Octo Slim Unified System Catalog & Chat-First MCP Controller (deduplicated, filterable, monitoring-only). */
(() => {
  "use strict";

  const FILTER_DEFS = [
    { key: "all", label: "Alle" },
    { key: "mcp", label: "MCP" },
    { key: "cli", label: "CLI" },
    { key: "repo", label: "Repos" },
    { key: "browser", label: "Browser" },
    { key: "system", label: "Systeme" },
    { key: "app", label: "Apps" },
    { key: "suggestion", label: "Vorschläge" },
    { key: "attention", label: "Handlungsbedarf", warn: true },
  ];
  const INV_CATS = { mcp: "mcp", cli: "cli", repo: "repo", browser: "browser", suggestion: "suggestion" };
  const INV_KIND_LABELS = { cli: "Offizielle CLI", repo: "Git-Repo", browser: "VM Chrome", suggestion: "Vorschlag", mcp: "MCP" };
  const CLI_LOGIN_TOOLS = new Set(["colab", "gcloud", "gh"]);

  function explainErr(slug, code) {
    const c = String(code || "fehler");
    if (c.includes("mcp_http_401")) return `Token für ${slug} gespeichert, aber der Server meldet 401. Bei Google MCP muss die OAuth-App mit „☑ Use this client for an AI-powered agent“ erstellt sein — füge ggf. die neue JSON im Chat ein und klicke erneut „Verbinden“.`;
    if (c.includes("oauth_requires_localhost_or_https")) return "OAuth-Rücksprung braucht http://127.0.0.1:8787, http://localhost:8787 oder https:// im Browser.";
    if (c.includes("mcp_oauth_client_missing")) return "Noch keine Google Agent-OAuth-JSON hinterlegt — füge sie einfach direkt in den Chat ein.";
    if (c.includes("mcp_oauth_scope_mismatch")) return `Rechte für ${slug} wurden geändert — klicke kurz auf „Mit Google verbinden“, um sie bei Google zu bestätigen.`;
    if (c.includes("oauth_state_expired")) return "OAuth-Sitzung abgelaufen (>15 Min). Bitte erneut auf „Verbinden“ klicken.";
    if (c.includes("oauth_state_mismatch")) return "OAuth-Sicherheitsprüfung fehlgeschlagen. Bitte erneut auf „Verbinden“ klicken.";
    if (c.includes("cli_keyring_ready_retry")) return `${slug}: Headless-Keyring (0600) wurde automatisch eingerichtet — bitte einmal erneut auf „Verbinden“ klicken.`;
    if (c.includes("cli_keyring_unavailable")) return `${slug}: OS-Keyring auf der VM gesperrt/nicht verfügbar — Token konnte nicht dauerhaft gespeichert werden.`;
    if (c.includes("cli_login_expired")) return `${slug}: Login-Sitzung abgelaufen (>5 Min) — bitte erneut auf „Verbinden“ klicken.`;
    if (c.includes("cli_not_installed")) return `${slug}: Offizielle CLI ist auf dieser VM noch nicht installiert.`;
    if (c.includes("cli_device_login_pending")) return `${slug}: Anmeldung im Browser noch offen — bitte zuerst auf GitHub bestätigen und dann erneut prüfen.`;
    if (c.includes("chrome_cdp_offline")) return `${slug}: VM-Chrome (CDP) ist nicht erreichbar — Browser auf der VM starten.`;
    return `${slug}: ${c}`;
  }

  function normKey(v) { return String(v || "").trim().toLowerCase(); }
  function normUrl(v) { const s = String(v || "").trim().toLowerCase(); return /^https?:\/\//.test(s) ? s.replace(/\/+$/, "") : ""; }
  function addKeys(byKey, keys, item) { for (const k of keys) { if (k && !byKey.has(k)) byKey.set(k, item); } }
  function findByKeys(byKey, keys) { for (const k of keys) { if (k && byKey.has(k)) return byKey.get(k); } return null; }
  function makeSearchText(parts) { return parts.filter(Boolean).join(" ").toLowerCase(); }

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
      const mode = s.access_mode === "read" || s.access_mode === "write" ? s.access_mode : "";
      const scopes = Array.isArray(s.scopes) ? s.scopes : [];
      const item = {
        source: "mcp", category: "mcp", id: String(s.name), name: String(s.name), kind: "mcp",
        statusGroup: ready ? "ok" : "warn", needsAttention: !ready, target: String(s.url || ""),
        detail: String(s.detail || ""), account: String(s.account || ""), chips: [], raw: s,
      };
      item.searchText = makeSearchText([
        "mcp", s.auth_type, s.name, s.url, s.account, s.detail,
        ready ? "bereit aktiv" : "login nötig",
        mode === "read" ? "nur lesen read only" : mode === "write" ? "lesen schreiben write" : "",
        ...scopes,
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
      const statusGroup = st === "connected" ? "ok" : st === "needs_auth" ? "warn" : st === "red" ? "red" : st === "suggestion" ? "suggest" : "off";
      const scopes = Array.isArray(it.scopes) ? it.scopes : [];
      const item = {
        source: "inventory", category: INV_CATS[kind] || "cli", id: String(it.id || it.name || ""),
        name: String(it.name || it.id || ""), kind, statusGroup,
        needsAttention: statusGroup === "red" || statusGroup === "warn",
        target: String(it.target || ""), detail: String(it.detail || ""), account: String(it.account || ""), chips: scopes, raw: it,
      };
      item.searchText = makeSearchText([
        kind, item.category, item.id, item.name, item.target, item.account, item.detail,
        statusGroup === "ok" ? "aktiv" : statusGroup === "warn" ? "login nötig" : statusGroup === "red" ? "fehler red" : statusGroup === "suggest" ? "vorschlag emp" : "aus", ...scopes,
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
        source: "system", category: "system", id: String(s.id || s.name || ""), name: String(s.name || s.id || ""),
        kind: normKey(s.kind || "api"), statusGroup, needsAttention: statusGroup === "red" || statusGroup === "warn",
        target: String(s.target || ""), detail: String(s.note || ""), account: "",
        chips: s.secret_env ? [`Env: ${s.secret_env}`] : [], raw: s,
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
        source: "app", category: "app", id: String(a.id || a.name || ""), name: String(a.name || a.id || ""),
        kind: "app", statusGroup: on ? "ok" : "off", needsAttention: false,
        target: String(a.url || ""), detail: String(a.description || ""), account: "", chips: [], raw: a,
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
    const counts = { all: 0, mcp: 0, cli: 0, repo: 0, browser: 0, system: 0, app: 0, suggestion: 0, attention: 0 };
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

  function renderMcpAccess(s, esc) {
    const mode = s.access_mode === "read" || s.access_mode === "write" ? s.access_mode : "";
    if (!mode) return "";
    const note = s.needs_reauth === true
      ? `<div class="mcp-reauth-note">🟡 Rechte geändert — kurz über „Mit Google verbinden“ bestätigen.</div>`
      : "";
    return `<div class="mcp-access-wrap">` +
      `<div class="mcp-access-bar" role="group" aria-label="Zugriffsrechte ${esc(s.name)}">` +
        `<button type="button" class="mcp-mode-btn${mode === "read" ? " active" : ""}" data-mcp-access="read" data-mcp-server="${esc(s.name)}" aria-pressed="${mode === "read"}">🔒 Nur Lesen</button>` +
        `<button type="button" class="mcp-mode-btn${mode === "write" ? " active is-write" : ""}" data-mcp-access="write" data-mcp-server="${esc(s.name)}" aria-pressed="${mode === "write"}">🔓 Lesen &amp; Schreiben</button>` +
      `</div>${note}</div>`;
  }

  function renderCliLoginBox(c, { esc, safeHref }) {
    if (!c || !c.session_id) return "";
    const href = safeHref(c.auth_url);
    const step1 = href
      ? `<a class="btn btn-primary btn-sm" href="${esc(href)}" target="_blank" rel="noopener noreferrer">1. Login im Browser öffnen ↗</a>`
      : "";
    const step2 = c.mode === "device"
      ? `<div class="muted">2. Einmalcode im Browser eingeben: <code>${esc(c.device_code || "")}</code> <button type="button" class="btn btn-ghost btn-sm" data-cli-copy-code="${esc(c.device_code || "")}">Kopieren</button></div>` +
        `<div class="card-btns"><button type="button" class="btn btn-primary btn-sm" data-cli-device-finish="${esc(c.tool)}" data-cli-sid="${esc(c.session_id)}">✅ Anmeldung prüfen</button>` +
        `<button type="button" class="btn btn-ghost btn-sm" data-cli-cancel="1">Abbrechen</button></div>`
      : `<form method="post" class="mcp-tok-form" data-cli-code-form="${esc(c.tool)}" data-cli-sid="${esc(c.session_id)}">` +
        `<input type="password" name="code" placeholder="2. Bestätigungscode aus Browser einfügen" autocomplete="off" required>` +
        `<button type="submit" class="btn btn-primary btn-sm">🔑 Verbinden</button>` +
        `<button type="button" class="btn btn-ghost btn-sm" data-cli-cancel="1">Abbrechen</button></form>`;
    return `<div class="cli-login-box"><div class="card-btns">${step1}</div>${step2}</div>`;
  }

  function renderUnifiedCard(it, { esc, safeHref, cliLogin = null, browserOpen = null }) {
    if (it.source === "mcp") {
      const s = it.raw;
      const ready = s.ready === true;
      const href = safeHref(s.url);
      const loginBtn = !ready && s.auth_type === "oauth"
        ? `<button type="button" class="btn btn-primary btn-sm" data-mcp-oauth="${esc(s.name)}">Mit Google verbinden</button>`
        : "";
      const accLine = it.account ? `<div><strong>Account:</strong> <code>${esc(it.account)}</code></div>` : "";
      const statusLbl = ready ? "🟢 Bereit" : (s.needs_reauth ? "🟡 Bestätigung nötig" : "🟡 Login nötig");
      return `<article class="card"><div class="card-head"><div><span class="pill pill-muted">MCP · ${esc(String(s.auth_type || "none").toUpperCase())}</span> <span class="pill ${ready ? "pill-ok" : "pill-warn"}">${statusLbl}</span></div><span class="muted">${href ? `<a href="${esc(href)}" target="_blank" rel="noopener noreferrer">${esc(href)}</a>` : esc(s.url || "")}</span></div><div class="card-title">${esc(s.name)}</div>${accLine}${s.detail && !s.needs_reauth ? `<div class="muted">${esc(s.detail)}</div>` : ""}${renderMcpAccess(s, esc)}<div class="card-btns">${loginBtn}<button type="button" class="btn btn-sm" data-mcp-test="${esc(s.name)}">Live testen</button><button type="button" class="btn btn-ghost btn-sm" data-mcp-offboard="${esc(s.name)}">Offboarding / Chat</button></div></article>`;
    }

    if (it.source === "inventory") {
      const raw = it.raw;
      const st = normKey(raw.status || "connected");
      const stCls = st === "connected" ? "pill-ok" : st === "needs_auth" || st === "suggestion" ? "pill-warn" : st === "red" ? "pill-danger" : "pill-muted";
      const stTxt = st === "connected" ? "🟢 Aktiv" : st === "needs_auth" ? "🟡 Login nötig" : st === "on_demand" ? "⚪ Bei Bedarf" : st === "red" ? "🔴 Fehler" : st === "suggestion" ? "💡 Vorschlag" : "⏸ Aus";
      const kindLbl = INV_KIND_LABELS[it.kind] || String(raw.kind || "sys").toUpperCase();
      const href = safeHref(raw.target);
      const scopes = it.chips || [];
      const cliTool = it.kind === "cli" ? normKey(raw.id).replace(/^cli-/, "") : "";
      const canCliLogin = it.kind === "cli" && CLI_LOGIN_TOOLS.has(cliTool) && st !== "connected";
      const activeCli = canCliLogin && cliLogin && cliLogin.tool === cliTool ? cliLogin : null;
      const brSite = it.kind === "browser" ? String(raw.site_id || "") : "";
      const brBox = brSite && browserOpen && browserOpen.site === brSite
        ? `<div class="cli-login-box"><div class="muted">Tab im VM-Chrome geöffnet:</div><div class="card-btns">${safeHref(browserOpen.rdpUrl) ? `<a class="btn btn-primary btn-sm" href="${esc(safeHref(browserOpen.rdpUrl))}" target="_blank" rel="noopener noreferrer">1. Remote Desktop öffnen ↗</a>` : ""}<button type="button" class="btn btn-sm" data-browser-probe="${esc(brSite)}">2. ✅ Login prüfen</button></div></div>`
        : "";
      const accLine = raw.account ? `<div><strong>Account:</strong> <code>${esc(raw.account)}</code></div>` : (it.kind === "oauth" ? `<div class="muted">🚩 Account nicht aufgelöst</div>` : "");
      const cliBtn = canCliLogin && !activeCli ? `<button type="button" class="btn btn-primary btn-sm" data-cli-login="${esc(cliTool)}">Verbinden</button> ` : "";
      const brBtns = brSite && st !== "red"
        ? `<button type="button" class="btn ${st === "connected" ? "btn-sm" : "btn-primary btn-sm"}" data-browser-open="${esc(brSite)}">In VM Chrome öffnen</button><button type="button" class="btn btn-sm" data-browser-probe="${esc(brSite)}">Prüfen</button>`
        : "";
      const btnHtml = st === "suggestion"
        ? `<button type="button" class="btn btn-primary btn-sm" data-inv-onboard="${esc(raw.id)}">Im Chat einrichten</button>`
        : brBtns
          ? `${brBtns}<button type="button" class="btn btn-ghost btn-sm" data-inv-offboard="${esc(raw.id)}">Chat</button>`
          : st === "red" || st === "needs_auth"
            ? `${cliBtn}<button type="button" class="btn ${cliBtn ? "btn-ghost" : "btn-primary"} btn-sm" data-inv-discuss="${esc(raw.id)}">Im Chat klären</button>`
            : `<button type="button" class="btn btn-ghost btn-sm" data-inv-offboard="${esc(raw.id)}">Offboarding / Chat</button>`;
      return `<article class="card"><div class="card-head"><div><span class="pill pill-muted">${esc(kindLbl)}</span> <span class="pill ${stCls}">${stTxt}</span></div><span class="muted">${href ? `<a href="${esc(href)}" target="_blank" rel="noopener noreferrer">${esc(href)}</a>` : esc(raw.target || "")}</span></div><div class="card-title">${esc(raw.name || raw.id)}</div>${accLine}${scopes.length ? `<div class="inv-scopes">${scopes.map((sc) => `<span class="chip">${esc(sc)}</span>`).join("")}</div>` : ""}${raw.detail ? `<div class="${st === "red" ? "goal-diag" : "muted"}">${esc(raw.detail)}</div>` : ""}${activeCli ? renderCliLoginBox(activeCli, { esc, safeHref }) : ""}${brBox}<div class="card-btns">${btnHtml}</div></article>`;
    }

    if (it.source === "system") {
      const s = it.raw;
      const st = normKey(s.status || "unchecked");
      const stCls = st === "connected" ? "pill-ok" : st === "red" ? "pill-danger" : "pill-muted";
      const stTxt = st === "connected" ? "🟢 Verbunden" : st === "red" ? "🔴 Fehler" : "⚪ Ungeprüft";
      const href = safeHref(s.target);
      return `<article class="card"><div class="card-head"><div><span class="pill pill-muted">${esc(String(s.kind || "api").toUpperCase())}</span> <span class="pill ${stCls}">${stTxt}</span>${s.secret_env ? ` <span class="pill pill-muted">Env: ${esc(s.secret_env)}</span>` : ""}</div><span class="muted">${esc(s.updated_at || "")}</span></div><div class="card-title">${esc(s.name || s.id)}</div><div>${href ? `<a href="${esc(href)}" target="_blank" rel="noopener noreferrer">${esc(href)}</a>` : `<code>${esc(s.target || "")}</code>`}</div>${s.note ? `<div class="muted">${esc(s.note)}</div>` : ""}<div class="card-btns">${st === "red" ? `<button type="button" class="btn btn-primary btn-sm" data-sys-discuss="${esc(s.id)}">Im Chat klären</button>` : ""}<button type="button" class="btn btn-ghost btn-sm" data-sys-offboard="${esc(s.id)}">Offboarding / Chat</button></div></article>`;
    }

    const a = it.raw;
    const on = a.enabled === true;
    const href = safeHref(a.url);
    return `<article class="card"><div class="card-head"><div><span class="pill pill-muted">APP</span> <span class="pill ${on ? "pill-ok" : "pill-muted"}">${on ? "🟢 Aktiv" : "⏸ Inaktiv"}</span> <span class="pill pill-muted">${a.builtin ? "Octo App" : "Eigene App"}</span></div>${on && href ? `<a href="${esc(href)}" target="_blank" rel="noopener noreferrer">Öffnen ↗</a>` : ""}</div><div class="card-title">${esc(a.name || a.id)}</div>${a.description ? `<div class="muted">${esc(a.description)}</div>` : ""}<div class="card-btns"><button type="button" class="btn btn-ghost btn-sm" data-app-chat="${esc(a.id)}" data-app-mode="${on ? "offboard" : "onboard"}">${on ? "Offboarding / Chat" : "Onboarding / Chat"}</button></div></article>`;
  }

  function createMcpController({ api, poll, setTab, esc, safeHref, getData, openConnectChat, openOffboardChat }) {
    const $ = (id) => document.getElementById(id);
    const st = { servers: [], googleReady: false, filter: "all", query: "", cliLogin: null, browserOpen: null };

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
      if (upd) upd.textContent = inv.updated_at ? `VM-Stand: ${inv.updated_at}` : "MCP · CLI · Repos · Browser · Vorschläge";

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
      const prevCodeEl = listEl.querySelector("form[data-cli-code-form] input[name='code']");
      const prevCodeVal = prevCodeEl ? String(prevCodeEl.value || "") : "";
      const hadCodeFocus = Boolean(prevCodeEl && document.activeElement === prevCodeEl);
      const visible = items.length ? filterSystemItems(items, { filter: st.filter, query: st.query }) : [];
      const hasCliCard = st.cliLogin && visible.some((it) => it.source === "inventory" && it.kind === "cli" && normKey(it.id) === `cli-${st.cliLogin.tool}` && normKey(it.raw.status) !== "connected");
      const fallbackCli = st.cliLogin && !hasCliCard
        ? `<article class="card"><div class="card-title">CLI-Login: ${esc(st.cliLogin.tool)}</div>${renderCliLoginBox(st.cliLogin, { esc, safeHref })}</article>`
        : "";
      if (!items.length) {
        listEl.innerHTML = fallbackCli + `<div class="card mcp-empty"><div class="muted">Noch keine Verbindungen, VM-Tools oder Apps aktiv.</div>` +
          `<button type="button" class="btn btn-primary btn-sm" data-mcp-connect-chat="1">+ Onboarding im Chat</button></div>`;
      } else if (!visible.length) {
        listEl.innerHTML = fallbackCli + `<div class="card mcp-empty"><div class="muted">Keine Einträge für diesen Filter.</div>` +
          `<button type="button" class="btn btn-sm" data-sys-filter-reset="1">Filter zurücksetzen</button></div>`;
      } else {
        listEl.innerHTML = fallbackCli + visible.map((it) => renderUnifiedCard(it, { esc, safeHref, cliLogin: st.cliLogin, browserOpen: st.browserOpen })).join("");
      }
      if (prevCodeVal || hadCodeFocus) {
        const nextCodeEl = listEl.querySelector("form[data-cli-code-form] input[name='code']");
        if (nextCodeEl) {
          nextCodeEl.value = prevCodeVal;
          if (hadCodeFocus) nextCodeEl.focus();
        }
      }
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

    async function finishCliLogin(tool, sid, code, btn) {
      if (!tool || !sid) return;
      if (btn) btn.disabled = true;
      try {
        const body = code ? { session_id: sid, code } : { session_id: sid };
        const res = await api(`/api/cli/${encodeURIComponent(tool)}/login/finish`, { method: "POST", body: JSON.stringify(body) });
        if (res.status === 202 || (res.body && res.body.pending)) {
          flash("warn", `🟡 ${explainErr(tool, "cli_device_login_pending")}`);
          return;
        }
        st.cliLogin = null;
        flash("ok", `🟢 ${tool} erfolgreich verbunden.`);
        await poll(true);
      } catch (err) {
        const msg = String(err.message || "");
        if (!msg.includes("invalid_auth_code") && !msg.includes("cli_device_login_pending")) st.cliLogin = null;
        reportErr(explainErr(tool, msg));
        renderSystem();
      } finally {
        if (btn) btn.disabled = false;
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
      if (t.dataset.cliCancel) {
        const prev = st.cliLogin;
        st.cliLogin = null;
        renderSystem();
        if (prev && prev.tool && prev.session_id) {
          api(`/api/cli/${encodeURIComponent(prev.tool)}/login/finish`, {
            method: "POST", body: JSON.stringify({ session_id: prev.session_id, cancel: true }),
          }).catch(() => {});
        }
        return true;
      }
      if (t.dataset.cliLogin) {
        const tool = normKey(t.dataset.cliLogin);
        if (!CLI_LOGIN_TOOLS.has(tool)) return true;
        t.disabled = true;
        const prev = t.textContent;
        t.textContent = "Starte …";
        try {
          const res = await api(`/api/cli/${encodeURIComponent(tool)}/login/start`, { method: "POST", body: "{}" });
          setTab("system");
          if (res.body && res.body.already_connected) {
            st.cliLogin = null;
            flash("ok", `🟢 ${tool} ist bereits verbunden.`);
            await poll(true);
          } else {
            st.cliLogin = res.body;
            st.filter = "all";
            st.query = "";
            const searchEl = $("sys-search");
            if (searchEl) searchEl.value = "";
            renderSystem();
          }
        } catch (err) {
          reportErr(explainErr(tool, err.message));
        } finally {
          t.textContent = prev;
          t.disabled = false;
        }
        return true;
      }
      if (t.dataset.cliCopyCode) {
        const dc = String(t.dataset.cliCopyCode || "");
        if (navigator.clipboard && navigator.clipboard.writeText) {
          navigator.clipboard.writeText(dc).then(() => flash("ok", `Einmalcode ${dc} kopiert.`)).catch(() => {});
        }
        return true;
      }
      if (t.dataset.cliDeviceFinish) {
        await finishCliLogin(normKey(t.dataset.cliDeviceFinish), String(t.dataset.cliSid || ""), "", t);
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
      if (t.dataset.mcpAccess) {
        const srv = t.dataset.mcpServer;
        const mode = t.dataset.mcpAccess;
        if (!srv || (mode !== "read" && mode !== "write")) return true;
        const cur = st.servers.find((x) => x && x.name === srv);
        if (cur && cur.access_mode === mode && cur.ready === true) return true;
        const bar = t.closest(".mcp-access-bar");
        const btns = bar ? Array.from(bar.querySelectorAll("button")) : [t];
        btns.forEach((b) => { b.disabled = true; });
        let redirecting = false;
        try {
          const res = await api(`/api/mcp/${encodeURIComponent(srv)}/access`, {
            method: "POST",
            body: JSON.stringify({ mode }),
          });
          const authUrl = String((res.body && res.body.auth_url) || "");
          if (authUrl.startsWith("https://")) {
            redirecting = true;
            window.location.assign(authUrl);
            return true;
          }
          const lbl = mode === "write" ? "Lesen & Schreiben" : "Nur Lesen";
          const isReady = Boolean(res.body && res.body.ready);
          flash(isReady ? "ok" : "warn", isReady
            ? `🟢 ${srv}: ${lbl} aktiv.`
            : `🟡 ${srv}: ${lbl} gewählt — bitte noch kurz über „Mit Google verbinden“ bestätigen.`);
          await refresh();
          await poll(true);
        } catch (err) {
          reportErr(explainErr(srv, err.message));
        } finally {
          if (!redirecting) btns.forEach((b) => { b.disabled = false; });
        }
        return true;
      }
      if (t.dataset.browserOpen || t.dataset.browserProbe) {
        const isOpen = Boolean(t.dataset.browserOpen);
        const site = String(isOpen ? t.dataset.browserOpen : t.dataset.browserProbe);
        t.disabled = true;
        try {
          const res = await api(`/api/browser/${encodeURIComponent(site)}/${isOpen ? "open" : "probe"}`, { method: "POST", body: "{}" });
          if (isOpen) {
            st.browserOpen = { site, name: (res.body && res.body.name) || site, rdpUrl: (res.body && res.body.remote_desktop_url) || "" };
            flash("ok", `Tab für ${st.browserOpen.name} im VM-Chrome geöffnet — jetzt über Remote Desktop anmelden und „Prüfen“ klicken.`);
            renderSystem();
          } else {
            st.browserOpen = null;
            const r = (res.body && res.body.result) || {};
            const ok = r.status === "connected";
            flash(ok ? "ok" : "warn", ok ? `🟢 ${site}: Session aktiv.` : `🟡 ${site}: ${r.detail || "Login nötig"}`);
            await poll(true);
          }
        } catch (err) {
          reportErr(explainErr(site, err.message));
          if (!isOpen) await poll(true);
        } finally { t.disabled = false; }
        return true;
      }
      if (t.dataset.mcpTest) {
        const slug = t.dataset.mcpTest;
        t.disabled = true;
        const prev = t.textContent;
        t.textContent = "Teste …";
        try {
          const res = await api(`/api/mcp/${encodeURIComponent(slug)}/test`, { method: "POST", body: "{}" });
          const tools = Array.isArray(res.body && res.body.tools) ? res.body.tools : [];
          flash("ok", `🟢 ${slug} live erreichbar (${(res.body && res.body.tool_count) || tools.length} Tools).`);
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
      const cliForm = ev.target && ev.target.closest ? ev.target.closest("form[data-cli-code-form]") : null;
      if (cliForm) {
        ev.preventDefault();
        const inp = cliForm.querySelector("input[name='code']");
        const code = String((inp && inp.value) || "").trim();
        if (!code) return;
        if (inp) inp.value = "";
        await finishCliLogin(normKey(cliForm.dataset.cliCodeForm), String(cliForm.dataset.cliSid || ""), code, cliForm.querySelector("button[type='submit']"));
        return;
      }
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

  window.OctoMcp = { createMcpController, buildUnifiedSystemItems, filterSystemItems, computeFilterCounts, renderUnifiedCard };
})();
