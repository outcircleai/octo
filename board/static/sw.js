/* Octo: push notifications, app shell and offline start of the page */
const CACHE = "octo-v1";
self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (e) => e.waitUntil(self.clients.claim()));
self.addEventListener("fetch", (e) => {
  if (e.request.mode !== "navigate") return;
  e.respondWith(fetch(e.request).then((r) => {
    if (r.ok && r.headers.get("X-Octo-Page")) { const c = r.clone(); caches.open(CACHE).then((x) => x.put("/", c)); }
    return r;
  }).catch(() => caches.match("/").then((c) => c || new Response("Offline", { status: 503 }))));
});
self.addEventListener("push", (e) => {
  let d = {}; try { d = e.data.json(); } catch (_) {}
  e.waitUntil(self.registration.showNotification(d.title || "Octo", { body: d.body || "", icon: "/icon-192.png", badge: "/icon-192.png", tag: d.tag || "octo", data: { url: "/" } }));
});
self.addEventListener("notificationclick", (e) => {
  e.notification.close();
  e.waitUntil(self.clients.matchAll({ type: "window", includeUncontrolled: true }).then((l) => {
    for (const c of l) if ("focus" in c) return c.focus();
    return self.clients.openWindow((e.notification.data && e.notification.data.url) || "/");
  }));
});
