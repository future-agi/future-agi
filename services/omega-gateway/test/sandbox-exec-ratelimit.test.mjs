// Agent sandbox exec/code/files rate class (`sandbox-exec`):
// Verifies that /exec, /code, and /files are no longer throttled by the 5/s interactive
// `write` bucket, sustain >= 40 concurrent exec/s per API key through the live gateway,
// return 429 with `rateClass: "sandbox-exec"` when burst is exceeded, and fail closed
// when the shared Redis store is unavailable.
import test from "node:test";
import assert from "node:assert/strict";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { loadConfig } from "../src/policy.mjs";
import {
  API_KEY_DIGEST_LIMIT_DEFAULTS,
  bucketsFor,
  createApiKeyDigestLimiter,
  createMemoryStore,
  createRateLimiter,
  FALLBACK_CLASSES,
  hashApiKeyCredential,
  RATE_CLASSES,
  rateLimitDescriptor,
  STORE_OUTAGE_RETRY_SECONDS,
} from "../src/ratelimit.mjs";
import { compileRoutePolicy, loadRoutePolicy } from "../src/route-policy.mjs";
import { rateClassOf } from "../src/rate-class.mjs";
import {
  claimsOf,
  cloudEnv,
  fixtureManifest,
  mintKeyAssertion,
  startGateway,
} from "./helpers.mjs";

const here = path.dirname(fileURLToPath(import.meta.url));
const SELFHOST_POLICY_FILE = path.join(
  here,
  "..",
  "config",
  "selfhost-route-policy.json",
);

const IDENTITY = {
  sub: "00000001-1111-4111-8111-111111111111",
  orgId: "66666666-6666-4666-8666-666666666666",
  workspaceId: "77777777-7777-4777-8777-777777777777",
  ip: "198.51.100.42",
};

const EXEC_TEMPLATE = "/workspace/x-fixture/sandboxes/{id}/exec";
const EXEC_PATH = "/workspace/x-fixture/sandboxes/sbx-1/exec";

const manifest = fixtureManifest((raw) => ({
  ...raw,
  routes: [
    ...raw.routes,
    {
      method: "POST",
      path: EXEC_TEMPLATE,
      role: "member",
      body: "json",
      timeout: "stream",
      rate: "write",
    },
  ],
}));

const routePolicy = compileRoutePolicy({
  schemaVersion: "omega-gateway-route-policy/v1",
  about: "sandbox-exec rate class test policy",
  products: {
    schemaVersion: "omega-route-products/v1",
    about: "sandbox-exec test products",
    products: ["sandboxes"],
    routes: [{ prefix: "/workspace/x-fixture/sandboxes", product: "sandboxes" }],
    whilePaused: [],
  },
  sessionOnly: [],
  rateClasses: {
    [`POST ${EXEC_TEMPLATE}`]: "sandbox-exec",
  },
  triggerSignature: [],
});

const configFor = (t) => loadConfig(cloudEnv(t));

test("sandbox-exec rate class provides agent-grade throughput and fails closed on store outage", async () => {
  assert.deepEqual(RATE_CLASSES["sandbox-exec"], [
    { scope: "user", capacity: 100, perSecond: 50 },
    { scope: "workspace", capacity: 300, perSecond: 150 },
  ]);
  assert.equal(FALLBACK_CLASSES.includes("sandbox-exec"), false);

  const broken = {
    kind: "redis",
    async take() {
      throw new Error("redis unavailable");
    },
    close() {},
  };
  const limiter = createRateLimiter({ store: broken });
  assert.deepEqual(await limiter.take("sandbox-exec", IDENTITY), {
    allowed: false,
    unavailable: true,
    retryAfterSeconds: STORE_OUTAGE_RETRY_SECONDS,
    store: "unavailable",
  });
});

test("selfhost-route-policy.json maps sandbox exec, code, and file writes to sandbox-exec", () => {
  const { policy, reason } = loadRoutePolicy(SELFHOST_POLICY_FILE);
  assert.equal(reason, undefined);
  assert.ok(policy);
  for (const id of [
    "POST /workspace/sandboxes/{sandbox}/exec",
    "POST /workspace/sandboxes/{sandbox}/code",
    "PUT /workspace/sandboxes/{sandbox}/files/{filePath}",
    "PUT /workspace/sandboxes/{sandbox}/upload/{filePath}",
    "DELETE /workspace/sandboxes/{sandbox}/files/{filePath}",
    "POST /workspace/sandboxes/{sandbox}/move",
  ]) {
    assert.equal(policy.rateClasses[id], "sandbox-exec", id);
  }
  assert.equal(
    rateClassOf(
      { method: "POST", path: "/workspace/sandboxes/{sandbox}/exec", rate: "write" },
      policy.rateClasses,
    ),
    "sandbox-exec",
  );
});

