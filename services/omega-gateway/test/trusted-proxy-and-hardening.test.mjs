// Security hardening tests covering trusted proxy CIDRs, per-trigger buckets,
// pre-exchange rate limit, humanOnly manifest & selfhost sessionOnly edge wall,
// /readyz manifest cooldown & 503, query credential stripping, server-owned
// request IDs, EE CSP/nosniff preservation, and cloud-mode rediss:// & issuer enforcement.
import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { randomBytes } from "node:crypto";
import { fileURLToPath } from "node:url";
import { loadConfig } from "../src/config.mjs";
import { createGateway } from "../src/server.mjs";
import {
  isIpInCidrs,
  normalizeIp,
  parseTrustedProxies,
  resolveClientIp,
} from "../src/client-ip.mjs";
import { compileConsoleRouteManifest } from "../src/manifest.mjs";
import { createManifestSource } from "../src/manifest-source.mjs";
import { createRateLimiter, RATE_CLASSES } from "../src/ratelimit.mjs";
import { loadRoutePolicy } from "../src/route-policy.mjs";
import { upstreamUrl } from "../src/upstream.mjs";
import {
  cloudEnv,
  fixtureManifest,
  json,
  mintAssertion,
  mintKeyAssertion,
  startGateway,
  writeJwks,
} from "./helpers.mjs";

const here = path.dirname(fileURLToPath(import.meta.url));
const gatewayDir = path.resolve(here, "..");
const SELFHOST_POLICY_FILE = path.join(
  gatewayDir,
  "config",
  "selfhost-route-policy.json",
);
const EE_HUMAN_ONLY_FIXTURE = path.join(
  here,
  "fixtures",
  "ee-human-only-routes.fixture.json",
);

// --- Trusted proxy CIDRs & per-trigger rate-limit buckets ---

test("parseTrustedProxies and resolveClientIp enforce right-to-left CIDR matching and ignore spoofed XFF", () => {
  const cidrs = parseTrustedProxies("127.0.0.1/32, 10.0.0.0/8, ::1/128");
  assert.equal(isIpInCidrs("127.0.0.1", cidrs), true);
  assert.equal(isIpInCidrs("::ffff:127.0.0.1", cidrs), true);
  assert.equal(isIpInCidrs("10.24.3.9", cidrs), true);
  assert.equal(isIpInCidrs("198.51.100.9", cidrs), false);
  assert.equal(normalizeIp("::ffff:192.0.2.5"), "192.0.2.5");

  // Direct untrusted client cannot spoof X-Forwarded-For.
  assert.equal(
    resolveClientIp(
      {
        socket: { remoteAddress: "198.51.100.9" },
        headers: { "x-forwarded-for": "203.0.113.5" },
      },
      { trustedProxies: cidrs },
    ),
    "198.51.100.9",
  );

  // Trusted proxy appends real client; client-prepended spoofed entry is ignored.
  assert.equal(
    resolveClientIp(
      {
        socket: { remoteAddress: "::ffff:127.0.0.1" },
        headers: { "x-forwarded-for": "203.0.113.99, 198.51.100.7, 10.1.2.3" },
      },
      { trustedProxies: cidrs },
    ),
    "198.51.100.7",
  );

  // Empty trustedProxies + 0 hops ignores X-Forwarded-For completely.
  assert.equal(
    resolveClientIp(
      {
        socket: { remoteAddress: "127.0.0.1" },
        headers: { "x-forwarded-for": "198.51.100.7" },
      },
      { trustedProxies: [], trustedProxyHops: 0 },
    ),
    "127.0.0.1",
  );

  assert.throws(() => parseTrustedProxies("not-an-ip/24"), /invalid IP/);
  assert.throws(() => parseTrustedProxies("127.0.0.1/33"), /out of range/);
});

