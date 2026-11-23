window.__tafelGcp = true;
/* Provides the window.claude.use(...) interface that the board used to get on claude.ai
   and forwards it to its own database (/api). The page fetches new data by polling (answered with 304 while nothing changed).
   Each address has its own pace (board cost 2026-11-13: one pull of every list every 5 s per open tab cost ~30k database reads an hour):
   the cards every 10 s, the chat every 5 s only while its tab is open (else every 60 s for the badge), the arms every 30 s, the
   figures, rules and links every 2 min, the other system documents every 60 s. A write, the network coming back and the page becoming
   visible again still pull everything at once. */
(function () {
  const TICK = 2500;
  function takt(pfad) {      // ms between two pulls of one address
    if (pfad.startsWith("/api/c/meldungen")) return 10000;
    if (pfad.startsWith("/api/c/chat")) { const w = document.querySelector(".wrap"); return w && w.dataset.tab === "heute" ? 5000 : 60000; }
    if (pfad.startsWith("/api/c/arms")) return 30000;
    if (pfad.startsWith("/api/d/system/brain")) return 20000;
    if (/^\/api\/c\/(kennzahlen|regeln|links|stopps)/.test(pfad)) return 120000;
    if (pfad.startsWith("/api/d/system/")) return 60000;
    return 10000;
  }
  const lauscher = new Set();
  async function api(url, opt) {
    const r = await fetch(url, Object.assign({ credentials: "same-origin" }, opt));
    if (r.status === 401) { location.href = "/"; throw Object.assign(new Error("Sign-in required"), { code: "unauthenticated" }); }
    if (!r.ok) throw Object.assign(new Error("HTTP " + r.status), { code: "http_" + r.status });
    return r.json();
  }
  // Polling reads: the server sends an ETag; the page keeps the last answer per address in memory and sends the ETag back. While nothing
  // changed the server answers 304 without a body, so an open board does not download every list again every 5 seconds.
  const merk = new Map();
  async function lesen(url) {
    const m = merk.get(url);
    const r = await fetch(url, { credentials: "same-origin", headers: m ? { "If-None-Match": m.etag } : {} });
    if (r.status === 401) { location.href = "/"; throw Object.assign(new Error("Sign-in required"), { code: "unauthenticated" }); }
    if (r.status === 304 && m) return m.body;
    if (!r.ok) throw Object.assign(new Error("HTTP " + r.status), { code: "http_" + r.status });
    const body = await r.json(), etag = r.headers.get("ETag");
    if (etag) { if (merk.size > 60 && !merk.has(url)) merk.clear(); merk.set(url, { etag, body }); } else merk.delete(url);
    return body;
  }
  const json = (m, body) => ({ method: m, headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  const docSnap = (id, data) => ({ id, exists: data != null, data: () => (data == null ? undefined : data) });
  function nachSchreiben() { lauscher.forEach((l) => l.ziehen()); }

  // Offline queue: writes made without network are remembered and sent later, in order.
  const QK = "octo-queue";
  const qlesen = () => { try { return JSON.parse(localStorage.getItem(QK) || "[]"); } catch (_) { return []; } };
  const qschreiben = (q) => { try { localStorage.setItem(QK, JSON.stringify(q)); } catch (_) {} window.__octoQueue = q.length; window.dispatchEvent(new CustomEvent("octo-queue", { detail: q.length })); };
  window.__octoQueue = qlesen().length;
  let leert = false;
  async function qleeren() {
    if (leert || !navigator.onLine) return; leert = true; let gesendet = 0;
    try {
      let q = qlesen();
      while (q.length) {
        const e = q[0];
        try { const r = await fetch(e.url, Object.assign({ credentials: "same-origin" }, e.opt)); if (r.status === 401) break; if (!r.ok && r.status >= 500) break; }
        catch (_) { break; }
        q = qlesen(); q.shift(); qschreiben(q); gesendet++;
      }
    } finally { leert = false; if (gesendet) nachSchreiben(); }      // only after something was sent: an empty queue used to pull every list every 15 s, hidden or not
  }
  window.addEventListener("online", () => { qleeren(); nachSchreiben(); }); setInterval(qleeren, 15000);
  async function schreiben(url, opt, pfad, daten, art) {
    try { return await api(url, opt); }
    catch (e) {
      if (e && e.code) throw e;   // pass real errors (login, HTTP) on; only network errors are queued
      const q = qlesen(); q.push({ url, opt, pfad, daten, art, ts: Date.now() }); qschreiben(q); return { ok: true, offline: true };
    }
  }
  function ausstehend(name) {
    const m = new Map();
    qlesen().forEach((e) => { if (e.pfad && e.pfad.startsWith(name + "/") && e.daten) { const id = e.pfad.slice(name.length + 1); m.set(id, Object.assign({}, m.get(id) || {}, e.daten)); } });
    return m;
  }

  function lausche(holen, cb, err, pfad) {
    const l = { letzter: null, pfad: pfad || "", zuletzt: 0, async ziehen() { l.zuletzt = Date.now(); try { const { snap, key } = await holen(); if (key !== l.letzter) { l.letzter = key; cb(snap); } } catch (e) { if (err && l.letzter !== "fehler") { l.letzter = "fehler"; err(e); } } } };
    lauscher.add(l); l.ziehen();
    return () => lauscher.delete(l);
  }
  setInterval(() => { if (document.hidden) return; const jetzt = Date.now(); lauscher.forEach((l) => { if (jetzt - l.zuletzt >= takt(l.pfad) - 200) l.ziehen(); }); }, TICK);
  document.addEventListener("visibilitychange", () => { if (!document.hidden) lauscher.forEach((l) => l.ziehen()); });

  function docRef(path) {
    const holen = async () => { const r = await lesen("/api/d/" + path); return { snap: docSnap(path.split("/").pop(), r.exists ? r.data : null), key: JSON.stringify(r.data) }; };
    return {
      id: path.split("/").pop(),
      get: async () => (await holen()).snap,
      set: async (d) => { await schreiben("/api/d/" + path, json("PUT", d), path, d, "set"); nachSchreiben(); },
      update: async (d) => { await schreiben("/api/d/" + path, json("PATCH", d), path, d, "update"); nachSchreiben(); },
      delete: async () => { await schreiben("/api/d/" + path, { method: "DELETE" }, path, null, "delete"); nachSchreiben(); },
      onSnapshot: (cb, err) => lausche(holen, cb, err, "/api/d/" + path),
    };
  }
  function query(name, ord, dir, lim) {
    const url = () => "/api/c/" + name + "?" + new URLSearchParams(Object.assign({}, ord ? { order: ord, dir } : {}, lim ? { limit: lim } : {}));
    const holen = async () => {
      const r = await lesen(url()); const docs = r.docs.slice(); const aus = ausstehend(name);
      aus.forEach((daten, id) => { const i = docs.findIndex((d) => d.id === id); if (i >= 0) docs[i] = { id, data: Object.assign({}, docs[i].data, daten) }; else docs.push({ id, data: daten }); });
      if (ord) docs.sort((a, b) => { const x = String(a.data[ord] || ""), y = String(b.data[ord] || ""); return dir === "desc" ? y.localeCompare(x) : x.localeCompare(y); });
      return { snap: { docs: docs.map((d) => docSnap(d.id, d.data)) }, key: JSON.stringify(docs) };
    };
    return {
      orderBy: (f, d) => query(name, f, d || "asc", lim),
      limit: (n) => query(name, ord, dir, n),
      get: async () => (await holen()).snap,
      doc: (id) => docRef(name + "/" + id),
      onSnapshot: (cb, err) => lausche(holen, cb, err, "/api/c/" + name),
    };
  }
  const db = { collection: (n) => query(n), doc: (p) => docRef(p) };
  const nutzer = { can: async () => true, canEdit: () => true, isOwner: () => true, id: async () => "owner" };
  const assets = { upload: async (file) => { const fd = new FormData(); fd.append("file", file, file.name); return api("/api/upload", { method: "POST", body: fd }); } };
  const tabelle = { db, user: nutzer, assets };
  window.claude = { use: async (n) => tabelle[n] || null };
})();
