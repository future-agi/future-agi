import test from "node:test";
import assert from "node:assert/strict";
import crypto from "node:crypto";
import http from "node:http";
import { loadConfig } from "../src/policy.mjs";
import { createRateLimiter, createMemoryStore } from "../src/ratelimit.mjs";
import { redactSecrets } from "../src/channel-token/redact.mjs";
import {
  SANDBOX_CHANNEL_SUBPROTOCOL,
  parseChannelSubprotocolHeader,
  validateChannelSubprotocolHeader,
} from "../src/sandbox-channel-ws.mjs";
import {
  ALL_PRODUCTS_ACTIVE,
  cloudEnv,
  fixtureManifest,
  fixturePolicy,
  json,
  mintAssertion,
  startGateway,
} from "./helpers.mjs";

const SANDBOX_BASE = (id) => `/workspace/x-fixture/sandboxes/${id}`;
const MINT_PATH = (id) => `${SANDBOX_BASE(id)}/channel/token`;
const CHANNEL_PATH = (id) => `${SANDBOX_BASE(id)}/channel`;

function sandboxChannelManifest(edit = (raw) => raw) {
  return fixtureManifest((raw) => {
    raw.params.sandbox = raw.params.id;
    raw.routes.push(
      {
        method: "POST",
        path: MINT_PATH("{sandbox}"),
        role: "member",
        body: "json",
        timeout: "write",
        rate: "write",
        credential: "channel-mint",
      },
      {
        method: "GET",
        path: CHANNEL_PATH("{sandbox}"),
        role: "member",
        body: "none",
        timeout: "stream",
        rate: "channel",
        credential: "channel",
      },
    );
    return edit(raw);
  });
}

function listen(server) {
  return new Promise((resolve) => {
    server.listen(0, "127.0.0.1", () => {
      const addr = server.address();
      resolve({ port: addr.port, url: `http://127.0.0.1:${addr.port}` });
    });
  });
}

function closeServer(server) {
  return new Promise((resolve) => {
    server.closeAllConnections?.();
    server.close(() => resolve());
  });
}

function rawUpgrade({ port, path, headers = {}, method = "GET" }) {
  return new Promise((resolve, reject) => {
    const key = crypto.randomBytes(16).toString("base64");
    const req = http.request({
      host: "127.0.0.1",
      port,
      path,
      method,
      headers: {
        Upgrade: "websocket",
        Connection: "Upgrade",
        "Sec-WebSocket-Key": key,
        "Sec-WebSocket-Version": "13",
        ...headers,
      },
    });
    req.on("upgrade", (res, socket, head) => {
      resolve({ statusCode: res.statusCode, headers: res.headers, socket, head });
    });
    req.on("response", (res) => {
      const chunks = [];
      res.on("data", (c) => chunks.push(c));
      res.on("end", () => {
        const text = Buffer.concat(chunks).toString("utf8");
        let parsed = null;
        try {
          parsed = JSON.parse(text);
        } catch {}
        resolve({
          statusCode: res.statusCode,
          headers: res.headers,
          body: text,
          json: parsed,
          socket: res.socket,
        });
      });
    });
    req.on("error", reject);
    req.end();
  });
}

function startWsUpstream(t, { onUpgrade, onRequest } = {}) {
  const sockets = new Set();
  let upgradeCount = 0;
  let lastHeaders = null;
  let lastPath = null;

  const server = http.createServer((req, res) => {
    if (onRequest) return onRequest(req, res);
    res.writeHead(404);
    res.end();
  });

  server.on("upgrade", (req, sock) => {
    upgradeCount += 1;
    lastHeaders = req.headers;
    lastPath = req.url;
    sockets.add(sock);
    sock.on("close", () => sockets.delete(sock));
    if (onUpgrade) {
      return onUpgrade(req, sock);
    }
    const accept = crypto
      .createHash("sha1")
      .update(
        `${req.headers["sec-websocket-key"]}258EAFA5-E914-47DA-95CA-C5AB0DC85B11`,
      )
      .digest("base64");
    sock.write(
      "HTTP/1.1 101 Switching Protocols\r\n" +
        "Upgrade: websocket\r\n" +
        "Connection: Upgrade\r\n" +
        `Sec-WebSocket-Accept: ${accept}\r\n` +
        `Sec-WebSocket-Protocol: ${SANDBOX_CHANNEL_SUBPROTOCOL}\r\n` +
        "Set-Cookie: internal_upstream_cookie=should-be-stripped\r\n" +
        "X-Internal-Secret: should-be-stripped\r\n\r\n",
    );
    sock.on("data", (chunk) => {
      sock.write(Buffer.concat([Buffer.from("echo:"), chunk]));
    });
  });

  return listen(server).then((addr) => {
    t.after(async () => {
      for (const s of sockets) s.destroy();
      await closeServer(server);
    });
    return {
      ...addr,
      sockets,
      get upgradeCount() {
        return upgradeCount;
      },
      get lastHeaders() {
        return lastHeaders;
      },
      get lastPath() {
        return lastPath;
      },
    };
  });
}