test("TRUSTED_PROXY_CIDRS and OMEGA_GATEWAY_TRUSTED_PROXIES control derived client IP for triggers and Django exchange", async (t) => {
  const { base, calls } = await startGateway(t, {
    config: loadConfig(
      cloudEnv(t, {
        TRUSTED_PROXY_CIDRS: "127.0.0.1/32,::1/128",
      }),
    ),
  });
  // Client prepends a spoofed IP, trusted loopback proxy appends real client 198.51.100.42.
  const res = await fetch(`${base}/workspace/x-fixture/alpha`, {
    headers: {
      authorization: `Bearer ${randomBytes(24).toString("hex")}`,
      "x-forwarded-for": "203.0.113.1, 198.51.100.42",
    },
  });
  assert.equal(res.status, 200);
  assert.equal(calls.exchange.length, 1);
  assert.equal(calls.exchange[0].init.headers["x-forwarded-for"], "198.51.100.42");

  // With no trusted proxy configured, rotating XFF never reaches Django and never gets new trigger buckets.
  const { base: untrustedBase, calls: untrustedCalls } = await startGateway(t, {
    config: loadConfig(cloudEnv(t)),
  });
  const res2 = await fetch(`${untrustedBase}/workspace/x-fixture/alpha`, {
    headers: {
      authorization: `Bearer ${randomBytes(24).toString("hex")}`,
      "x-forwarded-for": "198.51.100.99",
    },
  });
  assert.equal(res2.status, 200);
  assert.equal(
    untrustedCalls.exchange[0].init.headers["x-forwarded-for"],
    "127.0.0.1",
  );
});

test("per-trigger webhook buckets isolate one noisy trigger from another trigger behind a shared proxy", async (t) => {
  let clock = 1_000_000;
  const { base } = await startGateway(t, {
    config: loadConfig(cloudEnv(t)),
    rateLimiter: createRateLimiter({ now: () => clock }),
  });
  // Exhaust hook-a (60/min) from 127.0.0.1 even while rotating XFF.
  for (let i = 0; i < 61; i += 1) {
    const res = await fetch(`${base}/workspace/x-fixture/hooks/hook-a/events`, {
      method: "POST",
      body: "{}",
      headers: { "x-forwarded-for": `198.51.100.${i + 1}` },
    });
    assert.equal(res.status, i < 60 ? 200 : 429, `hook-a request #${i}`);
    await res.arrayBuffer();
  }
  // hook-b has its own per-trigger bucket and is NOT starved by hook-a.
  const hookB = await fetch(`${base}/workspace/x-fixture/hooks/hook-b/events`, {
    method: "POST",
    body: "{}",
  });
  assert.equal(hookB.status, 200);
});

test("two distinct clients behind a trusted loopback proxy have isolated trigger-webhook buckets", async (t) => {
  let clock = 1_500_000;
  const { base } = await startGateway(t, {
    config: loadConfig(
      cloudEnv(t, {
        OMEGA_GATEWAY_TRUSTED_PROXIES: "127.0.0.1/32,::1/128",
      }),
    ),
    rateLimiter: createRateLimiter({ now: () => clock }),
  });

  // Sender A (198.51.100.10) exhausts hook-a (60/min), even when prepending spoofed XFF IPs.
  for (let i = 0; i < 61; i += 1) {
    const res = await fetch(`${base}/workspace/x-fixture/hooks/hook-a/events`, {
      method: "POST",
      body: "{}",
      headers: {
        "x-forwarded-for": `203.0.113.${(i % 200) + 1}, 198.51.100.10`,
      },
    });
    assert.equal(res.status, i < 60 ? 200 : 429, `sender A hook-a #${i}`);
    await res.arrayBuffer();
  }

  // Sender B (198.51.100.20) arriving through the same loopback proxy is NOT blocked
  // on either the same trigger (hook-a) or another trigger (hook-b).
  const senderBSameTrigger = await fetch(
    `${base}/workspace/x-fixture/hooks/hook-a/events`,
    {
      method: "POST",
      body: "{}",
      headers: { "x-forwarded-for": "198.51.100.20" },
    },
  );
  assert.equal(senderBSameTrigger.status, 200);

  const senderBOtherTrigger = await fetch(
    `${base}/workspace/x-fixture/hooks/hook-b/events`,
    {
      method: "POST",
      body: "{}",
      headers: { "x-forwarded-for": "198.51.100.20" },
    },
  );
  assert.equal(senderBOtherTrigger.status, 200);
});

