// Bounded LRU cache of short-lived customer assertions minted for admitted API-key calls.
//
// Keeps synchronous session-exchange calls off the hot path for high-concurrency API-key
// workloads while preserving strict cryptographic scope isolation, short revocation windows,
// and fail-closed behavior (never caches errors, refusals, or expired assertions).
import crypto from "node:crypto";
import { ASSERTION_AUDIENCE } from "./assertion.mjs";
import { selectionHeaders } from "./credential.mjs";

export const ASSERTION_CACHE_DEFAULTS = Object.freeze({
  maxEntries: 4_096,
  ttlMs: 60_000,
  // Matches server.mjs REMINT_BELOW_SECONDS so a cached assertion always retains enough
  // remaining lifetime for body read + upstream forwarding without triggering per-call remints.
  refreshSkewMs: 20_000,
});

// Optional request headers that narrow resource/authorization scope when present.
const EXTRA_SCOPE_HEADERS = Object.freeze([
  "x-sandbox-id",
  "x-omega-scope",
  "x-target-scope",
]);

// Sub-resource file-path params stay inside the same sandbox/target scope so file operations
// on one sandbox share its assertion while distinct sandboxes or targets never share one.
const SUBRESOURCE_PATH_PARAMS = new Set(["filepath", "path", "*"]);

function extractTargetScope(routeTemplate, routePath) {
  if (typeof routeTemplate !== "string" || typeof routePath !== "string") {
    return [];
  }
  const templateParts = routeTemplate.split("/");
  const pathParts = routePath.split("/");
  const params = [];
  for (let i = 0; i < templateParts.length; i += 1) {
    const match = /^\{([^}]+)\}$/.exec(templateParts[i]);
    if (!match) continue;
    const name = match[1];
    if (SUBRESOURCE_PATH_PARAMS.has(name.toLowerCase())) continue;
    params.push([name, pathParts[i] ?? ""]);
  }
  return params;
}

/**
 * Cryptographic SHA-256 cache key bound to the API-key digest and full authorization/target scope:
 * issuer, audience, org/workspace selection headers, route-scoped tenant params, rate class,
 * target resource params (e.g. sandbox id), and any explicit scope headers.
 * Raw API keys and secrets are never accepted or stored.
 */
export function apiKeyAssertionCacheKey({
  apiKeyDigest,
  request,
  scoped = [],
  routeTemplate = "",
  routePath = "",
  rateClass = "",
  issuer = "",
  audience = ASSERTION_AUDIENCE,
}) {
  if (typeof apiKeyDigest !== "string" || apiKeyDigest.length === 0) {
    throw new Error("apiKeyDigest is required");
  }
  const selected = request ? selectionHeaders(request) : {};
  const orgHeader =
    typeof selected["x-organization-id"] === "string"
      ? selected["x-organization-id"].trim()
      : "";
  const workspaceHeader =
    typeof selected["x-workspace-id"] === "string"
      ? selected["x-workspace-id"].trim()
      : "";
  const extraHeaders = EXTRA_SCOPE_HEADERS.map((name) =>
    typeof request?.headers?.[name] === "string"
      ? request.headers[name].trim()
      : "",
  );
  const canonicalScoped = Array.isArray(scoped)
    ? scoped
        .map(([field, value]) => [String(field), String(value)])
        .sort(([a, av], [b, bv]) => a.localeCompare(b) || av.localeCompare(bv))
    : [];
  const targetScope = extractTargetScope(routeTemplate, routePath);
  return crypto
    .createHash("sha256")
    .update(
      JSON.stringify([
        "v1",
        apiKeyDigest,
        issuer || "",
        audience || ASSERTION_AUDIENCE,
        orgHeader,
        workspaceHeader,
        canonicalScoped,
        rateClass || "",
        targetScope,
        extraHeaders,
      ]),
    )
    .digest("hex");
}

/**
 * Bounded LRU cache for verified short-lived API-key assertions.
 * Never serves an expired or soon-to-expire assertion, never caches errors or non-API-key
 * assertions, and tracks hit/miss/coalesced/eviction/invalidation counters.
 */
export function createAssertionCache({
  maxEntries = ASSERTION_CACHE_DEFAULTS.maxEntries,
  ttlMs = ASSERTION_CACHE_DEFAULTS.ttlMs,
  refreshSkewMs = ASSERTION_CACHE_DEFAULTS.refreshSkewMs,
  now = () => Date.now(),
} = {}) {
  if (!Number.isInteger(maxEntries) || maxEntries < 1) {
    throw new RangeError("maxEntries must be a positive integer");
  }
  if (!Number.isFinite(ttlMs) || ttlMs < 0) {
    throw new RangeError("ttlMs must be >= 0");
  }
  if (!Number.isFinite(refreshSkewMs) || refreshSkewMs < 0) {
    throw new RangeError("refreshSkewMs must be >= 0");
  }
  const entries = new Map();
  const stats = {
    hits: 0,
    misses: 0,
    coalesced: 0,
    evictions: 0,
    invalidations: 0,
  };

  return {
    maxEntries,
    ttlMs,
    refreshSkewMs,
    stats,
    size: () => entries.size,
    has: (key) => entries.has(key),
    clear: () => {
      entries.clear();
    },
    recordCoalesced: () => {
      stats.coalesced += 1;
    },
    get(key, ts = now()) {
      if (ttlMs <= 0) {
        stats.misses += 1;
        return null;
      }
      const entry = entries.get(key);
      if (!entry) {
        stats.misses += 1;
        return null;
      }
      const tokenExpMs = entry.claims.exp * 1000;
      if (
        entry.expiresAt <= ts ||
        tokenExpMs <= ts ||
        tokenExpMs - refreshSkewMs <= ts
      ) {
        entries.delete(key);
        stats.misses += 1;
        return null;
      }
      entries.delete(key);
      entries.set(key, entry);
      stats.hits += 1;
      return { token: entry.token, claims: entry.claims };
    },
    set(key, credential, ts = now()) {
      if (ttlMs <= 0) return false;
      if (
        !credential ||
        typeof credential.token !== "string" ||
        credential.token.length === 0 ||
        !credential.claims ||
        !Number.isInteger(credential.claims.exp) ||
        credential.claims.auth_method !== "api_key"
      ) {
        return false;
      }
      const tokenRemainingMs = credential.claims.exp * 1000 - ts;
      const effectiveTtlMs = Math.min(ttlMs, tokenRemainingMs - refreshSkewMs);
      if (effectiveTtlMs <= 0) return false;
      entries.delete(key);
      if (entries.size >= maxEntries) {
        const oldest = entries.keys().next().value;
        if (oldest !== undefined) {
          entries.delete(oldest);
          stats.evictions += 1;
        }
      }
      entries.set(key, {
        token: credential.token,
        claims: credential.claims,
        expiresAt: ts + effectiveTtlMs,
      });
      return true;
    },
    delete(key) {
      if (entries.delete(key)) {
        stats.invalidations += 1;
        return true;
      }
      return false;
    },
  };
}