function mintTokenStub({ token, ttlMs = 60_000, status = 201 } = {}) {
  return (url, init) => {
    const { pathname } = new URL(url);
    const parts = pathname.split("/");
    const sandboxId = parts.at(-3);
    if (init.method === "POST" && pathname === MINT_PATH(sandboxId)) {
      return json(
        {
          channel: {
            token,
            sandboxId,
            expiresAt: new Date(Date.now() + ttlMs).toISOString(),
          },
        },
        status,
      );
    }
    return json({ ok: true });
  };
}

function wsConfig(t, upstreamUrl, envOverrides = {}, configOverrides = {}) {
  const env = cloudEnv(t, {
    OMEGA_GATEWAY_BASE_PATH: "/omega/api",
    OMEGA_ALLOWED_ORIGINS: "https://app.example.test",
    ...envOverrides,
  });
  return {
    ...loadConfig(env),
    remoteBaseUrl: upstreamUrl,
    ...configOverrides,
  };
}

test("parseChannelSubprotocolHeader requires omega.channel.v1 and exactly one valid omega.token.<token>", () => {
  const sample = ["sct", "sample", "aaaa"].join("_");
  assert.deepEqual(
    parseChannelSubprotocolHeader(`omega.channel.v1, omega.token.${sample}`),
    { ok: true, token: sample },
  );
  assert.equal(
    validateChannelSubprotocolHeader("omega.channel.v1, omega.token.abc123"),
    true,
  );
  assert.equal(validateChannelSubprotocolHeader("omega.channel.v1"), false);
  assert.equal(
    validateChannelSubprotocolHeader("omega.channel.v1, omega.token."),
    false,
  );
  assert.equal(
    validateChannelSubprotocolHeader(
      "omega.channel.v1, omega.token.one, omega.token.two",
    ),
    false,
  );
  assert.equal(validateChannelSubprotocolHeader("omega.token.abc123"), false);
  assert.equal(validateChannelSubprotocolHeader(""), false);
});

test("redactSecrets strips sct_ and omega.token.* values", () => {
  const secret = "sct_super_secret_token_99999999";
  const redacted = redactSecrets(
    `subprotocol=omega.channel.v1, omega.token.${secret} raw=${secret}`,
  );
  assert.equal(redacted.includes(secret), false);
  assert.ok(redacted.includes("omega.token.[redacted]"));
});

test("end-to-end: mint via HTTP then upgrade WS forwards Origin, strips auth & unsafe response headers, and relays frames", async (t) => {
  const token = `sct_${crypto.randomBytes(24).toString("base64url")}`;
  const up = await startWsUpstream(t);
  const config = wsConfig(t, up.url);
  const { base } = await startGateway(t, {
    config,
    manifest: sandboxChannelManifest(),
    handler: { upstream: mintTokenStub({ token }) },
  });

  // 1. Mint channel token via HTTP channel-mint route.
  const minted = await fetch(`${base}/omega/api${MINT_PATH("sbx-42")}`, {
    method: "POST",
    headers: {
      authorization: `Bearer ${mintAssertion()}`,
      "content-type": "application/json",
    },
    body: "{}",
  });
  assert.equal(minted.status, 201);

  // 2. Open WebSocket with minted token and allowed Origin.
  const port = Number(new URL(base).port);
  const res = await rawUpgrade({
    port,
    path: `/omega/api${CHANNEL_PATH("sbx-42")}`,
    headers: {
      Origin: "https://app.example.test",
      "Sec-WebSocket-Protocol": `omega.channel.v1, omega.token.${token}`,
      Cookie: "session=secret",
    },
  });
  assert.equal(res.statusCode, 101);
  assert.equal(up.lastPath, CHANNEL_PATH("sbx-42"));
  assert.equal(up.lastHeaders.origin, "https://app.example.test");
  assert.equal(up.lastHeaders.cookie, undefined);
  assert.equal(up.lastHeaders.authorization, undefined);
  assert.equal(up.lastHeaders["x-omega-assertion"], undefined);
  assert.equal(res.headers["set-cookie"], undefined, "unsafe upstream headers filtered");
  assert.equal(res.headers["x-internal-secret"], undefined);
  assert.equal(res.headers["sec-websocket-protocol"], SANDBOX_CHANNEL_SUBPROTOCOL);

  const echoed = await new Promise((resolve) => {
    res.socket.once("data", (d) => resolve(d.toString("utf8")));
    res.socket.write("ping-frame");
  });
  assert.equal(echoed, "echo:ping-frame");
  res.socket.destroy();
});

