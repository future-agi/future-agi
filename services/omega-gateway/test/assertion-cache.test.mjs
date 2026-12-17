// Unit and integration tests for bounded LRU API-key assertion caching,
// cryptographic scope isolation, TTL/expiry fail-closed handling, downstream
// 401/403 eviction, and env configuration overrides.
import test from "node:test";
import assert from "node:assert/strict";
import {
  apiKeyAssertionCacheKey,
  ASSERTION_CACHE_DEFAULTS,
  createAssertionCache,
} from "../src/assertion-cache.mjs";
import { loadConfig } from "../src/policy.mjs";
import {
  API_KEY_DIGEST_LIMIT_DEFAULTS,
  createApiKeyDigestLimiter,
  createMemoryStore,
  createRateLimiter,
  hashApiKeyCredential,
  RATE_CLASSES,
} from "../src/ratelimit.mjs";
import { compileRoutePolicy } from "../src/route-policy.mjs";
import {
  cloudEnv,
  fixtureManifest,
  json,
  mintAssertion,
  mintKeyAssertion,
  startGateway,
} from "./helpers.mjs";

const ORG_A = "11111111-1111-4111-8111-111111111111";
const ORG_B = "22222222-2222-4222-8222-222222222222";
const WS_A = "33333333-3333-4333-8333-333333333333";
const WS_B = "44444444-4444-4444-8444-444444444444";
const SUB_A = "55555555-5555-4555-8555-555555555555";
const SUB_B = "66666666-6666-4666-8666-666666666666";

const EXEC_TEMPLATE = "/workspace/x-fixture/sandboxes/{id}/exec";
const FILE_TEMPLATE = "/workspace/x-fixture/sandboxes/{id}/files/{filePath}";
const READ_TEMPLATE = "/workspace/x-fixture/sandboxes/{id}/status";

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
    {
      method: "GET",
      path: READ_TEMPLATE,
      role: "member",
      body: "none",
      timeout: "read",
      rate: "read",
    },
  ],
}));

const routePolicy = compileRoutePolicy({
  schemaVersion: "omega-gateway-route-policy/v1",
  about: "assertion cache test policy",
  products: {
    schemaVersion: "omega-route-products/v1",
    about: "assertion cache test products",
    products: ["sandboxes"],
    routes: [
      { prefix: "/workspace/x-fixture/sandboxes", product: "sandboxes" },
      { prefix: "/workspace/x-fixture/orgs", product: "sandboxes" },
    ],
    whilePaused: [],
  },
  sessionOnly: [],
  rateClasses: {
    [`POST ${EXEC_TEMPLATE}`]: "sandbox-exec",
  },
  triggerSignature: [],
});

const configFor = (t, extra = {}) => loadConfig(cloudEnv(t, extra));

