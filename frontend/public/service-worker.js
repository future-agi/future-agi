// @ts-nocheck
/* eslint-disable no-restricted-globals */
/* eslint-env serviceworker */
/* eslint-disable no-undef */

// Service Worker for Future AGI
//
// Strategy:
//   HTML        → network-first (always get latest index.html after deploys)
//   JS/CSS/etc  → network-first with cache fallback (prevents stale chunk errors)
//   Fonts/imgs  → cache-first (immutable, never change)
//
// Why NOT cache-first for JS:
//   After a deploy, chunk filenames change (e.g. TraceGrid-abc123.js → TraceGrid-def456.js).
//   If the SW serves a cached old index.html that references old chunks, or the browser
//   has a stale index.html, it requests old chunk URLs that no longer exist on the server.
//   Network-first ensures we always try the server first, falling back to cache only offline.

// v3: earlier versions stored URLs with query strings (sign-in callbacks can carry
// tokens there). Changing the name makes "activate" delete those caches.
const CACHE_NAME = "futureagi-v3";

// Whether a response may be written to CacheStorage. The cache is only an offline
// fallback for the app shell and static assets, so anything that can carry a secret
// or a per-user payload stays out of it:
//   - URLs with a query string (e.g. SSO callbacks with `sso_token`, review links)
//   - Omega console and API responses under /omega/
//   - responses the server marks `no-store` or `private`
function isCacheable(url, response) {
  if (!response || !response.ok) return false;
  if (url.search !== "") return false;
  if (url.pathname === "/omega" || url.pathname.startsWith("/omega/")) {
    return false;
  }
  const cacheControl = (response.headers.get("Cache-Control") || "").toLowerCase();
  if (/(^|[\s,])(no-store|private)([\s,=]|$)/.test(cacheControl)) return false;
  return true;
}

// Marketplace hand-off parameters carry single-use codes. A request whose
// address holds one is left to the browser and never stored in the cache.
const HANDOFF_PARAMS = [
  "aws_link_code",
  "onboarding_token",
  "onboarding_gcp_token",
];

// Install — skip waiting to activate immediately
self.addEventListener("install", (event) => {
  self.skipWaiting();
});

// Activate — claim clients and clean old caches
self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches
      .keys()
      .then((names) =>
        Promise.all(
          names
            .filter((name) => name !== CACHE_NAME)
            .map((name) => caches.delete(name)),
        ),
      )
      .then(() => self.clients.claim()),
  );
});

// Fetch
self.addEventListener("fetch", (event) => {
  const { request } = event;
  const url = new URL(request.url);

  // Only handle GET requests from our origin
  if (request.method !== "GET") return;
  if (url.origin !== self.location.origin) return;

  // Skip chrome extensions, hot module replacement, API calls
  if (url.protocol === "chrome-extension:") return;
  if (url.pathname.startsWith("/api/")) return;
  if (url.pathname.includes("__vite")) return;
  if (HANDOFF_PARAMS.some((name) => url.searchParams.has(name))) return;

  event.respondWith(handleFetch(request, url));
});

async function handleFetch(request, url) {
  // Immutable assets (fonts, images) — cache-first
  if (url.pathname.match(/\.(woff2?|ttf|eot|png|jpg|jpeg|gif|svg|ico)$/)) {
    return cacheFirst(request, url);
  }

  // Everything else (HTML, JS, CSS) — network-first
  // This prevents stale chunk errors after deploys
  return networkFirst(request, url);
}

async function networkFirst(request, url) {
  try {
    const response = await fetch(request);
    // Cache successful responses for offline fallback
    if (isCacheable(url, response)) {
      const cache = await caches.open(CACHE_NAME);
      cache.put(request, response.clone());
    }
    return response;
  } catch {
    // Network failed — try cache (offline support)
    const cached = await caches.match(request);
    return cached || new Response("Offline", { status: 503 });
  }
}

async function cacheFirst(request, url) {
  const cached = await caches.match(request);
  if (cached) return cached;

  try {
    const response = await fetch(request);
    if (isCacheable(url, response)) {
      const cache = await caches.open(CACHE_NAME);
      cache.put(request, response.clone());
    }
    return response;
  } catch {
    return new Response("Offline", { status: 503 });
  }
}
