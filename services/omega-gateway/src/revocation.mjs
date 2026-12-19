// Immediate API-key revocation tracking for omega-gateway's assertion pool and identity cache.
//
// Matches Future AGI Django's revocation contract (`futureagi/accounts/key_cache.py`,
// `futureagi/accounts/api_secrets.py`) and `fi-collector/pkg/auth/auth.go`:
// - Durable Redis markers: `fi:auth:revoked:apikey:<sha256(api_key)>` and
//   `fi:auth:revoked:<sha256(api_key:secret_key)>` (value = epoch ms, TTL 3600s).
// - Redis Pub/Sub channel: `fi:auth:revoke` (payload = `apikey:<sha256(api_key)>` or
//   `<sha256(api_key:secret_key)>`).
// - Signed Django feed heartbeat: `fi:auth:revocation_feed:heartbeat`
//   (`t=<epoch_ms>,kid=<keyId>,v1=<hmac_sha256(secret, "fi-auth-revocation-heartbeat/v1\n<epoch_ms>")>`,
//   TTL 60s), proving that the gateway's dedicated `OMEGA_GATEWAY_AUTH_REVOCATION_REDIS_URL`
//   points to the exact Redis instance Django writes revocations to.
// - Authenticated internal HTTP endpoint: `POST /revocations` signed with
//   `X-Omega-Host-Signature: t=<unix seconds>,kid=<keyId>,v1=<hex>` using the shared
//   `OMEGA_HOST_EVENTS_SECRETS_FILE` key over `omega-gateway-revocation/v1\n<t>.<rawBody>`.
//
// Strict fail-closed invariants:
// - API-key assertion pooling ONLY activates when ALL of these hold:
//   1. A dedicated revocation Redis client is configured (`OMEGA_GATEWAY_AUTH_REVOCATION_REDIS_URL`,
//      never falling back to `OMEGA_GATEWAY_RATE_LIMIT_REDIS_URL`).
//   2. `OMEGA_HOST_EVENTS_SECRETS_FILE` is configured so Django's heartbeat HMAC can be verified.
//   3. The `fi:auth:revoke` Pub/Sub subscriber is actively subscribed (for Redis URL connections).
//   4. `fi:auth:revocation_feed:heartbeat` is present, fresh (`<= 60s`), and carries a valid HMAC.
// - Whenever any condition fails (memory-store mode, missing dedicated URL, wrong Redis instance
//   without Django heartbeat, stale/invalid heartbeat, subscriber disconnected, or Redis error),
//   both `verifyFeed()` and `checkRevoked()` fail closed so the gateway bypasses pooling and
//   executes synchronous `count=1` exchanges against Django's primary DB (`key_is_current`).
import crypto from "node:crypto";
import net from "node:net";
import tls from "node:tls";
import { readSigningKey, SIGNATURE_HEADER } from "./manifest-source.mjs";
import {
  createRedisClient,
  encodeCommand,
  parseReply,
} from "./ratelimit-redis.mjs";
import { hashApiKeyCredential } from "./ratelimit.mjs";

export const FI_AUTH_REVOKE_CHANNEL = "fi:auth:revoke";
export const FI_AUTH_REVOKE_KEY_PREFIX = "fi:auth:revoked:";
export const FI_AUTH_REVOKE_HEARTBEAT_KEY = "fi:auth:revocation_feed:heartbeat";
export const FI_AUTH_REVOKE_HEARTBEAT_DOMAIN =
  "fi-auth-revocation-heartbeat/v1\n";
export const DEFAULT_HEARTBEAT_MAX_AGE_MS = 60_000;
export const API_KEY_REVOCATION_PREFIX = "apikey:";
export const REVOCATION_ENDPOINT = "/revocations";
export const REVOCATION_SIGNATURE_DOMAIN = "omega-gateway-revocation/v1\n";
export const REVOCATION_SIGNATURE_HEADER = SIGNATURE_HEADER;
export const REVOCATION_MAX_BODY_BYTES = 16 * 1024;
export const REVOCATION_MAX_TOKENS = 128;

const DEFAULT_MAX_WATERMARKS = 10_000;
const DEFAULT_WATERMARK_TTL_MS = 3_600_000;
const MAX_CLOCK_SKEW_SECONDS = 30;
const HEARTBEAT_MAX_FUTURE_SKEW_MS = 30_000;
const SIGNATURE_RE =
  /^t=(\d+),kid=([A-Za-z0-9][A-Za-z0-9_.-]{0,63}),v1=([0-9a-f]{64})$/;