test("live gateway sustains > 40 concurrent sandbox exec/s per member without write-class 429s and enforces sandbox-exec burst cap", async (t) => {
  const { base, calls } = await startGateway(t, {
    config: configFor(t),
    manifest,
    routePolicy,
    rateLimiter: createRateLimiter({ store: createMemoryStore() }),
  });

  // Fire 60 concurrent /exec requests (6x the old 10-burst interactive write limit).
  // Under the old `write` class (5/s, burst 10), 50 of 60 failed with 429 rateClass="write"!
  const t0 = performance.now();
  const batch = await Promise.all(
    Array.from({ length: 60 }, (_, idx) => {
      const token = mintKeyAssertion({
        sub: IDENTITY.sub,
        org_id: IDENTITY.orgId,
        workspace_id: IDENTITY.workspaceId,
        role: "member",
        products: { sandboxes: "active" },
      });
      return fetch(`${base}${EXEC_PATH}`, {
        method: "POST",
        headers: {
          authorization: `Bearer ${token}`,
          "content-type": "application/json",
        },
        body: JSON.stringify({ command: "echo ok" }),
      });
    }),
  );
  const elapsedSec = (performance.now() - t0) / 1000;
  const okCount = batch.filter((res) => res.status === 200).length;
  const throughput = okCount / elapsedSec;
  assert.equal(okCount, 60, `expected all 60 execs to pass, got ${okCount}`);
  assert.equal(calls.upstream.length, 60);
  assert.ok(
    throughput >= 40,
    `expected >= 40 exec/s through live gateway, measured ${throughput.toFixed(1)}/s`,
  );

  // Confirm 429 through live gateway reports rateClass "sandbox-exec" once burst is exhausted.
  const tightClasses = {
    ...RATE_CLASSES,
    "sandbox-exec": [
      { scope: "user", capacity: 3, perSecond: 0.001 },
      { scope: "workspace", capacity: 10, perSecond: 0.001 },
    ],
  };
  const tight = await startGateway(t, {
    config: configFor(t),
    manifest,
    routePolicy,
    rateLimiter: createRateLimiter({ classes: tightClasses }),
  });
  const callExec = (idx) =>
    fetch(`${tight.base}${EXEC_PATH}`, {
      method: "POST",
      headers: {
        authorization: `Bearer ${mintKeyAssertion({
          sub: IDENTITY.sub,
          org_id: IDENTITY.orgId,
          workspace_id: IDENTITY.workspaceId,
          role: "member",
          products: { sandboxes: "active" },
        })}`,
        "content-type": "application/json",
      },
      body: JSON.stringify({ command: "echo ok" }),
    });
  for (let i = 0; i < 3; i++) assert.equal((await callExec(i)).status, 200);
  const refused = await callExec(4);
  assert.equal(refused.status, 429);
  const body = await refused.json();
  assert.equal(body.error, "omega_rate_limited");
  assert.equal(body.rateClass, "sandbox-exec");
  assert.ok(Number(refused.headers.get("retry-after")) >= 1);
  assert.equal(tight.calls.upstream.length, 3);

  // Confirm bucket math directly for the real 100-burst user bucket.
  const store = createMemoryStore();
  const buckets = bucketsFor("sandbox-exec", IDENTITY);
  const now = 9_000_000;
  for (let i = 0; i < 100; i++) {
    assert.equal((await store.take(buckets, now)).allowed, true);
  }
  const over = await store.take(buckets, now);
  assert.equal(over.allowed, false);
  assert.ok(over.retryAfterMs > 0);
});


test("429 response names rateClass, limit, and plan, and refused API-key calls skip key exchange", async (t) => {
  const config = configFor(t);
  const tightLimiter = createRateLimiter({
    store: createMemoryStore(),
    classes: {
      ...RATE_CLASSES,
      "sandbox-exec": [{ scope: "user", capacity: 2, perSecond: 0.001 }],
    },
  });
  const gateway = await startGateway(t, {
    config,
    manifest,
    routePolicy,
    rateLimiter: tightLimiter,
    handler: {
      exchange: () =>
        new Response(
          JSON.stringify({
            accessToken: mintKeyAssertion({
              sub: IDENTITY.sub,
              org_id: IDENTITY.orgId,
              workspace_id: IDENTITY.workspaceId,
              role: "member",
              products: { sandboxes: "active" },
            }),
          }),
          { status: 200, headers: { "content-type": "application/json" } },
        ),
    },
  });

  const headers = {
    "x-api-key": "test-api-key-1",
    "x-secret-key": "test-secret-key-1",
    "content-type": "application/json",
  };
  const call = () =>
    fetch(`${gateway.base}${EXEC_PATH}`, {
      method: "POST",
      headers,
      body: JSON.stringify({ command: "echo ok" }),
    });

  const r1 = await call();
  assert.equal(r1.status, 200);
  const r2 = await call();
  assert.equal(r2.status, 200);
  assert.equal(gateway.calls.exchange.length, 2);
  assert.equal(gateway.calls.upstream.length, 2);

  // Third call hits sandbox-exec 429 BEFORE key exchange is called again.
  const r3 = await call();
  assert.equal(r3.status, 429);
  assert.ok(Number(r3.headers.get("retry-after")) >= 1);
  const body = await r3.json();
  assert.equal(body.error, "omega_rate_limited");
  assert.equal(body.rateClass, "sandbox-exec");
  assert.equal(body.plan, "default");
  assert.deepEqual(body.limit, {
    scope: "user",
    perSecond: 0.001,
    burst: 2,
  });
  assert.deepEqual(rateLimitDescriptor("sandbox-exec"), {
    scope: "user",
    perSecond: 50,
    burst: 100,
  });
  assert.equal(
    gateway.calls.exchange.length,
    2,
    "refused 429 call must not pay a key exchange",
  );
  assert.equal(gateway.calls.upstream.length, 2);
});

