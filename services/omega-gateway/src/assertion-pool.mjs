// Bounded, short-TTL LRU pool of single-use customer assertions for admitted API-key calls,
// paired with singleflight batch-mint coalescing and key-wide revocation eviction.
//
// Each assertion minted by Future AGI carries fresh `jti` and `nonce` replay identifiers that
// Omega EE consumes once. To keep synchronous session-exchange calls off the API-key hot path
// without ever replaying an assertion to EE, the pool requests bounded batches (`count` <= 8)
// of distinct single-use assertions and pops each assertion at most once.
//
// Security invariants:
// - Keys are SHA-256 digests of the hashed API-key credential plus issuer, audience, org and
//   workspace selection headers, route-scoped tenant params, rate class, target resource params,
//   and explicit scope headers. Raw API keys and secrets are never accepted or stored.
// - TTL is strictly clamped below `claims.exp - refreshSkewMs`, never retaining expired or
//   soon-to-expire assertions, errors, refusals, or non-API-key credentials.
// - Every `pop()` removes the assertion from the pool so no `jti`/`nonce` is ever handed out twice.
// - Secondary indexes (`apiKeyDigest`, `apiKeyHash`, `legacyDigest`) allow `deleteByApiKeyDigest`,
//   `deleteByApiKeyHash`, and `deleteByRevocationToken` to immediately evict EVERY scope queue and
//   invalidate EVERY in-flight batch for a revoked key across all sandboxes/targets.
// - `acquire()` runs an optional `isRevoked(hit)` guard before returning any pooled assertion; if
//   revoked or unavailable (fail-closed), it evicts/bypasses the pool and falls through to a fresh
//   synchronous single-token exchange against Django.
import crypto from "node:crypto";
import { ASSERTION_AUDIENCE } from "./assertion.mjs";
import { selectionHeaders } from "./credential.mjs";
import { API_KEY_REVOCATION_PREFIX } from "./revocation.mjs";

export const ASSERTION_POOL_MAX_BATCH = 8;

export const ASSERTION_POOL_DEFAULTS = Object.freeze({
  maxEntries: 4_096,
  batchSize: ASSERTION_POOL_MAX_BATCH,
  ttlMs: 15_000,
  // Matches server.mjs REMINT_BELOW_SECONDS so a pooled assertion always retains enough
  // remaining lifetime for body read and upstream forwarding without triggering remints.
  refreshSkewMs: 20_000,
});

// Optional request headers that narrow resource or authorization scope when present.
const EXTRA_SCOPE_HEADERS = Object.freeze([
  "x-sandbox-id",
  "x-omega-scope",
  "x-target-scope",
]);

// Sub-resource file-path params stay inside the same sandbox/target scope so file operations
// on one sandbox share its scoped pool while distinct sandboxes or targets never share one.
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
 * Cryptographic SHA-256 scope key bound to the hashed API-key credential and exact
 * tenant/principal/target authorization scope. Raw API keys and secrets are never accepted.
 */