const TOKEN_RE = /^(?:apikey:)?[0-9a-f]{64}$/;

/** SHA-256 hex digest of the public API key (matches `accounts.api_secrets.revocation_payloads`). */
export function hashApiKeyPublic(apiKey) {
  return crypto.createHash("sha256").update(String(apiKey), "utf8").digest("hex");
}

/** Legacy `sha256(api_key:secret_key)` digest published by `accounts.api_secrets.revocation_payloads`. */
export function hashApiKeyLegacyRevocation(apiKey, secretKey) {
  return crypto
    .createHash("sha256")
    .update(`${apiKey}:${secretKey}`, "utf8")
    .digest("hex");
}

/** All hashed revocation identifiers for a presented API-key credential (never stores raw keys). */
export function revocationTokensForApiKey(apiKey, secretKey, apiKeyDigest) {
  const apiKeyHash = hashApiKeyPublic(apiKey);
  const legacyDigest = hashApiKeyLegacyRevocation(apiKey, secretKey);
  const digest = apiKeyDigest || hashApiKeyCredential(apiKey, secretKey);
  return {
    apiKeyHash,
    legacyDigest,
    apiKeyDigest: digest,
    tokens: [`${API_KEY_REVOCATION_PREFIX}${apiKeyHash}`, legacyDigest, digest],
  };
}

/** Validate a revocation token string (`apikey:<64-hex>` or `<64-hex>`). */
export function isValidRevocationToken(token) {
  return typeof token === "string" && TOKEN_RE.test(token);
}

/** Sign a `fi:auth:revocation_feed:heartbeat` value (matches `accounts.key_cache._signed_revocation_heartbeat`). */
export function signRevocationFeedHeartbeat(
  { keyId, key },
  nowMs = Date.now(),
) {
  const tsMs = Math.floor(nowMs);
  const v1 = crypto
    .createHmac("sha256", key)
    .update(`${FI_AUTH_REVOKE_HEARTBEAT_DOMAIN}${tsMs}`, "ascii")
    .digest("hex");
  return `t=${tsMs},kid=${keyId},v1=${v1}`;
}

/** Verify a Django-authored `fi:auth:revocation_feed:heartbeat` value against `OMEGA_HOST_EVENTS_SECRETS_FILE`. */
export function verifyRevocationFeedHeartbeat({
  secretsFile,
  value,
  now = Date.now(),
  maxAgeMs = DEFAULT_HEARTBEAT_MAX_AGE_MS,
  maxFutureSkewMs = HEARTBEAT_MAX_FUTURE_SKEW_MS,
}) {
  if (!secretsFile) return { ok: false, reason: "heartbeat_unconfigured" };
  if (typeof value !== "string" || !value) {
    return { ok: false, reason: "heartbeat_missing" };
  }
  const match = SIGNATURE_RE.exec(value.trim());
  if (!match) return { ok: false, reason: "heartbeat_invalid" };
  const timestampMs = Number(match[1]);
  const keyId = match[2];
  const providedHex = match[3];
  if (!Number.isSafeInteger(timestampMs) || timestampMs <= 0) {
    return { ok: false, reason: "heartbeat_invalid" };
  }
  if (now - timestampMs > maxAgeMs) {
    return { ok: false, reason: "heartbeat_stale" };
  }
  if (timestampMs - now > maxFutureSkewMs) {
    return { ok: false, reason: "heartbeat_future" };
  }
  let signer;
  try {
    signer = readSigningKey(secretsFile, keyId);
  } catch {
    return { ok: false, reason: "heartbeat_invalid" };
  }
  const expectedHex = crypto
    .createHmac("sha256", signer.key)
    .update(`${FI_AUTH_REVOKE_HEARTBEAT_DOMAIN}${timestampMs}`, "ascii")
    .digest("hex");
  const expectedBuf = Buffer.from(expectedHex, "hex");
  const providedBuf = Buffer.from(providedHex, "hex");
  if (
    expectedBuf.length !== providedBuf.length ||
    !crypto.timingSafeEqual(expectedBuf, providedBuf)
  ) {
    return { ok: false, reason: "heartbeat_invalid" };
  }
  return { ok: true, keyId, timestampMs };
}