test("concurrent first calls on one cold API key pay one key exchange and are then limited before theirs", async (t) => {
  const tightLimiter = createRateLimiter({
    store: createMemoryStore(),
    classes: {
      ...RATE_CLASSES,
      "sandbox-exec": [{ scope: "user", capacity: 2, perSecond: 0.001 }],
    },
  });
  const gateway = await startGateway(t, {
    config: configFor(t),
    manifest,
    routePolicy,
    rateLimiter: tightLimiter,
    handler: {
      exchange: async () => {
        // A slow exchange, so every call arrives while the first one is still in flight.
        await new Promise((resolve) => setTimeout(resolve, 50));
        return new Response(
          JSON.stringify({
            accessToken: mintKeyAssertion({
              sub: IDENTITY.sub,
              org_id: IDENTITY.orgId,
              workspace_id: IDENTITY.workspaceId,
              role: "member",
              products: { sandboxes: "active" },
            }),
          }),
          { status: 200, headers: { "content-type": "application/json" } },
        );
      },
    },
  });
  const responses = await Promise.all(
    Array.from({ length: 6 }, () =>
      fetch(`${gateway.base}${EXEC_PATH}`, {
        method: "POST",
        headers: {
          "x-api-key": "test-api-key-cold",
          "x-secret-key": "test-secret-key-cold",
          "content-type": "application/json",
        },
        body: JSON.stringify({ command: "echo ok" }),
      }),
    ),
  );
  const statuses = responses.map((response) => response.status).sort();
  assert.deepEqual(statuses, [200, 200, 429, 429, 429, 429]);
  assert.equal(gateway.calls.upstream.length, 2);
  // Without the shared cold exchange every one of the 6 calls paid one. Here only the first
  // call and the calls the limiter admitted do (the first call itself may be the one refused).
  assert.ok(
    gateway.calls.exchange.length <= 3,
    `refused calls paid key exchanges: ${gateway.calls.exchange.length}`,
  );
});

test("a token taken on cached API-key claims is refunded when the exchange or the fresh claims refuse the call", async (t) => {
  const tightLimiter = createRateLimiter({
    store: createMemoryStore(),
    classes: {
      ...RATE_CLASSES,
      "sandbox-exec": [{ scope: "user", capacity: 2, perSecond: 0.001 }],
    },
  });
  const keyAssertion = (sandboxes) =>
    new Response(
      JSON.stringify({
        accessToken: mintKeyAssertion({
          sub: IDENTITY.sub,
          org_id: IDENTITY.orgId,
          workspace_id: IDENTITY.workspaceId,
          role: "member",
          products: { sandboxes },
        }),
      }),
      { status: 200, headers: { "content-type": "application/json" } },
    );
  // What the key exchange answers next: the key is valid, then revoked, then its workspace's
  // sandboxes are paused, then valid again.
  let next = "active";
  const gateway = await startGateway(t, {
    config: configFor(t),
    manifest,
    routePolicy,
    rateLimiter: tightLimiter,
    handler: {
      exchange: () =>
        next === "revoked"
          ? new Response(JSON.stringify({ code: "invalid_api_key" }), {
              status: 401,
              headers: { "content-type": "application/json" },
            })
          : keyAssertion(next),
    },
  });
  const call = () =>
    fetch(`${gateway.base}${EXEC_PATH}`, {
      method: "POST",
      headers: {
        "x-api-key": "test-api-key-refund",
        "x-secret-key": "test-secret-key-refund",
        "content-type": "application/json",
      },
      body: JSON.stringify({ command: "echo ok" }),
    });

  // Spends one of the two tokens and caches the key's claims.
  assert.equal((await call()).status, 200);
  // The cached claims admit the call, so it is pre-limited; the exchange then refuses it.
  next = "revoked";
  assert.equal((await call()).status, 401);
  // The cached claims still admit; the fresh claims close the product to new work.
  next = "paused";
  assert.equal((await call()).status, 503);
  // Both refused calls gave their token back, so one token is left for this call...
  next = "active";
  assert.equal((await call()).status, 200);
  // ...and none after it.
  assert.equal((await call()).status, 429);
  assert.equal(gateway.calls.upstream.length, 2);
});