export function apiKeyAssertionPoolKey({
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

function isUsableCredential(item, ts, refreshSkewMs) {
  if (
    !item ||
    typeof item.token !== "string" ||
    item.token.length === 0 ||
    !item.claims ||
    !Number.isInteger(item.claims.exp) ||
    item.claims.auth_method !== "api_key"
  ) {
    return false;
  }
  if (typeof item.claims.jti !== "string" || item.claims.jti.length === 0) {
    return false;
  }
  const tokenExpMs = item.claims.exp * 1000;
  return tokenExpMs > ts && tokenExpMs - refreshSkewMs > ts;
}

function deduplicateBatch(items) {
  const seenJtis = new Set();
  const seenNonces = new Set();
  const out = [];
  for (const item of items) {
    const jti = item?.claims?.jti;
    const nonce = item?.claims?.nonce;
    if (typeof jti !== "string" || !jti || seenJtis.has(jti)) continue;
    if (typeof nonce === "string" && nonce && seenNonces.has(nonce)) continue;
    seenJtis.add(jti);
    if (typeof nonce === "string" && nonce) seenNonces.add(nonce);
    out.push(item);
  }
  return out;
}

/**
 * Bounded LRU pool + singleflight batch coalescer for single-use API-key assertions.
 */
export function createAssertionPool({
  maxEntries = ASSERTION_POOL_DEFAULTS.maxEntries,
  batchSize = ASSERTION_POOL_DEFAULTS.batchSize,
  ttlMs = ASSERTION_POOL_DEFAULTS.ttlMs,
  refreshSkewMs = ASSERTION_POOL_DEFAULTS.refreshSkewMs,
  now = () => Date.now(),
} = {}) {
  if (!Number.isInteger(maxEntries) || maxEntries < 1) {
    throw new RangeError("maxEntries must be a positive integer");
  }
  if (
    !Number.isInteger(batchSize) ||
    batchSize < 1 ||
    batchSize > ASSERTION_POOL_MAX_BATCH
  ) {
    throw new RangeError(
      `batchSize must be an integer between 1 and ${ASSERTION_POOL_MAX_BATCH}`,
    );
  }
  if (!Number.isFinite(ttlMs) || ttlMs < 0) {
    throw new RangeError("ttlMs must be >= 0");
  }
  if (!Number.isFinite(refreshSkewMs) || refreshSkewMs < 0) {
    throw new RangeError("refreshSkewMs must be >= 0");
  }

  // LRU map of scopeKey -> array of unused `{ token, claims, expiresAt, mintedAt, jti }`
  const entries = new Map();
  // Active singleflight batch exchanges per scopeKey -> array of flight records
  const inflight = new Map();
  // Secondary key indexes so revoking an API key drops EVERY scope and in-flight batch for it.
  const keyMeta = new Map();
  const byApiKeyDigest = new Map();
  const byApiKeyHash = new Map();
  const byLegacyDigest = new Map();

  const stats = {
    hits: 0,
    misses: 0,
    coalesced: 0,
    evictions: 0,
    invalidations: 0,
    exchanges: 0,
  };

  const enabled = () => ttlMs > 0 && batchSize > 1;

  const addIndex = (map, indexKey, scopeKey) => {
    if (!indexKey) return;
    let set = map.get(indexKey);
    if (!set) {
      set = new Set();
      map.set(indexKey, set);
    }
    set.add(scopeKey);
  };

  const removeIndex = (map, indexKey, scopeKey) => {
    if (!indexKey) return;
    const set = map.get(indexKey);
    if (!set) return;
    set.delete(scopeKey);
    if (set.size === 0) map.delete(indexKey);
  };

  const trackKeyMeta = (scopeKey, meta) => {
    if (!meta) return;
    const prev = keyMeta.get(scopeKey) || {};
    const next = {
      apiKeyDigest: meta.apiKeyDigest || prev.apiKeyDigest || "",
      apiKeyHash: meta.apiKeyHash || prev.apiKeyHash || "",
      legacyDigest: meta.legacyDigest || prev.legacyDigest || "",
    };
    if (!next.apiKeyDigest && !next.apiKeyHash && !next.legacyDigest) return;
    keyMeta.set(scopeKey, next);
    addIndex(byApiKeyDigest, next.apiKeyDigest, scopeKey);
    addIndex(byApiKeyHash, next.apiKeyHash, scopeKey);
    addIndex(byLegacyDigest, next.legacyDigest, scopeKey);
  };

  const untrackKeyMetaIfIdle = (scopeKey) => {
    if (entries.has(scopeKey) || inflight.has(scopeKey)) return;
    const meta = keyMeta.get(scopeKey);
    if (!meta) return;
    removeIndex(byApiKeyDigest, meta.apiKeyDigest, scopeKey);
    removeIndex(byApiKeyHash, meta.apiKeyHash, scopeKey);
    removeIndex(byLegacyDigest, meta.legacyDigest, scopeKey);
    keyMeta.delete(scopeKey);
  };

  const pop = (key, ts = now()) => {
    if (!enabled()) {
      stats.misses += 1;
      return null;
    }
    const queue = entries.get(key);
    if (!queue || queue.length === 0) {
      stats.misses += 1;
      return null;
    }
    let found = null;
    while (queue.length > 0) {
      const candidate = queue.shift();
      const tokenExpMs = candidate.claims.exp * 1000;
      if (
        candidate.expiresAt > ts &&
        tokenExpMs > ts &&
        tokenExpMs - refreshSkewMs > ts
      ) {
        found = candidate;
        break;
      }
    }
    if (queue.length === 0) {
      entries.delete(key);
      untrackKeyMetaIfIdle(key);
    } else {
      // Refresh LRU position.
      entries.delete(key);
      entries.set(key, queue);
    }
    if (!found) {
      stats.misses += 1;
      return null;
    }
    stats.hits += 1;
    return {
      token: found.token,
      claims: found.claims,
      mintedAt: found.mintedAt,
      fromPool: true,
    };
  };

  const push = (key, credentials, ts = now(), meta = null) => {
    if (!enabled()) return 0;
    const list = Array.isArray(credentials) ? credentials : [credentials];
    const mintedAt =
      meta && Number.isFinite(meta.mintedAt) && meta.mintedAt > 0
        ? meta.mintedAt
        : ts;
    const valid = [];
    for (const item of list) {
      if (!isUsableCredential(item, ts, refreshSkewMs)) continue;
      const tokenRemainingMs = item.claims.exp * 1000 - ts;
      const effectiveTtlMs = Math.min(ttlMs, tokenRemainingMs - refreshSkewMs);
      if (effectiveTtlMs <= 0) continue;
      valid.push({
        token: item.token,
        claims: item.claims,
        expiresAt: ts + effectiveTtlMs,
        mintedAt:
          Number.isFinite(item.mintedAt) && item.mintedAt > 0
            ? item.mintedAt
            : mintedAt,
        jti: item.claims.jti,
      });
    }
    if (valid.length === 0) return 0;

    let queue = entries.get(key);
    if (queue) {
      entries.delete(key);
      // Prune expired items in place before appending.
      queue = queue.filter((entry) => {
        const tokenExpMs = entry.claims.exp * 1000;
        return (
          entry.expiresAt > ts &&
          tokenExpMs > ts &&
          tokenExpMs - refreshSkewMs > ts
        );
      });
    } else {
      if (entries.size >= maxEntries) {
        const oldest = entries.keys().next().value;
        if (oldest !== undefined) {
          entries.delete(oldest);
          untrackKeyMetaIfIdle(oldest);
          stats.evictions += 1;
        }
      }
      queue = [];
    }

    const existingJtis = new Set(queue.map((e) => e.jti));
    let added = 0;
    for (const entry of valid) {
      if (existingJtis.has(entry.jti)) continue;
      existingJtis.add(entry.jti);
      queue.push(entry);
      added += 1;
    }
    // Bound per-scope queue depth to batchSize so memory stays strictly bounded.
    if (queue.length > batchSize) {
      queue.splice(0, queue.length - batchSize);
    }
    if (queue.length > 0) {
      entries.set(key, queue);
      trackKeyMeta(key, meta);
    } else {
      untrackKeyMetaIfIdle(key);
    }
    return added;
  };

  const invalidate = (key) => {
    let invalidated = false;
    if (entries.delete(key)) {
      invalidated = true;
    }
    const flights = inflight.get(key);
    if (flights && flights.length > 0) {
      for (const flight of flights) {
        flight.invalidated = true;
      }
      invalidated = true;
    }
    untrackKeyMetaIfIdle(key);
    if (invalidated) {
      stats.invalidations += 1;
    }
    return invalidated;
  };

  const invalidateIndex = (map, indexKey) => {
    if (!indexKey) return 0;
    const scopes = map.get(indexKey);
    if (!scopes || scopes.size === 0) return 0;
    let count = 0;
    for (const scopeKey of [...scopes]) {
      if (invalidate(scopeKey)) count += 1;
    }
    return count;
  };

  const deleteByApiKeyDigest = (apiKeyDigest) =>
    invalidateIndex(byApiKeyDigest, apiKeyDigest);

  const deleteByApiKeyHash = (apiKeyHash) =>
    invalidateIndex(byApiKeyHash, apiKeyHash);

  const deleteByLegacyDigest = (legacyDigest) =>
    invalidateIndex(byLegacyDigest, legacyDigest);

  const deleteByRevocationToken = (token) => {
    if (typeof token !== "string" || token.length === 0) return 0;
    if (token.startsWith(API_KEY_REVOCATION_PREFIX)) {
      return deleteByApiKeyHash(token.slice(API_KEY_REVOCATION_PREFIX.length));
    }
    return deleteByLegacyDigest(token) + deleteByApiKeyDigest(token);
  };

  const clear = () => {
    entries.clear();
    for (const flights of inflight.values()) {
      for (const flight of flights) {
        flight.invalidated = true;
      }
    }
    if (inflight.size === 0) {
      keyMeta.clear();
      byApiKeyDigest.clear();
      byApiKeyHash.clear();
      byLegacyDigest.clear();
    }
  };

  /**
   * Acquire one unique single-use assertion for `key`:
   * 1. Pop an unused, unexpired assertion from the scoped LRU pool. If `options.isRevoked` is
   *    provided, verify revocation before returning: if revoked (or if the check fails/is
   *    unavailable), evict/bypass the pool and run a fresh synchronous `mintBatch(1)`.
   * 2. Otherwise coalesce onto an in-flight batch for `key` with spare slot capacity.
   * 3. Otherwise start a new batch exchange (`count = batchSize`) and distribute distinct
   *    assertions across all coalesced waiters, storing leftover unused assertions in the pool
   *    only if the flight was not invalidated/revoked.
   */
  const acquire = async (key, mintBatch, options = {}) => {
    const meta = options
      ? {
          apiKeyDigest: options.apiKeyDigest || "",
          apiKeyHash: options.apiKeyHash || "",
          legacyDigest: options.legacyDigest || "",
        }
      : null;

    if (!enabled()) {
      stats.exchanges += 1;
      const minted = await mintBatch(1);
      return minted?.token ? { ...minted, fromPool: false } : minted;
    }

    const hit = pop(key);
    if (hit) {
      if (typeof options?.isRevoked === "function") {
        let status;
        try {
          status = await options.isRevoked(hit);
        } catch {
          status = { revoked: false, unavailable: true };
        }
        const revoked =
          status === true || Boolean(status && status.revoked);
        const unavailable = Boolean(status && status.unavailable);
        if (revoked || unavailable) {
          if (revoked) {
            if (meta?.apiKeyHash) deleteByApiKeyHash(meta.apiKeyHash);
            if (meta?.apiKeyDigest) deleteByApiKeyDigest(meta.apiKeyDigest);
            if (meta?.legacyDigest) deleteByLegacyDigest(meta.legacyDigest);
            invalidate(key);
          }
          stats.exchanges += 1;
          const direct = await mintBatch(1);
          return direct?.token ? { ...direct, fromPool: false } : direct;
        }
      }
      return hit;
    }

    if (typeof options?.canPool === "function") {
      let allowed = false;
      try {
        allowed = Boolean(await options.canPool());
      } catch {
        allowed = false;
      }
      if (!allowed) {
        stats.exchanges += 1;
        const direct = await mintBatch(1);
        return direct?.token ? { ...direct, fromPool: false } : direct;
      }
    }

    let flights = inflight.get(key);
    if (flights) {
      const open = flights.find(
        (flight) => !flight.invalidated && flight.waiters.length < batchSize,
      );
      if (open) {
        stats.coalesced += 1;
        const settled = await new Promise((resolve, reject) => {
          open.waiters.push({ resolve, reject });
        });
        if (settled && settled.__fallbackDirectMint) {
          stats.exchanges += 1;
          const direct = await mintBatch(1);
          return direct?.token ? { ...direct, fromPool: false } : direct;
        }
        return settled;
      }
    }

    const mintStartedAt = now();
    const flight = {
      invalidated: false,
      mintStartedAt,
      waiters: [],
    };
    const leaderPromise = new Promise((resolve, reject) => {
      flight.waiters.push({ resolve, reject });
    });
    if (!flights) {
      flights = [];
      inflight.set(key, flights);
    }
    flights.push(flight);
    trackKeyMeta(key, meta);

    const removeFlight = () => {
      const current = inflight.get(key);
      if (current) {
        const idx = current.indexOf(flight);
        if (idx !== -1) current.splice(idx, 1);
        if (current.length === 0) inflight.delete(key);
      }
      untrackKeyMetaIfIdle(key);
    };

    stats.exchanges += 1;
    Promise.resolve()
      .then(() => mintBatch(batchSize))
      .then(
        (result) => {
          removeFlight();
          const waiters = flight.waiters;
          if (!result || !result.token) {
            for (const waiter of waiters) waiter.resolve(result);
            return;
          }
          const rawTokens =
            Array.isArray(result.tokens) && result.tokens.length > 0
              ? result.tokens
              : [{ token: result.token, claims: result.claims }];
          const uniqueTokens = deduplicateBatch(rawTokens);
          const usableTokens =
            uniqueTokens.length > 0
              ? uniqueTokens
              : [{ token: result.token, claims: result.claims }];

          const assignedCount = Math.min(waiters.length, usableTokens.length);
          for (let i = 0; i < assignedCount; i += 1) {
            const item = usableTokens[i];
            waiters[i].resolve({
              token: item.token,
              claims: item.claims,
              mintedAt: mintStartedAt,
              fromPool: i > 0,
            });
          }
          // If the exchange returned fewer tokens than waiters (for example a single-token
          // fallback or legacy mock), excess waiters mint their own fresh token rather than
          // ever sharing a single-use jti.
          for (let i = assignedCount; i < waiters.length; i += 1) {
            waiters[i].resolve({ __fallbackDirectMint: true });
          }
          const revokedDuringMint =
            typeof options?.wasRevokedSince === "function" &&
            Boolean(options.wasRevokedSince(mintStartedAt));
          if (
            !flight.invalidated &&
            !revokedDuringMint &&
            usableTokens.length > assignedCount
          ) {
            push(key, usableTokens.slice(assignedCount), now(), {
              ...meta,
              mintedAt: mintStartedAt,
            });
          }
        },
        (error) => {
          removeFlight();
          for (const waiter of flight.waiters) waiter.reject(error);
        },
      );

    return leaderPromise;
  };

  return {
    maxEntries,
    batchSize,
    ttlMs,
    refreshSkewMs,
    stats,
    size: () => entries.size,
    tokenCount: (key) =>
      key
        ? (entries.get(key)?.length ?? 0)
        : [...entries.values()].reduce((sum, q) => sum + q.length, 0),
    has: (key) => (entries.get(key)?.length ?? 0) > 0,
    pop,
    push,
    delete: invalidate,
    deleteByApiKeyDigest,
    deleteByApiKeyHash,
    deleteByLegacyDigest,
    deleteByRevocationToken,
    clear,
    acquire,
  };
}
