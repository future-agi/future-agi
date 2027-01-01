import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { loadConfig } from "../src/config.mjs";
import { compileConsoleRouteManifest } from "../src/manifest.mjs";
import { createRateLimiter } from "../src/ratelimit.mjs";
import {
  checkPolicyAgainstManifest,
  loadRoutePolicy,
} from "../src/route-policy.mjs";
import {
  cloudEnv,
  fixtureManifest,
  fixturePolicy,
  json,
  startGateway,
} from "./helpers.mjs";

const here = path.dirname(fileURLToPath(import.meta.url));
const SELFHOST_POLICY_FILE = path.join(
  here,
  "..",
  "config",
  "selfhost-route-policy.json",
);

const DEVICE_AUTH_ROUTES = [
  {
    method: "POST",
    path: "/workspace/auth/device/start",
    role: "member",
    body: "json",
    timeout: "write",
    rate: "write",
    credential: "device-auth",
  },
  {
    method: "POST",
    path: "/workspace/auth/device/poll",
    role: "member",
    body: "json",
    timeout: "write",
    rate: "write",
    credential: "device-auth",
  },
  {
    method: "POST",
    path: "/workspace/auth/token/refresh",
    role: "member",
    body: "json",
    timeout: "write",
    rate: "write",
    credential: "device-auth",
  },
  {
    method: "POST",
    path: "/workspace/auth/logout",
    role: "member",
    body: "json",
    timeout: "write",
    rate: "write",
    credential: "device-auth",
  },
];

function deviceAuthSetup() {
  const policy = fixturePolicy((raw) => ({
    ...raw,
    products: {
      ...raw.products,
      routes: [
        ...raw.products.routes,
        { prefix: "/workspace/auth", product: "console" },
      ],
    },
    rateClasses: {
      ...raw.rateClasses,
      "POST /workspace/auth/device/start": "device-auth",
      "POST /workspace/auth/device/poll": "device-auth",
      "POST /workspace/auth/token/refresh": "device-auth",
      "POST /workspace/auth/logout": "device-auth",
    },
  }));
  const manifest = fixtureManifest(
    (raw) => ({
      ...raw,
      routes: [...raw.routes, ...DEVICE_AUTH_ROUTES],
    }),
    policy,
  );
  return { policy, manifest };
}

test("admits the 4 CLI device-auth endpoints under /omega/api/v1/auth/* with derived-IP forwarding and default-deny on all other /v1/* paths", async (t) => {
  const { policy, manifest } = deviceAuthSetup();
  const { base, calls } = await startGateway(t, {
    config: loadConfig(
      cloudEnv(t, {
        OMEGA_GATEWAY_BASE_PATH: "/omega/api",
        TRUSTED_PROXY_CIDRS: "127.0.0.1/32,::1/128",
      }),
    ),
    manifest,
    routePolicy: policy,
    handler: {
      upstream: (url, init) => {
        const parsed = new URL(url);
        return json({ ok: true, forwardedPath: parsed.pathname, hasAuth: Boolean(init.headers.authorization) });
      },
    },
  });

  // 1. All 4 exact CLI device-auth paths succeed WITHOUT session exchange,
  //    forward to W2 /workspace/auth/* with single derived client IP, and forward
  //    Authorization ONLY on /logout.
  const cases = [
    {
      pub: "/omega/api/v1/auth/device/start",
      ee: "/workspace/auth/device/start",
      body: { clientName: "omega-cli" },
      headers: {
        "x-forwarded-for": "10.9.9.9, 198.51.100.11",
        authorization: "Bearer should-be-dropped-on-start",
        "x-omega-workspace": "spoofed",
      },
      expectIp: "198.51.100.11",
      expectAuth: undefined,
    },
    {
      pub: "/omega/api/v1/auth/device/poll",
      ee: "/workspace/auth/device/poll",
      body: { deviceCode: "dc_123" },
      headers: {
        "x-forwarded-for": "10.8.8.8, 198.51.100.12",
        authorization: "Bearer should-be-dropped-on-poll",
      },
      expectIp: "198.51.100.12",
      expectAuth: undefined,
    },
    {
      pub: "/omega/api/v1/auth/token/refresh",
      ee: "/workspace/auth/token/refresh",
      body: { refreshToken: "rt_abc", deviceId: "dev-1" },
      headers: {
        "x-forwarded-for": "203.0.113.42",
        authorization: "Bearer should-be-dropped-on-refresh",
      },
      expectIp: "203.0.113.42",
      expectAuth: undefined,
    },
    {
      pub: "/omega/api/v1/auth/logout",
      ee: "/workspace/auth/logout",
      body: { refreshToken: "rt_abc" },
      headers: {
        "x-forwarded-for": "203.0.113.43",
        authorization: "Bearer tui_jwt_logout_token",
      },
      expectIp: "203.0.113.43",
      expectAuth: "Bearer tui_jwt_logout_token",
    },
  ];

  for (const [idx, c] of cases.entries()) {
    const res = await fetch(`${base}${c.pub}`, {
      method: "POST",
      headers: {
        "content-type": "application/json",
        ...c.headers,
      },
      body: JSON.stringify(c.body),
    });
    assert.equal(res.status, 200, `${c.pub} status`);
    const payload = await res.json();
    assert.equal(payload.forwardedPath, c.ee);
    const up = calls.upstream[idx];
    assert.equal(up.init.headers["x-forwarded-for"], c.expectIp);
    assert.equal(up.init.headers["x-forwarded-for"].includes(","), false);
    assert.equal(up.init.headers.authorization, c.expectAuth);
    assert.equal(up.init.headers["x-omega-workspace"], undefined);
  }
  // Zero Django session exchanges on device-auth routes.
  assert.equal(calls.exchange.length, 0);

  // 2. Every other /v1/* path and non-POST method MUST fail closed 403 route_not_allowed!
  for (const [method, badPath] of [
    ["GET", "/omega/api/v1/auth/device/start"],
    ["POST", "/omega/api/v1/auth/device/approve"],
    ["GET", "/omega/api/v1/auth/whoami"],
    ["POST", "/omega/api/v1/chat/completions"],
    ["POST", "/omega/api/v1/billing/bundle/promo/claim"],
    ["POST", "/omega/api/v1/auth/device/start/extra"],
    ["POST", "/omega/api/v1/auth/token/refresh%2f.."],
  ]) {
    const res = await fetch(`${base}${badPath}`, {
      method,
      headers: method === "POST" ? { "content-type": "application/json" } : {},
      body: method === "POST" ? "{}" : undefined,
    });
    assert.equal(res.status, 403, `${method} ${badPath} must be 403`);
    const err = await res.json();
    assert.equal(err.error, "route_not_allowed");
  }
  assert.equal(calls.upstream.length, 4);
});