test("a key back after more than 5 idle minutes is limited before its key exchange, and a token taken for an identity the exchange no longer returns is refunded", async (t) => {
  t.mock.timers.enable({ apis: ["Date"], now: Date.now() });
  const OTHER_SUB = "00000002-2222-4222-8222-222222222222";
  const store = createMemoryStore();
  const tightLimiter = createRateLimiter({
    store,
    classes: {
      ...RATE_CLASSES,
      "sandbox-exec": [{ scope: "user", capacity: 2, perSecond: 0.00001 }],
    },
  });
  let sub = IDENTITY.sub;
  const gateway = await startGateway(t, {
    config: configFor(t),
    manifest,
    routePolicy,
    rateLimiter: tightLimiter,
    handler: {
      exchange: () =>
        new Response(
          JSON.stringify({
            accessToken: mintKeyAssertion({
              sub,
              org_id: IDENTITY.orgId,
              workspace_id: IDENTITY.workspaceId,
              role: "member",
              products: { sandboxes: "active" },
            }),
          }),
          { status: 200, headers: { "content-type": "application/json" } },
        ),
    },
  });
  const call = (apiKey) =>
    fetch(`${gateway.base}${EXEC_PATH}`, {
      method: "POST",
      headers: {
        "x-api-key": apiKey,
        "x-secret-key": "test-secret-key-idle",
        "content-type": "application/json",
      },
      body: JSON.stringify({ command: "echo ok" }),
    });

  // Key B spends one of its person's two tokens, then sits idle for 10 minutes; the exchange
  // now returns another person for it (a re-pinned key).
  assert.equal((await call("test-api-key-idle-b")).status, 200);
  t.mock.timers.tick(10 * 60 * 1000);
  sub = OTHER_SUB;
  // Its cached identity takes the first person's last token before the exchange; the exchange
  // names the other person, so that token goes back and the other person's bucket pays.
  assert.equal((await call("test-api-key-idle-b")).status, 200);
  // The refunded token is there for key A, a cold key of the first person...
  sub = IDENTITY.sub;
  assert.equal((await call("test-api-key-idle-a")).status, 200);
  // ...and the bucket is now empty. Key A sits idle for 10 minutes and comes back: its call is
  // refused on the cached identity before any key exchange.
  t.mock.timers.tick(10 * 60 * 1000);
  const exchanges = gateway.calls.exchange.length;
  const refused = await call("test-api-key-idle-a");
  assert.equal(refused.status, 429);
  assert.equal((await refused.json()).rateClass, "sandbox-exec");
  assert.equal(gateway.calls.exchange.length, exchanges);
  assert.equal(gateway.calls.upstream.length, 3);
});

test("pre-exchange API-key-digest LRU limiter blocks with 429 limit/plan before cache lookup and mint, and never logs raw keys", async (t) => {
  let clock = 5_000_000;
  const digestLimiter = createApiKeyDigestLimiter({
    maxEntries: 8,
    capacity: 2,
    perSecond: 0.001,
    plan: "pro",
    now: () => clock,
  });
  let cacheLookups = 0;
  const backingCache = new Map();
  const spyCache = {
    get(key) {
      cacheLookups += 1;
      return backingCache.get(key);
    },
    set(key, value) {
      return backingCache.set(key, value);
    },
    delete(key) {
      return backingCache.delete(key);
    },
    keys() {
      return backingCache.keys();
    },
    get size() {
      return backingCache.size;
    },
  };
  const accessLogs = [];
  const refusalLogs = [];
  const gateway = await startGateway(t, {
    config: configFor(t),
    manifest,
    routePolicy,
    rateLimiter: createRateLimiter({ store: createMemoryStore() }),
    apiKeyPreExchangeLimiter: digestLimiter,
    apiKeyIdentityCache: spyCache,
    log: (line) => accessLogs.push(JSON.stringify(line)),
    refusalLog: (line) => refusalLogs.push(line),
    handler: {
      exchange: () =>
        new Response(
          JSON.stringify({
            accessToken: mintKeyAssertion({
              sub: IDENTITY.sub,
              org_id: IDENTITY.orgId,
              workspace_id: IDENTITY.workspaceId,
              role: "member",
              plan: "pro",
              products: { sandboxes: "active" },
            }),
          }),
          { status: 200, headers: { "content-type": "application/json" } },
        ),
    },
  });

  const rawApiKey = "ak_live_super_secret_key_value_12345";
  const rawSecretKey = "sk_live_super_secret_token_67890";
  const call = (workspaceHeader) =>
    fetch(`${gateway.base}${EXEC_PATH}`, {
      method: "POST",
      headers: {
        "x-api-key": rawApiKey,
        "x-secret-key": rawSecretKey,
        ...(workspaceHeader ? { "x-workspace-id": workspaceHeader } : {}),
        "content-type": "application/json",
      },
      body: JSON.stringify({ command: "echo ok" }),
    });

  assert.equal((await call()).status, 200);
  assert.equal((await call()).status, 200);
  const lookupsAfterAllowed = cacheLookups;
  const exchangesAfterAllowed = gateway.calls.exchange.length;
  assert.ok(lookupsAfterAllowed >= 2);
  assert.equal(exchangesAfterAllowed, 2);

  // Third call (even with a different x-workspace-id header) must 429 BEFORE cache lookup and mint().
  const refused = await call(IDENTITY.workspaceId);
  assert.equal(refused.status, 429);
  assert.ok(Number(refused.headers.get("retry-after")) >= 1);
  const body = await refused.json();
  assert.equal(body.error, "omega_rate_limited");
  assert.equal(body.reason, "rate_limited");
  assert.equal(body.rateClass, "api-key-exchange");
  assert.equal(body.plan, "pro");
  assert.deepEqual(body.limit, {
    scope: "api-key",
    perSecond: 0.001,
    burst: 2,
  });
  assert.equal(
    cacheLookups,
    lookupsAfterAllowed,
    "digest-limited 429 must skip apiKeyIdentityCache lookup",
  );
  assert.equal(
    gateway.calls.exchange.length,
    exchangesAfterAllowed,
    "digest-limited 429 must skip mint() session exchange",
  );

  // Verify raw API key and secret never appear in limiter, logs, or response body.
  const digest = hashApiKeyCredential(rawApiKey, rawSecretKey);
  assert.equal(digestLimiter.has(digest), true);
  assert.equal(digestLimiter.has(rawApiKey), false);
  assert.equal(digestLimiter.has(rawSecretKey), false);
  const allOutput = [
    ...accessLogs,
    ...refusalLogs,
    JSON.stringify(body),
  ].join("\n");
  assert.equal(allOutput.includes(rawApiKey), false, "raw x-api-key leaked");
  assert.equal(allOutput.includes(rawSecretKey), false, "raw x-secret-key leaked");

  // After refill, requests succeed again.
  clock += 2_000_000;
  assert.equal((await call()).status, 200);
});

