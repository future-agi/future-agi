package edge

import (
	"fmt"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/config"
)

// WorkerVersionHeader identifies the generated edge worker schema version sent to the gateway.
const WorkerVersionHeader = "x-agentcc-edge-worker-version"

// WorkerVersion is the current generated edge worker version.
const WorkerVersion = "2"

// Generate produces a complete edge worker script (JavaScript) from the edge config.
// The worker handles:
// - Geographic routing to the nearest backend region
// - Weighted load balancing across regions
// - Edge caching using the Cache API, keyed per caller credential
// - Header forwarding including auth
// - SSE streaming passthrough
func Generate(cfg config.EdgeConfig) string {
	if !cfg.Enabled || len(cfg.Regions) == 0 {
		return "// Edge proxy disabled or no regions configured.\n"
	}

	var b strings.Builder

	b.WriteString(header())
	b.WriteString(regionConfig(cfg.Regions))
	b.WriteString(cacheConfig(cfg.Cache))
	b.WriteString(selectBackendFunc())
	b.WriteString(buildCacheKeyFunc())
	if cfg.Cache.Enabled {
		b.WriteString(cacheHelpersFunc())
	}
	b.WriteString(fetchHandler(cfg.Cache.Enabled))
	b.WriteString(footer())

	return b.String()
}

func header() string {
	return `// Agentcc Gateway Edge Proxy — Auto-generated edge worker
// Do not edit manually. Regenerate via: GET /-/admin/edge/config

`
}

func regionConfig(regions []config.EdgeRegionConfig) string {
	var b strings.Builder
	b.WriteString("const BACKENDS = [\n")
	for _, r := range regions {
		b.WriteString(fmt.Sprintf("  { name: %q, url: %q, weight: %d },\n", r.Name, r.Backend, r.Weight))
	}
	b.WriteString("];\n\n")

	b.WriteString("const TOTAL_WEIGHT = BACKENDS.reduce((sum, b) => sum + b.weight, 0);\n\n")
	return b.String()
}

func cacheConfig(cache config.EdgeCacheConfig) string {
	return fmt.Sprintf(`const EDGE_WORKER_VERSION = %q;
const CACHE_ENABLED = %t;
const CACHE_DEFAULT_TTL = %d; // seconds
const CACHE_MAX_SIZE = %d; // bytes

`, WorkerVersion, cache.Enabled, cache.DefaultTTL, cache.MaxSize)
}

func selectBackendFunc() string {
	return `// Weighted random backend selection.
function selectBackend() {
  let r = Math.random() * TOTAL_WEIGHT;
  for (const backend of BACKENDS) {
    r -= backend.weight;
    if (r <= 0) return backend;
  }
  return BACKENDS[BACKENDS.length - 1];
}

`
}

func buildCacheKeyFunc() string {
	return `// Build a cache key scoped to caller identity, request path, cache namespace, and body.
async function buildCacheKey(request, body) {
  const url = new URL(request.url);
  const auth = request.headers.get("authorization") || "";
  const apiKey = request.headers.get("x-api-key") || "";
  const googApiKey = request.headers.get("x-goog-api-key") || "";
  const namespace = request.headers.get("x-agentcc-cache-namespace") || "";
  const metadata = request.headers.get("x-agentcc-metadata") || "";
  const providerLock = request.headers.get("x-agentcc-provider-lock") || "";
  const guardrailPolicy = request.headers.get("x-guardrail-policy") || "";
  const asyncHeader = request.headers.get("x-agentcc-async") || "";
  const anthropicVersion = request.headers.get("anthropic-version") || "";
  const providerKey = request.headers.get("x-agentcc-provider-key") || "";
  const keyMaterial = JSON.stringify([
    request.method,
    url.pathname,
    url.search,
    auth,
    apiKey,
    googApiKey,
    namespace,
    metadata,
    providerLock,
    guardrailPolicy,
    asyncHeader,
    anthropicVersion,
    providerKey,
    body,
  ]);
  const encoder = new TextEncoder();
  const data = encoder.encode(keyMaterial);
  const hashBuffer = await crypto.subtle.digest("SHA-256", data);
  const hashArray = Array.from(new Uint8Array(hashBuffer));
  const hashHex = hashArray.map(b => b.toString(16).padStart(2, "0")).join("");
  return new Request(url.origin + "/__cache/" + hashHex, {
    method: "GET",
  });
}

`
}

