// Manifest-governed WebSocket upgrade proxy for `credential: "channel"` routes.
//
// Enforces the same security wall as HTTP channel requests in `channel-token/serve.mjs`:
//   1. drain refusal (503) and upgrade header/target validation;
//   2. no credentials in query string and strict `config.basePath` stripping;
//   3. manifest route decision (default deny; must be a `credential: "channel"` route, not hidden);
//   4. `Origin` allowlist enforcement and forwarding to upstream;
//   5. no other credential header (`Authorization`, API key, assertion) and a single valid
//      `omega.token.<token>` subprotocol paired with `omega.channel.v1`;
//   6. channel-token binding verification (`bindings.mjs`: minted by EE through this gateway,
//      live, matching the bound path parameter scope);
//   7. session-only, role floor + scope params, product wall and rate limit on the minting claims;
//   8. upstream handshake timeout, filtered 101 response headers, binding forget on upstream 401/409,
//      and socket teardown on gateway drain or token expiry/eviction.
import http from "node:http";
import https from "node:https";
import { resolveClientIp } from "./client-ip.mjs";
import { securityHeaders } from "./console-origin.mjs";
import { decideProduct } from "./product-wall.mjs";
import { rateClassOf } from "./rate-class.mjs";
import { decideIdentity, decideRoute } from "./routes.mjs";
import { decideSessionOnly } from "./session-only.mjs";
import { startRequest } from "./trace.mjs";
import {
  bindingPrefixFor,
  boundValues,
} from "./channel-token/manifest-credential.mjs";

export const SANDBOX_CHANNEL_SUBPROTOCOL = "omega.channel.v1";
export const SANDBOX_CHANNEL_TOKEN_PREFIX = "omega.token.";

const DEFAULT_HANDSHAKE_TIMEOUT_MS = 15_000;
const TOKEN_CHAR_RE = /^[A-Za-z0-9._-]{1,256}$/;

const FORWARDED_WS_REQUEST_HEADERS = Object.freeze([
  "sec-websocket-key",
  "sec-websocket-version",
  "sec-websocket-protocol",
  "sec-websocket-extensions",
]);

const ALLOWED_WS_RESPONSE_HEADERS = new Set([
  "upgrade",
  "connection",
  "sec-websocket-accept",
  "sec-websocket-protocol",
  "sec-websocket-extensions",
]);