test("createApiKeyDigestLimiter bounds memory via LRU eviction and retains hot or actively throttled digests", () => {
  let clock = 1_000_000;
  const limiter = createApiKeyDigestLimiter({
    maxEntries: 3,
    capacity: 2,
    perSecond: 0.001,
    now: () => clock,
  });
  const d1 = hashApiKeyCredential("k1", "s1");
  const d2 = hashApiKeyCredential("k2", "s2");
  const d3 = hashApiKeyCredential("k3", "s3");
  const d4 = hashApiKeyCredential("k4", "s4");
  const d5 = hashApiKeyCredential("k5", "s5");

  assert.equal(limiter.take(d1).allowed, true);
  assert.equal(limiter.take(d2).allowed, true);
  assert.equal(limiter.take(d3).allowed, true);
  assert.equal(limiter.size(), 3);

  // Touch d1 (consumes second token) so d2 becomes least-recently-used.
  assert.equal(limiter.take(d1).allowed, true);
  // Hammer d1 while exhausted: must stay MRU and remain throttled.
  assert.equal(limiter.take(d1).allowed, false);

  // Inserting d4 evicts LRU entry (d2), keeping d1 and d3.
  assert.equal(limiter.take(d4).allowed, true);
  assert.equal(limiter.size(), 3);
  assert.equal(limiter.has(d2), false);
  assert.equal(limiter.has(d1), true);
  assert.equal(limiter.has(d3), true);
  assert.equal(limiter.has(d4), true);
  assert.equal(limiter.take(d1).allowed, false);

  // Inserting d5 evicts d3 (next LRU), size remains capped at maxEntries=3.
  assert.equal(limiter.take(d5).allowed, true);
  assert.equal(limiter.size(), 3);
  assert.equal(limiter.has(d3), false);
  assert.equal(limiter.has(d1), true);
  assert.equal(limiter.has(d4), true);
  assert.equal(limiter.has(d5), true);

  assert.throws(() => createApiKeyDigestLimiter({ maxEntries: 0 }), RangeError);
  assert.throws(() => createApiKeyDigestLimiter({ capacity: 0 }), RangeError);
  assert.throws(() => createApiKeyDigestLimiter({ perSecond: 0 }), RangeError);
});