test("logs one warning when X-Forwarded-For arrives without trusted proxies configured", async (t) => {
  const logs = [];
  const { base } = await startGateway(t, {
    config: loadConfig(cloudEnv(t)),
    log: (record) => logs.push(record),
  });

  for (let i = 0; i < 3; i += 1) {
    const res = await fetch(`${base}/workspace/x-fixture/hooks/hook-a/events`, {
      method: "POST",
      body: "{}",
      headers: { "x-forwarded-for": `198.51.100.${i + 1}` },
    });
    assert.equal(res.status, 200);
    await res.arrayBuffer();
  }

  const warnings = logs.filter(
    (entry) => entry.event === "omega-gateway.untrusted-forwarded-for",
  );
  assert.equal(warnings.length, 1);
  assert.equal(warnings[0].level, "warn");
  assert.equal(warnings[0].peer, "127.0.0.1");
});

test("pre-exchange rate limit throttles failed exchanges before calling Django while refunding successful ones", async (t) => {
  let clock = 2_000_000;
  let allowExchange = false;
  const { base, calls } = await startGateway(t, {
    config: loadConfig(cloudEnv(t)),
    rateLimiter: createRateLimiter({
      now: () => clock,
      classes: {
        ...RATE_CLASSES,
        "exchange-attempt": [{ scope: "ip", capacity: 3, perSecond: 0.01 }],
      },
    }),
    handler: {
      exchange: () =>
        allowExchange
          ? json({ accessToken: mintAssertion() })
          : json({ error: "unauthorized" }, 401),
    },
  });
  const badAuth = { authorization: `Bearer ${randomBytes(24).toString("hex")}` };
  for (let i = 0; i < 3; i += 1) {
    const r = await fetch(`${base}/workspace/x-fixture/alpha`, { headers: badAuth });
    assert.equal(r.status, 401);
  }
  assert.equal(calls.exchange.length, 3);
  const blocked = await fetch(`${base}/workspace/x-fixture/alpha`, { headers: badAuth });
  assert.equal(blocked.status, 429);
  assert.equal((await blocked.json()).rateClass, "exchange-attempt");
  assert.equal(calls.exchange.length, 3, "throttled attempt must not reach Django");

  // After window refills, successful exchanges are refunded and never exhaust the 3-token bucket.
  clock += 600_000;
  allowExchange = true;
  for (let i = 0; i < 6; i += 1) {
    const ok = await fetch(`${base}/workspace/x-fixture/alpha`, { headers: badAuth });
    assert.equal(ok.status, 200, `successful exchange #${i}`);
  }
});

// --- sessionOnly parity & manifest humanOnly enforcement ---

test("selfhost-route-policy.json covers 100% of EE human-only manifest routes", () => {
  const { policy, reason } = loadRoutePolicy(SELFHOST_POLICY_FILE);
  assert.equal(reason, undefined);
  const fixture = JSON.parse(fs.readFileSync(EE_HUMAN_ONLY_FIXTURE, "utf8"));
  assert.ok(fixture.humanOnlyRoutes.length >= 27);
  const missing = fixture.humanOnlyRoutes.filter(
    (routeId) => !policy.sessionOnly.has(routeId),
  );
  assert.deepEqual(
    missing,
    [],
    `missing EE human-only routes in selfhost-route-policy.json: ${missing.join(", ")}`,
  );
});

