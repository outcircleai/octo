(() => {
  "use strict";

  function explainErr(slug, code) {
    const c = String(code || "fehler");
    if (c.includes("mcp_http_401")) {
      return `Token für ${slug} gespeichert, aber der Server meldet 401. Bei Google MCP muss die OAuth-App mit „☑ Use this client for an AI-powered agent“ erstellt sein — lade ggf. die neue JSON oben hoch und klicke erneut „Verbinden“.`;
    }
    if (c.includes("oauth_requires_localhost_or_https")) {
      return "OAuth-Rücksprung braucht http://127.0.0.1:8787, http://localhost:8787 oder https:// im Browser.";
    }
    if (c.includes("mcp_oauth_client_missing")) {
      return "Noch keine Google Agent-OAuth-JSON hinterlegt — bitte zuerst oben hochladen.";
    }
    if (c.includes("oauth_state_expired")) return "OAuth-Sitzung abgelaufen (>15 Min). Bitte erneut auf „Verbinden“ klicken.";
    if (c.includes("oauth_state_mismatch")) return "OAuth-Sicherheitsprüfung fehlgeschlagen. Bitte erneut auf „Verbinden“ klicken.";
    return `${slug}: ${c}`;
  }

  function createMcpController({ api, poll, setTab, esc, safeHref }) {
    const $ = (id) => document.getElementById(id);
    const st = { servers: [], presets: [], googleReady: false };

    function flash(kind, text) {
      const box = $("mcp-flash");
      if (!box) return;
      if (!text) { box.className = "hidden"; box.textContent = ""; return; }
      box.className = kind === "ok" ? "goal-healed" : kind === "warn" ? "mcp-warn" : "goal-diag";
      box.textContent = text;
    }

    function renderGoogleBar() {
      const pill = $("mcp-client-pill");
      const btn = $("btn-mcp-upload-client");
      const info = $("mcp-google-info");
      if (pill) {
        pill.textContent = st.googleReady ? "🟢 OAuth-App bereit" : "🟡 OAuth-JSON fehlt";
        pill.className = `pill ${st.googleReady ? "pill-ok" : "pill-warn"}`;
      }
      if (btn) btn.textContent = st.googleReady ? "Agent-JSON ersetzen" : "Google Agent-JSON hochladen";
      if (info) {
        info.textContent = st.googleReady
          ? "Einmalig hinterlegt (0600) — gilt für Gmail, Drive & Calendar MCP."
          : "Einmalig nötig für Google MCP: Desktop-App mit „☑ Use this client for an AI-powered agent“.";
      }
    }

    function renderServers() {
      const el = $("panel-mcp-servers");
      if (!el) return;
      renderGoogleBar();
      if (!st.servers.length) {
        el.innerHTML = `<div class="card"><div class="muted">Noch kein MCP-Server verbunden. Klicke unten auf <strong>+ MCP-Verbindung hinzufügen</strong> (z. B. Gmail MCP).</div></div>`;
        return;
      }
      el.innerHTML = st.servers.map((s) => {
        const ready = s.ready === true;
        const href = safeHref(s.url);
        const tools = Array.isArray(s.safe_auto_tools) ? s.safe_auto_tools : [];
        const isOauth = s.auth_type === "oauth";
        const isBearer = s.auth_type === "bearer";
        const connectBtn = isOauth
          ? `<button type="button" class="btn btn-primary btn-sm" data-mcp-oauth="${esc(s.name)}">${ready ? "Neu verbinden" : "Mit Google verbinden"}</button>`
          : isBearer
            ? `<button type="button" class="btn btn-primary btn-sm" data-mcp-token="${esc(s.name)}">${ready ? "API-Key ändern" : "API-Key setzen"}</button>`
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
            ${connectBtn}
            <button type="button" class="btn btn-sm" data-mcp-test="${esc(s.name)}">Live testen</button>
            <button type="button" class="btn btn-sm btn-danger" data-mcp-del="${esc(s.name)}">Entfernen</button>
          </div>
        </article>`;
      }).join("");
    }

    function applyPreset(pid) {
      const form = $("form-add-mcp");
      if (!form) return;
      const p = st.presets.find((x) => x.id === pid);
      if (!p) {
        form.reset();
        form.elements.auth_type.value = "bearer";
        syncAuthFields();
        return;
      }
      form.elements.name.value = p.id || "";
      form.elements.url.value = p.url || "";
      form.elements.auth_type.value = p.auth_type || "oauth";
      form.elements.scopes.value = (p.scopes || []).join(", ");
      form.elements.safe_auto_tools.value = (p.safe_auto_tools || []).join(", ");
      form.elements.bearer_token.value = "";
      syncAuthFields();
    }

    function syncAuthFields() {
      const form = $("form-add-mcp");
      if (!form) return;
      const t = form.elements.auth_type.value;
      const rowOauth = $("mcp-row-oauth");
      const rowBearer = $("mcp-row-bearer");
      if (rowOauth) rowOauth.classList.toggle("hidden", t !== "oauth");
      if (rowBearer) rowBearer.classList.toggle("hidden", t !== "bearer");
    }

    async function refresh() {
      try {
        const res = await api("/api/mcp/servers");
        if (res.status === 200 && res.body) {
          st.servers = Array.isArray(res.body.servers) ? res.body.servers : [];
          st.presets = Array.isArray(res.body.presets) ? res.body.presets : [];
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
      if (t.id === "btn-mcp-upload-client") {
        $("mcp-client-file")?.click();
        return true;
      }
      if (t.dataset.mcpPreset) {
        applyPreset(t.dataset.mcpPreset === "custom" ? "" : t.dataset.mcpPreset);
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
          flash("err", explainErr(slug, err.message));
        }
        return true;
      }
      if (t.dataset.mcpToken) {
        const slug = t.dataset.mcpToken;
        const tok = window.prompt(`API-Key / Bearer-Token für '${slug}' eingeben (wird 0600 lokal gespeichert):`);
        if (!tok || !tok.trim()) return true;
        t.disabled = true;
        try {
          const res = await api(`/api/mcp/${encodeURIComponent(slug)}/token`, {
            method: "POST", body: JSON.stringify({ token: tok.trim() }),
          });
          if (res.body && res.body.test_ok) {
            flash("ok", `🟢 ${slug} verbunden (${(res.body.test && res.body.test.tool_count) || 0} Tools live geprüft).`);
          } else {
            flash("warn", `🟡 Token gespeichert, Live-Test meldet: ${(res.body && res.body.test && res.body.test.error) || "Fehler"}`);
          }
          await refresh();
          await poll(true);
        } catch (err) {
          flash("err", explainErr(slug, err.message));
        } finally {
          t.disabled = false;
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
          flash("err", explainErr(slug, err.message));
        } finally {
          t.textContent = prev;
          t.disabled = false;
        }
        return true;
      }
      if (t.dataset.mcpDel) {
        const slug = t.dataset.mcpDel;
        t.disabled = true;
        try {
          await api(`/api/mcp/${encodeURIComponent(slug)}`, { method: "DELETE" });
          flash("ok", `Verbindung '${slug}' entfernt.`);
          await refresh();
          await poll(true);
        } catch (err) {
          t.disabled = false;
          flash("err", explainErr(slug, err.message));
        }
        return true;
      }
      return false;
    }

    $("mcp-client-file")?.addEventListener("change", async (ev) => {
      const file = ev.target.files && ev.target.files[0];
      ev.target.value = "";
      if (!file) return;
      try {
        const raw = await file.text();
        const res = await api("/api/mcp/oauth-client", { method: "POST", body: JSON.stringify({ slot: "google", json: raw }) });
        flash("ok", `🟢 Google Agent-OAuth-JSON gespeichert (${(res.body && res.body.client_id_hint) || "ok"}). Jetzt einfach „Mit Google verbinden“ klicken.`);
        await refresh();
      } catch (err) {
        flash("err", `OAuth-JSON ungültig: ${err.message}`);
      }
    });

    $("form-add-mcp")?.elements?.auth_type?.addEventListener("change", syncAuthFields);
    $("form-add-mcp")?.addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const f = ev.target;
      const btn = f.querySelector("button[type='submit']");
      if (btn) btn.disabled = true;
      const fd = new FormData(f);
      try {
        const name = String(fd.get("name") || "").trim().toLowerCase();
        await api("/api/mcp/servers", {
          method: "POST",
          body: JSON.stringify({
            name,
            url: String(fd.get("url") || "").trim(),
            auth_type: String(fd.get("auth_type") || "oauth").trim(),
            scopes: String(fd.get("scopes") || "").split(",").map((s) => s.trim()).filter(Boolean),
            safe_auto_tools: String(fd.get("safe_auto_tools") || "").split(",").map((s) => s.trim()).filter(Boolean),
            bearer_token: String(fd.get("bearer_token") || "").trim(),
          }),
        });
        f.reset();
        syncAuthFields();
        const det = $("sec-add-mcp");
        if (det) det.open = false;
        flash("ok", `🟢 '${name}' angelegt — klicke jetzt oben auf „Mit Google verbinden“ oder „Live testen“.`);
        await refresh();
        await poll(true);
      } catch (err) {
        flash("err", `Speichern fehlgeschlagen: ${err.message}`);
      } finally {
        if (btn) btn.disabled = false;
      }
    });

    syncAuthFields();
    handleReturnHash();
    refresh();
    return { refresh, handleClick };
  }

  window.OctoMcp = { createMcpController };
})();