/** Sign an internal `POST /revocations` request body with a host-events key. */
export function signRevocationRequest({ keyId, key }, rawBody, now = Date.now()) {
  const t = Math.floor(now / 1000);
  const bodyBuf = Buffer.isBuffer(rawBody)
    ? rawBody
    : Buffer.from(String(rawBody), "utf8");
  const prefix = Buffer.from(`${REVOCATION_SIGNATURE_DOMAIN}${t}.`, "ascii");
  const v1 = crypto
    .createHmac("sha256", key)
    .update(Buffer.concat([prefix, bodyBuf]))
    .digest("hex");
  return `t=${t},kid=${keyId},v1=${v1}`;
}

/** Verify an incoming `POST /revocations` HMAC signature against `OMEGA_HOST_EVENTS_SECRETS_FILE`. */
export function verifyRevocationRequest({
  secretsFile,
  header,
  rawBody,
  now = Date.now(),
  maxSkewSeconds = MAX_CLOCK_SKEW_SECONDS,
}) {
  if (!secretsFile) return { ok: false, reason: "revocation_unconfigured" };
  if (typeof header !== "string" || !header) {
    return { ok: false, reason: "signature_missing" };
  }
  const match = SIGNATURE_RE.exec(header.trim());
  if (!match) return { ok: false, reason: "signature_invalid" };
  const timestamp = Number(match[1]);
  const keyId = match[2];
  const providedHex = match[3];
  if (!Number.isSafeInteger(timestamp)) {
    return { ok: false, reason: "signature_invalid" };
  }
  const nowSec = Math.floor(now / 1000);
  if (Math.abs(nowSec - timestamp) > maxSkewSeconds) {
    return { ok: false, reason: "signature_expired" };
  }
  let signer;
  try {
    signer = readSigningKey(secretsFile, keyId);
  } catch {
    return { ok: false, reason: "signature_invalid" };
  }
  const bodyBuf = Buffer.isBuffer(rawBody)
    ? rawBody
    : Buffer.from(String(rawBody), "utf8");
  const prefix = Buffer.from(
    `${REVOCATION_SIGNATURE_DOMAIN}${timestamp}.`,
    "ascii",
  );
  const expectedHex = crypto
    .createHmac("sha256", signer.key)
    .update(Buffer.concat([prefix, bodyBuf]))
    .digest("hex");
  const expectedBuf = Buffer.from(expectedHex, "hex");
  const providedBuf = Buffer.from(providedHex, "hex");
  if (
    expectedBuf.length !== providedBuf.length ||
    !crypto.timingSafeEqual(expectedBuf, providedBuf)
  ) {
    return { ok: false, reason: "signature_invalid" };
  }
  return { ok: true, keyId };
}

/**
 * Minimal RESP2 Redis Pub/Sub subscriber for `fi:auth:revoke` (zero external dependencies).
 * Tracks live subscription confirmation so callers can fail closed whenever Pub/Sub is
 * disconnected; reconnects with bounded backoff and `.unref()`ed timers.
 */
