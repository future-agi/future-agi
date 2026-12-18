// Immediate API-key revocation tracking for omega-gateway's assertion pool and identity cache.
//
// Matches Future AGI Django's revocation contract (`futureagi/accounts/key_cache.py`,
// `futureagi/accounts/api_secrets.py`) and `fi-collector/pkg/auth/auth.go`:
// - Durable Redis markers: `fi:auth:revoked:apikey:<sha256(api_key)>` and
//   `fi:auth:revoked:<sha256(api_key:secret_key)>` (value = epoch ms, TTL 3600s).
// - Redis Pub/Sub channel: `fi:auth:revoke` (payload = `apikey:<sha256(api_key)>` or
//   `<sha256(api_key:secret_key)>`).
// - Authenticated internal HTTP endpoint: `POST /revocations` signed with
//   `X-Omega-Host-Signature: t=<unix seconds>,kid=<keyId>,v1=<hex>` using the shared
//   `OMEGA_HOST_EVENTS_SECRETS_FILE` key over `omega-gateway-revocation/v1\n<t>.<rawBody>`.
//
// Fail-closed invariant:
// - When a Redis client is active, every pool pop verifies the durable Redis revocation keys
//   (`MGET`) against the assertion's `mintedAt` timestamp. If Redis reports a revocation, all
//   pooled assertions across every scope for that key are evicted immediately and 0 pooled
//   assertions are forwarded to EE. If Redis is unreachable or errors, pooling fails closed
//   (`unavailable: true`) so the gateway falls through to a synchronous single-token exchange
//   against Django's primary DB (`key_is_current`).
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
export const API_KEY_REVOCATION_PREFIX = "apikey:";
export const REVOCATION_ENDPOINT = "/revocations";
export const REVOCATION_SIGNATURE_DOMAIN = "omega-gateway-revocation/v1\n";
export const REVOCATION_SIGNATURE_HEADER = SIGNATURE_HEADER;
export const REVOCATION_MAX_BODY_BYTES = 16 * 1024;
export const REVOCATION_MAX_TOKENS = 128;

const DEFAULT_MAX_WATERMARKS = 10_000;
const DEFAULT_WATERMARK_TTL_MS = 3_600_000;
const MAX_CLOCK_SKEW_SECONDS = 30;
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
 * Reconnects with bounded backoff; all timers are `.unref()`ed so clean shutdown is never blocked.
 */
function createRedisRevocationSubscriber(options, { onMessage, log }) {
  const connectTimeoutMs = options.connectTimeoutMs ?? 1_500;
  let socket = null;
  let closed = false;
  let reconnectTimer = null;
  let backoffMs = 250;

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
      scheduleReconnect();
    });
  };

  return {
    start() {
      if (!closed) connect();
    },
    close() {
      closed = true;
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
 * Revocation tracker combining:
 * 1. Bounded in-memory revocation watermarks populated by Redis Pub/Sub (`fi:auth:revoke`),
 *    authenticated `POST /revocations`, or local 401/invalidation signals.
 * 2. Live durable Redis marker check (`MGET fi:auth:revoked:apikey:<hash> fi:auth:revoked:<legacy>`)
 *    before popping from the assertion pool, failing closed (`unavailable: true`) on Redis error.
 */
export function createApiKeyRevocationTracker({
  redisOptions = null,
  redisClient = null,
  maxEntries = DEFAULT_MAX_WATERMARKS,
  ttlMs = DEFAULT_WATERMARK_TTL_MS,
  onRevoke = () => {},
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
        log,
      })
    : null;

  const stats = {
    marked: 0,
    localHits: 0,
    redisChecks: 0,
    redisHits: 0,
    redisErrors: 0,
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

    if (!client) {
      return { revoked: false, unavailable: false, source: "local" };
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
    if (keys.length === 0) {
      return { revoked: false, unavailable: false, source: "redis" };
    }

    stats.redisChecks += 1;
    let reply;
    try {
      reply = await client.command(["MGET", ...keys]);
    } catch {
      stats.redisErrors += 1;
      return { revoked: false, unavailable: true, source: "redis-error" };
    }
    if (!Array.isArray(reply)) {
      stats.redisErrors += 1;
      return { revoked: false, unavailable: true, source: "redis-error" };
    }

    let latestRedisMs = 0;
    let matchedToken = null;
    for (let i = 0; i < reply.length; i += 1) {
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
    return { revoked: false, unavailable: false, source: "redis" };
  };

  return {
    stats,
    hasRedis: Boolean(client),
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
