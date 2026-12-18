// Bounded, short-TTL LRU pool of single-use customer assertions for admitted API-key calls,
// paired with singleflight batch-mint coalescing.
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
// - `delete(key)` immediately evicts the scope queue and marks any in-flight batch for that scope
//   invalidated so a stale mint settling after a 401/403 revocation can never repopulate the pool.
import crypto from "node:crypto";
import { ASSERTION_AUDIENCE } from "./assertion.mjs";
import { selectionHeaders } from "./credential.mjs";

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

  // LRU map of scopeKey -> array of unused `{ token, claims, expiresAt, jti }`
  const entries = new Map();
  // Active singleflight batch exchanges per scopeKey -> array of flight records
  const inflight = new Map();
  const stats = {
    hits: 0,
    misses: 0,
    coalesced: 0,
    evictions: 0,
    invalidations: 0,
    exchanges: 0,
  };

  const enabled = () => ttlMs > 0 && batchSize > 1;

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
    return { token: found.token, claims: found.claims, fromPool: true };
  };

  const push = (key, credentials, ts = now()) => {
    if (!enabled()) return 0;
    const list = Array.isArray(credentials) ? credentials : [credentials];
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
    if (invalidated) {
      stats.invalidations += 1;
    }
    return invalidated;
  };

  const clear = () => {
    entries.clear();
    for (const flights of inflight.values()) {
      for (const flight of flights) {
        flight.invalidated = true;
      }
    }
  };

  /**
   * Acquire one unique single-use assertion for `key`:
   * 1. Pop an unused, unexpired assertion from the scoped LRU pool (0ms fast path).
   * 2. Otherwise coalesce onto an in-flight batch for `key` with spare slot capacity.
   * 3. Otherwise start a new batch exchange (`count = batchSize`) and distribute distinct
   *    assertions across all coalesced waiters, storing any leftover unused assertions in the pool.
   */
  const acquire = async (key, mintBatch) => {
    if (!enabled()) {
      stats.exchanges += 1;
      const minted = await mintBatch(1);
      return minted?.token ? { ...minted, fromPool: false } : minted;
    }

    const hit = pop(key);
    if (hit) return hit;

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

    const flight = {
      invalidated: false,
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

    const removeFlight = () => {
      const current = inflight.get(key);
      if (!current) return;
      const idx = current.indexOf(flight);
      if (idx !== -1) current.splice(idx, 1);
      if (current.length === 0) inflight.delete(key);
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
              fromPool: i > 0,
            });
          }
          // If the exchange returned fewer tokens than waiters (for example a single-token
          // fallback or legacy mock), excess waiters mint their own fresh token rather than
          // ever sharing a single-use jti.
          for (let i = assignedCount; i < waiters.length; i += 1) {
            waiters[i].resolve({ __fallbackDirectMint: true });
          }
          if (!flight.invalidated && usableTokens.length > assignedCount) {
            push(key, usableTokens.slice(assignedCount), now());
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
    tokenCount: (key) => (key ? (entries.get(key)?.length ?? 0) : [...entries.values()].reduce((sum, q) => sum + q.length, 0)),
    has: (key) => (entries.get(key)?.length ?? 0) > 0,
    pop,
    push,
    delete: invalidate,
    clear,
    acquire,
  };
}
