// Fail-closed WebSocket upgrade proxy for `/workspace/sandboxes/{sandbox}/channel`.
//
// Only upgrades on the exact sandbox channel path with `Sec-WebSocket-Protocol`
// carrying `omega.channel.v1` and a non-empty `omega.token.<token>` subprotocol.
// Caller cookies, Authorization headers, and spoofed X-Omega-* headers are
// stripped before forwarding to the configured Omega EE upstream.

import http from "node:http";
import https from "node:https";

export const SANDBOX_CHANNEL_SUBPROTOCOL = "omega.channel.v1";
export const SANDBOX_CHANNEL_TOKEN_PREFIX = "omega.token.";
const SANDBOX_CHANNEL_PATH_RE =
  /^\/workspace\/sandboxes\/([a-zA-Z0-9._-]{1,128})\/channel$/;

const FORWARDED_WS_HEADERS = [
  "sec-websocket-key",
  "sec-websocket-version",
  "sec-websocket-protocol",
  "sec-websocket-extensions",
];

function writeHttpError(socket, status, reason, code) {
  if (socket.destroyed || !socket.writable) return;
  const body = JSON.stringify({ error: code, message: reason });
  socket.write(
    `HTTP/1.1 ${status} ${reason}\r\n` +
      `Content-Type: application/json; charset=utf-8\r\n` +
      `Content-Length: ${Buffer.byteLength(body)}\r\n` +
      `Connection: close\r\n\r\n` +
      body,
  );
  socket.destroy();
}

export function matchSandboxChannelPath(rawUrl, basePath = "") {
  if (typeof rawUrl !== "string" || rawUrl.length === 0) return null;
  let parsed;
  try {
    parsed = new URL(rawUrl, "http://gateway.local");
  } catch {
    return null;
  }
  if (parsed.search && parsed.search.length > 0) {
    // Reject query parameters on the channel upgrade to avoid token-in-URL leakage.
    return null;
  }
  let pathname = parsed.pathname;
  const prefix =
    typeof basePath === "string" ? basePath.replace(/\/+$/, "") : "";
  if (prefix && (pathname === prefix || pathname.startsWith(`${prefix}/`))) {
    pathname = pathname.slice(prefix.length) || "/";
  }
  const match = SANDBOX_CHANNEL_PATH_RE.exec(pathname);
  if (!match) return null;
  return { sandboxId: match[1], upstreamPath: pathname };
}

export function validateChannelSubprotocolHeader(headerValue) {
  if (typeof headerValue !== "string" || headerValue.trim().length === 0) {
    return false;
  }
  const tokens = headerValue
    .split(",")
    .map((part) => part.trim())
    .filter(Boolean);
  let hasProtocol = false;
  let hasDataToken = false;
  for (const item of tokens) {
    if (item === SANDBOX_CHANNEL_SUBPROTOCOL) {
      hasProtocol = true;
    } else if (
      item.startsWith(SANDBOX_CHANNEL_TOKEN_PREFIX) &&
      item.length > SANDBOX_CHANNEL_TOKEN_PREFIX.length &&
      !/\s/.test(item)
    ) {
      hasDataToken = true;
    }
  }
  return hasProtocol && hasDataToken;
}