test("manifest humanOnly:true and selfhost sessionOnly reject API-key callers at the edge on approvals and settings", async (t) => {
  const { policy } = loadRoutePolicy(SELFHOST_POLICY_FILE);
  const eeLikeManifest = compileConsoleRouteManifest(
    {
      schemaVersion: "console-route-manifest/v1",
      about: "synthetic parity manifest for humanOnly enforcement",
      params: {
        id: "[A-Za-z0-9_.-]+",
        deployment: "[A-Za-z0-9_.-]+",
      },
      scopeParams: {},
      classes: {
        role: ["viewer", "member", "admin", "owner"],
        body: ["none", "json", "bundle"],
        timeout: ["read", "write", "model", "stream"],
        rate: ["read", "write", "model-start", "public-share"],
      },
      hidden: {},
      routes: [
        {
          method: "POST",
          path: "/workspace/approvals/{id}",
          role: "member",
          body: "json",
          timeout: "write",
          rate: "write",
        },
        {
          method: "POST",
          path: "/workspace/api-keys",
          role: "admin",
          body: "json",
          timeout: "write",
          rate: "write",
        },
        {
          method: "PUT",
          path: "/workspace/tool-policy/workspace",
          role: "admin",
          body: "json",
          timeout: "write",
          rate: "write",
        },
        {
          method: "POST",
          path: "/workspace/credentials",
          role: "admin",
          body: "json",
          timeout: "write",
          rate: "write",
        },
        {
          method: "PUT",
          path: "/workspace/observe/settings",
          role: "admin",
          body: "json",
          timeout: "write",
          rate: "write",
        },
        {
          method: "PUT",
          path: "/workspace/sandboxes/settings",
          role: "admin",
          body: "json",
          timeout: "write",
          rate: "write",
        },
        {
          method: "PATCH",
          path: "/workspace/approval-settings",
          role: "admin",
          body: "json",
          timeout: "write",
          rate: "write",
        },
        {
          method: "POST",
          path: "/workspace/deployments/{deployment}/resume",
          role: "admin",
          body: "json",
          timeout: "write",
          rate: "write",
        },
        // Route marked humanOnly:true directly in the manifest, NOT listed in sessionOnly.
        {
          method: "POST",
          path: "/workspace/projects/{id}/manifest-human-only",
          role: "member",
          body: "json",
          timeout: "write",
          rate: "write",
          humanOnly: true,
        },
      ],
      eeOnly: [],
    },
    { triggerSignatureRoutes: policy.triggerSignature },
  );

  const { base, calls } = await startGateway(t, {
    config: loadConfig(cloudEnv(t)),
    manifest: eeLikeManifest,
    routePolicy: policy,
  });

  const keyAuth = {
    authorization: `Bearer ${mintKeyAssertion({ role: "admin" })}`,
    "content-type": "application/json",
  };
  for (const [method, urlPath] of [
    ["POST", "/workspace/approvals/apr_123"],
    ["POST", "/workspace/api-keys"],
    ["PUT", "/workspace/tool-policy/workspace"],
    ["POST", "/workspace/credentials"],
    ["PUT", "/workspace/observe/settings"],
    ["PUT", "/workspace/sandboxes/settings"],
    ["PATCH", "/workspace/approval-settings"],
    ["POST", "/workspace/deployments/dep_1/resume"],
    ["POST", "/workspace/projects/proj_1/manifest-human-only"],
  ]) {
    const res = await fetch(`${base}${urlPath}`, {
      method,
      headers: keyAuth,
      body: "{}",
    });
    assert.equal(res.status, 403, `${method} ${urlPath} must reject api_key`);
    assert.equal((await res.json()).error, "omega_human_session_required");
  }
  assert.equal(calls.upstream.length, 0, "no API-key humanOnly request may reach EE");

  // A human browser session assertion is allowed on both policy and manifest humanOnly routes.
  const sessionAuth = {
    authorization: `Bearer ${mintAssertion({ role: "admin" })}`,
    "content-type": "application/json",
  };
  const okApproval = await fetch(`${base}/workspace/approvals/apr_123`, {
    method: "POST",
    headers: sessionAuth,
    body: "{}",
  });
  assert.equal(okApproval.status, 200);
  const okManifest = await fetch(
    `${base}/workspace/projects/proj_1/manifest-human-only`,
    { method: "POST", headers: sessionAuth, body: "{}" },
  );
  assert.equal(okManifest.status, 200);
  assert.equal(calls.upstream.length, 2);
});

// --- Gateway hardening: readyz, credential queries, traceparent, headers, Redis TLS ---