test("fails closed on unminted/forged token, cross-sandbox token, Authorization header, query token, wrong basePath, and non-channel route", async (t) => {
  const token = `sct_${crypto.randomBytes(24).toString("base64url")}`;
  const up = await startWsUpstream(t);
  const config = wsConfig(t, up.url);
  const { base } = await startGateway(t, {
    config,
    manifest: sandboxChannelManifest(),
    handler: { upstream: mintTokenStub({ token }) },
  });
  const port = Number(new URL(base).port);

  // Mint token for sbx-1.
  const minted = await fetch(`${base}/omega/api${MINT_PATH("sbx-1")}`, {
    method: "POST",
    headers: {
      authorization: `Bearer ${mintAssertion()}`,
      "content-type": "application/json",
    },
    body: "{}",
  });
  assert.equal(minted.status, 201);

  // Forged / unminted token -> 401 unknown_channel_token.
  const forged = await rawUpgrade({
    port,
    path: `/omega/api${CHANNEL_PATH("sbx-1")}`,
    headers: {
      Origin: "https://app.example.test",
      "Sec-WebSocket-Protocol": "omega.channel.v1, omega.token.sct_forged_unminted",
    },
  });
  assert.equal(forged.statusCode, 401);
  assert.equal(forged.json?.reason, "unknown_channel_token");

  // Token minted for sbx-1 used on sbx-2 -> 404 channel_token_other_scope.
  const otherScope = await rawUpgrade({
    port,
    path: `/omega/api${CHANNEL_PATH("sbx-2")}`,
    headers: {
      Origin: "https://app.example.test",
      "Sec-WebSocket-Protocol": `omega.channel.v1, omega.token.${token}`,
    },
  });
  assert.equal(otherScope.statusCode, 404);
  assert.equal(otherScope.json?.reason, "channel_token_other_scope");

  // Authorization header on channel WS -> 401 credential_on_channel_route.
  const withAuth = await rawUpgrade({
    port,
    path: `/omega/api${CHANNEL_PATH("sbx-1")}`,
    headers: {
      Origin: "https://app.example.test",
      Authorization: `Bearer ${mintAssertion()}`,
      "Sec-WebSocket-Protocol": `omega.channel.v1, omega.token.${token}`,
    },
  });
  assert.equal(withAuth.statusCode, 401);
  assert.equal(withAuth.json?.reason, "credential_on_channel_route");

  // Query token -> 400 credential_in_query.
  const withQueryToken = await rawUpgrade({
    port,
    path: `/omega/api${CHANNEL_PATH("sbx-1")}?token=${token}`,
    headers: {
      Origin: "https://app.example.test",
      "Sec-WebSocket-Protocol": `omega.channel.v1, omega.token.${token}`,
    },
  });
  assert.equal(withQueryToken.statusCode, 400);
  assert.equal(withQueryToken.json?.error, "credential_in_query");

  // Missing basePath on app listener -> 404 (strict basePath enforcement).
  const noBase = await rawUpgrade({
    port,
    path: CHANNEL_PATH("sbx-1"),
    headers: {
      Origin: "https://app.example.test",
      "Sec-WebSocket-Protocol": `omega.channel.v1, omega.token.${token}`,
    },
  });
  assert.equal(noBase.statusCode, 404);

  // Non-channel manifest route -> 403 not_a_channel_route.
  const nonChannel = await rawUpgrade({
    port,
    path: "/omega/api/workspace/x-fixture/alpha",
    headers: {
      Origin: "https://app.example.test",
      "Sec-WebSocket-Protocol": `omega.channel.v1, omega.token.${token}`,
    },
  });
  assert.equal(nonChannel.statusCode, 403);
  assert.equal(nonChannel.json?.reason, "not_a_channel_route");

  // Unlisted route -> 403 route_not_in_manifest.
  const unlisted = await rawUpgrade({
    port,
    path: `/omega/api${SANDBOX_BASE("sbx-1")}/exec`,
    headers: {
      Origin: "https://app.example.test",
      "Sec-WebSocket-Protocol": `omega.channel.v1, omega.token.${token}`,
    },
  });
  assert.equal(unlisted.statusCode, 403);
  assert.equal(unlisted.json?.reason, "route_not_in_manifest");

  assert.equal(up.upgradeCount, 0, "no refused attempt ever reaches upstream");
});