function createRedisRevocationSubscriber(
  options,
  { onMessage, onStateChange, log },
) {
  const connectTimeoutMs = options.connectTimeoutMs ?? 1_500;
  let socket = null;
  let closed = false;
  let subscribed = false;
  let reconnectTimer = null;
  let backoffMs = 250;
  const readyWaiters = new Set();

  const setSubscribed = (next) => {
    if (subscribed === next) return;
    subscribed = next;
    try {
      onStateChange?.(next);
    } catch {}
    if (next) {
      for (const resolve of readyWaiters) {
        try {
          resolve(true);
        } catch {}
      }
      readyWaiters.clear();
    }
  };

  const scheduleReconnect = () => {
    if (closed || reconnectTimer !== null) return;
    const delay = backoffMs;
    backoffMs = Math.min(backoffMs * 2, 10_000);
    reconnectTimer = setTimeout(() => {
      reconnectTimer = null;
      connect();
    }, delay);
    reconnectTimer.unref?.();
  };

  const connect = () => {
    if (closed || socket) return;
    let buffer = Buffer.alloc(0);
    const connectOptions = { host: options.host, port: options.port };
    const raw = options.tls
      ? tls.connect({ ...connectOptions, servername: options.host })
      : net.connect(connectOptions);
    socket = raw;
    raw.setNoDelay(true);
    raw.setTimeout(connectTimeoutMs, () => {
      raw.destroy(new Error("redis pubsub connect timed out"));
    });

    raw.on("data", (chunk) => {
      buffer = buffer.length ? Buffer.concat([buffer, chunk]) : chunk;
      let offset = 0;
      for (;;) {
        let parsed;
        try {
          parsed = parseReply(buffer, offset);
        } catch {
          raw.destroy(new Error("redis pubsub protocol error"));
          return;
        }
        if (parsed === undefined) break;
        offset = parsed.offset;
        const value = parsed.value;
        if (
          Array.isArray(value) &&
          value.length >= 3 &&
          value[0] === "subscribe" &&
          value[1] === FI_AUTH_REVOKE_CHANNEL
        ) {
          setSubscribed(true);
        } else if (
          Array.isArray(value) &&
          value.length >= 3 &&
          value[0] === "message" &&
          value[1] === FI_AUTH_REVOKE_CHANNEL &&
          typeof value[2] === "string"
        ) {
          onMessage(value[2]);
        }
      }
      if (offset > 0) buffer = buffer.subarray(offset);
    });

    raw.once(options.tls ? "secureConnect" : "connect", () => {
      raw.setTimeout(0);
      backoffMs = 250;
      const writes = [];
      if (options.password) {
        writes.push(
          encodeCommand(
            options.username
              ? ["AUTH", options.username, options.password]
              : ["AUTH", options.password],
          ),
        );
      }
      if (options.db) {
        writes.push(encodeCommand(["SELECT", options.db]));
      }
      writes.push(encodeCommand(["SUBSCRIBE", FI_AUTH_REVOKE_CHANNEL]));
      raw.write(Buffer.concat(writes));
    });

    raw.on("error", (error) => {
      setSubscribed(false);
      try {
        log?.({
          event: "omega-gateway.revocation-pubsub",
          status: "error",
          reason: error?.code || error?.message || "socket_error",
        });
      } catch {}
    });

    raw.once("close", () => {
      if (socket === raw) socket = null;
      setSubscribed(false);
      scheduleReconnect();
    });
  };

  return {
    isSubscribed: () => subscribed,
    waitUntilSubscribed(timeoutMs = 2_000) {
      if (subscribed) return Promise.resolve(true);
      if (closed) return Promise.resolve(false);
      return new Promise((resolve) => {
        const onReady = (ok) => {
          clearTimeout(timer);
          readyWaiters.delete(onReady);
          resolve(ok);
        };
        const timer = setTimeout(() => {
          readyWaiters.delete(onReady);
          resolve(subscribed);
        }, timeoutMs);
        timer.unref?.();
        readyWaiters.add(onReady);
      });
    },
    start() {
      if (!closed) connect();
    },
    close() {
      closed = true;
      setSubscribed(false);
      for (const resolve of readyWaiters) {
        try {
          resolve(false);
        } catch {}
      }
      readyWaiters.clear();
      if (reconnectTimer !== null) {
        clearTimeout(reconnectTimer);
        reconnectTimer = null;
      }
      socket?.destroy();
      socket = null;
    },
  };
}

/**
 * Fail-closed revocation tracker combining:
 * 1. Dedicated Django revocation Redis feed (`OMEGA_GATEWAY_AUTH_REVOCATION_REDIS_URL`) verified
 *    by a live `fi:auth:revoke` Pub/Sub subscription AND a fresh HMAC-signed Django heartbeat
 *    (`fi:auth:revocation_feed:heartbeat`).
 * 2. Bounded in-memory revocation watermarks populated by Redis Pub/Sub (`fi:auth:revoke`),
 *    authenticated `POST /revocations`, or local 401/invalidation signals.
 * 3. Live single-RTT `MGET` verifying BOTH durable Redis markers (`fi:auth:revoked:*`) AND the
 *    Django heartbeat before every pool pop, failing closed (`unavailable: true`) whenever Redis
 *    is unconfigured, disconnected, missing a valid Django heartbeat, or returns an error.
 */