test("/readyz returns 503 with checks.manifest=closed when no manifest is loaded and honors refresh cooldown", async (t) => {
  let manifestFetches = 0;
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "omega-gw-readyz-"));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const secretsFile = path.join(dir, "secrets.json");
  fs.writeFileSync(
    secretsFile,
    JSON.stringify({
      schemaVersion: "omega-host-events-secrets/v1",
      keys: [{ keyId: "k1", secret: "s".repeat(48) }],
    }),
    { mode: 0o600 },
  );

  const cfg = loadConfig(
    cloudEnv(t, {
      OMEGA_HOST_EVENTS_SECRETS_FILE: secretsFile,
      OMEGA_GATEWAY_ROUTE_POLICY_FILE: SELFHOST_POLICY_FILE,
      OMEGA_GATEWAY_ROUTE_MANIFEST_MISS_COOLDOWN_MS: "5000",
    }),
  );
  const gw = createGateway({
    config: cfg,
    log: () => {},
    refusalLog: () => {},
    rateLimiter: createRateLimiter(),
    fetchImpl: async (url) => {
      const target = String(url);
      if (target.includes("session-exchange")) return json({}, 401);
      if (target.endsWith("/readyz"))
        return json({ status: "ready", ready: true }, 200);
      if (target.includes("/host/console-route-manifest")) {
        manifestFetches += 1;
        return json({ code: "signature_invalid" }, 401);
      }
      return json({ ok: true });
    },
  });
  await gw.routeManifest.ready;
  await new Promise((resolve) => gw.app.listen(0, "127.0.0.1", resolve));
  t.after(() => gw.drain(0));
  const base = `http://127.0.0.1:${gw.app.address().port}`;
  const initialFetches = manifestFetches;

  // Burst 20 unauthenticated /readyz requests: must return 503 with manifest=closed and NOT hammer EE.
  for (let i = 0; i < 20; i += 1) {
    const r = await fetch(`${base}/readyz`);
    assert.equal(r.status, 503);
    const body = await r.json();
    assert.equal(body.ready, false);
    assert.equal(body.checks.manifest, "closed");
  }
  assert.ok(
    manifestFetches - initialFetches <= 1,
    `expected <= 1 cooldown-gated manifest refresh, saw ${manifestFetches - initialFetches}`,
  );

  // Non-probe peer network sees { ready } without internal checks.
  const { base: publicBase } = await startGateway(t, {
    config: loadConfig(
      cloudEnv(t, { OMEGA_GATEWAY_PROBE_CIDRS: "10.99.0.0/16" }),
    ),
    handler: {
      probe: (url) =>
        url.includes("session-exchange")
          ? json({}, 401)
          : json({ status: "ready", ready: true }, 200),
    },
  });
  const ext = await fetch(`${publicBase}/readyz`);
  assert.equal(ext.status, 200);
  assert.deepEqual(await ext.json(), { ready: true });
});

test("?assertion=, ?jwt=, and credential-prefixed query params are refused and stripped before EE", async (t) => {
  const { base, calls } = await startGateway(t, {
    config: loadConfig(cloudEnv(t)),
  });
  const auth = { authorization: `Bearer ${mintAssertion()}` };
  for (const query of [
    "?assertion=omega_delegate_abc",
    "?jwt=eyJhbGciOiJSUzI1NiJ9.a.b",
    "?bearer=secret",
    "?session=sess_123",
    "?sessionid=sess_123",
    "?id_token=tok_123",
    "?foo=omega_delegate_secret",
    "?bar=cct_channel_secret",
  ]) {
    const res = await fetch(`${base}/workspace/x-fixture/alpha${query}`, {
      headers: auth,
    });
    assert.equal(res.status, 400, query);
    assert.equal((await res.json()).error, "credential_in_query", query);
  }
  assert.equal(calls.upstream.length, 0);

  // Defence-in-depth: upstreamUrl strips banned keys if invoked directly.
  assert.equal(
    upstreamUrl(
      "https://omega.example.test",
      "/workspace/x-fixture/alpha",
      "?ok=1&assertion=secret&jwt=tok",
    ),
    "https://omega.example.test/workspace/x-fixture/alpha?ok=1",
  );
  // Channel token preserved when explicitly allowed for a channel route.
  assert.equal(
    upstreamUrl(
      "https://omega.example.test",
      "/workspace/x-fixture/channel",
      "?token=cct_ok&jwt=bad",
      { allowChannelToken: true },
    ),
    "https://omega.example.test/workspace/x-fixture/channel?token=cct_ok",
  );
});

test("client traceparent never sets x-request-id and flags=00 cannot disable OTLP export", async (t) => {
  const exported = [];
  const { base, calls } = await startGateway(t, {
    config: loadConfig(cloudEnv(t)),
    exporter: {
      enabled: true,
      record(ctx) {
        exported.push({ sampled: ctx.sampled, requestId: ctx.requestId, traceId: ctx.traceId });
      },
      async flush() {},
      async shutdown() {},
    },
  });
  const clientTraceId = "0af7651916cd43dd8448eb211c80319c";
  const unsampled = `00-${clientTraceId}-b7ad6b7169203331-00`;
  const res = await fetch(`${base}/workspace/x-fixture/alpha`, {
    headers: {
      authorization: `Bearer ${mintAssertion()}`,
      traceparent: unsampled,
    },
  });
  assert.equal(res.status, 200);
  const reqId = res.headers.get("x-request-id");
  assert.match(reqId, /^[0-9a-f]{32}$/);
  assert.notEqual(reqId, clientTraceId, "client traceparent must never set x-request-id");
  assert.equal(calls.upstream[0].init.headers["x-request-id"], reqId);
  await new Promise((r) => setTimeout(r, 20));
  assert.equal(exported.length, 1);
  assert.equal(exported[0].sampled, true);
  assert.equal(exported[0].requestId, reqId);
});