test("enforces Origin allowlist on app listener and refuses all WS upgrades on Console listener", async (t) => {
  const token = `sct_${crypto.randomBytes(24).toString("base64url")}`;
  const up = await startWsUpstream(t);
  const config = wsConfig(t, up.url, {
    OMEGA_CONSOLE_ORIGIN: "https://console.example.test",
    OMEGA_CONSOLE_PORT: "0",
  });
  const { base, consoleBase } = await startGateway(t, {
    config,
    manifest: sandboxChannelManifest(),
    handler: { upstream: mintTokenStub({ token }) },
  });
  assert.ok(consoleBase, "console listener is enabled");

  await fetch(`${base}/omega/api${MINT_PATH("sbx-1")}`, {
    method: "POST",
    headers: {
      authorization: `Bearer ${mintAssertion()}`,
      "content-type": "application/json",
    },
    body: "{}",
  });

  // Evil origin on app listener -> 403 origin_not_allowed.
  const badOrigin = await rawUpgrade({
    port: Number(new URL(base).port),
    path: `/omega/api${CHANNEL_PATH("sbx-1")}`,
    headers: {
      Origin: "https://evil.example",
      "Sec-WebSocket-Protocol": `omega.channel.v1, omega.token.${token}`,
    },
  });
  assert.equal(badOrigin.statusCode, 403);
  assert.equal(badOrigin.json?.error, "origin_not_allowed");

  // Sandboxed iframe `Origin: null` -> 403 origin_not_allowed.
  const nullOrigin = await rawUpgrade({
    port: Number(new URL(base).port),
    path: `/omega/api${CHANNEL_PATH("sbx-1")}`,
    headers: {
      Origin: "null",
      "Sec-WebSocket-Protocol": `omega.channel.v1, omega.token.${token}`,
    },
  });
  assert.equal(nullOrigin.statusCode, 403);
  assert.equal(nullOrigin.json?.error, "origin_not_allowed");

  // Console listener refuses WS upgrade outright -> 403 console_upgrade_not_allowed.
  const consoleUpgrade = await rawUpgrade({
    port: Number(new URL(consoleBase).port),
    path: `/omega/api${CHANNEL_PATH("sbx-1")}`,
    headers: {
      Origin: "https://console.example.test",
      "Sec-WebSocket-Protocol": `omega.channel.v1, omega.token.${token}`,
    },
  });
  assert.equal(consoleUpgrade.statusCode, 403);
  assert.equal(consoleUpgrade.json?.reason, "console_upgrade_not_allowed");
  assert.equal(up.upgradeCount, 0, "neither evil origin nor console listener reached upstream");
});

