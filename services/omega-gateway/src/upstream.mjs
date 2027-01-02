// Request bodies and the call to EE, by the manifest's body and timeout classes.
//
// Bodies: `none` forwards nothing (a stray body up to 1 KiB is read and dropped), `json` is
// capped at OMEGA_MAX_BODY_BYTES, `bundle` (deployment bundles, sandbox file writes) at
// OMEGA_MAX_BUNDLE_BYTES; a declared length over the cap is refused before a byte is read.
//
// Responses are piped, never buffered (gateway RSS stays under 150 MB during
// a 200 MB download): EE's body streams to the browser with backpressure, and a browser that
// goes away cancels the EE stream. The timeout class bounds the wait for EE's response
// headers only, so streams and long downloads stay open once they start.
import { Readable } from "node:stream";
import {
  isDeviceAuthLogoutPath,
  isWorkspaceRoutePath,
} from "./manifest.mjs";
import { publicRedirect } from "./redirect.mjs";

// Request headers copied from the browser besides the assertion, trace context,
// and gateway-derived client IP (x-forwarded-for on /workspace/*). Host selection
// headers go to the issuer only; X-Omega-* authority headers, cookies and raw
// caller forwarding headers are dropped.
const FORWARDED_REQUEST_HEADERS = [
  "content-type",
  "idempotency-key",
  "if-match",
  "if-none-match",
  "last-event-id",
  "mcp-protocol-version",
  "mcp-session-id",
];
// Receipt and security headers forwarded from EE. Redirect Locations are
// validated and rewritten separately; EE's own request id is kept under another name.
const FORWARDED_RESPONSE_HEADERS = [
  "etag",
  "retry-after",
  "x-correlation-id",
  "x-omega-operation-id",
  "x-omega-receipt-id",
  "x-omega-idempotency-key",
  "content-disposition",
  "content-security-policy",
  "x-content-type-options",
  "mcp-protocol-version",
  "mcp-session-id",
];
const STRIPPED_UPSTREAM_QUERY_KEYS = new Set([
  "access_token",
  "api_key",
  "api-key",
  "apikey",
  "assertion",
  "authorization",
  "bearer",
  "credential",
  "credentials",
  "id_token",
  "jwt",
  "key",
  "secret",
  "secret_key",
  "secret-key",
  "secretkey",
  "session",
  "sessionid",
  "token",
  "x-api-key",
  "x-secret-key",
]);
const NONE_BODY_TOLERANCE = 1_024;
const DEFAULT_MAX_TRIGGER_BYTES = 65_536;
const DEFAULT_BODY_READ_TIMEOUT_MS = 30_000;
const DEFAULT_BUNDLE_MIN_BYTES_PER_SEC = 65_536;
const DEFAULT_BODY_RATE_WINDOW_MS = 10_000;

export class BodyRefused extends Error {}
export class BodyBudgetExceeded extends Error {}
export class BodyReadTimeout extends Error {}

/**
 * Process-wide and per-workspace byte budget for concurrently buffered request bodies.
 * When `maxPerKeyBytes` is configured, no single `${org_id}:${workspace_id}` key can
 * reserve more than its share of the shared pool.
 */
export function createBodyBufferBudget(maxBytes, options = {}) {
  const maxPerKeyBytes =
    Number.isFinite(options.maxPerKeyBytes) && options.maxPerKeyBytes > 0
      ? Math.min(maxBytes, options.maxPerKeyBytes)
      : maxBytes;
  let inFlight = 0;
  const byKey = new Map();
  return {
    get inFlight() {
      return inFlight;
    },
    get maxBytes() {
      return maxBytes;
    },
    get maxPerKeyBytes() {
      return maxPerKeyBytes;
    },
    inFlightFor(key) {
      return key ? (byKey.get(key) ?? 0) : 0;
    },
    canReserve(bytes, key = null) {
      if (bytes <= 0) return true;
      if (inFlight + bytes > maxBytes) return false;
      if (key) {
        const current = byKey.get(key) ?? 0;
        if (current + bytes > maxPerKeyBytes) return false;
      }
      return true;
    },
    tryReserve(bytes, key = null) {
      if (bytes <= 0) return true;
      if (inFlight + bytes > maxBytes) return false;
      if (key) {
        const current = byKey.get(key) ?? 0;
        if (current + bytes > maxPerKeyBytes) return false;
        byKey.set(key, current + bytes);
      }
      inFlight += bytes;
      return true;
    },
    release(bytes, key = null) {
      if (bytes <= 0) return;
      inFlight = Math.max(0, inFlight - bytes);
      if (key) {
        const next = (byKey.get(key) ?? 0) - bytes;
        if (next <= 0) byKey.delete(key);
        else byKey.set(key, next);
      }
    },
  };
}