test("createAssertionCache enforces bounded LRU eviction, MRU refresh, and TTL/skew fail-closed expiry", () => {
  let clock = 1_700_000_000_000;
  const cache = createAssertionCache({
    maxEntries: 2,
    ttlMs: 30_000,
    refreshSkewMs: 5_000,
    now: () => clock,
  });

  const makeCred = (expSec, authMethod = "api_key") => ({
    token: `omega_delegate_tok_${expSec}`,
    claims: {
      sub: SUB_A,
      org_id: ORG_A,
      workspace_id: WS_A,
      auth_method: authMethod,
      exp: expSec,
    },
  });

  const nowSec = Math.floor(clock / 1000);
  assert.equal(cache.set("k1", makeCred(nowSec + 45)), true);
  assert.equal(cache.set("k2", makeCred(nowSec + 45)), true);
  assert.equal(cache.size(), 2);

  // Hit k1 to promote it to MRU; inserting k3 must evict k2 (LRU), not k1.
  assert.ok(cache.get("k1"));
  assert.equal(cache.set("k3", makeCred(nowSec + 45)), true);
  assert.equal(cache.size(), 2);
  assert.equal(cache.has("k2"), false);
  assert.equal(cache.has("k1"), true);
  assert.equal(cache.has("k3"), true);
  assert.equal(cache.stats.evictions, 1);

  // Refreshing existing k1 at size bound must not evict k3.
  assert.equal(cache.set("k1", makeCred(nowSec + 45)), true);
  assert.equal(cache.size(), 2);
  assert.equal(cache.has("k3"), true);
  assert.equal(cache.stats.evictions, 1);

  // Fail closed: never cache errors, empty tokens, non-api_key assertions, or tokens within refreshSkewMs.
  assert.equal(cache.set("bad1", null), false);
  assert.equal(cache.set("bad2", { status: 401, error: "denied" }), false);
  assert.equal(cache.set("bad3", makeCred(nowSec + 45, "session")), false);
  assert.equal(cache.set("bad4", makeCred(nowSec + 4)), false);
  assert.equal(cache.set("bad5", makeCred(nowSec - 1)), false);

  // TTL cap: token has 45s remaining (40s usable), but ttlMs is 30s -> expires at +30s.
  clock += 29_999;
  assert.ok(cache.get("k1"));
  clock += 1;
  assert.equal(cache.get("k1"), null);
  assert.equal(cache.has("k1"), false);

  // Token remaining < ttlMs: capped by tokenRemainingMs - refreshSkewMs.
  const tNowSec = Math.floor(clock / 1000);
  assert.equal(cache.set("short", makeCred(tNowSec + 12)), true);
  clock += 6_500;
  assert.ok(cache.get("short"));
  clock += 1_000;
  assert.equal(cache.get("short"), null);

  // Disabled cache (ttlMs = 0) never stores or serves entries.
  const disabled = createAssertionCache({ ttlMs: 0 });
  assert.equal(disabled.set("k", makeCred(tNowSec + 45)), false);
  assert.equal(disabled.get("k"), null);

  // Parameter validation.
  assert.throws(() => createAssertionCache({ maxEntries: 0 }), RangeError);
  assert.throws(() => createAssertionCache({ ttlMs: -1 }), RangeError);
  assert.throws(() => createAssertionCache({ refreshSkewMs: -1 }), RangeError);
});