export function createApiKeyRevocationTracker({
  redisOptions = null,
  redisClient = null,
  secretsFile = "",
  heartbeatMaxAgeMs = DEFAULT_HEARTBEAT_MAX_AGE_MS,
  maxEntries = DEFAULT_MAX_WATERMARKS,
  ttlMs = DEFAULT_WATERMARK_TTL_MS,
  onRevoke = () => {},
  onFeedDegraded = () => {},
  log = () => {},
  now = () => Date.now(),
} = {}) {
  const watermarks = new Map();
  const listeners = new Set();
  if (typeof onRevoke === "function") listeners.add(onRevoke);

  const ownsClient = Boolean(!redisClient && redisOptions);
  const client =
    redisClient || (redisOptions ? createRedisClient(redisOptions) : null);
  const subscriber = redisOptions
    ? createRedisRevocationSubscriber(redisOptions, {
        onMessage: (token) => markRevoked(token, now()),
        onStateChange: (isUp) => {
          if (!isUp) {
            try {
              onFeedDegraded?.("subscriber_disconnected");
            } catch {}
          }
        },
        log,
      })
    : null;

  let inflightFeedCheck = null;

  const stats = {
    marked: 0,
    localHits: 0,
    redisChecks: 0,
    redisHits: 0,
    redisErrors: 0,
    feedChecks: 0,
    feedUnavailable: 0,
  };

  const isSubscriberReady = () => {
    if (!client) return false;
    if (subscriber) return subscriber.isSubscribed();
    return true;
  };

  const getWatermark = (token, ts) => {
    if (!token) return 0;
    const entry = watermarks.get(token);
    if (!entry) return 0;
    if (entry.expiresAt <= ts) {
      watermarks.delete(token);
      return 0;
    }
    watermarks.delete(token);
    watermarks.set(token, entry);
    return entry.revokedAtMs;
  };

  const markRevoked = (token, revokedAtMs = now()) => {
    if (typeof token !== "string" || token.length === 0) return false;
    const ts = now();
    const effectiveMs =
      Number.isFinite(revokedAtMs) && revokedAtMs > 0 ? revokedAtMs : ts;
    const existing = watermarks.get(token);
    const nextMs = existing
      ? Math.max(existing.revokedAtMs, effectiveMs)
      : effectiveMs;
    if (watermarks.has(token)) {
      watermarks.delete(token);
    } else if (watermarks.size >= maxEntries) {
      const oldest = watermarks.keys().next().value;
      if (oldest !== undefined) watermarks.delete(oldest);
    }
    watermarks.set(token, { revokedAtMs: nextMs, expiresAt: ts + ttlMs });
    stats.marked += 1;
    for (const listener of listeners) {
      try {
        listener(token, nextMs);
      } catch {}
    }
    return true;
  };

  const localRevokedAtMs = ({
    apiKeyHash = "",
    legacyDigest = "",
    apiKeyDigest = "",
  } = {}) => {
    const ts = now();
    const candidates = [
      apiKeyHash ? `${API_KEY_REVOCATION_PREFIX}${apiKeyHash}` : "",
      legacyDigest,
      apiKeyDigest,
    ];
    let latest = 0;
    for (const token of candidates) {
      if (!token) continue;
      const marked = getWatermark(token, ts);
      if (marked > latest) latest = marked;
    }
    return latest;
  };

  const verifyFeed = async () => {
    stats.feedChecks += 1;
    if (!client) {
      stats.feedUnavailable += 1;
      return { ok: false, reason: "no_redis" };
    }
    if (!secretsFile) {
      stats.feedUnavailable += 1;
      return { ok: false, reason: "no_secrets_file" };
    }
    if (!isSubscriberReady()) {
      stats.feedUnavailable += 1;
      return { ok: false, reason: "subscriber_not_ready" };
    }
    if (inflightFeedCheck) {
      return inflightFeedCheck;
    }
    const checkPromise = (async () => {
      let rawHeartbeat;
      try {
        rawHeartbeat = await client.command([
          "GET",
          FI_AUTH_REVOKE_HEARTBEAT_KEY,
        ]);
      } catch {
        stats.redisErrors += 1;
        stats.feedUnavailable += 1;
        return { ok: false, reason: "redis_error" };
      }
      const verified = verifyRevocationFeedHeartbeat({
        secretsFile,
        value: rawHeartbeat,
        now: now(),
        maxAgeMs: heartbeatMaxAgeMs,
      });
      if (!verified.ok) {
        stats.feedUnavailable += 1;
        return { ok: false, reason: verified.reason };
      }
      return {
        ok: true,
        keyId: verified.keyId,
        timestampMs: verified.timestampMs,
      };
    })();
    inflightFeedCheck = checkPromise;
    try {
      return await checkPromise;
    } finally {
      if (inflightFeedCheck === checkPromise) {
        inflightFeedCheck = null;
      }
    }
  };

  const checkRevoked = async ({
    apiKeyHash = "",
    legacyDigest = "",
    apiKeyDigest = "",
    mintedAt = 0,
  } = {}) => {
    const localMs = localRevokedAtMs({
      apiKeyHash,
      legacyDigest,
      apiKeyDigest,
    });
    if (localMs > 0 && localMs >= mintedAt) {
      stats.localHits += 1;
      return {
        revoked: true,
        unavailable: false,
        source: "local",
        revokedAtMs: localMs,
      };
    }

    // Strictly fail closed whenever the dedicated verified Django revocation feed is not active.
    if (!client) {
      stats.feedUnavailable += 1;
      return { revoked: false, unavailable: true, source: "no-redis" };
    }
    if (!secretsFile) {
      stats.feedUnavailable += 1;
      return { revoked: false, unavailable: true, source: "no-secrets" };
    }
    if (!isSubscriberReady()) {
      stats.feedUnavailable += 1;
      return {
        revoked: false,
        unavailable: true,
        source: "subscriber-disconnected",
      };
    }

    const keys = [];
    const tokens = [];
    if (apiKeyHash) {
      const tok = `${API_KEY_REVOCATION_PREFIX}${apiKeyHash}`;
      keys.push(`${FI_AUTH_REVOKE_KEY_PREFIX}${tok}`);
      tokens.push(tok);
    }
    if (legacyDigest) {
      keys.push(`${FI_AUTH_REVOKE_KEY_PREFIX}${legacyDigest}`);
      tokens.push(legacyDigest);
    }
    const mgetKeys = [...keys, FI_AUTH_REVOKE_HEARTBEAT_KEY];

    stats.redisChecks += 1;
    let reply;
    try {
      reply = await client.command(["MGET", ...mgetKeys]);
    } catch {
      stats.redisErrors += 1;
      return { revoked: false, unavailable: true, source: "redis-error" };
    }
    if (!Array.isArray(reply) || reply.length !== mgetKeys.length) {
      stats.redisErrors += 1;
      return { revoked: false, unavailable: true, source: "redis-error" };
    }

    let latestRedisMs = 0;
    let matchedToken = null;
    for (let i = 0; i < keys.length; i += 1) {
      const rawVal = reply[i];
      if (rawVal === null || rawVal === undefined) continue;
      const parsedMs = Number(rawVal);
      const effectiveMs =
        Number.isFinite(parsedMs) && parsedMs > 0 ? parsedMs : now();
      if (effectiveMs >= latestRedisMs) {
        latestRedisMs = effectiveMs;
        matchedToken = tokens[i];
      }
    }
    if (matchedToken && latestRedisMs >= mintedAt) {
      stats.redisHits += 1;
      markRevoked(matchedToken, latestRedisMs);
      return {
        revoked: true,
        unavailable: false,
        source: "redis",
        revokedAtMs: latestRedisMs,
      };
    }

    const heartbeatCheck = verifyRevocationFeedHeartbeat({
      secretsFile,
      value: reply[keys.length],
      now: now(),
      maxAgeMs: heartbeatMaxAgeMs,
    });
    if (!heartbeatCheck.ok) {
      stats.feedUnavailable += 1;
      return {
        revoked: false,
        unavailable: true,
        source: heartbeatCheck.reason,
      };
    }

    return { revoked: false, unavailable: false, source: "redis" };
  };

  return {
    stats,
    hasRedis: Boolean(client),
    hasSubscriber: Boolean(subscriber),
    isSubscriberReady,
    waitUntilSubscribed(timeoutMs = 2_000) {
      if (subscriber) return subscriber.waitUntilSubscribed(timeoutMs);
      return Promise.resolve(Boolean(client));
    },
    verifyFeed,
    addListener(fn) {
      if (typeof fn === "function") listeners.add(fn);
    },
    markRevoked,
    localRevokedAtMs,
    checkRevoked,
    start() {
      client?.warm?.();
      subscriber?.start();
    },
    close() {
      subscriber?.close();
      if (ownsClient) client?.close?.();
    },
  };
}
