/* CityPulse minimal network-first service worker for PWA / TWA support. */
const CACHE_NAME = "citypulse-shell-v1";
const SHELL_ASSETS = [
  "/static/css/style.css",
  "/static/img/logo.svg",
  "/static/img/icon-192.png",
  "/static/img/icon-512.png"
];

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME)
      .then((cache) => cache.addAll(SHELL_ASSETS))
      .catch(() => {})
      .then(() => self.skipWaiting())
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys().then((keys) =>
      Promise.all(keys.filter((key) => key !== CACHE_NAME).map((key) => caches.delete(key)))
    ).then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", (event) => {
  const req = event.request;
  if (req.method !== "GET") return;

  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return;
  if (url.pathname.startsWith("/api/") || url.pathname.startsWith("/.well-known/")) return;

  if (req.mode === "navigate") {
    event.respondWith(
      fetch(req).catch(() => new Response(
        '<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>CityPulse Offline</title><style>body{margin:0;min-height:100vh;display:grid;place-items:center;background:#080e1a;color:#f4f7ff;font-family:system-ui,sans-serif;text-align:center;padding:24px}button{margin-top:16px;padding:12px 22px;border:0;border-radius:999px;background:#438dff;color:#fff;font-weight:700;cursor:pointer}</style></head><body><main><h2>You are offline</h2><p>Connect to the internet to check live queues and bookings.</p><button onclick="location.reload()">Try Again</button></main></body></html>',
        { headers: { "Content-Type": "text/html; charset=utf-8" } }
      ))
    );
    return;
  }

  event.respondWith(
    fetch(req)
      .then((res) => {
        if (res.ok && SHELL_ASSETS.includes(url.pathname)) {
          const copy = res.clone();
          caches.open(CACHE_NAME).then((cache) => cache.put(req, copy)).catch(() => {});
        }
        return res;
      })
      .catch(() => caches.match(req))
  );
});