function capFor(bodyClass, config) {
  if (bodyClass === "bundle") return config.maxBundleBytes;
  if (bodyClass === "trigger")
    return config.maxTriggerBytes ?? DEFAULT_MAX_TRIGGER_BYTES;
  if (bodyClass === "json") return config.maxBodyBytes;
  return NONE_BODY_TOLERANCE;
}

/** Read the request body by its class; `undefined` when nothing is forwarded. */
export async function readBody(request, bodyClass, config, options = {}) {
  if (request.method === "GET" || request.method === "HEAD") return undefined;
  const limit = capFor(bodyClass, config);
  const declared = Number(request.headers["content-length"]);
  if (Number.isFinite(declared) && declared > limit)
    throw new BodyRefused("request body too large");
  const budget = options.budget ?? null;
  const budgetKey =
    typeof options.budgetKey === "string" && options.budgetKey.length > 0
      ? options.budgetKey
      : null;
  if (
    budget &&
    bodyClass !== "none" &&
    Number.isFinite(declared) &&
    declared > 0
  ) {
    const allowed =
      typeof budget.canReserve === "function"
        ? budget.canReserve(declared, budgetKey)
        : budget.inFlight + declared <= budget.maxBytes;
    if (!allowed)
      throw new BodyBudgetExceeded("in-flight body buffer budget exceeded");
  }
  const defaultTimeout =
    bodyClass === "bundle"
      ? Math.max(config.bodyReadTimeoutMs ?? DEFAULT_BODY_READ_TIMEOUT_MS, 120_000)
      : (config.bodyReadTimeoutMs ?? DEFAULT_BODY_READ_TIMEOUT_MS);
  const timeoutMs = options.timeoutMs ?? defaultTimeout;
  const minBytesPerSec =
    options.minBytesPerSec ??
    (bodyClass === "bundle"
      ? (config.bodyMinBytesPerSec ?? DEFAULT_BUNDLE_MIN_BYTES_PER_SEC)
      : 0);
  const rateWindowMs =
    options.rateWindowMs ??
    config.bodyRateWindowMs ??
    DEFAULT_BODY_RATE_WINDOW_MS;
  const chunks = [];
  let size = 0;
  let reserved = 0;
  let bytesInWindow = 0;
  let timedOut = false;
  const releaseNow = () => {
    if (budget && reserved > 0) {
      budget.release(reserved, budgetKey);
      reserved = 0;
    }
  };
  let timer = null;
  if (Number.isFinite(timeoutMs) && timeoutMs > 0) {
    timer = setTimeout(() => {
      timedOut = true;
      request.destroy(new BodyReadTimeout("request body read timed out"));
    }, timeoutMs);
    timer.unref?.();
  }
  let rateTimer = null;
  if (
    Number.isFinite(minBytesPerSec) &&
    minBytesPerSec > 0 &&
    Number.isFinite(rateWindowMs) &&
    rateWindowMs > 0
  ) {
    const minBytesForWindow = Math.max(
      1,
      Math.floor((minBytesPerSec * rateWindowMs) / 1_000),
    );
    rateTimer = setInterval(() => {
      if (bytesInWindow < minBytesForWindow) {
        timedOut = true;
        request.destroy(
          new BodyReadTimeout("request body upload rate below minimum"),
        );
      } else {
        bytesInWindow = 0;
      }
    }, rateWindowMs);
    rateTimer.unref?.();
  }
  try {
    for await (const chunk of request) {
      size += chunk.length;
      bytesInWindow += chunk.length;
      if (size > limit) throw new BodyRefused("request body too large");
      if (budget && bodyClass !== "none") {
        if (!budget.tryReserve(chunk.length, budgetKey))
          throw new BodyBudgetExceeded("in-flight body buffer budget exceeded");
        reserved += chunk.length;
      }
      chunks.push(chunk);
    }
  } catch (error) {
    releaseNow();
    if (timedOut) throw new BodyReadTimeout("request body read timed out");
    throw error;
  } finally {
    if (timer) clearTimeout(timer);
    if (rateTimer) clearInterval(rateTimer);
  }
  if (bodyClass === "none" || size === 0) {
    releaseNow();
    return undefined;
  }
  if (options.releaseRef) {
    options.releaseRef.release = releaseNow;
  } else {
    releaseNow();
  }
  return Buffer.concat(chunks);
}

