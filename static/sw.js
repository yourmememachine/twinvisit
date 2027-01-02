"use strict";
/* TwinVisit service worker: caches ONLY the static app shell so
   the installed app opens instantly and offline-of-network still
   shows its face. It never caches /api/ or any account data —
   those requests always go to the network, untouched. */
const SHELL_CACHE = "twinvisit-shell-v140";
const SHELL_FILES = [
  "/",
  "/index.html",
  "/style.css?v=140",
  "/app.js?v=140",
  "/test-tone.m4a",
  "/logo.webp",
  "/logo-mark.webp",
  "/avatar/maya.webp",
  "/avatar/maya-blink.webp",
  "/avatar/maya-talk.webp",
  "/avatar/maya-smile.webp",
  "/avatar/maya-laugh.webp",
  "/avatar/maya-concern.webp",
  "/avatar/clone.webp",
  "/avatar/clone-blink.webp",
  "/avatar/clone-talk.webp",
  "/avatar/clone-smile.webp",
  "/avatar/clone-laugh.webp",
  "/avatar/clone-concern.webp",
  "/manifest.webmanifest",
  "/icons/icon-192.png",
  "/icons/icon-512.png",
  "/icons/icon-maskable-512.png",
  "/icons/apple-touch-icon.png",
  "/fonts/dm-sans-latin.woff2",
  "/fonts/dm-sans-latin-ext.woff2",
  "/fonts/dm-serif-latin.woff2",
  "/fonts/dm-serif-latin-ext.woff2",
  "/vendor/mediapipe-pose/pose.js",
];

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches.open(SHELL_CACHE)
      // Bypass the HTTP cache, or a "new" shell can precache old files.
      .then((cache) => cache.addAll(SHELL_FILES.map((u) => new Request(u, { cache: "reload" }))))
      .then(() => self.skipWaiting())
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(
        keys.filter((k) => k !== SHELL_CACHE).map((k) => caches.delete(k))
      ))
      .then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", (event) => {
  const url = new URL(event.request.url);
  // Account data and sign-in traffic: network only, never cached,
  // never served from cache. Same for anything cross-origin and
  // anything that is not a plain GET.
  if (event.request.method !== "GET" || url.origin !== self.location.origin ||
      url.pathname.startsWith("/api/")) {
    return;
  }
  if (event.request.mode === "navigate") {
    // Fresh page when the network answers; the cached shell when
    // it does not, so the installed app still opens offline.
    event.respondWith(
      fetch(event.request, { cache: "no-store" }).then((res) => {
        // A dead tunnel or restarting server answers 5xx, not a
        // network error: show the app shell instead of that page.
        if (res.status < 500) return res;
        return caches.match("/index.html").then((c) => c || res);
      }).catch(() => caches.match("/index.html"))
    );
    return;
  }
  // Shell code (app.js/style.css/index): network first so an
  // update ships the moment it deploys — cache-first here once
  // kept a stale UI/voice on a phone for hours. Cache is only
  // the offline fallback. Images/fonts stay cache-first.
  const isShellCode = /\/(app\.js|style\.css|index\.html)$/.test(url.pathname);
  if (isShellCode) {
    event.respondWith(
      fetch(event.request, { cache: "no-store" }).then((res) => {
        if (res && res.ok) {
          const copy = res.clone();
          caches.open(SHELL_CACHE).then((cache) => cache.put(event.request, copy));
        }
        return res;
      }).catch(() => caches.match(event.request))
    );
    return;
  }
  event.respondWith(
    caches.match(event.request).then((cached) => {
      const refresh = fetch(event.request).then((res) => {
        if (res && res.ok) {
          const copy = res.clone();
          caches.open(SHELL_CACHE).then((cache) => cache.put(event.request, copy));
        }
        return res;
      }).catch(() => cached);
      return cached || refresh;
    })
  );
});

/* ---- Web Push: generic bodies only, never message content ---- */
self.addEventListener("push", (event) => {
  let data = { title: "TwinVisit", body: "New activity", url: "/" };
  try { data = { ...data, ...event.data.json() }; } catch (e) { /* generic */ }
  event.waitUntil(
    self.registration.showNotification(data.title, {
      body: data.body,
      icon: "/icons/icon-192.png",
      badge: "/icons/icon-192.png",
      data: { url: data.url || "/" },
      vibrate: [200, 100, 200],
      tag: "twinvisit-social",
      renotify: true,
    })
  );
});
self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const url = (event.notification.data && event.notification.data.url) || "/";
  event.waitUntil(
    clients.matchAll({ type: "window", includeUncontrolled: true })
      .then((clientList) => {
        for (const client of clientList) {
          if (new URL(client.url).origin === self.location.origin &&
              "focus" in client) {
            if ("navigate" in client) client.navigate(url);
            return client.focus();
          }
        }
        if (clients.openWindow) return clients.openWindow(url);
      })
  );
});