func cacheHelpersFunc() string {
	return `// Check whether the request carries a gateway credential.
function hasCallerCredential(request, url) {
  const auth = (request.headers.get("authorization") || "").trim();
  const apiKey = (request.headers.get("x-api-key") || "").trim();
  const googApiKey = (request.headers.get("x-goog-api-key") || "").trim();
  const queryKey = (url.searchParams.get("key") || "").trim();
  const hasAuth = auth !== "" && !/^bearer$/i.test(auth);
  return Boolean(hasAuth || apiKey || googApiKey || queryKey);
}

// Parse Cache-Control header directives into a lowercase dictionary.
function parseCacheControl(headerValue) {
  const directives = Object.create(null);
  if (!headerValue) return directives;
  for (const rawPart of headerValue.split(",")) {
    const part = rawPart.trim();
    if (!part) continue;
    const eqIdx = part.indexOf("=");
    if (eqIdx === -1) {
      directives[part.toLowerCase()] = true;
    } else {
      const name = part.slice(0, eqIdx).trim().toLowerCase();
      let val = part.slice(eqIdx + 1).trim();
      if (val.length >= 2 && val.startsWith('"') && val.endsWith('"')) {
        val = val.slice(1, -1);
      }
      if (name) {
        directives[name] = val;
      }
    }
  }
  return directives;
}

// x-agentcc-cache values meaning the gateway's own response cache handled the
// request for this org: the org opted in and the request was cacheable. Any
// other value ("skip", "skip_org_disabled", none) is never stored at the edge.
const GATEWAY_CACHEABLE = new Set(["miss", "hit_exact", "hit_semantic"]);

// Check whether the gateway response explicitly authorizes edge caching.
function isResponseEdgeCacheable(proxyResponse) {
  if (proxyResponse.status !== 200) return false;
  const etag = (proxyResponse.headers.get("etag") || "").trim();
  if (!etag) return false;
  const agentccCache = (proxyResponse.headers.get("x-agentcc-cache") || "").toLowerCase();
  if (agentccCache.startsWith("skip")) return false;
  if (!GATEWAY_CACHEABLE.has(agentccCache)) return false;
  const varyValues = (proxyResponse.headers.get("vary") || "")
    .split(",")
    .map(v => v.trim());
  if (varyValues.includes("*")) return false;
  const cc = parseCacheControl(proxyResponse.headers.get("cache-control"));
  if (!("public" in cc)) return false;
  if ("no-store" in cc || "private" in cc || "no-cache" in cc) return false;
  if (cc["max-age"] === "0") return false;
  return true;
}

// Resolve the effective cache TTL in seconds from gateway response headers.
function resolveEdgeCacheTTL(proxyResponse) {
  const cc = parseCacheControl(proxyResponse.headers.get("cache-control"));
  let ccTTL = null;
  if ("max-age" in cc) {
    if (typeof cc["max-age"] !== "string" || !/^\d+$/.test(cc["max-age"])) return 0;
    ccTTL = parseInt(cc["max-age"], 10);
  }
  const ttlHeader = proxyResponse.headers.get("x-agentcc-cache-ttl");
  let headerTTL = null;
  if (ttlHeader !== null && ttlHeader.trim() !== "") {
    if (!/^\d+$/.test(ttlHeader.trim())) return 0;
    headerTTL = parseInt(ttlHeader.trim(), 10);
  }
  if (ccTTL !== null && headerTTL !== null) {
    return Math.min(ccTTL, headerTTL);
  }
  if (ccTTL !== null) return ccTTL;
  if (headerTTL !== null) return headerTTL;
  return CACHE_DEFAULT_TTL;
}

// Per-request headers that must not be stored or replayed stale on edge hits.
function isVolatileResponseHeader(name) {
  const lower = name.toLowerCase();
  return (
    lower === "x-agentcc-cost" ||
    lower === "x-agentcc-credits-used" ||
    lower === "x-agentcc-credits-remaining" ||
    lower === "x-agentcc-latency-ms" ||
    lower === "x-agentcc-provider-latency-ms" ||
    lower === "x-agentcc-request-id" ||
    lower === "x-agentcc-trace-id" ||
    lower === "retry-after" ||
    lower.startsWith("x-ratelimit-") ||
    lower.startsWith("ratelimit-")
  );
}

// Ensure Vary lists every gateway credential header without duplicates.
function ensureRequiredVary(headers) {
  const varyTokens = new Set(
    (headers.get("vary") || "")
      .split(",")
      .map(v => v.trim().toLowerCase())
      .filter(Boolean)
  );
  for (const required of ["Authorization", "x-api-key", "x-goog-api-key"]) {
    if (!varyTokens.has(required.toLowerCase())) {
      headers.append("Vary", required);
      varyTokens.add(required.toLowerCase());
    }
  }
}

`
}