function sanitizeUpstreamSearch(search, { allowChannelToken = false } = {}) {
  if (!search || search === "?") return search;
  const params = new URLSearchParams(search);
  let dirty = false;
  for (const key of params.keys()) {
    const lower = key.toLowerCase();
    if (
      STRIPPED_UPSTREAM_QUERY_KEYS.has(lower) &&
      !(allowChannelToken && lower === "token")
    ) {
      dirty = true;
      break;
    }
  }
  if (!dirty) return search;
  const kept = new URLSearchParams();
  for (const [key, value] of params.entries()) {
    const lower = key.toLowerCase();
    if (
      STRIPPED_UPSTREAM_QUERY_KEYS.has(lower) &&
      !(allowChannelToken && lower === "token")
    ) {
      continue;
    }
    kept.append(key, value);
  }
  const serialized = kept.toString();
  return serialized ? `?${serialized}` : "";
}

/**
 * The URL EE will be sent, or `null` when a URL parser would turn the matched path into a
 * different one (a `#`, a character fetch re-encodes, a dot segment): what the route wall matched
 * must be byte for byte what EE receives, or nothing is sent.
 */
export function upstreamUrl(
  remoteBaseUrl,
  path,
  search,
  { allowChannelToken = false } = {},
) {
  const cleanSearch = sanitizeUpstreamSearch(search, { allowChannelToken });
  let url;
  try {
    url = new URL(`${remoteBaseUrl}${path}${cleanSearch}`);
  } catch {
    return null;
  }
  const basePath = new URL(remoteBaseUrl).pathname.replace(/\/+$/, "");
  return url.pathname === `${basePath}${path}` && url.hash === ""
    ? url.href
    : null;
}

/**
 * Call EE and pipe its answer to the browser.
 *
 * @returns {Promise<{ status: number, error?: string, stream?: boolean }>}
 */