test("concurrent burst on cold invalid API key is capped by digest limiter before cache lookup and mint", async (t) => {
  let cacheLookups = 0;
  const backingCache = new Map();
  const spyCache = {
    get(key) {
      cacheLookups += 1;
      return backingCache.get(key);
    },
    set: (k, v) => backingCache.set(k, v),
    delete: (k) => backingCache.delete(k),
    keys: () => backingCache.keys(),
    get size() {
      return backingCache.size;
    },
  };
  const gateway = await startGateway(t, {
    config: configFor(t),
    manifest,
    routePolicy,
    rateLimiter: createRateLimiter({ store: createMemoryStore() }),
    apiKeyPreExchangeLimiter: createApiKeyDigestLimiter({
      maxEntries: 16,
      capacity: 3,
      perSecond: 0.001,
    }),
    apiKeyIdentityCache: spyCache,
    handler: {
      exchange: () =>
        new Response(JSON.stringify({ code: "invalid_api_key" }), {
          status: 401,
          headers: { "content-type": "application/json" },
        }),
    },
  });

  const responses = await Promise.all(
    Array.from({ length: 20 }, () =>
      fetch(`${gateway.base}${EXEC_PATH}`, {
        method: "POST",
        headers: {
          "x-api-key": "bad-concurrent-key",
          "x-secret-key": "bad-concurrent-secret",
          "content-type": "application/json",
        },
        body: JSON.stringify({ command: "echo ok" }),
      }),
    ),
  );
  const statuses = responses.map((r) => r.status);
  assert.equal(statuses.filter((s) => s === 401).length, 3);
  assert.equal(statuses.filter((s) => s === 429).length, 17);
  assert.ok(
    cacheLookups <= 6,
    `only the 3 admitted calls may touch cache, saw ${cacheLookups} lookups`,
  );
  assert.ok(
    gateway.calls.exchange.length <= 3,
    `17 limited calls must never reach mint(), saw ${gateway.calls.exchange.length}`,
  );
});

test("in-process mock 20-worker API-key loopback load sustains >= 25 exec/s with p50 < 500ms", async (t) => {
  const gateway = await startGateway(t, {
    config: configFor(t),
    manifest,
    routePolicy,
    rateLimiter: createRateLimiter({ store: createMemoryStore() }),
    handler: {
      exchange: () =>
        new Response(
          JSON.stringify({
            accessToken: mintKeyAssertion({
              sub: IDENTITY.sub,
              org_id: IDENTITY.orgId,
              workspace_id: IDENTITY.workspaceId,
              role: "member",
              plan: "pro",
              products: { sandboxes: "active" },
            }),
          }),
          { status: 200, headers: { "content-type": "application/json" } },
        ),
    },
  });

  const workers = 20;
  const perWorker = 5;
  const latenciesMs = [];
  const started = performance.now();
  await Promise.all(
    Array.from({ length: workers }, async () => {
      for (let i = 0; i < perWorker; i += 1) {
        const reqStart = performance.now();
        const res = await fetch(`${gateway.base}${EXEC_PATH}`, {
          method: "POST",
          headers: {
            "x-api-key": "load-test-api-key",
            "x-secret-key": "load-test-secret-key",
            "content-type": "application/json",
          },
          body: JSON.stringify({ command: "echo ok" }),
        });
        assert.equal(res.status, 200);
        await res.arrayBuffer();
        latenciesMs.push(performance.now() - reqStart);
      }
    }),
  );
  const elapsedSec = (performance.now() - started) / 1000;
  latenciesMs.sort((a, b) => a - b);
  const p50Ms = latenciesMs[Math.floor(latenciesMs.length / 2)];
  const throughput = latenciesMs.length / elapsedSec;
  assert.equal(latenciesMs.length, 100);
  assert.ok(
    throughput >= 25,
    `expected >= 25 exec/s in-process loopback, measured ${throughput.toFixed(1)}/s`,
  );
  assert.ok(
    p50Ms < 500,
    `expected p50 < 500ms in-process loopback, measured ${p50Ms.toFixed(1)}ms`,
  );
});

const bearerTokenOf = (init) => {
  const headers = init?.headers ?? {};
  const entries =
    typeof headers.entries === "function"
      ? [...headers.entries()]
      : Object.entries(headers);
  for (const [, value] of entries) {
    const match = /omega_delegate_[A-Za-z0-9_.-]+/.exec(String(value));
    if (match) return match[0];
  }
  return null;
};