test("proxied EE responses preserve Content-Security-Policy and enforce X-Content-Type-Options: nosniff", async (t) => {
  const csp = "default-src 'none'; sandbox";
  const { base } = await startGateway(t, {
    config: loadConfig(cloudEnv(t)),
    handler: {
      upstream: (url) =>
        url.includes("alpha")
          ? new Response(JSON.stringify({ ok: true }), {
              status: 200,
              headers: {
                "content-type": "application/json",
                "content-security-policy": csp,
                "x-content-type-options": "nosniff",
              },
            })
          : json({ ok: true }),
    },
  });
  const auth = { authorization: `Bearer ${mintAssertion()}` };
  const withCsp = await fetch(`${base}/workspace/x-fixture/alpha`, { headers: auth });
  assert.equal(withCsp.status, 200);
  assert.equal(withCsp.headers.get("content-security-policy"), csp);
  assert.equal(withCsp.headers.get("x-content-type-options"), "nosniff");

  const withoutEeHeader = await fetch(`${base}/workspace/x-fixture/platform`, { headers: auth });
  assert.equal(withoutEeHeader.status, 200);
  assert.equal(withoutEeHeader.headers.get("x-content-type-options"), "nosniff");
});

test("cloud mode requires rediss:// (unless opted out), supports Redis password file, and requires OMEGA_ASSERTION_ISSUER", (t) => {
  const jwks = writeJwks(t);
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "omega-gw-redis-pw-"));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const pwFile = path.join(dir, "redis.pw");
  fs.writeFileSync(pwFile, "super-secret-redis-pass\n", { mode: 0o600 });

  const cloudBase = {
    OMEGA_REMOTE_BASE_URL: "https://omega.example.com",
    OMEGA_SESSION_EXCHANGE_URL:
      "https://futureagi.example.com/accounts/omega/session-exchange/",
    OMEGA_ASSERTION_JWKS_FILE: jwks,
    OMEGA_ASSERTION_ISSUER: "https://futureagi.example.com/omega",
  };

  // Plaintext redis:// refused in cloud mode by default.
  assert.throws(
    () =>
      loadConfig({
        ...cloudBase,
        OMEGA_GATEWAY_RATE_LIMIT_REDIS_URL: "redis://redis.example.com:6379",
      }),
    /must use rediss:\/\//,
  );

  // Explicit opt-out allows plaintext redis:// when needed in a private mesh.
  assert.equal(
    loadConfig({
      ...cloudBase,
      OMEGA_GATEWAY_RATE_LIMIT_REDIS_URL: "redis://redis.example.com:6379",
      OMEGA_GATEWAY_ALLOW_INSECURE_REDIS_IN_CLOUD: "on",
    }).rateLimitStore.tls,
    false,
  );

  // rediss:// + password file succeeds and reads password from file.
  const tlsConfig = loadConfig({
    ...cloudBase,
    OMEGA_GATEWAY_RATE_LIMIT_REDIS_URL: "rediss://redis.example.com:6380/2",
    OMEGA_GATEWAY_RATE_LIMIT_REDIS_PASSWORD_FILE: pwFile,
  });
  assert.equal(tlsConfig.rateLimitStore.tls, true);
  assert.equal(tlsConfig.rateLimitStore.password, "super-secret-redis-pass");

  // Missing OMEGA_ASSERTION_ISSUER refused in cloud mode.
  assert.throws(
    () =>
      loadConfig({
        ...cloudBase,
        OMEGA_ASSERTION_ISSUER: "",
        OMEGA_GATEWAY_RATE_LIMIT_REDIS_URL: "rediss://redis.example.com:6380",
      }),
    /OMEGA_ASSERTION_ISSUER is required in cloud mode/,
  );
});