export function attachSandboxChannelUpgrade(
  server,
  { config, lifecycle, refusalLog } = {},
) {
  server.on("upgrade", (request, socket, head) => {
    const logRefusal = (status, reason) => {
      if (typeof refusalLog === "function") {
        refusalLog({
          method: request.method || "GET",
          path: "/workspace/sandboxes/:id/channel",
          status,
          reason,
        });
      }
    };

    if (lifecycle && typeof lifecycle.isDraining === "function" && lifecycle.isDraining()) {
      logRefusal(503, "gateway_draining");
      writeHttpError(socket, 503, "Service Unavailable", "gateway_draining");
      return;
    }

    const upgradeHeader = String(request.headers.upgrade || "").toLowerCase();
    if (upgradeHeader !== "websocket") {
      logRefusal(400, "invalid_upgrade");
      writeHttpError(socket, 400, "Bad Request", "invalid_upgrade");
      return;
    }

    const matched = matchSandboxChannelPath(request.url, config?.basePath);
    if (!matched) {
      logRefusal(404, "not_found");
      writeHttpError(socket, 404, "Not Found", "not_found");
      return;
    }

    const protoHeader = request.headers["sec-websocket-protocol"];
    if (!validateChannelSubprotocolHeader(protoHeader)) {
      logRefusal(401, "channel_token_required");
      writeHttpError(socket, 401, "Unauthorized", "channel_token_required");
      return;
    }

    if (!config?.remoteBaseUrl) {
      logRefusal(502, "upstream_not_configured");
      writeHttpError(socket, 502, "Bad Gateway", "upstream_not_configured");
      return;
    }

    let target;
    try {
      const base = new URL(config.remoteBaseUrl);
      const basePrefix = base.pathname.replace(/\/+$/, "");
      target = new URL(`${basePrefix}${matched.upstreamPath}`, base.origin);
    } catch {
      logRefusal(502, "upstream_invalid");
      writeHttpError(socket, 502, "Bad Gateway", "upstream_invalid");
      return;
    }

    const headers = {
      host: target.host,
      connection: "Upgrade",
      upgrade: "websocket",
    };
    for (const key of FORWARDED_WS_HEADERS) {
      const val = request.headers[key];
      if (typeof val === "string" && val.length > 0) {
        headers[key] = val;
      }
    }

    const transport = target.protocol === "https:" ? https : http;
    const upstreamReq = transport.request({
      protocol: target.protocol,
      hostname: target.hostname,
      port: target.port || (target.protocol === "https:" ? 443 : 80),
      path: `${target.pathname}${target.search}`,
      method: "GET",
      headers,
    });

    const cleanup = (upstreamSocket) => {
      if (upstreamSocket && !upstreamSocket.destroyed) upstreamSocket.destroy();
      if (!socket.destroyed) socket.destroy();
    };

    upstreamReq.on("upgrade", (upstreamRes, upstreamSocket, upstreamHead) => {
      if (socket.destroyed) {
        upstreamSocket.destroy();
        return;
      }
      const statusCode = upstreamRes.statusCode || 101;
      const statusMessage = upstreamRes.statusMessage || "Switching Protocols";
      let rawResponse = `HTTP/1.1 ${statusCode} ${statusMessage}\r\n`;
      for (let i = 0; i < upstreamRes.rawHeaders.length; i += 2) {
        rawResponse += `${upstreamRes.rawHeaders[i]}: ${upstreamRes.rawHeaders[i + 1]}\r\n`;
      }
      rawResponse += "\r\n";
      socket.write(rawResponse);
      if (upstreamHead && upstreamHead.length > 0) {
        socket.write(upstreamHead);
      }
      if (head && head.length > 0) {
        upstreamSocket.write(head);
      }
      upstreamSocket.pipe(socket);
      socket.pipe(upstreamSocket);

      socket.on("error", () => cleanup(upstreamSocket));
      upstreamSocket.on("error", () => cleanup(upstreamSocket));
      socket.on("close", () => cleanup(upstreamSocket));
      upstreamSocket.on("close", () => cleanup(upstreamSocket));
    });

    upstreamReq.on("response", (upstreamRes) => {
      const status = upstreamRes.statusCode || 502;
      const reason = upstreamRes.statusMessage || "Bad Gateway";
      upstreamRes.resume();
      logRefusal(status, "upstream_upgrade_refused");
      writeHttpError(socket, status, reason, "upstream_upgrade_refused");
    });

    upstreamReq.on("error", () => {
      logRefusal(502, "upstream_unreachable");
      writeHttpError(socket, 502, "Bad Gateway", "upstream_unreachable");
    });

    socket.on("close", () => {
      if (!upstreamReq.destroyed) upstreamReq.destroy();
    });

    upstreamReq.end();
  });
}