test("API-key calls against a one-use-jti upstream receive a fresh unique jti per request across sequential and 20 concurrent workers", async (t) => {
  const consumedJtis = new Set();
  let replayed = 0;
  let simulateDelayMs = 0;
  const gateway = await startGateway(t, {
    config: configFor(t),
    manifest,
    routePolicy,
    rateLimiter: createRateLimiter({ store: createMemoryStore() }),
    handler: {
      exchange: async () => {
        if (simulateDelayMs > 0) {
          await new Promise((resolve) => setTimeout(resolve, simulateDelayMs));
        }
        return new Response(
          JSON.stringify({
            accessToken: mintKeyAssertion({
              sub: IDENTITY.sub,
              org_id: IDENTITY.orgId,
              workspace_id: IDENTITY.workspaceId,
              role: "member",
              plan: "pro",
              products: { sandboxes: "active" },
            }),
          }),
          { status: 200, headers: { "content-type": "application/json" } },
        );
      },
      upstream: (_url, init) => {
        const token = bearerTokenOf(init);
        if (!token) {
          return new Response(JSON.stringify({ code: "assertion_invalid" }), {
            status: 401,
            headers: { "content-type": "application/json" },
          });
        }
        const { jti } = claimsOf(token);
        if (!jti || consumedJtis.has(jti)) {
          replayed += 1;
          return new Response(JSON.stringify({ code: "assertion_replayed" }), {
            status: 401,
            headers: { "content-type": "application/json" },
          });
        }
        consumedJtis.add(jti);
        return new Response(JSON.stringify({ ok: true }), {
          status: 200,
          headers: { "content-type": "application/json" },
        });
      },
    },
  });

  // 1. 6 sequential API-key calls: every call mints and forwards a fresh single-use jti.
  const sequentialStatuses = [];
  for (let i = 0; i < 6; i += 1) {
    const res = await fetch(`${gateway.base}${EXEC_PATH}`, {
      method: "POST",
      headers: {
        "x-api-key": "one-use-seq-key",
        "x-secret-key": "one-use-seq-secret",
        "content-type": "application/json",
      },
      body: JSON.stringify({ command: "echo ok" }),
    });
    sequentialStatuses.push(res.status);
    await res.arrayBuffer();
  }
  assert.deepEqual(sequentialStatuses, [200, 200, 200, 200, 200, 200]);
  assert.equal(consumedJtis.size, 6);
  assert.equal(replayed, 0);
  assert.equal(gateway.calls.exchange.length, 6);
  assert.equal(gateway.calls.upstream.length, 6);

  // 2. 20 concurrent cold workers on one API key: cold-key identity singleflight still
  // gives every admitted worker its own fresh single-use assertion (20/20 200, 0 replays).
  simulateDelayMs = 20;
  const concurrentStatuses = await Promise.all(
    Array.from({ length: 20 }, async () => {
      const res = await fetch(`${gateway.base}${EXEC_PATH}`, {
        method: "POST",
        headers: {
          "x-api-key": "one-use-concurrent-key",
          "x-secret-key": "one-use-concurrent-secret",
          "content-type": "application/json",
        },
        body: JSON.stringify({ command: "echo ok" }),
      });
      await res.arrayBuffer();
      return res.status;
    }),
  );
  assert.deepEqual(
    concurrentStatuses,
    Array.from({ length: 20 }, () => 200),
    `expected all 20 concurrent workers to get 200 with fresh jtis, got ${JSON.stringify(concurrentStatuses)}`,
  );
  assert.equal(replayed, 0);
  assert.equal(consumedJtis.size, 26);
  assert.equal(gateway.calls.exchange.length, 26);
  assert.equal(gateway.calls.upstream.length, 26);
});

test("aligned pre-exchange digest limiter returns 429 with 0 FA exchanges even when identity cache is cold/evicted or non-key headers vary", async (t) => {
  const backingCache = new Map();
  let cacheLookups = 0;
  const spyCache = {
    get(key) {
      cacheLookups += 1;
      return backingCache.get(key);
    },
    set: (k, v) => backingCache.set(k, v),
    delete: (k) => backingCache.delete(k),
    clear: () => backingCache.clear(),
    keys: () => backingCache.keys(),
    get size() {
      return backingCache.size;
    },
  };
  const tightLimiter = createRateLimiter({
    store: createMemoryStore(),
    classes: {
      ...RATE_CLASSES,
      "sandbox-exec": [{ scope: "user", capacity: 2, perSecond: 0.001 }],
    },
  });
  const gateway = await startGateway(t, {
    config: configFor(t),
    manifest,
    routePolicy,
    rateLimiter: tightLimiter,
    apiKeyIdentityCache: spyCache,
    handler: {
      exchange: () =>
        new Response(
          JSON.stringify({
            accessToken: mintKeyAssertion({
              sub: IDENTITY.sub,
              org_id: IDENTITY.orgId,
              workspace_id: IDENTITY.workspaceId,
              role: "member",
              plan: "pro",
              products: { sandboxes: "active" },
            }),
          }),
          { status: 200, headers: { "content-type": "application/json" } },
        ),
    },
  });

  const call = (extraHeaders = {}) =>
    fetch(`${gateway.base}${EXEC_PATH}`, {
      method: "POST",
      headers: {
        "x-api-key": "parity-exhaust-key",
        "x-secret-key": "parity-exhaust-secret",
        "content-type": "application/json",
        ...extraHeaders,
      },
      body: JSON.stringify({ command: "echo ok" }),
    });

  // Exhaust the 2-token sandbox-exec limit.
  assert.equal((await call()).status, 200);
  assert.equal((await call()).status, 200);
  const exchangesBeforeExhausted = gateway.calls.exchange.length;
  assert.equal(exchangesBeforeExhausted, 2);

  // Evict the identity cache to simulate cold/evicted state.
  spyCache.clear();
  const lookupsBeforeRefused = cacheLookups;

  // Call 3 (cold/evicted cache) must 429 on sandbox-exec with 0 exchanges and 0 cache lookups.
  const r3 = await call();
  assert.equal(r3.status, 429);
  assert.ok(Number(r3.headers.get("retry-after")) >= 1);
  const body3 = await r3.json();
  assert.equal(body3.error, "omega_rate_limited");
  assert.equal(body3.rateClass, "sandbox-exec");
  assert.equal(body3.plan, "pro");
  assert.deepEqual(body3.limit, {
    scope: "user",
    perSecond: 0.001,
    burst: 2,
  });
  assert.equal(gateway.calls.exchange.length, exchangesBeforeExhausted);
  assert.equal(cacheLookups, lookupsBeforeRefused);

  // Call 4 (varying x-workspace-id and x-organization-id headers) must also 429 with 0 exchanges.
  const r4 = await call({
    "x-workspace-id": "99999999-9999-4999-8999-999999999999",
    "x-organization-id": "88888888-8888-4888-8888-888888888888",
  });
  assert.equal(r4.status, 429);
  const body4 = await r4.json();
  assert.equal(body4.rateClass, "sandbox-exec");
  assert.equal(body4.plan, "pro");
  assert.equal(gateway.calls.exchange.length, exchangesBeforeExhausted);
  assert.equal(cacheLookups, lookupsBeforeRefused);
  assert.equal(gateway.calls.upstream.length, 2);
});