const QUERY_CREDENTIAL_KEYS = new Set([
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

const QUERY_CREDENTIAL_PREFIXES = Object.freeze([
  "cct_",
  "sct_",
  "omega_delegate_",
  "fi_",
]);

// RFC 6455 close frames (FIN=1, opcode=0x8, unmasked 2-byte status code).
const WS_CLOSE_GOING_AWAY = Buffer.from([0x88, 0x02, 0x03, 0xe9]); // 1001
const WS_CLOSE_POLICY_VIOLATION = Buffer.from([0x88, 0x02, 0x03, 0xf0]); // 1008

function rawTarget(request) {
  const target = request.url || "";
  if (!target.startsWith("/") || target.includes("#")) return null;
  const mark = target.indexOf("?");
  return mark === -1
    ? { path: target, search: "" }
    : { path: target.slice(0, mark), search: target.slice(mark) };
}

function routePathOf(urlPath, basePath) {
  if (!basePath) return urlPath;
  if (urlPath === basePath) return "/";
  return urlPath.startsWith(`${basePath}/`)
    ? urlPath.slice(basePath.length)
    : null;
}

function hasCredentialInQuery(search) {
  if (!search) return false;
  const params = new URLSearchParams(search);
  for (const [key, value] of params.entries()) {
    if (QUERY_CREDENTIAL_KEYS.has(key.toLowerCase())) return true;
    if (QUERY_CREDENTIAL_PREFIXES.some((prefix) => value.startsWith(prefix))) {
      return true;
    }
  }
  return false;
}

function sanitizeHeaderValue(value) {
  return String(value ?? "").replace(/[\r\n]+/g, "");
}

function writeHttpError(socket, status, bodyObj, extraHeaders = {}) {
  if (socket.destroyed || !socket.writable) return;
  const statusText = http.STATUS_CODES[status] || "Error";
  const body = JSON.stringify(bodyObj);
  const lines = [
    `HTTP/1.1 ${status} ${statusText}`,
    "content-type: application/json; charset=utf-8",
    "cache-control: no-store",
    "x-content-type-options: nosniff",
    `content-length: ${Buffer.byteLength(body)}`,
    "connection: close",
  ];
  for (const [name, value] of Object.entries(extraHeaders)) {
    if (value !== undefined) {
      lines.push(`${sanitizeHeaderValue(name)}: ${sanitizeHeaderValue(value)}`);
    }
  }
  socket.end(`${lines.join("\r\n")}\r\n\r\n${body}`, () => {
    if (!socket.destroyed) socket.destroy();
  });
}

function writeFilteredUpgradeResponse(socket, upstreamRes, requestId) {
  const statusCode = upstreamRes.statusCode || 101;
  const statusMessage = sanitizeHeaderValue(
    upstreamRes.statusMessage || "Switching Protocols",
  );
  const lines = [`HTTP/1.1 ${statusCode} ${statusMessage}`];
  const rawHeaders = upstreamRes.rawHeaders || [];
  for (let i = 0; i < rawHeaders.length; i += 2) {
    const name = rawHeaders[i];
    const value = rawHeaders[i + 1];
    if (!name || !ALLOWED_WS_RESPONSE_HEADERS.has(name.toLowerCase())) continue;
    lines.push(`${sanitizeHeaderValue(name)}: ${sanitizeHeaderValue(value)}`);
  }
  if (requestId) {
    lines.push(`x-request-id: ${sanitizeHeaderValue(requestId)}`);
  }
  socket.write(`${lines.join("\r\n")}\r\n\r\n`);
}

/**
 * Parse and validate `Sec-WebSocket-Protocol` for channel upgrades.
 * Requires `omega.channel.v1` and exactly one valid `omega.token.<token>`.
 */
export function parseChannelSubprotocolHeader(headerValue) {
  if (typeof headerValue !== "string" || !headerValue.trim()) {
    return { ok: false, reason: "channel_token_required" };
  }
  const items = headerValue
    .split(",")
    .map((s) => s.trim())
    .filter(Boolean);
  let hasProtocol = false;
  const tokens = [];
  for (const item of items) {
    if (item === SANDBOX_CHANNEL_SUBPROTOCOL) {
      hasProtocol = true;
    } else if (item.startsWith(SANDBOX_CHANNEL_TOKEN_PREFIX)) {
      const token = item.slice(SANDBOX_CHANNEL_TOKEN_PREFIX.length);
      if (!TOKEN_CHAR_RE.test(token)) {
        return { ok: false, reason: "malformed_channel_token" };
      }
      tokens.push(token);
    }
  }
  if (!hasProtocol) {
    return { ok: false, reason: "channel_subprotocol_required" };
  }
  if (tokens.length === 0) {
    return { ok: false, reason: "channel_token_required" };
  }
  if (tokens.length !== 1) {
    return { ok: false, reason: "malformed_channel_token" };
  }
  return { ok: true, token: tokens[0] };
}

/** Boolean helper for `Sec-WebSocket-Protocol` shape checks. */
export function validateChannelSubprotocolHeader(headerValue) {
  return parseChannelSubprotocolHeader(headerValue).ok;
}

/**
 * Refuse all WebSocket upgrades on the Console-origin listener (fail-closed).
 */
export function attachConsoleUpgradeRefusal(
  consoleServer,
  { config, refusalLog } = {},
) {
  consoleServer.on("upgrade", (request, socket) => {
    socket.on("error", () => {});
    const logPath = String(request.url || "/").split("?")[0];
    if (typeof refusalLog === "function") {
      refusalLog({
        method: request.method || "GET",
        path: logPath,
        status: 403,
        error: "origin_not_allowed",
        reason: "console_upgrade_not_allowed",
      });
    }
    writeHttpError(
      socket,
      403,
      {
        error: "origin_not_allowed",
        reason: "console_upgrade_not_allowed",
      },
      securityHeaders(config?.mode),
    );
  });
}

/**
 * Attach the manifest-governed WebSocket upgrade handler to the `app` listener only.
 */
export function attachSandboxChannelUpgrade(
  server,
  {
    config,
    lifecycle,
    manifestSource,
    channels,
    limiter,
    routeProducts = null,
    sessionOnly = null,
    rateClasses = {},
    refusalLog,
    handshakeTimeoutMs,
    now = () => Date.now(),
  } = {},
) {
  server.on("upgrade", (request, socket, head) => {
    socket.on("error", () => {});
    handleUpgrade({
      request,
      socket,
      head,
      config,
      lifecycle,
      manifestSource,
      channels,
      limiter,
      routeProducts,
      sessionOnly,
      rateClasses,
      refusalLog,
      handshakeTimeoutMs,
      now,
    }).catch(() => {
      if (!socket.destroyed && socket.writable) {
        writeHttpError(socket, 502, {
          error: "omega_gateway_failure",
          reason: "upgrade_failure",
        });
      } else if (!socket.destroyed) {
        socket.destroy();
      }
    });
  });
}

async function handleUpgrade({
  request,
  socket,
  head,
  config,
  lifecycle,
  manifestSource,
  channels,
  limiter,
  routeProducts,
  sessionOnly,
  rateClasses,
  refusalLog,
  handshakeTimeoutMs,
  now,
}) {
  const context = startRequest(request, { listener: "app" });
  const verified = Boolean(config?.assertionPublicKeys);
  const logPath = String(request.url || "/").split("?")[0];
  let knownClaims;

  const refuse = ({
    status,
    error,
    reason,
    retryAfterSeconds,
    extraHeaders = {},
  }) => {
    if (typeof refusalLog === "function") {
      refusalLog({
        method: request.method || "GET",
        path: logPath,
        status,
        error,
        reason,
        claims: knownClaims,
        verified,
      });
    }
    const headers = {
      "x-request-id": context.requestId,
      ...(retryAfterSeconds
        ? { "retry-after": String(retryAfterSeconds) }
        : {}),
      ...extraHeaders,
    };
    const body = {
      error,
      ...(reason ? { reason } : {}),
      requestId: context.requestId,
    };
    writeHttpError(socket, status, body, headers);
  };

  // 1. Drain check (lifecycle.draining is a boolean getter).
  if (lifecycle?.draining) {
    return refuse({
      status: 503,
      error: "omega_gateway_draining",
      reason: "gateway_draining",
      retryAfterSeconds: 1,
    });
  }

  // 2. Method & WebSocket upgrade header checks.
  if (request.method !== "GET") {
    return refuse({
      status: 405,
      error: "method_not_allowed",
      reason: "upgrade_requires_get",
    });
  }
  const upgradeHeader = String(request.headers.upgrade || "").toLowerCase();
  if (upgradeHeader !== "websocket") {
    return refuse({
      status: 400,
      error: "invalid_upgrade",
      reason: "invalid_upgrade",
    });
  }
  const wsKey = request.headers["sec-websocket-key"];
  if (typeof wsKey !== "string" || !wsKey.trim()) {
    return refuse({
      status: 400,
      error: "invalid_upgrade",
      reason: "missing_websocket_key",
    });
  }

  // 3. Origin-form target, query credential refusal, and strict basePath stripping.
  const target = rawTarget(request);
  if (!target) {
    return refuse({
      status: 400,
      error: "bad_request_target",
      reason: "bad_request_target",
    });
  }
  if (hasCredentialInQuery(target.search)) {
    return refuse({
      status: 400,
      error: "credential_in_query",
      reason: "credential_in_query",
    });
  }
  const routePath = routePathOf(target.path, config?.basePath);
  if (routePath === null) {
    return refuse({
      status: 404,
      error: "not_found",
      reason: "outside_base_path",
    });
  }

  // 4. Manifest route decision (default deny; must be a `channel` credential route).
  let manifest = manifestSource?.current?.() ?? { routes: [], params: {} };
  let decision = decideRoute("GET", routePath, manifest);
  if (
    !decision.allowed &&
    decision.reason === "route_not_in_manifest" &&
    manifestSource?.refreshOnMiss
  ) {
    const attempt = manifestSource.refreshOnMiss();
    if (attempt) {
      const reloaded =
        typeof attempt.then === "function" ? await attempt : Boolean(attempt);
      if (reloaded) {
        manifest = manifestSource.current();
        decision = decideRoute("GET", routePath, manifest);
      }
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
      return refuse({
        status: 503,
        error: "manifest_temporarily_unavailable",
        reason: mState.reason || "manifest_temporarily_unavailable",
        retryAfterSeconds: mState.retryAfterSec || 5,
      });
    }
    return refuse({
      status: 403,
      error: "route_not_allowed",
      reason: decision.reason,
    });
  }
  if (decision.route.credential !== "channel") {
    return refuse({
      status: 403,
      error: "route_not_allowed",
      reason: "not_a_channel_route",
    });
  }
  if (decision.route.hiddenBy !== undefined) {
    return refuse({
      status: 404,
      error: "not_found",
      reason: "feature_hidden",
    });
  }

  // 5. Origin allowlist check (CSWSH protection).
  const origin = request.headers.origin;
  if (origin !== undefined) {
    const allowedOrigins = Array.isArray(config?.allowedOrigins)
      ? config.allowedOrigins
      : [];
    if (!origin || !allowedOrigins.includes(origin)) {
      return refuse({
        status: 403,
        error: "origin_not_allowed",
        reason: "origin_not_allowed",
      });
    }
  }

  // 6. Channel credential & binding checks (mirrors channel-token/serve.mjs).
  if (
    request.headers.authorization !== undefined ||
    request.headers["x-api-key"] !== undefined ||
    request.headers["x-secret-key"] !== undefined ||
    request.headers["x-omega-assertion"] !== undefined
  ) {
    return refuse({
      status: 401,
      error: "channel_token_invalid",
      reason: "credential_on_channel_route",
    });
  }

  const parsedProto = parseChannelSubprotocolHeader(
    request.headers["sec-websocket-protocol"],
  );
  if (!parsedProto.ok) {
    return refuse({
      status: 401,
      error: "channel_token_invalid",
      reason: parsedProto.reason,
    });
  }
  const token = parsedProto.token;

  if (!channels || typeof channels.find !== "function") {
    return refuse({
      status: 401,
      error: "channel_token_invalid",
      reason: "unknown_channel_token",
    });
  }
  const binding = channels.find(token);
  if (binding === undefined) {
    return refuse({
      status: 401,
      error: "channel_token_invalid",
      reason: "unknown_channel_token",
    });
  }
  if (binding.expired) {
    return refuse({
      status: 401,
      error: "channel_token_invalid",
      reason: "expired_channel_token",
    });
  }

  const prefix = bindingPrefixFor(manifest, decision.route);
  const values = boundValues(binding.prefix, routePath);
  const sameScope =
    prefix === binding.prefix &&
    Object.entries(binding.bound).every(
      ([name, value]) => values[name] === value,
    );
  if (!sameScope) {
    return refuse({
      status: 404,
      error: "not_found",
      reason: "channel_token_other_scope",
    });
  }

  // 7. Authorization (sessionOnly, role floor + scope, product wall) and rate limit.
  const claims = binding.claims;
  knownClaims = claims;
  if (sessionOnly) {
    const humanOnly = decideSessionOnly(decision.route, claims, sessionOnly);
    if (humanOnly) return refuse(humanOnly);
  }
  const identity = decideIdentity(decision, claims);
  if (!identity.allowed) {
    return refuse({
      status: 403,
      error:
        identity.reason === "role_below_floor"
          ? "omega_role_not_permitted"
          : "omega_scope_mismatch",
      reason: identity.reason,
    });
  }
  // Opening an interactive channel starts new work, so paused products refuse 503 as well as dark 404.
  const product = decideProduct(routeProducts, "POST", routePath, claims, {
    verified,
  });
  if (!product.ok) {
    return refuse(product);
  }

  if (limiter && typeof limiter.take === "function") {
    const rate = rateClassOf(decision.route, rateClasses);
    const ip = resolveClientIp(request, config ?? {});
    const limit = await limiter.take(rate, {
      sub: claims?.sub,
      orgId: claims?.org_id,
      workspaceId: claims?.workspace_id,
      ip,
    });
    if (limit.unavailable) {
      return refuse({
        status: 503,
        error: "omega_rate_limit_unavailable",
        reason: "rate_store_unavailable",
        retryAfterSeconds: limit.retryAfterSeconds,
      });
    }
    if (!limit.allowed) {
      return refuse({
        status: 429,
        error: "omega_rate_limited",
        reason: "rate_limited",
        retryAfterSeconds: limit.retryAfterSeconds,
      });
    }
  }

  // Re-check drain after async awaits before dialing upstream.
  if (lifecycle?.draining) {
    return refuse({
      status: 503,
      error: "omega_gateway_draining",
      reason: "gateway_draining",
      retryAfterSeconds: 1,
    });
  }
  if (socket.destroyed) return;

  // 8. Dial upstream with handshake timeout and allowlisted headers (including Origin).
  if (!config?.remoteBaseUrl) {
    return refuse({
      status: 502,
      error: "upstream_not_configured",
      reason: "upstream_not_configured",
    });
  }
  let upstreamUrl;
  try {
    const base = new URL(config.remoteBaseUrl);
    const basePrefix = base.pathname.replace(/\/+$/, "");
    upstreamUrl = new URL(`${basePrefix}${routePath}${target.search}`, base.origin);
  } catch {
    return refuse({
      status: 502,
      error: "upstream_invalid",
      reason: "upstream_invalid",
    });
  }

  const headers = {
    ...context.outboundHeaders(),
    host: upstreamUrl.host,
    connection: "Upgrade",
    upgrade: "websocket",
  };
  for (const key of FORWARDED_WS_REQUEST_HEADERS) {
    const val = request.headers[key];
    if (typeof val === "string" && val.length > 0) {
      headers[key] = val;
    }
  }
  if (typeof origin === "string" && origin.length > 0) {
    headers.origin = origin;
  }

  const timeoutMs =
    handshakeTimeoutMs ??
    config.timeouts?.[decision.route.timeout] ??
    config.requestTimeoutMs ??
    DEFAULT_HANDSHAKE_TIMEOUT_MS;

  const transport = upstreamUrl.protocol === "https:" ? https : http;
  const upstreamReq = transport.request({
    protocol: upstreamUrl.protocol,
    hostname: upstreamUrl.hostname,
    port: upstreamUrl.port || (upstreamUrl.protocol === "https:" ? 443 : 80),
    path: `${upstreamUrl.pathname}${upstreamUrl.search}`,
    method: "GET",
    headers,
  });

  let handshakeSettled = false;
  let handshakeTimer = null;
  const clearHandshakeTimer = () => {
    if (handshakeTimer !== null) {
      clearTimeout(handshakeTimer);
      handshakeTimer = null;
    }
  };
  if (Number.isFinite(timeoutMs) && timeoutMs > 0) {
    handshakeTimer = setTimeout(() => {
      if (handshakeSettled) return;
      handshakeSettled = true;
      upstreamReq.destroy();
      refuse({
        status: 504,
        error: "gateway_timeout",
        reason: "upstream_handshake_timeout",
      });
    }, timeoutMs);
    handshakeTimer.unref?.();
  }

  upstreamReq.on("upgrade", (upstreamRes, upstreamSocket, upstreamHead) => {
    if (handshakeSettled) {
      upstreamSocket.destroy();
      return;
    }
    handshakeSettled = true;
    clearHandshakeTimer();

    if (socket.destroyed || lifecycle?.draining) {
      upstreamSocket.destroy();
      if (!socket.destroyed) {
        refuse({
          status: 503,
          error: "omega_gateway_draining",
          reason: "gateway_draining",
          retryAfterSeconds: 1,
        });
      }
      return;
    }

    writeFilteredUpgradeResponse(socket, upstreamRes, context.requestId);
    if (upstreamHead && upstreamHead.length > 0) {
      socket.write(upstreamHead);
    }
    if (head && head.length > 0) {
      upstreamSocket.write(head);
    }

    let closed = false;
    let expiryTimer = null;
    let untrackLifecycle = () => {};
    let unsubForget = () => {};

    const teardown = (closeFrame) => {
      if (closed) return;
      closed = true;
      if (expiryTimer !== null) {
        clearTimeout(expiryTimer);
        expiryTimer = null;
      }
      untrackLifecycle();
      unsubForget();
      socket.unpipe(upstreamSocket);
      upstreamSocket.unpipe(socket);
      if (closeFrame && !socket.destroyed && socket.writable) {
        try {
          socket.end(closeFrame, () => {
            if (!socket.destroyed) socket.destroy();
          });
        } catch {
          if (!socket.destroyed) socket.destroy();
        }
      } else if (!socket.destroyed) {
        socket.destroy();
      }
      if (!upstreamSocket.destroyed) upstreamSocket.destroy();
    };

    // Close on drain.
    if (lifecycle && typeof lifecycle.trackSocket === "function") {
      untrackLifecycle = lifecycle.trackSocket(() =>
        teardown(WS_CLOSE_GOING_AWAY),
      );
    }

    // Close on binding forget/eviction (e.g. session end or upstream refusal).
    if (typeof channels.onForget === "function") {
      unsubForget = channels.onForget(token, () =>
        teardown(WS_CLOSE_POLICY_VIOLATION),
      );
    }

    // Close when the token binding expires (re-checks in case it was renewed).
    const scheduleExpiry = (expiresAtMs) => {
      if (!Number.isFinite(expiresAtMs)) return;
      const delay = Math.max(0, expiresAtMs - now());
      expiryTimer = setTimeout(() => {
        expiryTimer = null;
        if (closed) return;
        const current = channels.find(token);
        if (!current || current.expired) {
          teardown(WS_CLOSE_POLICY_VIOLATION);
          return;
        }
        if (
          Number.isFinite(current.expiresAtMs) &&
          current.expiresAtMs > now()
        ) {
          scheduleExpiry(current.expiresAtMs);
        } else {
          teardown(WS_CLOSE_POLICY_VIOLATION);
        }
      }, delay);
      expiryTimer.unref?.();
    };
    scheduleExpiry(binding.expiresAtMs);

    upstreamSocket.pipe(socket);
    socket.pipe(upstreamSocket);

    socket.on("error", () => teardown());
    upstreamSocket.on("error", () => teardown());
    socket.on("close", () => teardown());
    upstreamSocket.on("close", () => teardown());
  });

  upstreamReq.on("response", (upstreamRes) => {
    if (handshakeSettled) {
      upstreamRes.resume();
      return;
    }
    handshakeSettled = true;
    clearHandshakeTimer();
    const status = upstreamRes.statusCode || 502;
    if (status === 401 || status === 409) {
      channels.forget?.(token);
    }
    upstreamRes.resume();
    refuse({
      status,
      error: "upstream_upgrade_refused",
      reason: "upstream_upgrade_refused",
    });
  });

  upstreamReq.on("error", () => {
    if (handshakeSettled) return;
    handshakeSettled = true;
    clearHandshakeTimer();
    refuse({
      status: 502,
      error: "upstream_unreachable",
      reason: "upstream_unreachable",
    });
  });

  socket.once("close", () => {
    if (!handshakeSettled) {
      handshakeSettled = true;
      clearHandshakeTimer();
      if (!upstreamReq.destroyed) upstreamReq.destroy();
    }
  });

  upstreamReq.end();
}