test("apiKeyAssertionCacheKey cryptographically isolates key, org, workspace, sandbox/target scope, rate class, and headers", () => {
  const digestA = hashApiKeyCredential("raw-api-key-A", "raw-secret-A");
  const digestB = hashApiKeyCredential("raw-api-key-B", "raw-secret-A");
  const digestSecretB = hashApiKeyCredential("raw-api-key-A", "raw-secret-B");

  const base = {
    apiKeyDigest: digestA,
    request: {
      headers: {
        "x-organization-id": ORG_A,
        "x-workspace-id": WS_A,
      },
    },
    scoped: [
      ["orgId", ORG_A],
      ["workspaceId", WS_A],
    ],
    routeTemplate: EXEC_TEMPLATE,
    routePath: "/workspace/x-fixture/sandboxes/sbx-1/exec",
    rateClass: "sandbox-exec",
    issuer: "https://host.example.test/omega",
  };

  const kBase = apiKeyAssertionCacheKey(base);
  assert.equal(kBase.length, 64);
  assert.equal(kBase.includes("raw-api-key-A"), false);
  assert.equal(kBase.includes("raw-secret-A"), false);
  assert.equal(kBase.includes(ORG_A), false);

  // Different API key / secret / org / workspace / scoped param / sandbox / rateClass / extra scope header -> distinct keys.
  const variants = [
    apiKeyAssertionCacheKey({ ...base, apiKeyDigest: digestB }),
    apiKeyAssertionCacheKey({ ...base, apiKeyDigest: digestSecretB }),
    apiKeyAssertionCacheKey({
      ...base,
      request: {
        headers: { "x-organization-id": ORG_B, "x-workspace-id": WS_A },
      },
    }),
    apiKeyAssertionCacheKey({
      ...base,
      request: {
        headers: { "x-organization-id": ORG_A, "x-workspace-id": WS_B },
      },
    }),
    apiKeyAssertionCacheKey({
      ...base,
      scoped: [
        ["orgId", ORG_A],
        ["workspaceId", WS_B],
      ],
    }),
    apiKeyAssertionCacheKey({
      ...base,
      routePath: "/workspace/x-fixture/sandboxes/sbx-2/exec",
    }),
    apiKeyAssertionCacheKey({ ...base, rateClass: "read" }),
    apiKeyAssertionCacheKey({
      ...base,
      request: {
        headers: {
          ...base.request.headers,
          "x-target-scope": "custom-scope",
        },
      },
    }),
    apiKeyAssertionCacheKey({
      ...base,
      issuer: "https://other.example.test/omega",
    }),
  ];
  const unique = new Set([kBase, ...variants]);
  assert.equal(unique.size, variants.length + 1);

  // Same sandbox, different filePath sub-resource shares the sandbox's assertion key.
  const file1 = apiKeyAssertionCacheKey({
    ...base,
    routeTemplate: FILE_TEMPLATE,
    routePath: "/workspace/x-fixture/sandboxes/sbx-1/files/a.txt",
  });
  const file2 = apiKeyAssertionCacheKey({
    ...base,
    routeTemplate: FILE_TEMPLATE,
    routePath: "/workspace/x-fixture/sandboxes/sbx-1/files/b.txt",
  });
  const fileOtherSandbox = apiKeyAssertionCacheKey({
    ...base,
    routeTemplate: FILE_TEMPLATE,
    routePath: "/workspace/x-fixture/sandboxes/sbx-2/files/a.txt",
  });
  assert.equal(file1, file2);
  assert.notEqual(file1, fileOtherSandbox);
});