test("enforces role floor, product wall, and rate limit on WS upgrade", async (t) => {
  const token = `sct_${crypto.randomBytes(24).toString("base64url")}`;
  const up = await startWsUpstream(t);
  const config = wsConfig(t, up.url);

  // 1. Role floor: channel route requires admin, minting user is member -> 403 omega_role_not_permitted.
  {
    const adminChannelManifest = sandboxChannelManifest((raw) => {
      const wsRoute = raw.routes.find((r) => r.path === CHANNEL_PATH("{sandbox}"));
      wsRoute.role = "admin";
      return raw;
    });
    const { base } = await startGateway(t, {
      config,
      manifest: adminChannelManifest,
      handler: { upstream: mintTokenStub({ token }) },
    });
    await fetch(`${base}/omega/api${MINT_PATH("sbx-1")}`, {
      method: "POST",
      headers: {
        authorization: `Bearer ${mintAssertion({ role: "member" })}`,
        "content-type": "application/json",
      },
      body: "{}",
    });
    const res = await rawUpgrade({
      port: Number(new URL(base).port),
      path: `/omega/api${CHANNEL_PATH("sbx-1")}`,
      headers: {
        Origin: "https://app.example.test",
        "Sec-WebSocket-Protocol": `omega.channel.v1, omega.token.${token}`,
      },
    });
    assert.equal(res.statusCode, 403);
    assert.equal(res.json?.error, "omega_role_not_permitted");
  }

  // 2. Product wall: dark product blocks mint (404), paused product on WS path blocks upgrade (503).
  {
    const policy = fixturePolicy();
    const { base: pausedBase } = await startGateway(t, {
      config,
      manifest: sandboxChannelManifest(),
      routeProducts: policy.products,
      handler: { upstream: mintTokenStub({ token }) },
    });
    const { sandboxes: _dark, ...withoutSandboxes } = ALL_PRODUCTS_ACTIVE;
    const mintDark = await fetch(`${pausedBase}/omega/api${MINT_PATH("sbx-1")}`, {
      method: "POST",
      headers: {
        authorization: `Bearer ${mintAssertion({
          products: withoutSandboxes,
        })}`,
        "content-type": "application/json",
      },
      body: "{}",
    });
    assert.equal(mintDark.status, 404, "mint itself is blocked when product is dark");

    const wsSplitPolicy = fixturePolicy((raw) => {
      raw.products.routes.push(
        { prefix: "/workspace/x-fixture/sandboxes/sbx-1/channel/token", product: "sandboxes" },
        { prefix: "/workspace/x-fixture/sandboxes/sbx-1/channel", product: "deployments" },
      );
      return raw;
    });
    const { base: splitBase } = await startGateway(t, {
      config,
      manifest: sandboxChannelManifest(),
      routeProducts: wsSplitPolicy.products,
      handler: { upstream: mintTokenStub({ token }) },
    });
    const okMint = await fetch(`${splitBase}/omega/api${MINT_PATH("sbx-1")}`, {
      method: "POST",
      headers: {
        authorization: `Bearer ${mintAssertion({
          products: { ...ALL_PRODUCTS_ACTIVE, sandboxes: "active", deployments: "paused" },
        })}`,
        "content-type": "application/json",
      },
      body: "{}",
    });
    assert.equal(okMint.status, 201);
    const wsPausedRes = await rawUpgrade({
      port: Number(new URL(splitBase).port),
      path: `/omega/api${CHANNEL_PATH("sbx-1")}`,
      headers: {
        Origin: "https://app.example.test",
        "Sec-WebSocket-Protocol": `omega.channel.v1, omega.token.${token}`,
      },
    });
    assert.equal(wsPausedRes.statusCode, 503);
    assert.equal(wsPausedRes.json?.error, "product_paused");

    const tokenDark = `sct_${crypto.randomBytes(24).toString("base64url")}`;
    const { base: darkWsBase } = await startGateway(t, {
      config,
      manifest: sandboxChannelManifest(),
      routeProducts: wsSplitPolicy.products,
      handler: { upstream: mintTokenStub({ token: tokenDark }) },
    });
    const { deployments: _darkDep, ...withoutDeployments } = ALL_PRODUCTS_ACTIVE;
    const mintForDarkWs = await fetch(`${darkWsBase}/omega/api${MINT_PATH("sbx-1")}`, {
      method: "POST",
      headers: {
        authorization: `Bearer ${mintAssertion({
          products: withoutDeployments,
        })}`,
        "content-type": "application/json",
      },
      body: "{}",
    });
    assert.equal(mintForDarkWs.status, 201);
    const wsDarkRes = await rawUpgrade({
      port: Number(new URL(darkWsBase).port),
      path: `/omega/api${CHANNEL_PATH("sbx-1")}`,
      headers: {
        Origin: "https://app.example.test",
        "Sec-WebSocket-Protocol": `omega.channel.v1, omega.token.${tokenDark}`,
      },
    });
    assert.equal(wsDarkRes.statusCode, 404);
    assert.equal(wsDarkRes.json?.error, "product_not_admitted");
  }

  // 3. Rate limit: custom limiter with channel burst 1 -> second upgrade gets 429 + retry-after.
  {
    const tightLimiter = createRateLimiter({
      store: createMemoryStore(),
      classes: {
        write: [{ scope: "user", capacity: 10, perSecond: 10 }],
        channel: [{ scope: "user", capacity: 1, perSecond: 0.01 }],
      },
    });
    t.after(() => tightLimiter.close());
    const { base } = await startGateway(t, {
      config,
      manifest: sandboxChannelManifest(),
      rateLimiter: tightLimiter,
      handler: { upstream: mintTokenStub({ token }) },
    });
    await fetch(`${base}/omega/api${MINT_PATH("sbx-1")}`, {
      method: "POST",
      headers: {
        authorization: `Bearer ${mintAssertion()}`,
        "content-type": "application/json",
      },
      body: "{}",
    });
    const port = Number(new URL(base).port);
    const first = await rawUpgrade({
      port,
      path: `/omega/api${CHANNEL_PATH("sbx-1")}`,
      headers: {
        Origin: "https://app.example.test",
        "Sec-WebSocket-Protocol": `omega.channel.v1, omega.token.${token}`,
      },
    });
    assert.equal(first.statusCode, 101);
    first.socket.destroy();

    const second = await rawUpgrade({
      port,
      path: `/omega/api${CHANNEL_PATH("sbx-1")}`,
      headers: {
        Origin: "https://app.example.test",
        "Sec-WebSocket-Protocol": `omega.channel.v1, omega.token.${token}`,
      },
    });
    assert.equal(second.statusCode, 429);
    assert.equal(second.json?.error, "omega_rate_limited");
    assert.ok(second.headers["retry-after"]);
  }
});

