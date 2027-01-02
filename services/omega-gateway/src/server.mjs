// Omega customer gateway: Future AGI browser session -> customer assertion -> Omega EE.
//
// Adapted from Squad's services/omega-squad-gateway/src/server.mjs. The request
// path, in order (each step is its own module):
//   1. trace context and request id (trace.mjs), probes, drain refusal (lifecycle.mjs);
//   2. the route decision, generated from the route manifest, default deny (routes.mjs);
//   3. the credential: a presented assertion is checked, a browser token or a personal API
//      key exchanged (credential.mjs); then the product wall: the verified key
//      must name the route's product in its `products` claim
//      (product-wall.mjs); the human-session-only verbs refuse every method but a browser
//      session (session-only.mjs);
//   4. the role floor and scope parameters, then the rate limit for the route's class
//      (routes.mjs, rate-class.mjs, ratelimit.mjs), all before the body is read; a key the
//      gateway exchanged and a slow upload aged is minted again before it is spent (for the
//      same identity, or refused), and a presented assertion the upload outlived is refused,
//      never forwarded expired (upstream.mjs reads the body); a route of a feature the manifest
//      hides answers 404 `not_found`, in EE's envelope, and goes no further;
//   5. EE, with the timeout class, and the answer piped back (upstream.mjs).
// Two listeners share this path: the app listener on the Future AGI origin (`/omega/api`,
// Sandboxes and Deployments tabs, browser tokens or assertions) and, when configured, the
// Console-origin listener (static Console build, assertions only; console-origin.mjs).
// Every answer the gateway gives itself instead of EE's also writes one refusal line with its
// reason (refusal-log.mjs), beside the access record of every request.
import crypto from "node:crypto";
import http from "node:http";
import { pathToFileURL } from "node:url";
import { loadConfig } from "./config.mjs";
import {
  DEFAULT_PROBE_CIDRS,
  isIpInCidrs,
  resolveClientIp,
} from "./client-ip.mjs";
import {
  apiKeyAssertionPoolKey,
  createAssertionPool,
} from "./assertion-pool.mjs";
import {
  API_KEY_REVOCATION_PREFIX,
  createApiKeyRevocationTracker,
  isValidRevocationToken,
  REVOCATION_ENDPOINT,
  REVOCATION_MAX_BODY_BYTES,
  REVOCATION_MAX_TOKENS,
  REVOCATION_SIGNATURE_HEADER,
  revocationTokensForApiKey,
  verifyRevocationRequest,
} from "./revocation.mjs";
import {
  apiKeyCredential,
  checkPresentedAssertion,
  mintFromCredential,
  presentedCredential,
  sameIdentity,
  selectionHeaders,
} from "./credential.mjs";
import {
  CSP_REPORT_PATH,
  isCspReportPath,
  readCspReport,
  securityHeaders,
  serveStatic,
} from "./console-origin.mjs";
import { createChannelBindings } from "./channel-token/bindings.mjs";
import { CHANNEL_TOKEN_QUERY } from "./channel-token/manifest-credential.mjs";
import { redactSecrets } from "./channel-token/redact.mjs";
import {
  isChannelTarget,
  mintAwareFetch,
  serveChannelRequest,
} from "./channel-token/serve.mjs";
import { createLifecycle } from "./lifecycle.mjs";
import { createSpanExporter } from "./otlp.mjs";
import {
  createApiKeyDigestLimiter,
  createMemoryStore,
  createRateLimiter,
  hashApiKeyCredential,
  rateLimitDescriptor,
} from "./ratelimit.mjs";
import { createRedisStore } from "./ratelimit-redis.mjs";
import { decideIdentity, decidePreflight, decideRoute } from "./routes.mjs";
import { attachConsoleUpgradeRefusal, attachSandboxChannelUpgrade } from "./sandbox-channel-ws.mjs";
import { resolveDeviceAuthAlias } from "./manifest.mjs";
import {
  createManifestSource,
  staticManifestSource,
} from "./manifest-source.mjs";
import { loadRoutePolicy } from "./route-policy.mjs";
import { rateClassOf } from "./rate-class.mjs";
import { TRIGGER_BUDGETS } from "./trigger-budget-contract.mjs";
import { decideSessionOnly } from "./session-only.mjs";
import { accessRecord, serverTiming, startRequest } from "./trace.mjs";
import {
  BodyBudgetExceeded,
  BodyReadTimeout,
  BodyRefused,
  createBodyBufferBudget,
  forwardToEe,
  readBody,
} from "./upstream.mjs";
import { decideProduct } from "./product-wall.mjs";
import { createRefusalLog } from "./refusal-log.mjs";

