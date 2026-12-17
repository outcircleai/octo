/* Octo Slim Chat-First MCP Controller: pure status monitoring on SYSTEM, chat-driven onboarding/offboarding & inline secret-safe token entry. */
(() => {
  "use strict";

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

  function createMcpController({ api, poll, setTab, esc, safeHref, openConnectChat, openOffboardChat }) {
    const $ = (id) => document.getElementById(id);
    const st = { servers: [], googleReady: false };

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

    function renderServers() {
      const pill = $("mcp-client-pill");
      if (pill) {
        pill.textContent = st.googleReady ? "🟢 OAuth-App bereit" : "🟡 OAuth-JSON fehlt";
        pill.className = `pill ${st.googleReady ? "pill-ok" : "pill-warn"}`;
      }
      const el = $("panel-mcp-servers");
      if (!el) return;
      if (!st.servers.length) {
        el.innerHTML = `<div class="card mcp-empty"><div class="muted">Noch kein MCP-Dienst verbunden.</div>` +
          `<button type="button" class="btn btn-primary btn-sm" data-mcp-connect-chat="1">+ Onboarding im Chat</button></div>`;
        return;
      }
      el.innerHTML = st.servers.map((s) => {
        const ready = s.ready === true;
        const href = safeHref(s.url);
        const tools = Array.isArray(s.safe_auto_tools) ? s.safe_auto_tools : [];
        const loginBtn = !ready && s.auth_type === "oauth"
          ? `<button type="button" class="btn btn-primary btn-sm" data-mcp-oauth="${esc(s.name)}">Mit Google verbinden</button>`
          : "";
        return `<article class="card">
          <div class="card-head">
            <div>
              <span class="pill pill-muted">MCP · ${esc(String(s.auth_type || "none").toUpperCase())}</span>
              <span class="pill ${ready ? "pill-ok" : "pill-warn"}">${ready ? "🟢 Bereit" : "🟡 Login nötig"}</span>
            </div>
            <span class="muted">${href ? `<a href="${esc(href)}" target="_blank" rel="noopener noreferrer">${esc(href)}</a>` : esc(s.url || "")}</span>
          </div>
          <div class="card-title">${esc(s.name)}</div>
          ${s.detail ? `<div class="muted">${esc(s.detail)}</div>` : ""}
          ${tools.length ? `<div class="inv-scopes">${tools.map((t) => `<span class="chip">${esc(t)}</span>`).join("")}</div>` : ""}
          <div class="card-btns">
            ${loginBtn}
            <button type="button" class="btn btn-sm" data-mcp-test="${esc(s.name)}">Live testen</button>
            <button type="button" class="btn btn-ghost btn-sm" data-mcp-offboard="${esc(s.name)}">Offboarding / Chat</button>
          </div>
        </article>`;
      }).join("");
    }

    async function refresh() {
      try {
        const res = await api("/api/mcp/servers");
        if (res.status === 200 && res.body) {
          st.servers = Array.isArray(res.body.servers) ? res.body.servers : [];
          st.googleReady = res.body.google_client_ready === true;
          renderServers();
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
      if (t.dataset.mcpTest) {
        const slug = t.dataset.mcpTest;
        t.disabled = true;
        const prev = t.textContent;
        t.textContent = "Teste …";
        try {
          const res = await api(`/api/mcp/${encodeURIComponent(slug)}/test`, { method: "POST", body: "{}" });
          flash("ok", `🟢 ${slug} live erreichbar (${(res.body && res.body.tool_count) || 0} Tools).`);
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
    return { refresh, handleClick, isGoogleReady: () => st.googleReady };
  }

  window.OctoMcp = { createMcpController };
})();