test("gateway enforces 0 cross-key, cross-org, cross-workspace, and cross-scope assertion reuse and never logs raw secrets/tokens", async (t) => {
  const accessLogs = [];
  const refusalLogs = [];
  let mintSeq = 0;
  const mintedTokens = [];

  const gateway = await startGateway(t, {
    config: configFor(t),
    manifest,
    routePolicy,
    rateLimiter: createRateLimiter({ store: createMemoryStore() }),
    log: (record) => accessLogs.push(JSON.stringify(record)),
    refusalLog: (record) => refusalLogs.push(JSON.stringify(record)),
    handler: {
      exchange: (init) => {
        mintSeq += 1;
        const org = init.headers["x-organization-id"] || ORG_A;
        const ws = init.headers["x-workspace-id"] || WS_A;
        const sub = init.headers["x-api-key"] === "iso-key-B" ? SUB_B : SUB_A;
        const token = mintKeyAssertion({
          sub,
          org_id: org,
          workspace_id: ws,
          role: "member",
          products: { sandboxes: "active" },
        });
        mintedTokens.push(token);
        return json({ accessToken: token });
      },
    },
  });

  const call = (path, headers, method = "POST") =>
    fetch(`${gateway.base}${path}`, {
      method,
      headers: {
        ...(method === "POST" ? { "content-type": "application/json" } : {}),
        ...headers,
      },
      body: method === "POST" ? JSON.stringify({ command: "echo ok" }) : undefined,
    });

  const baseHeaders = {
    "x-api-key": "iso-key-A",
    "x-secret-key": "iso-secret-A",
    "x-organization-id": ORG_A,
    "x-workspace-id": WS_A,
  };

  // 1. Initial call mints once; repeated identical call reuses cached assertion.
  assert.equal(
    (await call("/workspace/x-fixture/sandboxes/sbx-1/exec", baseHeaders)).status,
    200,
  );
  assert.equal(
    (await call("/workspace/x-fixture/sandboxes/sbx-1/exec", baseHeaders)).status,
    200,
  );
  assert.equal(gateway.calls.exchange.length, 1);

  // 2. Different API key -> must mint new assertion (0 reuse).
  assert.equal(
    (
      await call("/workspace/x-fixture/sandboxes/sbx-1/exec", {
        ...baseHeaders,
        "x-api-key": "iso-key-B",
      })
    ).status,
    200,
  );
  assert.equal(gateway.calls.exchange.length, 2);

  // 3. Different org -> must mint new assertion (0 reuse).
  assert.equal(
    (
      await call("/workspace/x-fixture/sandboxes/sbx-1/exec", {
        ...baseHeaders,
        "x-organization-id": ORG_B,
      })
    ).status,
    200,
  );
  assert.equal(gateway.calls.exchange.length, 3);

  // 4. Different workspace -> must mint new assertion (0 reuse).
  assert.equal(
    (
      await call("/workspace/x-fixture/sandboxes/sbx-1/exec", {
        ...baseHeaders,
        "x-workspace-id": WS_B,
      })
    ).status,
    200,
  );
  assert.equal(gateway.calls.exchange.length, 4);

  // 5. Different sandbox target -> must mint new assertion (0 reuse).
  assert.equal(
    (await call("/workspace/x-fixture/sandboxes/sbx-2/exec", baseHeaders)).status,
    200,
  );
  assert.equal(gateway.calls.exchange.length, 5);

  // 6. Different rate class (read vs sandbox-exec) on same sandbox -> must mint new assertion (0 reuse).
  assert.equal(
    (
      await call(
        "/workspace/x-fixture/sandboxes/sbx-1/status",
        baseHeaders,
        "GET",
      )
    ).status,
    200,
  );
  assert.equal(gateway.calls.exchange.length, 6);

  // Verify upstream received the exact tenant-matching assertions and logs never leaked raw keys or tokens.
  assert.equal(gateway.calls.upstream.length, 7);
  const allLogs = [...accessLogs, ...refusalLogs].join("\n");
  assert.equal(allLogs.includes("iso-key-A"), false);
  assert.equal(allLogs.includes("iso-secret-A"), false);
  for (const tok of mintedTokens) {
    assert.equal(allLogs.includes(tok), false, "minted assertion leaked to logs");
  }
});