test("enforces per-derived-IP rate limiting before reading body on device-auth routes and isolates distinct IPs", async (t) => {
  const { policy, manifest } = deviceAuthSetup();
  let clock = 1_000_000;
  const { base, calls } = await startGateway(t, {
    config: loadConfig(
      cloudEnv(t, {
        OMEGA_GATEWAY_BASE_PATH: "/omega/api",
        TRUSTED_PROXY_CIDRS: "127.0.0.1/32,::1/128",
      }),
    ),
    manifest,
    routePolicy: policy,
    rateLimiter: createRateLimiter({ now: () => clock }),
    handler: {
      upstream: () => json({ deviceCode: "dc_ok" }),
    },
  });

  // Exhaust ip A's 30-request burst on /device/start.
  for (let i = 0; i < 30; i += 1) {
    const res = await fetch(`${base}/omega/api/v1/auth/device/start`, {
      method: "POST",
      headers: {
        "content-type": "application/json",
        "x-forwarded-for": "198.51.100.50",
      },
      body: JSON.stringify({ clientName: "omega-cli" }),
    });
    assert.equal(res.status, 200, `ip A request ${i}`);
  }

  // 31st request from ip A is throttled 429 before reaching EE.
  const throttled = await fetch(`${base}/omega/api/v1/auth/device/start`, {
    method: "POST",
    headers: {
      "content-type": "application/json",
      "x-forwarded-for": "198.51.100.50",
    },
    body: JSON.stringify({ clientName: "omega-cli" }),
  });
  assert.equal(throttled.status, 429);
  assert.equal((await throttled.json()).error, "omega_rate_limited");
  assert.equal(calls.upstream.length, 30);

  // Distinct ip B is unaffected by ip A's exhaustion.
  const otherIp = await fetch(`${base}/omega/api/v1/auth/device/start`, {
    method: "POST",
    headers: {
      "content-type": "application/json",
      "x-forwarded-for": "203.0.113.77",
    },
    body: JSON.stringify({ clientName: "omega-cli" }),
  });
  assert.equal(otherIp.status, 200);
  assert.equal(calls.upstream.length, 31);
  assert.equal(calls.upstream[30].init.headers["x-forwarded-for"], "203.0.113.77");

  // Even for ip A, /device/poll has its own per-route bucket so polling isn't starved by /start.
  const pollRes = await fetch(`${base}/omega/api/v1/auth/device/poll`, {
    method: "POST",
    headers: {
      "content-type": "application/json",
      "x-forwarded-for": "198.51.100.50",
    },
    body: JSON.stringify({ deviceCode: "dc_ok" }),
  });
  assert.equal(pollRes.status, 200);
});

test("manifest compiler rejects credential: device-auth on non-allowlisted routes and selfhost-route-policy validates cleanly", () => {
  const { policy, reason } = loadRoutePolicy(SELFHOST_POLICY_FILE);
  assert.equal(reason, undefined);
  assert.ok(policy);

  const raw = JSON.parse(fs.readFileSync(SELFHOST_POLICY_FILE, "utf8"));
  for (const id of [
    "POST /workspace/auth/device/start",
    "POST /workspace/auth/device/poll",
    "POST /workspace/auth/token/refresh",
    "POST /workspace/auth/logout",
  ]) {
    assert.equal(raw.rateClasses[id], "device-auth");
  }

  // Valid 4 device-auth routes pass manifest compilation + selfhost policy check.
  const baseManifest = {
    schemaVersion: "console-route-manifest/v1",
    about: "device-auth selfhost validation test",
    params: {},
    scopeParams: {},
    classes: {
      role: ["member", "admin", "owner"],
      body: ["none", "json"],
      timeout: ["read", "write"],
      rate: ["read", "write"],
    },
    hidden: {},
    routes: DEVICE_AUTH_ROUTES,
    eeOnly: [],
  };
  const validManifest = compileConsoleRouteManifest(baseManifest, {
    triggerSignatureRoutes: policy.triggerSignature,
  });
  checkPolicyAgainstManifest(policy, validManifest);

  // Any other route claiming credential: "device-auth" MUST fail manifest compilation.
  assert.throws(
    () =>
      compileConsoleRouteManifest(
        {
          ...baseManifest,
          routes: [
            ...DEVICE_AUTH_ROUTES,
            {
              method: "POST",
              path: "/workspace/credentials",
              role: "member",
              body: "json",
              timeout: "write",
              rate: "write",
              credential: "device-auth",
            },
          ],
        },
        { triggerSignatureRoutes: policy.triggerSignature },
      ),
    /cannot use device-auth credentials/,
  );
});