test("enforces handshake timeout (504) and forgets binding when upstream refuses 401", async (t) => {
  // 1. Handshake timeout: upstream never answers upgrade -> 504 gateway_timeout.
  {
    const token = `sct_${crypto.randomBytes(24).toString("base64url")}`;
    const hanging = await startWsUpstream(t, {
      onUpgrade: () => {
        // Intentionally never reply to simulate a stalled upstream handshake.
      },
    });
    const config = wsConfig(
      t,
      hanging.url,
      {},
      { timeouts: { read: 150, write: 150, model: 150, stream: 150 } },
    );
    const { base } = await startGateway(t, {
      config,
      manifest: sandboxChannelManifest(),
      handler: { upstream: mintTokenStub({ token }) },
    });
    await fetch(`${base}/omega/api${MINT_PATH("sbx-1")}`, {
      method: "POST",
      headers: {
        authorization: `Bearer ${mintAssertion()}`,
        "content-type": "application/json",
      },
      body: "{}",
    });
    const res = await rawUpgrade({
      port: Number(new URL(base).port),
      path: `/omega/api${CHANNEL_PATH("sbx-1")}`,
      headers: {
        Origin: "https://app.example.test",
        "Sec-WebSocket-Protocol": `omega.channel.v1, omega.token.${token}`,
      },
    });
    assert.equal(res.statusCode, 504);
    assert.equal(res.json?.reason, "upstream_handshake_timeout");
  }

  // 2. Upstream HTTP 401 refusal propagates 401 and forgets binding locally.
  {
    const token = `sct_${crypto.randomBytes(24).toString("base64url")}`;
    let upstreamHits = 0;
    const refusing = await startWsUpstream(t, {
      onUpgrade: (_req, sock) => {
        upstreamHits += 1;
        const body = JSON.stringify({ error: "channel_token_invalid" });
        sock.end(
          "HTTP/1.1 401 Unauthorized\r\n" +
            "Content-Type: application/json\r\n" +
            `Content-Length: ${Buffer.byteLength(body)}\r\n` +
            "Connection: close\r\n\r\n" +
            body,
        );
      },
    });
    const config = wsConfig(t, refusing.url);
    const { base } = await startGateway(t, {
      config,
      manifest: sandboxChannelManifest(),
      handler: { upstream: mintTokenStub({ token }) },
    });
    await fetch(`${base}/omega/api${MINT_PATH("sbx-1")}`, {
      method: "POST",
      headers: {
        authorization: `Bearer ${mintAssertion()}`,
        "content-type": "application/json",
      },
      body: "{}",
    });
    const port = Number(new URL(base).port);
    const first = await rawUpgrade({
      port,
      path: `/omega/api${CHANNEL_PATH("sbx-1")}`,
      headers: {
        Origin: "https://app.example.test",
        "Sec-WebSocket-Protocol": `omega.channel.v1, omega.token.${token}`,
      },
    });
    assert.equal(first.statusCode, 401);
    assert.equal(upstreamHits, 1);

    // Second attempt must be refused locally at gateway without hitting upstream again.
    const second = await rawUpgrade({
      port,
      path: `/omega/api${CHANNEL_PATH("sbx-1")}`,
      headers: {
        Origin: "https://app.example.test",
        "Sec-WebSocket-Protocol": `omega.channel.v1, omega.token.${token}`,
      },
    });
    assert.equal(second.statusCode, 401);
    assert.equal(second.json?.reason, "unknown_channel_token");
    assert.equal(upstreamHits, 1);
  }
});