// Matched lower-cased. The API-key spellings are here so a key put in a URL is
// refused before it can reach EE's request line or any log, never forwarded.
const CREDENTIAL_QUERY_KEYS = new Set([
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
const CREDENTIAL_QUERY_VALUE_PREFIXES = ["omega_delegate_", "cct_"];
// A key with less than this left after its body was read is minted again before it goes to EE.
const REMINT_BELOW_SECONDS = 20;
// EE's workspace envelope version: a hidden feature's 404 is the body EE gives an app that is not offered.
const WORKSPACE_SCHEMA_VERSION = "omega-workspace/v1";
const EXPOSED_HEADERS =
  "retry-after, server-timing, x-request-id, x-upstream-request-id, etag, x-omega-operation-id, x-omega-receipt-id, x-omega-idempotency-key, content-disposition, mcp-protocol-version, mcp-session-id";

// OME-609. A request Node's HTTP parser refuses (a control byte in a header, an unknown method,
// Transfer-Encoding with Content-Length, headers over the limit) never reaches `dispatch`. Node's
// own answer to it is "HTTP/1.1 400 Bad Request\r\nConnection: close\r\n\r\n" (431 on header
// overflow): no body and no content type, and an ingress in front relays it with its own
// `Server: nginx`, so it reads as an empty nginx 400. The gateway answers those refusals in JSON
// with a stable code and logs one refusal line, never the refused bytes. The parser stays strict.
//
// Headers up to 32 KiB: ingress-nginx's default large_client_header_buffers (4 x 8k) then refuses
// first, with its own page, instead of Node refusing what the ingress let through (IAP's cookies
// and assertion, split over several header lines, pass 16 KiB, Node's default).
const SERVER_OPTIONS = Object.freeze({ maxHeaderSize: 32 * 1024 });
// Liveness and readiness: the gateway's own paths, outside the route manifest.
// API-key identity cache, used only to rate-limit a key before its exchange: the
// exchange stays authoritative for admission, so an entry only decides whether a cached key may
// spend (or be refused) a token without paying the exchange. Every successful exchange refreshes
// it. An entry outlives a short idle gap on purpose: the key's (user, workspace) buckets may be
// spent by that person's other keys or sessions meanwhile, and a key back from a pause is then
// refused before its exchange too. Stale claims never admit a call (the exchange still runs for
// every call the limiter lets through, and a token taken for an identity the exchange no longer
// returns is refunded); the size bound evicts the least recently used key first.
const API_KEY_IDENTITY_CACHE_TTL_MS = 24 * 60 * 60 * 1000;
const API_KEY_IDENTITY_CACHE_MAX = 4096;

function apiKeyCacheKey(presented, request) {
  const selected = selectionHeaders(request);
  return crypto
    .createHash("sha256")
    .update(
      `${presented.apiKey}\u0000${presented.secretKey}\u0000${selected["x-organization-id"] ?? ""}\u0000${selected["x-workspace-id"] ?? ""}`,
    )
    .digest("hex");
}

function getCachedApiKeyIdentity(cache, key, now = Date.now()) {
  if (!cache) return null;
  const entry = cache.get(key);
  if (!entry) return null;
  if (entry.expiresAt <= now) {
    cache.delete(key);
    return null;
  }
  cache.delete(key);
  cache.set(key, entry);
  return entry;
}

function setCachedApiKeyIdentity(
  cache,
  key,
  claims,
  { now = Date.now(), apiKeyHash = "", legacyDigest = "", credentialDigest = "" } = {},
) {
  if (!cache || !claims?.sub || !claims?.org_id || !claims?.workspace_id) return;
  cache.delete(key);
  if (cache.size >= API_KEY_IDENTITY_CACHE_MAX) {
    const oldest = cache.keys().next().value;
    if (oldest !== undefined) cache.delete(oldest);
  }
  cache.set(key, {
    sub: claims.sub,
    orgId: claims.org_id,
    workspaceId: claims.workspace_id,
    plan: typeof claims.plan === "string" && claims.plan ? claims.plan : "default",
    apiKeyHash,
    legacyDigest,
    credentialDigest,
    // The verified claims, so the pre-limit runs only where the route, verb and product
    // decisions would admit the key (a refused verb spends no token).
    claims,
    expiresAt: now + API_KEY_IDENTITY_CACHE_TTL_MS,
  });
}

function evictApiKeyIdentityByToken(cache, token) {
  if (!cache || typeof token !== "string" || !token || cache.size === 0) return 0;
  const isApiKeyHash = token.startsWith(API_KEY_REVOCATION_PREFIX);
  const hashVal = isApiKeyHash
    ? token.slice(API_KEY_REVOCATION_PREFIX.length)
    : "";
  const pairs =
    typeof cache.entries === "function"
      ? [...cache.entries()]
      : typeof cache.keys === "function" && typeof cache.get === "function"
        ? [...cache.keys()].map((k) => [k, cache.get(k)])
        : [];
  let removed = 0;
  for (const [cacheKey, entry] of pairs) {
    if (!entry) continue;
    const matches = isApiKeyHash
      ? entry.apiKeyHash === hashVal
      : entry.legacyDigest === token || entry.credentialDigest === token;
    if (matches) {
      cache.delete(cacheKey);
      removed += 1;
    }
  }
  return removed;
}

async function readBoundedBytes(request, maxBytes) {
  const chunks = [];
  let total = 0;
  for await (const chunk of request) {
    total += chunk.length;
    if (total > maxBytes) {
      return { tooLarge: true, body: null };
    }
    chunks.push(chunk);
  }
  return { tooLarge: false, body: Buffer.concat(chunks) };
}

const PROBE_PATHS = Object.freeze(["/healthz", "/readyz"]);
const CLIENT_ERRORS = {
  HPE_HEADER_OVERFLOW: [431, "request_headers_too_large"],
  HPE_CHUNK_EXTENSIONS_OVERFLOW: [413, "request_body_unreadable"],
  HPE_REQUEST_TIMEOUT: [408, "request_timeout"],
  ERR_HTTP_REQUEST_TIMEOUT: [408, "request_timeout"],
};

function answerClientError(error, socket, refusalLog) {
  // Nothing to answer on a connection the client already dropped, or once a response on it has
  // started (a pipelined request after one in flight): close it, as Node does.
  if (
    error?.code === "ECONNRESET" ||
    !socket.writable ||
    socket._httpMessage?.headersSent
  ) {
    socket.destroy();
    return;
  }
  const [status, code] = CLIENT_ERRORS[error?.code] ?? [400, "bad_request"];
  // The parser's code only (e.g. hpe_invalid_header_token): never its message or raw packet.
  const reason = /^[A-Z0-9_]{1,64}$/.test(error?.code ?? "")
    ? error.code.toLowerCase()
    : "parse_error";
  const body = JSON.stringify({ error: code, reason });
  // Close both directions once the answer is written, as Node's default does: `end` alone leaves
  // the socket half-open until the client's FIN or the connection checker's timeout.
  socket.end(
    `HTTP/1.1 ${status} ${http.STATUS_CODES[status]}\r\n` +
      "content-type: application/json; charset=utf-8\r\n" +
      "cache-control: no-store\r\n" +
      `content-length: ${Buffer.byteLength(body)}\r\n` +
      "connection: close\r\n\r\n" +
      body,
    () => socket.destroy(),
  );
  // A client that went away is not a refusal: a connection closed mid-request, or one opened
  // and never used (a browser's preconnect) until the request timeout.
  const clientGone =
    error?.code === "HPE_INVALID_EOF_STATE" ||
    (status === 408 && socket.bytesRead === 0);
  if (!clientGone)
    refusalLog({ method: "-", path: "-", status, error: code, reason });
}

function corsHeaders(request, config) {
  const origin = request.headers.origin;
  if (!origin || !config.allowedOrigins.includes(origin)) return {};
  return {
    "access-control-allow-origin": origin,
    "access-control-allow-credentials": "true",
    "access-control-allow-headers":
      "authorization, content-type, idempotency-key, if-match, if-none-match, last-event-id, mcp-protocol-version, mcp-session-id, x-api-key, x-secret-key, x-organization-id, x-workspace-id, traceparent, tracestate, x-omega-event-id, x-omega-timestamp, x-omega-trigger-signature",
    "access-control-allow-methods": "GET,POST,PATCH,PUT,DELETE,OPTIONS",
    "access-control-expose-headers": EXPOSED_HEADERS,
    "timing-allow-origin": origin,
    vary: "Origin",
  };
}

/**
 * The raw request target, split. Only origin-form (`/path?query`) is accepted, and never a
 * `#`: a browser never sends a fragment, and fetch would cut the target there, so EE would
 * receive a different path from the one the wall matched.
 */
function rawTarget(request) {
  const target = request.url || "";
  if (!target.startsWith("/") || target.includes("#")) return null;
  const mark = target.indexOf("?");
  return mark === -1
    ? { path: target, search: "" }
    : { path: target.slice(0, mark), search: target.slice(mark) };
}

function routePathOf(path, basePath) {
  if (!basePath) return path;
  if (path === basePath) return "/";
  return path.startsWith(`${basePath}/`) ? path.slice(basePath.length) : null;
}

function clientIp(request, config) {
  return resolveClientIp(request, config);
}

/** The limiter a gateway gets unless a test injects one: Redis when configured, with its outage policy. */
export function defaultRateLimiter(config, log) {
  const store =
    config.rateLimitStore?.kind === "redis"
      ? createRedisStore(config.rateLimitStore)
      : createMemoryStore();
  return createRateLimiter({ store, fallback: createMemoryStore(), log });
}

// No channel token survives a log line; the record holds none by design (trace.mjs).
const defaultLog = (record) =>
  process.stdout.write(`${redactSecrets(JSON.stringify(record))}\n`);

/**
 * Build both listeners and their shared state.
 *
 * @param {{ config?: object, fetchImpl?: typeof fetch, rateLimiter?: object, exporter?: object,
 *           log?: (record: object) => void, manifest?: object, exportFetch?: typeof fetch,
 *           routePolicy?: object | null, routeProducts?: object,
 *           refusalLog?: (entry: object) => void }} [options]
 *   `log` takes the access record of every request; `refusalLog` one line per answer the
 *   gateway gives itself. Without `manifest` (a compiled manifest, for tests) the Console route
 *   manifest is loaded from EE at runtime and refreshed (manifest-source.mjs); without
 *   `routePolicy` (compiled, route-policy.mjs) the policy file the config names is read.
 *   `routeProducts` replaces the policy's product table.
 */
export function createGateway({
  config = loadConfig(),
  fetchImpl = globalThis.fetch,
  rateLimiter,
  apiKeyPreExchangeLimiter,
  apiKeyIdentityCache = new Map(),
  apiKeyAssertionPool,
  apiKeyRevocationTracker,
  revocationRedisClient,
  exporter,
  log = defaultLog,
  manifest,
  exportFetch,
  routePolicy,
  routeProducts,
  refusalLog = createRefusalLog(),
} = {}) {
  const loadedPolicy =
    routePolicy === undefined
      ? loadRoutePolicy(config.routePolicyFile)
      : { policy: routePolicy, reason: "no route policy" };
  const policy = loadedPolicy.policy;
  const manifestSource =
    manifest !== undefined
      ? staticManifestSource(manifest)
      : createManifestSource({
          baseUrl: config.remoteBaseUrl,
          ...(config.routeManifest ?? {}),
          policy,
          policyReason: loadedPolicy.reason,
          fetchImpl,
          log,
        });
  manifestSource.start();
  const limiter = rateLimiter ?? defaultRateLimiter(config, log);
  const spans =
    exporter ??
    createSpanExporter(config.otlp, {
      fetchImpl: exportFetch ?? globalThis.fetch,
      log,
    });
  const lifecycle = createLifecycle(config, { fetchImpl });
  // The channel tokens this gateway saw EE mint, by digest (channel-token/bindings.mjs).
  const channels = createChannelBindings();
  const maxBufferedBytes = config.maxBufferedBytes ?? 268_435_456;
  const maxBundleBytes = config.maxBundleBytes ?? 67_108_864;
  const maxBodyBytes = config.maxBodyBytes ?? 1_048_576;
  const maxWorkspaceBufferedBytes =
    config.maxWorkspaceBufferedBytes ??
    Math.min(
      maxBufferedBytes,
      Math.max(maxBundleBytes, Math.floor(maxBufferedBytes / 8)),
    );
  const bodyBudget = createBodyBufferBudget(maxBufferedBytes, {
    maxPerKeyBytes: maxWorkspaceBufferedBytes,
  });
  const maxJsonBufferedBytes =
    config.maxJsonBufferedBytes ?? Math.max(maxBodyBytes * 16, 16_777_216);
  const maxWorkspaceJsonBufferedBytes =
    config.maxWorkspaceJsonBufferedBytes ??
    Math.min(
      maxJsonBufferedBytes,
      Math.max(maxBodyBytes * 2, Math.floor(maxJsonBufferedBytes / 8)),
    );
  const jsonBodyBudget = createBodyBufferBudget(maxJsonBufferedBytes, {
    maxPerKeyBytes: maxWorkspaceJsonBufferedBytes,
  });
  const proxyWarningState = { warned: false };
  const preExchangeLimiter =
    apiKeyPreExchangeLimiter !== undefined
      ? apiKeyPreExchangeLimiter
      : createApiKeyDigestLimiter({
          maxEntries: config.apiKeyDigestLimit?.maxEntries,
          capacity: config.apiKeyDigestLimit?.capacity,
          perSecond: config.apiKeyDigestLimit?.perSecond,
        });
  const assertionPool =
    apiKeyAssertionPool !== undefined
      ? apiKeyAssertionPool
      : createAssertionPool({
          maxEntries: config.assertionCache?.maxEntries,
          batchSize: config.assertionCache?.batchSize,
          ttlMs: config.assertionCache?.ttlMs,
          refreshSkewMs: config.assertionCache?.refreshSkewMs,
        });
  const handleRevokedToken = (token) => {
    assertionPool?.deleteByRevocationToken?.(token);
    evictApiKeyIdentityByToken(apiKeyIdentityCache, token);
  };
  // Auth revocation MUST use the dedicated Django revocation Redis URL
  // (`OMEGA_GATEWAY_AUTH_REVOCATION_REDIS_URL`) and NEVER fall back to
  // `OMEGA_GATEWAY_RATE_LIMIT_REDIS_URL`. Without a verified dedicated Redis feed,
  // API-key assertion pooling fails closed to synchronous `count=1` exchanges.
  const authRevocationRedis =
    config.authRevocationStore?.kind === "redis"
      ? config.authRevocationStore
      : null;
  const revocationTracker =
    apiKeyRevocationTracker !== undefined
      ? apiKeyRevocationTracker
      : createApiKeyRevocationTracker({
          redisOptions:
            !revocationRedisClient && authRevocationRedis
              ? authRevocationRedis
              : null,
          redisClient: revocationRedisClient ?? null,
          secretsFile: config.routeManifest?.secretsFile || "",
          onRevoke: handleRevokedToken,
          onFeedDegraded: () => {
            assertionPool?.clear?.();
          },
          log,
        });
  if (apiKeyRevocationTracker !== undefined) {
    revocationTracker?.addListener?.(handleRevokedToken);
  } else if (authRevocationRedis && !revocationRedisClient) {
    revocationTracker.start();
  }
  // One exchange per cold key at a time: concurrent first calls wait for it, then go
  // through the cached pre-limit instead of each paying an exchange.
  const apiKeyIdentityInflight = new Map();
  const deps = {
    apiKeyIdentityCache,
    apiKeyIdentityInflight,
    apiKeyAssertionPool: assertionPool,
    apiKeyRevocationTracker: revocationTracker,
    apiKeyPreExchangeLimiter: preExchangeLimiter,
    config,
    fetchImpl,
    limiter,
    lifecycle,
    manifestSource,
    routeProducts: routeProducts ?? policy?.products ?? null,
    sessionOnly: policy?.sessionOnly ?? new Set(),
    rateClasses: policy?.rateClasses ?? {},
    refusalLog,
    channels,
    bodyBudget,
    jsonBodyBudget,
    log,
    proxyWarningState,
  };

  function dispatch(listener) {
    return (request, response) => {
      const context = startRequest(request, { listener });
      lifecycle.track(response);
      response.once("close", () => {
        if (context.status === undefined) context.status = response.statusCode;
        try {
          log(accessRecord(context));
          spans.record(context);
        } catch {}
      });
      handle(request, response, context, deps).catch(() => {
        context.reason = context.reason ?? "gateway_failure";
        if (!response.headersSent) {
          context.status = 502;
          response.writeHead(502, {
            "content-type": "application/json; charset=utf-8",
            "cache-control": "no-store",
            "x-content-type-options": "nosniff",
            "x-request-id": context.requestId,
          });
          response.end(
            JSON.stringify({
              error: "omega_gateway_failure",
              requestId: context.requestId,
            }),
          );
          refusalLog({
            method: request.method,
            path: String(request.url || "/").split("?")[0],
            status: 502,
            error: "omega_gateway_failure",
          });
        } else {
          response.destroy();
        }
      });
    };
  }

  const app = http.createServer(SERVER_OPTIONS, dispatch("app"));
  const consoleServer = config.consoleOrigin
    ? http.createServer(SERVER_OPTIONS, dispatch("console"))
    : null;
  const servers = [app, consoleServer].filter(Boolean);
  for (const server of servers) {
    server.on("clientError", (error, socket) =>
      answerClientError(error, socket, refusalLog),
    );
  }
  attachSandboxChannelUpgrade(app, deps);
  if (consoleServer) {
    attachConsoleUpgradeRefusal(consoleServer, { config, refusalLog });
  }
  const gateway = {
    config,
    app,
    console: consoleServer,
    lifecycle,
    rateLimiter: limiter,
    revocationTracker,
    revokeApiKey({ token, apiKeyHash, apiKeyDigest, legacyDigest, revokedAtMs } = {}) {
      let count = 0;
      if (token && revocationTracker?.markRevoked?.(token, revokedAtMs)) count += 1;
      if (
        apiKeyHash &&
        revocationTracker?.markRevoked?.(
          `${API_KEY_REVOCATION_PREFIX}${apiKeyHash}`,
          revokedAtMs,
        )
      ) {
        count += 1;
      }
      if (legacyDigest && revocationTracker?.markRevoked?.(legacyDigest, revokedAtMs))
        count += 1;
      if (apiKeyDigest && revocationTracker?.markRevoked?.(apiKeyDigest, revokedAtMs))
        count += 1;
      return count;
    },
    exporter: spans,
    /** The Console route manifest in force: `current()`, `ready` (first load), `refresh()`. */
    routeManifest: manifestSource,
    /** Stop taking work, end streams, wait for the rest (bounded), flush spans, release Redis. */
    async drain(drainMs = config.drainMs) {
      manifestSource.stop();
      revocationTracker?.close?.();
      const outcome = await lifecycle.drain(servers, drainMs);
      await spans.shutdown().catch(() => {});
      limiter.close();
      return outcome;
    },
  };
  app.omega = gateway;
  return gateway;
}

/** The app listener alone (the shape the local stack and older callers use). */
export function createGatewayServer(options = {}) {
  return createGateway(options).app;
}

async function handle(
  request,
  response,
  context,
  {
    config,
    fetchImpl,
    limiter,
    lifecycle,
    manifestSource,
    routeProducts,
    sessionOnly,
    rateClasses,
    refusalLog,
    channels,
    bodyBudget,
    jsonBodyBudget,
    log,
    proxyWarningState,
    apiKeyIdentityCache,
    apiKeyIdentityInflight,
    apiKeyAssertionPool,
    apiKeyRevocationTracker,
    apiKeyPreExchangeLimiter,
  },
) {
  const isConsole = context.listener === "console";
  // One manifest for the whole request, whatever a refresh does meanwhile (empty while none is
  // loaded: every route refused).
  let manifest = manifestSource.current();
  const refreshManifestOnMiss = () => {
    const attempt = manifestSource.refreshOnMiss?.();
    if (!attempt) return false;
    if (typeof attempt.then !== "function") {
      manifest = manifestSource.current();
      return true;
    }
    return attempt.then((reloaded) => {
      if (reloaded) manifest = manifestSource.current();
      return Boolean(reloaded);
    });
  };
  // The refusal line names org and workspace only from a key whose signature this gateway checked.
  const verified = Boolean(config.assertionPublicKeys);
  const logPath = String(request.url || "/").split("?")[0];
  let knownClaims;
  const cors = isConsole ? {} : corsHeaders(request, config);
  const base = () => ({
    ...cors,
    "x-content-type-options": "nosniff",
    ...(isConsole ? securityHeaders(config.mode) : {}),
    "x-request-id": context.requestId,
    "server-timing": serverTiming(context),
  });
  const respond = (status, body, extra = {}) => {
    context.status = status;
    if (body.reason) context.reason = body.reason;
    else if (status >= 400) context.reason = body.error;
    // `reason` is a stable code (never token or request material); `requestId` is server-generated.
    response.writeHead(status, {
      "content-type": "application/json; charset=utf-8",
      "cache-control": "no-store",
      ...base(),
      ...extra,
    });
    response.end(
      JSON.stringify({
        ...body,
        ...(status >= 400 ? { requestId: context.requestId } : {}),
      }),
    );
    if (status >= 400 && body.error) {
      refusalLog({
        method: request.method,
        path: logPath,
        status,
        error: body.error,
        reason: body.reason,
        claims: knownClaims,
        verified,
      });
    }
  };
  // A feature the Console does not show (manifest `hidden`): the answer EE gives an Integrations app that
  // is not offered (404, `schemaVersion`, `error: { code, message }`, `code`, `message`, `request_id`): the
  // same status, code and five keys here and at EE's route wall for every tenant. Not indistinguishable: this body is compact
  // JSON with no x-upstream-request-id, and its request_id is the gateway's. The refusal line names it.
  const respondHidden = () => {
    context.status = 404;
    context.reason = "feature_hidden";
    const message = "Not found.";
    response.writeHead(404, {
      "content-type": "application/json; charset=utf-8",
      "cache-control": "no-store",
      ...base(),
    });
    response.end(
      JSON.stringify({
        schemaVersion: WORKSPACE_SCHEMA_VERSION,
        error: { code: "not_found", message },
        code: "not_found",
        message,
        request_id: context.requestId,
      }),
    );
    refusalLog({
      method: request.method,
      path: logPath,
      status: 404,
      error: "not_found",
      reason: "feature_hidden",
      claims: knownClaims,
      verified,
    });
  };
  const refuse = (refusal) => {
    if (refusal.claims) knownClaims = refusal.claims;
    const extra = refusal.retryAfterSeconds
      ? { "retry-after": String(refusal.retryAfterSeconds) }
      : {};
    const body = { error: refusal.error, reason: refusal.reason };
    if (refusal.rateClass)
      Object.assign(body, {
        rateClass: refusal.rateClass,
        retryAfterSeconds: refusal.retryAfterSeconds,
        ...(refusal.limit ? { limit: refusal.limit } : {}),
        ...(refusal.plan ? { plan: refusal.plan } : {}),
      });
    if (refusal.rateClass === "trigger-ingress") body.budgets = TRIGGER_BUDGETS;
    respond(refusal.status, body, extra);
  };

  if (request.method === "OPTIONS") {
    // A preflight on a path the manifest refuses gets the typed refusal every other method gets
    // there (a target that is not origin-form, its 400), before any exchange or upstream call.
    // Every other preflight is answered here with 204.
    const preflight = rawTarget(request);
    if (!preflight) return respond(400, { error: "bad_request_target" });
    const preflightPath = routePathOf(preflight.path, config.basePath);
    if (
      preflightPath !== null &&
      !PROBE_PATHS.includes(preflight.path) &&
      !PROBE_PATHS.includes(preflightPath) &&
      !(isConsole && isCspReportPath(preflight.path))
    ) {
      let decision = decidePreflight(preflightPath, manifest);
      if (!decision.allowed && decision.reason === "route_not_in_manifest") {
        const refreshed = refreshManifestOnMiss();
        if (refreshed && (refreshed === true || (await refreshed))) {
          decision = decidePreflight(preflightPath, manifest);
        }
      }
      if (!decision.allowed) {
        const mState = manifestSource?.state?.();
        if (
          decision.reason === "route_not_in_manifest" &&
          Array.isArray(manifest.routes) &&
          manifest.routes.length === 0 &&
          mState?.status === "closed" &&
          mState.transient === true
        ) {
          return respond(
            503,
            {
              error: "manifest_temporarily_unavailable",
              reason:
                mState.reason ||
                "Route manifest temporarily unavailable; retry shortly.",
              retryable: true,
            },
            { "retry-after": String(mState.retryAfterSec || 5) },
          );
        }
        return respond(403, {
          error: "route_not_allowed",
          reason: decision.reason,
        });
      }
    }
    context.status = 204;
    response.writeHead(204, {
      ...cors,
      ...(isConsole ? securityHeaders(config.mode) : {}),
    });
    response.end();
    return;
  }
  const target = rawTarget(request);
  if (!target) return respond(400, { error: "bad_request_target" });
  // Credentials belong in the exchanged browser session, never in a URL; a channel route's own
  // token is the one exception, and only on that route (channel-token/serve.mjs).
  let channelTarget = isChannelTarget(
    request.method,
    routePathOf(target.path, config.basePath),
    manifest,
  );
  const queryParams = new URLSearchParams(target.search);
  if (
    !channelTarget &&
    manifest.routes.length === 0 &&
    queryParams.has(CHANNEL_TOKEN_QUERY)
  ) {
    const refreshed = refreshManifestOnMiss();
    if (refreshed && (refreshed === true || (await refreshed))) {
      channelTarget = isChannelTarget(
        request.method,
        routePathOf(target.path, config.basePath),
        manifest,
      );
    }
  }
  for (const [key, value] of queryParams.entries()) {
    const allowedChannelToken = channelTarget && key === CHANNEL_TOKEN_QUERY;
    if (CREDENTIAL_QUERY_KEYS.has(key.toLowerCase()) && !allowedChannelToken) {
      return respond(400, { error: "credential_in_query" });
    }
    if (
      !allowedChannelToken &&
      CREDENTIAL_QUERY_VALUE_PREFIXES.some((prefix) =>
        value.startsWith(prefix),
      )
    ) {
      return respond(400, { error: "credential_in_query" });
    }
  }
  if (
    isConsole &&
    isCspReportPath(target.path) &&
    request.method === "POST"
  ) {
    const report = await readCspReport(request);
    context.route = CSP_REPORT_PATH;
    if (report)
      context.reason = `csp:${report.directive}:${report.blocked}:${report.disposition}`;
    context.status = 204;
    response.writeHead(204, securityHeaders(config.mode));
    response.end();
    return;
  }
  const routePath = routePathOf(target.path, config.basePath);
  // Liveness and readiness are the gateway's own; they need no session and name no upstream.
  for (const probe of PROBE_PATHS) {
    if (target.path !== probe && routePath !== probe) continue;
    context.route = probe;
    if (request.method !== "GET" && request.method !== "HEAD")
      return respond(405, { error: "method_not_allowed" });
    if (probe === "/healthz") return respond(200, { live: true });
    const state = await lifecycle.readiness();
    const manifestState = manifestSource.state?.();
    if (state.checks?.ee === "ok") {
      const manifestStatus = manifestState?.status;
      if (manifestStatus === "closed" || manifestStatus === "stale") {
        // Cooldown-gated refresh so unauthenticated /readyz bursts cannot drive EE manifest traffic.
        void manifestSource.refreshOnMiss?.();
      }
    }
    const currentManifest = manifestSource.current?.();
    const manifestLoaded =
      Array.isArray(currentManifest?.routes) &&
      currentManifest.routes.length > 0;
    const manifestCheck = manifestLoaded
      ? "ok"
      : manifestState?.status || "closed";
    const ready = Boolean(state.ready && manifestLoaded);
    const probeCidrs = config.probeCidrs ?? DEFAULT_PROBE_CIDRS;
    const showChecks = isIpInCidrs(
      request.socket?.remoteAddress || "",
      probeCidrs,
    );
    const body = showChecks
      ? { ready, checks: { ...state.checks, manifest: manifestCheck } }
      : { ready };
    return respond(ready ? 200 : 503, body);
  }
  // Authenticated internal API-key revocation endpoint (signed with OMEGA_HOST_EVENTS_SECRETS_FILE).
  if (
    !isConsole &&
    (target.path === REVOCATION_ENDPOINT || routePath === REVOCATION_ENDPOINT)
  ) {
    context.route = REVOCATION_ENDPOINT;
    if (request.method !== "POST") {
      return respond(405, { error: "method_not_allowed" });
    }
    const readRes = await readBoundedBytes(request, REVOCATION_MAX_BODY_BYTES);
    if (readRes.tooLarge) {
      return respond(413, { error: "revocation_body_too_large" });
    }
    const check = verifyRevocationRequest({
      secretsFile: config.routeManifest?.secretsFile || "",
      header: request.headers[REVOCATION_SIGNATURE_HEADER],
      rawBody: readRes.body,
    });
    if (!check.ok) {
      return respond(check.reason === "revocation_unconfigured" ? 503 : 401, {
        error: "revocation_unauthorized",
        reason: check.reason,
      });
    }
    let payload;
    try {
      payload = JSON.parse(readRes.body.toString("utf8"));
    } catch {
      return respond(400, { error: "revocation_invalid_json" });
    }
    const tokens = payload?.tokens;
    if (
      !Array.isArray(tokens) ||
      tokens.length === 0 ||
      tokens.length > REVOCATION_MAX_TOKENS ||
      tokens.some((tok) => !isValidRevocationToken(tok))
    ) {
      return respond(400, { error: "revocation_invalid_tokens" });
    }
    const revokedAtMs =
      typeof payload.revokedAtMs === "number" &&
      Number.isFinite(payload.revokedAtMs) &&
      payload.revokedAtMs > 0
        ? payload.revokedAtMs
        : Date.now();
    let revoked = 0;
    for (const token of tokens) {
      if (apiKeyRevocationTracker?.markRevoked?.(token, revokedAtMs)) {
        revoked += 1;
      }
    }
    return respond(200, { ok: true, revoked });
  }
  if (lifecycle.draining)
    return respond(
      503,
      { error: "omega_gateway_draining" },
      { connection: "close", "retry-after": "1" },
    );
  if (routePath === null) {
    if (
      isConsole &&
      serveStatic(request, response, target.path, config.consoleOrigin, {
        mode: config.mode,
        extraHeaders: { "x-request-id": context.requestId },
      })
    ) {
      context.route = "static";
      context.status = 200;
      return;
    }
    return respond(404, { error: "not_found" });
  }
  const aliasedDeviceAuthPath = resolveDeviceAuthAlias(
    request.method,
    routePath,
  );
  const matchPath = aliasedDeviceAuthPath ?? routePath;
  let decision = decideRoute(request.method, matchPath, manifest);
  if (!decision.allowed && decision.reason === "route_not_in_manifest") {
    const refreshed = refreshManifestOnMiss();
    if (refreshed && (refreshed === true || (await refreshed))) {
      decision = decideRoute(request.method, matchPath, manifest);
    }
  }
  if (
    aliasedDeviceAuthPath !== null &&
    decision.allowed &&
    decision.route.credential !== "device-auth"
  ) {
    decision = { allowed: false, reason: "route_not_in_manifest" };
  }
  if (!decision.allowed) {
    const mState = manifestSource?.state?.();
    if (
      decision.reason === "route_not_in_manifest" &&
      Array.isArray(manifest.routes) &&
      manifest.routes.length === 0 &&
      mState?.status === "closed" &&
      mState.transient === true
    ) {
      return respond(
        503,
        {
          error: "manifest_temporarily_unavailable",
          reason:
            mState.reason ||
            "Route manifest temporarily unavailable; retry shortly.",
          retryable: true,
        },
        { "retry-after": String(mState.retryAfterSec || 5) },
      );
    }
    return respond(403, {
      error: "route_not_allowed",
      reason: decision.reason,
    });
  }
  context.route = decision.route.path;
  // The manifest's class, or the gateway class that refines it (for sandbox creates).
  const rateClass = rateClassOf(decision.route, rateClasses);
  context.rateClass = rateClass;
  if (decision.route.rate === "public-share" && !config.publicShare)
    return respond(404, { error: "not_found", reason: "public_share_closed" });
  if (
    isConsole &&
    request.headers.origin &&
    request.headers.origin !== config.consoleOrigin.origin
  ) {
    return respond(403, { error: "origin_not_allowed" });
  }
  const derivedIp = clientIp(request, config);
  if (
    proxyWarningState &&
    !proxyWarningState.warned &&
    (!Array.isArray(config.trustedProxies) || config.trustedProxies.length === 0) &&
    !(Number(config.trustedProxyHops || 0) > 0) &&
    typeof request.headers?.["x-forwarded-for"] === "string" &&
    request.headers["x-forwarded-for"].trim() !== ""
  ) {
    proxyWarningState.warned = true;
    log?.({
      event: "omega-gateway.untrusted-forwarded-for",
      level: "warn",
      peer: derivedIp,
      message:
        "Received X-Forwarded-For without OMEGA_GATEWAY_TRUSTED_PROXIES/TRUSTED_PROXY_CIDRS or OMEGA_GATEWAY_TRUSTED_PROXY_HOPS configured; falling back to socket peer address. Configure OMEGA_GATEWAY_TRUSTED_PROXIES behind Caddy or nginx so clients do not share one rate-limit bucket.",
    });
  }
  if (decision.route.credential === "channel") {
    if (decision.route.hiddenBy !== undefined) return respondHidden();
    return serveChannelRequest({
      request,
      response,
      context,
      config,
      fetchImpl,
      decision,
      routePath,
      search: target.search,
      manifest,
      bindings: channels,
      routeProducts,
      sessionOnly,
      bodyBudget,
      jsonBodyBudget,
      verified,
      refuse,
      limiter,
      ip: derivedIp,
      headers: base,
      trackStream: lifecycle.trackStream,
    });
  }
  if (decision.route.credential === "trigger-signature") {
    if (decision.route.hiddenBy !== undefined) return respondHidden();
    // No session exchange, bearer parsing or caller-claimed tenant. EE verifies the signature
    // and re-joins the stored owner's live membership, role and Console admission on every event.
    // Pre-verification traffic pays its derived source-IP + trigger bucket so one noisy trigger
    // cannot starve another workspace's triggers even behind a shared proxy.
    const ingressRateClass = "trigger-ingress";
    context.rateClass = ingressRateClass;
    const limit = await limiter.take(ingressRateClass, {
      ip: derivedIp,
      trigger: routePath,
    });
    context.rateStore = limit.store;
    if (limit.unavailable)
      return refuse({
        status: 503,
        error: "omega_rate_limit_unavailable",
        reason: "rate_store_unavailable",
        rateClass: ingressRateClass,
        retryAfterSeconds: limit.retryAfterSeconds,
      });
    if (!limit.allowed)
      return refuse({
        status: 429,
        error: "omega_rate_limited",
        reason: "rate_limited",
        rateClass: ingressRateClass,
        retryAfterSeconds: limit.retryAfterSeconds,
      });
    let body;
    const releaseRef = { release: () => {} };
    try {
      const triggerBodyClass =
        decision.route.body === "none" ? "none" : "trigger";
      body = await readBody(request, triggerBodyClass, config, {
        budget: jsonBodyBudget ?? bodyBudget,
        budgetKey: `trigger:${derivedIp}`,
        releaseRef,
      });
    } catch (error) {
      if (error instanceof BodyRefused)
        return refuse({ status: 413, error: "request_body_refused" });
      if (error instanceof BodyBudgetExceeded)
        return refuse({ status: 503, error: "omega_body_budget_exceeded" });
      if (error instanceof BodyReadTimeout)
        return refuse({ status: 408, error: "request_body_timeout" });
      return refuse({ status: 400, error: "request_body_refused" });
    }
    let result;
    try {
      result = await forwardToEe({
        request,
        response,
        config,
        context,
        route: decision.route,
        path: routePath,
        search: target.search,
        fetchImpl,
        body,
        headers: base,
        trackStream: lifecycle.trackStream,
      });
    } finally {
      releaseRef.release();
    }
    if (result.error && !response.headersSent)
      respond(result.status, { error: result.error });
    return;
  }
  if (decision.route.credential === "device-auth") {
    if (decision.route.hiddenBy !== undefined) return respondHidden();
    // Unauthenticated/self-authenticated CLI device-auth: NO browser session exchange or
    // caller-claimed tenant. Strict per-derivedIp + route rate limiting runs BEFORE reading
    // the bounded JSON body (fail-closed on Redis outage).
    const deviceRateClass =
      rateClass === "device-auth" ? rateClass : "device-auth";
    context.rateClass = deviceRateClass;
    const limit = await limiter.take(deviceRateClass, {
      ip: derivedIp,
      trigger: matchPath,
    });
    context.rateStore = limit.store;
    if (limit.unavailable)
      return refuse({
        status: 503,
        error: "omega_rate_limit_unavailable",
        reason: "rate_store_unavailable",
        rateClass: deviceRateClass,
        retryAfterSeconds: limit.retryAfterSeconds,
      });
    if (!limit.allowed)
      return refuse({
        status: 429,
        error: "omega_rate_limited",
        reason: "rate_limited",
        rateClass: deviceRateClass,
        retryAfterSeconds: limit.retryAfterSeconds,
      });
    let body;
    const releaseRef = { release: () => {} };
    try {
      const deviceBodyClass =
        decision.route.body === "none" ? "none" : "json";
      body = await readBody(request, deviceBodyClass, config, {
        budget: jsonBodyBudget ?? bodyBudget,
        budgetKey: `device-auth:${derivedIp}`,
        releaseRef,
      });
    } catch (error) {
      if (error instanceof BodyRefused)
        return refuse({ status: 413, error: "request_body_too_large" });
      if (error instanceof BodyBudgetExceeded)
        return refuse({ status: 503, error: "omega_body_budget_exceeded" });
      if (error instanceof BodyReadTimeout)
        return refuse({ status: 408, error: "request_body_timeout" });
      return refuse({ status: 400, error: "request_body_unreadable" });
    }
    let result;
    try {
      result = await forwardToEe({
        request,
        response,
        config,
        context,
        route: decision.route,
        path: matchPath,
        search: target.search,
        fetchImpl,
        body,
        headers: base,
        clientIp: derivedIp,
        trackStream: lifecycle.trackStream,
      });
    } finally {
      releaseRef.release();
    }
    if (result.error && !response.headersSent)
      respond(result.status, { error: result.error });
    return;
  }
  const keyPresented = apiKeyCredential(request);
  const presented = keyPresented ?? presentedCredential(request);
  if (presented.status && !presented.kind) return refuse(presented);
  if (!presented.kind)
    return refuse({
      status: 401,
      error: "omega_session_unavailable",
      reason: "no_credential",
    });
  // The Console origin never handles a Future AGI browser token or API key.
  if (isConsole && presented.kind !== "assertion")
    return respond(401, { error: "omega_assertion_required" });

  const limitDescriptor = (cls) =>
    limiter.descriptor?.(cls) ?? rateLimitDescriptor(cls);
  let preLimitedIdentity = null;
  // A token taken on cached claims is given back when the verified claims refuse the call or
  // speak for another identity, so a refused call never spends one.
  const refundPreLimit = async () => {
    if (!preLimitedIdentity) return;
    const spent = preLimitedIdentity;
    preLimitedIdentity = null;
    await limiter.refund?.(rateClass, {
      sub: spent.sub,
      orgId: spent.orgId,
      workspaceId: spent.workspaceId,
      ip: derivedIp,
    });
  };
  const admit = async (claims) => {
    const identity = decideIdentity(decision, claims);
    if (!identity.allowed) {
      await refundPreLimit();
      return {
        status: 403,
        error:
          identity.reason === "role_below_floor"
            ? "omega_role_not_permitted"
            : "omega_scope_mismatch",
        reason: identity.reason,
      };
    }
    context.tenant = { org: claims.org_id, workspace: claims.workspace_id };
    if (
      preLimitedIdentity &&
      preLimitedIdentity.sub === claims.sub &&
      preLimitedIdentity.orgId === claims.org_id &&
      preLimitedIdentity.workspaceId === claims.workspace_id
    ) {
      return null;
    }
    await refundPreLimit();
    const limit = await limiter.take(rateClass, {
      sub: claims.sub,
      orgId: claims.org_id,
      workspaceId: claims.workspace_id,
      ip: derivedIp,
    });
    context.rateStore = limit.store;
    // The shared limit store is down and this class may not fall back.
    if (limit.unavailable)
      return {
        status: 503,
        error: "omega_rate_limit_unavailable",
        reason: "rate_store_unavailable",
        rateClass,
        retryAfterSeconds: limit.retryAfterSeconds,
      };
    if (!limit.allowed)
      return {
        status: 429,
        error: "omega_rate_limited",
        reason: "rate_limited",
        rateClass,
        limit: limitDescriptor(rateClass),
        plan: typeof claims.plan === "string" && claims.plan ? claims.plan : "default",
        retryAfterSeconds: limit.retryAfterSeconds,
      };
    return null;
  };
  const read = async (claims) => {
    const releaseRef = { release: () => {} };
    const bodyClass = decision.route.body;
    const pool =
      bodyClass === "json" || bodyClass === "trigger"
        ? (jsonBodyBudget ?? bodyBudget)
        : bodyBudget;
    const budgetKey =
      claims && (claims.org_id || claims.workspace_id)
        ? `${claims.org_id ?? ""}:${claims.workspace_id ?? ""}`
        : null;
    try {
      return {
        body: await readBody(request, bodyClass, config, {
          budget: pool,
          budgetKey,
          releaseRef,
        }),
        release: () => releaseRef.release(),
      };
    } catch (error) {
      if (error instanceof BodyRefused)
        return { refusal: { status: 413, error: "request_body_too_large" } };
      if (error instanceof BodyBudgetExceeded)
        return { refusal: { status: 503, error: "omega_body_budget_exceeded" } };
      if (error instanceof BodyReadTimeout)
        return { refusal: { status: 408, error: "request_body_timeout" } };
      return { refusal: { status: 400, error: "request_body_unreadable" } };
    }
  };

  // Either way the caller is proven, admitted and limited before a byte of the body is read,
  // so a stranger can never make the gateway buffer an upload.
  // Django limits key attempts per key and client source (accounts/omega_throttles.py), so the
  // exchange names the client this gateway saw: one address (`clientIp`), never the caller's own
  // X-Forwarded-For chain. Django believes it only from a proxy it is configured to trust.
  const exchangeHeaders = () => ({
    ...context.outboundHeaders(),
    "x-forwarded-for": derivedIp,
  });
  const mint = async ({ count = 1 } = {}) => {
    const enforcePreExchange =
      typeof limiter.hasClass === "function"
        ? limiter.hasClass("exchange-attempt")
        : false;
    if (enforcePreExchange) {
      const preLimit = await limiter.take("exchange-attempt", {
        ip: derivedIp,
      });
      context.rateStore = preLimit.store;
      if (preLimit.unavailable) {
        return {
          status: 503,
          error: "omega_rate_limit_unavailable",
          reason: "rate_store_unavailable",
          rateClass: "exchange-attempt",
          retryAfterSeconds: preLimit.retryAfterSeconds,
        };
      }
      if (!preLimit.allowed) {
        return {
          status: 429,
          error: "omega_rate_limited",
          reason: "rate_limited",
          rateClass: "exchange-attempt",
          limit: limitDescriptor("exchange-attempt"),
          plan: "default",
          retryAfterSeconds: preLimit.retryAfterSeconds,
        };
      }
    }
    const minted = await context.time("mint", () =>
      mintFromCredential(
        presented,
        request,
        config,
        fetchImpl,
        exchangeHeaders(),
        { count },
      ),
    );
    if (enforcePreExchange && minted?.token) {
      await limiter.refund?.("exchange-attempt", { ip: derivedIp });
    }
    return minted;
  };
  // The product wall: only claims this gateway verified count, so an edited
  // `products` claim never passes; a dark product answers 404, a paused one 503 for new work.
  const productWall = (claims) => {
    const product = decideProduct(
      routeProducts,
      request.method,
      routePath,
      claims,
      { verified },
    );
    return product.ok ? null : product;
  };
  let apiKeyDigest = null;
  let credentialDigest = null;
  let apiKeyRevocationIds = null;
  let assertionPoolKey = null;
  let apiKeyIdentityCached = false;
  let digestLimitTaken = null;
  let finishColdExchange = null;
  const refundDigestLimit = () => {
    if (!digestLimitTaken) return;
    const taken = digestLimitTaken;
    digestLimitTaken = null;
    apiKeyPreExchangeLimiter?.refund?.(taken.digest, {
      rateClass: taken.rateClass,
      limit: taken.limit,
    });
  };
  if (presented.kind === "api-key") {
    credentialDigest = hashApiKeyCredential(
      presented.apiKey,
      presented.secretKey,
    );
    apiKeyRevocationIds = revocationTokensForApiKey(
      presented.apiKey,
      presented.secretKey,
      credentialDigest,
    );
    const routeLimit = limitDescriptor(rateClass);
    const preExchangeDigestLimit = apiKeyPreExchangeLimiter?.take(
      credentialDigest,
      { rateClass, limit: routeLimit },
    );
    if (preExchangeDigestLimit && !preExchangeDigestLimit.allowed) {
      return refuse({
        status: 429,
        error: "omega_rate_limited",
        reason: "rate_limited",
        rateClass: preExchangeDigestLimit.rateClass || rateClass,
        limit: preExchangeDigestLimit.limit ?? routeLimit,
        plan: preExchangeDigestLimit.plan || "default",
        retryAfterSeconds: preExchangeDigestLimit.retryAfterSeconds,
      });
    }
    if (preExchangeDigestLimit?.allowed) {
      digestLimitTaken = {
        digest: credentialDigest,
        rateClass,
        limit: routeLimit,
      };
    }
    apiKeyDigest = apiKeyCacheKey(presented, request);
    assertionPoolKey = apiKeyAssertionPoolKey({
      apiKeyDigest: credentialDigest,
      request,
      scoped: decision.scoped,
      routeTemplate: decision.route.path,
      routePath,
      rateClass,
      issuer: config.assertionIssuer,
    });
    let cached = getCachedApiKeyIdentity(apiKeyIdentityCache, apiKeyDigest);
    if (!cached && apiKeyIdentityInflight) {
      const pending = apiKeyIdentityInflight.get(apiKeyDigest);
      if (pending) {
        await pending;
        cached = getCachedApiKeyIdentity(apiKeyIdentityCache, apiKeyDigest);
      } else {
        let resolveExchange;
        const exchange = new Promise((resolve) => {
          resolveExchange = resolve;
        });
        apiKeyIdentityInflight.set(apiKeyDigest, exchange);
        finishColdExchange = () => {
          if (apiKeyIdentityInflight.get(apiKeyDigest) === exchange)
            apiKeyIdentityInflight.delete(apiKeyDigest);
          resolveExchange();
        };
      }
    }
    apiKeyIdentityCached = Boolean(cached);
    // Pre-limit only a call the cached claims would admit: a session-only verb, a role below
    // the floor, a scope pivot or a closed product is refused below on the verified claims,
    // before the limiter, and spends nothing.
    const cachedAdmits =
      cached?.claims &&
      !productWall(cached.claims) &&
      !decideSessionOnly(decision.route, cached.claims, sessionOnly) &&
      decideIdentity(decision, cached.claims).allowed;
    if (cachedAdmits) {
      const preRouteLimit = await limiter.take(rateClass, {
        sub: cached.sub,
        orgId: cached.orgId,
        workspaceId: cached.workspaceId,
        ip: derivedIp,
      });
      context.rateStore = preRouteLimit.store;
      if (preRouteLimit.unavailable) {
        return refuse({
          status: 503,
          error: "omega_rate_limit_unavailable",
          reason: "rate_store_unavailable",
          rateClass,
          retryAfterSeconds: preRouteLimit.retryAfterSeconds,
        });
      }
      if (!preRouteLimit.allowed) {
        return refuse({
          status: 429,
          error: "omega_rate_limited",
          reason: "rate_limited",
          rateClass,
          limit: limitDescriptor(rateClass),
          plan: cached.plan || "default",
          retryAfterSeconds: preRouteLimit.retryAfterSeconds,
        });
      }
      preLimitedIdentity = cached;
    }
  }
  const evictAllForApiKey = () => {
    if (apiKeyRevocationIds?.apiKeyHash) {
      apiKeyAssertionPool?.deleteByApiKeyHash?.(apiKeyRevocationIds.apiKeyHash);
      evictApiKeyIdentityByToken(
        apiKeyIdentityCache,
        `${API_KEY_REVOCATION_PREFIX}${apiKeyRevocationIds.apiKeyHash}`,
      );
    }
    if (apiKeyRevocationIds?.legacyDigest) {
      apiKeyAssertionPool?.deleteByLegacyDigest?.(
        apiKeyRevocationIds.legacyDigest,
      );
    }
    if (credentialDigest) {
      apiKeyAssertionPool?.deleteByApiKeyDigest?.(credentialDigest);
    }
    if (assertionPoolKey) {
      apiKeyAssertionPool?.delete?.(assertionPoolKey);
    }
    if (apiKeyDigest) {
      apiKeyIdentityCache?.delete?.(apiKeyDigest);
    }
  };
  let credential;
  let credentialFromPool = false;
  try {
    if (presented.kind === "assertion") {
      credential = checkPresentedAssertion(presented.token, request, config);
    } else if (
      presented.kind === "api-key" &&
      assertionPoolKey &&
      apiKeyAssertionPool
    ) {
      // If the identity cache entry was evicted or expired, never serve stale pooled assertions;
      // drop the scope queue so the next call re-validates live against Django.
      if (!apiKeyIdentityCached && apiKeyAssertionPool.has?.(assertionPoolKey)) {
        apiKeyAssertionPool.delete?.(assertionPoolKey);
      }
      credential = await apiKeyAssertionPool.acquire(
        assertionPoolKey,
        (count) => mint({ count }),
        {
          apiKeyDigest: credentialDigest || "",
          apiKeyHash: apiKeyRevocationIds?.apiKeyHash || "",
          legacyDigest: apiKeyRevocationIds?.legacyDigest || "",
          canPool: async () => {
            if (!apiKeyRevocationTracker?.hasRedis) return false;
            const feed = await apiKeyRevocationTracker.verifyFeed();
            return Boolean(feed?.ok);
          },
          isRevoked: async (hit) => {
            if (!apiKeyRevocationTracker?.hasRedis) {
              return { revoked: false, unavailable: true };
            }
            const check = await apiKeyRevocationTracker.checkRevoked({
              apiKeyHash: apiKeyRevocationIds?.apiKeyHash || "",
              legacyDigest: apiKeyRevocationIds?.legacyDigest || "",
              apiKeyDigest: credentialDigest || "",
              mintedAt: hit?.mintedAt || 0,
            });
            if (check.revoked) {
              evictAllForApiKey();
              return { revoked: true };
            }
            if (check.unavailable) {
              return { unavailable: true };
            }
            return false;
          },
          wasRevokedSince: (mintStartedAt) => {
            if (!apiKeyRevocationTracker) return false;
            const latest = apiKeyRevocationTracker.localRevokedAtMs({
              apiKeyHash: apiKeyRevocationIds?.apiKeyHash || "",
              legacyDigest: apiKeyRevocationIds?.legacyDigest || "",
              apiKeyDigest: credentialDigest || "",
            });
            return latest > 0 && latest >= mintStartedAt;
          },
        },
      );
      credentialFromPool = Boolean(credential?.fromPool);
    } else {
      credential = await mint();
    }
    if (apiKeyDigest && credential.token) {
      setCachedApiKeyIdentity(apiKeyIdentityCache, apiKeyDigest, credential.claims, {
        apiKeyHash: apiKeyRevocationIds?.apiKeyHash || "",
        legacyDigest: apiKeyRevocationIds?.legacyDigest || "",
        credentialDigest: credentialDigest || "",
      });
      if (credentialDigest) {
        const plan =
          typeof credential.claims.plan === "string" && credential.claims.plan
            ? credential.claims.plan
            : "default";
        apiKeyPreExchangeLimiter?.rememberPlan?.(credentialDigest, plan);
      }
    }
  } finally {
    finishColdExchange?.();
  }
  if (!credential.token) {
    if (credential.status === 401) {
      evictAllForApiKey();
    } else if (assertionPoolKey) {
      apiKeyAssertionPool?.delete(assertionPoolKey);
    }
    if (preLimitedIdentity) refundDigestLimit();
    await refundPreLimit();
    return refuse(credential);
  }
  knownClaims = credential.claims;
  const closed = productWall(credential.claims);
  if (closed) {
    if (assertionPoolKey) apiKeyAssertionPool?.delete(assertionPoolKey);
    refundDigestLimit();
    await refundPreLimit();
    return refuse(closed);
  }
  // Approvals, share links, sharing and settings take a person, never a key (session-only.mjs);
  // refused before the limiter and the body, so a refused verb spends nothing.
  const humanOnly = decideSessionOnly(
    decision.route,
    credential.claims,
    sessionOnly,
  );
  if (humanOnly) {
    if (assertionPoolKey) apiKeyAssertionPool?.delete(assertionPoolKey);
    refundDigestLimit();
    await refundPreLimit();
    return refuse(humanOnly);
  }
  const refusal = await admit(credential.claims);
  if (refusal) {
    if (refusal.status === 403) {
      if (assertionPoolKey) apiKeyAssertionPool?.delete(assertionPoolKey);
      refundDigestLimit();
    }
    return refuse(refusal);
  }
  // Proven, admitted to the product and limited like any request; never read or forwarded.
  if (decision.route.hiddenBy !== undefined) return respondHidden();
  const got = await read(credential.claims);
  if (got.refusal) return refuse(got.refusal);
  try {
    // A key this gateway exchanged (from a browser token or an API key) that a slow upload has
    // aged is replaced before it is spent, so EE never sees a key about to expire (for
    // example an SDK's 1 GiB upload by API key). A presented assertion cannot be re-minted here:
    // if the upload outlived it, it is refused with the code the Future AGI client already
    // retries with a fresh key (omegaClient.js STALE_ASSERTION_CODES), instead of being sent to
    // EE expired. Streaming the body to EE is the full fix (owed).
    if (
      presented.kind === "assertion" &&
      Math.floor(Date.now() / 1000) >= credential.claims.exp
    ) {
      return respond(401, {
        error: "omega_assertion_rejected",
        reason: "expired_assertion",
        message:
          "The key expired while the upload was read. Retry with a fresh key.",
      });
    }
    const revalidateFreshCredential = (admitted, fresh) => {
      if (!fresh.token) {
        if (assertionPoolKey) apiKeyAssertionPool?.delete(assertionPoolKey);
        return fresh;
      }
      if (!sameIdentity(admitted, fresh.claims)) {
        if (assertionPoolKey) apiKeyAssertionPool?.delete(assertionPoolKey);
        return {
          status: 403,
          error: "omega_scope_mismatch",
          reason: "scope_mismatch",
          claims: admitted,
        };
      }
      knownClaims = fresh.claims;
      const reclosed = productWall(fresh.claims);
      if (reclosed) {
        if (assertionPoolKey) apiKeyAssertionPool?.delete(assertionPoolKey);
        return reclosed;
      }
      const reHumanOnly = decideSessionOnly(
        decision.route,
        fresh.claims,
        sessionOnly,
      );
      if (reHumanOnly) {
        if (assertionPoolKey) apiKeyAssertionPool?.delete(assertionPoolKey);
        return reHumanOnly;
      }
      const identity = decideIdentity(decision, fresh.claims);
      if (!identity.allowed) {
        if (assertionPoolKey) apiKeyAssertionPool?.delete(assertionPoolKey);
        return {
          status: 403,
          error:
            identity.reason === "role_below_floor"
              ? "omega_role_not_permitted"
              : "omega_scope_mismatch",
          reason: identity.reason,
        };
      }
      return null;
    };
    if (
      presented.kind !== "assertion" &&
      credential.claims.exp - Math.floor(Date.now() / 1000) < REMINT_BELOW_SECONDS
    ) {
      const admitted = credential.claims;
      credential = await mint({ count: 1 });
      credentialFromPool = false;
      const remintRefusal = revalidateFreshCredential(admitted, credential);
      if (remintRefusal) return refuse(remintRefusal);
    }
    const body = got.body;
    const sendUpstream = (cred, allowRetry) =>
      forwardToEe({
        request,
        response,
        config,
        context,
        route: decision.route,
        path: routePath,
        search: target.search,
        fetchImpl: mintAwareFetch(fetchImpl, {
          decision,
          routePath,
          manifest,
          bindings: channels,
          claims: cred.claims,
        }),
        token: cred.token,
        body,
        headers: base,
        clientIp: derivedIp,
        trackStream: lifecycle.trackStream,
        // Only retry on 401 (rejected/expired/revoked assertion); genuine 403 permission
        // denials are streamed directly to the caller without wasting a fresh exchange + retry.
        shouldRetry: allowRetry ? (status) => status === 401 : undefined,
      });
    let result = await sendUpstream(
      credential,
      Boolean(assertionPoolKey && credentialFromPool),
    );
    if (assertionPoolKey && result.status === 401) {
      evictAllForApiKey();
      if (result.retry) {
        const admitted = credential.claims;
        const fresh = await mint({ count: 1 });
        const retryRefusal = revalidateFreshCredential(admitted, fresh);
        if (retryRefusal) {
          evictAllForApiKey();
          return refuse(retryRefusal);
        }
        credential = fresh;
        credentialFromPool = false;
        result = await sendUpstream(credential, false);
        if (result.status === 401) {
          evictAllForApiKey();
        }
      }
    } else if (assertionPoolKey && result.status === 403) {
      apiKeyAssertionPool?.delete(assertionPoolKey);
    }
    if (result.error && !response.headersSent)
      respond(result.status, { error: result.error });
  } finally {
    got.release?.();
  }
}

if (
  process.argv[1] &&
  import.meta.url === pathToFileURL(process.argv[1]).href
) {
  const config = loadConfig();
  const gateway = createGateway({ config });
  // The first manifest attempt settles (bounded by its timeout) before the listeners open, so a
  // replica that can load EE's manifest takes traffic with it; one that cannot serves no Console
  // route and keeps trying every refresh interval.
  await gateway.routeManifest.ready;
  const listen = (server, port, host, name) =>
    new Promise((resolve, reject) => {
      server.once("error", reject);
      server.listen(port, host, () => {
        defaultLog({
          event: "omega-gateway.listening",
          listener: name,
          url: `http://${host}:${server.address().port}`,
          mode: config.mode,
          rateStore: gateway.rateLimiter.storeKind,
          otlp: gateway.exporter.enabled,
          trustedProxyCount: config.trustedProxies?.length ?? 0,
          trustedProxyHops: config.trustedProxyHops ?? 0,
        });
        resolve();
      });
    });
  await listen(gateway.app, config.port, config.host, "app");
  if (gateway.console)
    await listen(
      gateway.console,
      config.consoleOrigin.port,
      config.consoleOrigin.host,
      "console",
    );
  let stopping = false;
  const stop = async (signal) => {
    if (stopping) return;
    stopping = true;
    defaultLog({
      event: "omega-gateway.draining",
      signal,
      inFlight: gateway.lifecycle.inFlight(),
    });
    const outcome = await gateway.drain();
    defaultLog({ event: "omega-gateway.stopped", ...outcome });
    process.exit(0);
  };
  process.once("SIGTERM", () => stop("SIGTERM"));
  process.once("SIGINT", () => stop("SIGINT"));
}