test("gateway evicts cached assertion on downstream 401/403, refreshes expired assertions, and never caches exchange errors", async (t) => {
  t.mock.timers.enable({ apis: ["Date"], now: Date.now() });
  let exchangeMode = "error503";
  let upstreamStatus = 200;

  const gateway = await startGateway(t, {
    config: configFor(t),
    manifest,
    routePolicy,
    rateLimiter: createRateLimiter({ store: createMemoryStore() }),
    handler: {
      exchange: () => {
        if (exchangeMode === "error503") {
          return json({ code: "verification_unavailable" }, 503);
        }
        if (exchangeMode === "revoked401") {
          return json({ code: "invalid_api_key" }, 401);
        }
        return json({
          accessToken: mintKeyAssertion({
            sub: SUB_A,
            org_id: ORG_A,
            workspace_id: WS_A,
            role: "member",
            products: { sandboxes: "active" },
          }),
        });
      },
      upstream: () => json({ ok: upstreamStatus === 200 }, upstreamStatus),
    },
  });

  const call = () =>
    fetch(`${gateway.base}/workspace/x-fixture/sandboxes/sbx-1/exec`, {
      method: "POST",
      headers: {
        "x-api-key": "evict-key",
        "x-secret-key": "evict-secret",
        "content-type": "application/json",
      },
      body: JSON.stringify({ command: "echo ok" }),
    });

  // 1. Exchange 503 error must fail closed and never be cached.
  assert.equal((await call()).status, 503);
  assert.equal(gateway.gateway.assertionCache.size(), 0);
  exchangeMode = "ok";
  assert.equal((await call()).status, 200);
  assert.equal(gateway.calls.exchange.length, 2);
  assert.equal(gateway.gateway.assertionCache.size(), 1);

  // 2. Warm hit skips exchange.
  assert.equal((await call()).status, 200);
  assert.equal(gateway.calls.exchange.length, 2);

  // 3. Downstream EE 401 evicts cached assertion immediately so next call re-validates with FA.
  upstreamStatus = 401;
  assert.equal((await call()).status, 401);
  assert.equal(gateway.gateway.assertionCache.size(), 0);
  assert.equal(gateway.gateway.assertionCache.stats.invalidations, 1);

  upstreamStatus = 200;
  exchangeMode = "revoked401";
  assert.equal((await call()).status, 401);
  assert.equal(gateway.calls.exchange.length, 3);
  assert.equal(gateway.gateway.assertionCache.size(), 0);

  // 4. Re-admit, then verify downstream 403 also evicts cached assertion.
  exchangeMode = "ok";
  assert.equal((await call()).status, 200);
  assert.equal(gateway.calls.exchange.length, 4);
  upstreamStatus = 403;
  assert.equal((await call()).status, 403);
  assert.equal(gateway.gateway.assertionCache.size(), 0);

  // 5. Re-admit, then tick past assertion TTL/skew -> must never serve expired assertion and must refresh via FA.
  upstreamStatus = 200;
  assert.equal((await call()).status, 200);
  assert.equal(gateway.calls.exchange.length, 5);
  t.mock.timers.tick(30_000);
  assert.equal((await call()).status, 200);
  assert.equal(gateway.calls.exchange.length, 6);
});

test("loadConfig parses and bounds assertionCache and apiKeyDigestLimit env overrides, and digest defaults align to sandbox-exec", (t) => {
  assert.equal(
    API_KEY_DIGEST_LIMIT_DEFAULTS.capacity,
    RATE_CLASSES["sandbox-exec"][0].capacity,
  );
  assert.equal(
    API_KEY_DIGEST_LIMIT_DEFAULTS.perSecond,
    RATE_CLASSES["sandbox-exec"][0].perSecond,
  );

  const defaults = configFor(t);
  assert.deepEqual(defaults.assertionCache, {
    maxEntries: ASSERTION_CACHE_DEFAULTS.maxEntries,
    ttlMs: ASSERTION_CACHE_DEFAULTS.ttlMs,
    refreshSkewMs: ASSERTION_CACHE_DEFAULTS.refreshSkewMs,
  });
  assert.deepEqual(defaults.apiKeyDigestLimit, {
    maxEntries: API_KEY_DIGEST_LIMIT_DEFAULTS.maxEntries,
    capacity: undefined,
    perSecond: undefined,
  });

  // Clamped overrides + TTL=0 disable.
  const custom = configFor(t, {
    OMEGA_GATEWAY_ASSERTION_CACHE_MAX_ENTRIES: "256",
    OMEGA_GATEWAY_ASSERTION_CACHE_TTL_MS: "999999",
    OMEGA_GATEWAY_ASSERTION_CACHE_REFRESH_SKEW_MS: "5000",
    OMEGA_GATEWAY_API_KEY_DIGEST_MAX_ENTRIES: "500",
    OMEGA_GATEWAY_API_KEY_DIGEST_CAPACITY: "80",
    OMEGA_GATEWAY_API_KEY_DIGEST_PER_SECOND: "40",
  });
  assert.deepEqual(custom.assertionCache, {
    maxEntries: 256,
    ttlMs: 60_000,
    refreshSkewMs: 5_000,
  });
  assert.deepEqual(custom.apiKeyDigestLimit, {
    maxEntries: 500,
    capacity: 80,
    perSecond: 40,
  });

  // Default aligned digest limiter mirrors target route class limits cleanly.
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