test("closes established WebSocket sockets on gateway drain and on token expiry", async (t) => {
  // 1. Gateway drain closes established WS socket with close frame and refuses new upgrades with 503.
  {
    const token = `sct_${crypto.randomBytes(24).toString("base64url")}`;
    const up = await startWsUpstream(t);
    const config = wsConfig(t, up.url);
    const { base, gateway } = await startGateway(t, {
      config,
      manifest: sandboxChannelManifest(),
      handler: { upstream: mintTokenStub({ token }) },
    });
    await fetch(`${base}/omega/api${MINT_PATH("sbx-1")}`, {
      method: "POST",
      headers: {
        authorization: `Bearer ${mintAssertion()}`,
        "content-type": "application/json",
      },
      body: "{}",
    });
    const res = await rawUpgrade({
      port: Number(new URL(base).port),
      path: `/omega/api${CHANNEL_PATH("sbx-1")}`,
      headers: {
        Origin: "https://app.example.test",
        "Sec-WebSocket-Protocol": `omega.channel.v1, omega.token.${token}`,
      },
    });
    assert.equal(res.statusCode, 101);

    const closed = new Promise((resolve) => {
      const received = [];
      res.socket.on("data", (chunk) => received.push(chunk));
      res.socket.once("close", () => resolve(Buffer.concat(received)));
    });
    const outcome = await gateway.drain(200);
    assert.ok(outcome.streamsEnded >= 1, "drain reports closing established WS socket");
    const closeBytes = await closed;
    assert.ok(closeBytes.includes(Buffer.from([0x88, 0x02, 0x03, 0xe9])));
  }

  // 2. Token expiry closes established WS socket automatically.
  {
    const token = `sct_${crypto.randomBytes(24).toString("base64url")}`;
    const up = await startWsUpstream(t);
    const config = wsConfig(t, up.url);
    const { base } = await startGateway(t, {
      config,
      manifest: sandboxChannelManifest(),
      handler: { upstream: mintTokenStub({ token, ttlMs: 250 }) },
    });
    await fetch(`${base}/omega/api${MINT_PATH("sbx-1")}`, {
      method: "POST",
      headers: {
        authorization: `Bearer ${mintAssertion()}`,
        "content-type": "application/json",
      },
      body: "{}",
    });
    const res = await rawUpgrade({
      port: Number(new URL(base).port),
      path: `/omega/api${CHANNEL_PATH("sbx-1")}`,
      headers: {
        Origin: "https://app.example.test",
        "Sec-WebSocket-Protocol": `omega.channel.v1, omega.token.${token}`,
      },
    });
    assert.equal(res.statusCode, 101);

    const closeBytes = await new Promise((resolve, reject) => {
      const received = [];
      const timer = setTimeout(
        () => reject(new Error("socket did not close after token expiry")),
        2_000,
      );
      res.socket.on("data", (chunk) => received.push(chunk));
      res.socket.once("close", () => {
        clearTimeout(timer);
        resolve(Buffer.concat(received));
      });
    });
    assert.ok(closeBytes.includes(Buffer.from([0x88, 0x02, 0x03, 0xf0])));
  }
});