func fetchHandler(cacheEnabled bool) string {
	var b strings.Builder

	b.WriteString(`export default {
  async fetch(request, env, ctx) {
    // Only proxy POST requests to API endpoints.
    if (request.method !== "POST") {
      return new Response("Method not allowed", { status: 405 });
    }

    const backend = selectBackend();
    const url = new URL(request.url);
    const targetURL = backend.url + url.pathname + url.search;

    // Clone the body for potential caching.
    const body = await request.text();

    // Check if this is a streaming request.
    let isStream = url.pathname.endsWith(":streamGenerateContent");
    if (!isStream) {
      try {
        const parsed = JSON.parse(body);
        isStream = parsed.stream === true;
      } catch (e) {
        // Not JSON, forward as-is.
      }
    }

    // Forward headers (including auth).
    const headers = new Headers();
    for (const [key, value] of request.headers) {
      headers.set(key, value);
    }
    headers.set("x-agentcc-edge-region", backend.name);
    headers.set("x-agentcc-edge-worker-version", EDGE_WORKER_VERSION);

`)

	if cacheEnabled {
		b.WriteString(`    // Revalidate cached responses with the gateway before serving any hit
    // so authentication, authorization, and org/key cache policies always run.
    const hasAuth = hasCallerCredential(request, url);
    const isAsync = (request.headers.get("x-agentcc-async") || "").trim().toLowerCase() === "true";
    const reqCC = parseCacheControl(request.headers.get("cache-control"));
    const reqNoStore = "no-store" in reqCC;
    const reqForceRefresh =
      "no-cache" in reqCC ||
      reqCC["max-age"] === "0" ||
      request.headers.get("x-agentcc-cache-force-refresh") === "true";
    const canUseCache = CACHE_ENABLED && !isStream && !isAsync && hasAuth && !reqNoStore;
    const canReadCache = canUseCache && !reqForceRefresh;

    let cacheKey = null;
    let cachedResponse = null;
    let sentConditional = false;
    if (canUseCache) {
      cacheKey = await buildCacheKey(request, body);
      if (canReadCache) {
        const candidate = await caches.default.match(cacheKey);
        const candidateETag = candidate ? (candidate.headers.get("etag") || "").trim() : "";
        if (candidate && candidateETag) {
          cachedResponse = candidate;
          if (!headers.has("if-none-match")) {
            headers.set("if-none-match", candidateETag);
            sentConditional = true;
          }
        }
      }
    }

`)
	}

	b.WriteString(`    let proxyResponse = await fetch(targetURL, {
      method: "POST",
      headers: headers,
      body: body,
    });

`)

	if cacheEnabled {
		b.WriteString(`    // Serve the cached response only after the gateway authenticates the
    // request and validates the org-scoped ETag with 304 Not Modified.
    if (sentConditional && cachedResponse && proxyResponse.status === 304) {
      const revalidatedETag = (proxyResponse.headers.get("etag") || "").trim();
      const cachedETag = (cachedResponse.headers.get("etag") || "").trim();
      const revalidatedCC = parseCacheControl(proxyResponse.headers.get("cache-control"));
      const revalidatedCacheStatus = (proxyResponse.headers.get("x-agentcc-cache") || "").toLowerCase();
      if (
        revalidatedETag !== "" &&
        revalidatedETag === cachedETag &&
        !("no-store" in revalidatedCC) &&
        !("private" in revalidatedCC) &&
        !revalidatedCacheStatus.startsWith("skip")
      ) {
        const respHeaders = new Headers(cachedResponse.headers);
        for (const key of Array.from(respHeaders.keys())) {
          if (isVolatileResponseHeader(key)) {
            respHeaders.delete(key);
          }
        }
        for (const [key, value] of proxyResponse.headers) {
          const lower = key.toLowerCase();
          if (
            isVolatileResponseHeader(lower) ||
            lower === "x-agentcc-cache" ||
            lower === "cache-control" ||
            lower === "etag" ||
            lower === "vary" ||
            lower === "date"
          ) {
            respHeaders.set(key, value);
          }
        }
        ensureRequiredVary(respHeaders);
        respHeaders.set("x-agentcc-edge-cache", "hit");
        respHeaders.set("x-agentcc-edge-region", backend.name);
        return new Response(cachedResponse.body, {
          status: cachedResponse.status,
          statusText: cachedResponse.statusText,
          headers: respHeaders,
        });
      }
      await caches.default.delete(cacheKey);
      headers.delete("if-none-match");
      proxyResponse = await fetch(targetURL, {
        method: "POST",
        headers: headers,
        body: body,
      });
    }

    // Cache only responses explicitly marked public with an ETag by the gateway.
    if (canUseCache && cacheKey) {
      let stored = false;
      if (isResponseEdgeCacheable(proxyResponse)) {
        const contentLength = parseInt(proxyResponse.headers.get("content-length") || "0", 10);
        if (CACHE_MAX_SIZE === 0 || Number.isNaN(contentLength) || contentLength <= CACHE_MAX_SIZE) {
          const ttl = resolveEdgeCacheTTL(proxyResponse);
          if (ttl > 0) {
            const responseToCache = proxyResponse.clone();
            const bodyBuffer = await responseToCache.arrayBuffer();
            if (CACHE_MAX_SIZE === 0 || bodyBuffer.byteLength <= CACHE_MAX_SIZE) {
              const cacheHeaders = new Headers(responseToCache.headers);
              for (const key of Array.from(cacheHeaders.keys())) {
                if (isVolatileResponseHeader(key)) {
                  cacheHeaders.delete(key);
                }
              }
              cacheHeaders.set("Cache-Control", "public, max-age=" + ttl);
              ensureRequiredVary(cacheHeaders);
              const cacheable = new Response(bodyBuffer, {
                status: responseToCache.status,
                headers: cacheHeaders,
              });
              ctx.waitUntil(caches.default.put(cacheKey, cacheable));
              stored = true;
            }
          }
        }
      }
      const respCC = parseCacheControl(proxyResponse.headers.get("cache-control"));
      const respCacheStatus = (proxyResponse.headers.get("x-agentcc-cache") || "").toLowerCase();
      const validPassthrough304 =
        !sentConditional &&
        proxyResponse.status === 304 &&
        !("no-store" in respCC) &&
        !("private" in respCC) &&
        !respCacheStatus.startsWith("skip");
      if (!stored && (cachedResponse || reqForceRefresh) && !validPassthrough304) {
        ctx.waitUntil(caches.default.delete(cacheKey));
      }
    }

`)
	}

	b.WriteString(`    // Add edge metadata headers.
    const isNullBodyStatus =
      proxyResponse.status === 204 ||
      proxyResponse.status === 205 ||
      proxyResponse.status === 304;
    const response = new Response(
      isNullBodyStatus ? null : proxyResponse.body,
      proxyResponse
    );
    response.headers.set("x-agentcc-edge-region", backend.name);
    response.headers.set("x-agentcc-edge-cache", "miss");
    return response;
  },
};
`)

	return b.String()
}

func footer() string {
	return ""
}