export async function forwardToEe({
  request,
  response,
  config,
  fetchImpl,
  context,
  route,
  path,
  search,
  token,
  body,
  headers,
  clientIp,
  trackStream,
  shouldRetry,
}) {
  const target = upstreamUrl(config.remoteBaseUrl, path, search, {
    allowChannelToken: route?.credential === "channel",
  });
  if (target === null) return { status: 400, error: "bad_request_target" };
  // A channel route sends EE no assertion: its token travels in the query, alone.
  // Forward the single gateway-derived browser client IP on /workspace/* routes
  // (never the caller's raw X-Forwarded-For chain) so EE can enforce per-client
  // IP anti-abuse limits (e.g. /workspace/billing/bundle/promo/claim).
  const upstreamHeaders = {
    accept: request.headers.accept || "application/json",
    ...(token ? { authorization: `Bearer ${token}` } : {}),
    ...(clientIp && isWorkspaceRoutePath(path)
      ? { "x-forwarded-for": clientIp }
      : {}),
    ...context.outboundHeaders(),
  };
  for (const name of FORWARDED_REQUEST_HEADERS) {
    if (typeof request.headers[name] === "string")
      upstreamHeaders[name] = request.headers[name];
  }
  // Signed event metadata is data, never authority. Forward it only on a route admitted with the
  // trigger-signature credential (the route policy names which).
  if (request.method === "POST" && route.credential === "trigger-signature") {
    for (const name of [
      "x-omega-event-id",
      "x-omega-timestamp",
      "x-omega-trigger-signature",
    ]) {
      if (typeof request.headers[name] === "string")
        upstreamHeaders[name] = request.headers[name];
    }
  }
  // Device-auth logout may present the CLI session bearer token to revoke its own family;
  // never forward Authorization on start/poll/refresh.
  if (
    request.method === "POST" &&
    route.credential === "device-auth" &&
    isDeviceAuthLogoutPath(path) &&
    typeof request.headers.authorization === "string" &&
    request.headers.authorization.trim() !== ""
  ) {
    upstreamHeaders.authorization = request.headers.authorization;
  }
  const controller = new AbortController();
  let timedOut = false;
  const timer = setTimeout(() => {
    timedOut = true;
    controller.abort();
  }, config.timeouts[route.timeout] ?? config.requestTimeoutMs);
  // A browser that leaves before EE answers cancels reads, streams and model calls. A write
  // carries on in EE, so its receipt is there for the retry with the same Idempotency-Key.
  const onEarlyClose = () => {
    if (!response.writableFinished) controller.abort();
  };
  if (route.timeout !== "write") response.once("close", onEarlyClose);
  let upstream;
  try {
    upstream = await context.time("ee", () =>
      fetchImpl(target, {
        method: request.method,
        redirect: "manual",
        headers: upstreamHeaders,
        body,
        signal: controller.signal,
      }),
    );
  } catch {
    const status = timedOut ? 504 : 502;
    return {
      status,
      error: timedOut ? "omega_remote_timeout" : "omega_remote_unreachable",
    };
  } finally {
    clearTimeout(timer);
    response.off("close", onEarlyClose);
  }
  if (typeof shouldRetry === "function" && shouldRetry(upstream.status)) {
    await upstream.body?.cancel?.().catch(() => {});
    return { status: upstream.status, retry: true };
  }
  const contentType =
    upstream.headers.get("content-type") || "application/json";
  const out = {};
  // Manual fetch exposes the real 3xx and all its headers. Only Location gets
  // special handling; the same response-header allowlist below applies to every status.
  // 304 without Location is a conditional response, not a redirect to follow.
  if (
    upstream.status >= 300 &&
    upstream.status < 400 &&
    (upstream.status !== 304 || upstream.headers.has("location"))
  ) {
    const location = publicRedirect(
      upstream.headers.get("location"),
      target,
      config,
    );
    if (location === null) {
      await upstream.body?.cancel().catch(() => {});
      return { status: 502, error: "omega_remote_bad_redirect" };
    }
    out.location = location;
  }
  for (const name of FORWARDED_RESPONSE_HEADERS) {
    const value = upstream.headers.get(name);
    if (value) out[name] = value;
  }
  const eeRequestId = upstream.headers.get("x-request-id");
  if (eeRequestId && /^[\x21-\x7e]{1,128}$/.test(eeRequestId))
    out["x-upstream-request-id"] = eeRequestId;
  // fetch decodes compressed bodies, so a length is only true when nothing was encoded.
  const length = upstream.headers.get("content-length");
  if (length && !upstream.headers.get("content-encoding"))
    out["content-length"] = length;
  const isStream = contentType.includes("text/event-stream");
  context.status = upstream.status;
  // Tenant-scoped responses must not be retained by a browser, CDN or mesh cache,
  // and always enforce nosniff while preserving EE's Content-Security-Policy header.
  response.writeHead(upstream.status, {
    ...out,
    "content-type": contentType,
    "cache-control": "no-store",
    "x-content-type-options": "nosniff",
    ...headers(),
  });
  if (!upstream.body || request.method === "HEAD") {
    response.end();
    return { status: upstream.status };
  }
  const stream = Readable.fromWeb(upstream.body);
  const onClose = () => stream.destroy();
  response.once("close", onClose);
  stream.once("close", () => response.off("close", onClose));
  if (isStream) trackStream?.(response, stream);
  await new Promise((resolve) => {
    stream.once("error", () => {
      response.destroy();
      resolve();
    });
    response.once("close", resolve);
    stream.pipe(response);
  });
  return { status: upstream.status, stream: isStream };
}