test("allowed API key within its sandbox-exec limit is not double-counted across pre-exchange and identity limiters", async (t) => {
  t.mock.timers.enable({ apis: ["Date"], now: Date.now() });
  const exactLimiter = createRateLimiter({
    store: createMemoryStore(),
    classes: {
      ...RATE_CLASSES,
      "sandbox-exec": [
        { scope: "user", capacity: 50, perSecond: 50 },
        { scope: "workspace", capacity: 150, perSecond: 150 },
      ],
    },
  });
  const gateway = await startGateway(t, {
    config: configFor(t),
    manifest,
    routePolicy,
    rateLimiter: exactLimiter,
    handler: {
      exchange: () =>
        new Response(
          JSON.stringify({
            accessToken: mintKeyAssertion({
              sub: IDENTITY.sub,
              org_id: IDENTITY.orgId,
              workspace_id: IDENTITY.workspaceId,
              role: "member",
              plan: "pro",
              products: { sandboxes: "active" },
            }),
          }),
          { status: 200, headers: { "content-type": "application/json" } },
        ),
    },
  });

  const call = () =>
    fetch(`${gateway.base}${EXEC_PATH}`, {
      method: "POST",
      headers: {
        "x-api-key": "no-double-count-key",
        "x-secret-key": "no-double-count-secret",
        "content-type": "application/json",
      },
      body: JSON.stringify({ command: "echo ok" }),
    });

  // Full 50-request burst at t=0 must all succeed (not throttled at 25).
  for (let i = 0; i < 50; i += 1) {
    assert.equal((await call()).status, 200, `call ${i + 1}/50 must succeed`);
  }
  assert.equal(gateway.calls.exchange.length, 50);

  // 51st call at t=0 hits 429 with 0 extra exchanges.
  const over = await call();
  assert.equal(over.status, 429);
  assert.equal((await over.json()).rateClass, "sandbox-exec");
  assert.equal(gateway.calls.exchange.length, 50);

  // After 1 second (50/s refill), another full 50 requests succeed cleanly.
  t.mock.timers.tick(1_000);
  for (let i = 0; i < 50; i += 1) {
    assert.equal(
      (await call()).status,
      200,
      `refilled call ${i + 1}/50 must succeed`,
    );
  }
  assert.equal(gateway.calls.upstream.length, 100);
  assert.equal(gateway.calls.exchange.length, 100);
});

test("loadConfig parses and bounds apiKeyDigestLimit env overrides, and digest defaults align to sandbox-exec", (t) => {
  assert.equal(
    API_KEY_DIGEST_LIMIT_DEFAULTS.capacity,
    RATE_CLASSES["sandbox-exec"][0].capacity,
  );
  assert.equal(
    API_KEY_DIGEST_LIMIT_DEFAULTS.perSecond,
    RATE_CLASSES["sandbox-exec"][0].perSecond,
  );

  const defaults = loadConfig(cloudEnv(t));
  assert.deepEqual(defaults.apiKeyDigestLimit, {
    maxEntries: API_KEY_DIGEST_LIMIT_DEFAULTS.maxEntries,
    capacity: undefined,
    perSecond: undefined,
  });

  const custom = loadConfig({
    ...cloudEnv(t),
    OMEGA_GATEWAY_API_KEY_DIGEST_MAX_ENTRIES: "500",
    OMEGA_GATEWAY_API_KEY_DIGEST_CAPACITY: "80",
    OMEGA_GATEWAY_API_KEY_DIGEST_PER_SECOND: "40",
  });
  assert.deepEqual(custom.apiKeyDigestLimit, {
    maxEntries: 500,
    capacity: 80,
    perSecond: 40,
  });

  const aligned = createApiKeyDigestLimiter();
  assert.equal(aligned.aligned, true);
  assert.deepEqual(aligned.descriptor("sandbox-exec"), {
    scope: "user",
    perSecond: 50,
    burst: 100,
  });
  assert.deepEqual(aligned.descriptor("write"), {
    scope: "user",
    perSecond: 5,
    burst: 10,
  });
});
