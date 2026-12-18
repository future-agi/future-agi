// Comprehensive tests for bounded, scope-isolated, short-TTL single-use API-key assertion
// pooling, singleflight batch coalescing, 401/403 immediate invalidation + single retry,
// rolling-deploy 400 fallback, and 20-worker concurrency throughput against a one-use-jti EE.
import test from "node:test";
import assert from "node:assert/strict";
import {
  ASSERTION_POOL_DEFAULTS,
  apiKeyAssertionPoolKey,
  createAssertionPool,
} from "../src/assertion-pool.mjs";
import { loadConfig } from "../src/policy.mjs";
import {
  createMemoryStore,
  createRateLimiter,
  hashApiKeyCredential,
  RATE_CLASSES,
} from "../src/ratelimit.mjs";
import { compileRoutePolicy } from "../src/route-policy.mjs";
import {
  claimsOf,
  cloudEnv,
  fixtureManifest,
  mintAssertion,
  mintKeyAssertion,
  startGateway,
} from "./helpers.mjs";

const IDENTITY_A = {
  sub: "00000001-1111-4111-8111-111111111111",
  orgId: "66666666-6666-4666-8666-666666666666",
  workspaceId: "77777777-7777-4777-8777-777777777777",
};

const IDENTITY_B = {
  sub: "00000002-2222-4222-8222-222222222222",
  orgId: "88888888-8888-4888-8888-888888888888",
  workspaceId: "99999999-9999-4999-8999-999999999999",
};

const EXEC_TEMPLATE = "/workspace/x-fixture/sandboxes/{id}/exec";
const FILES_TEMPLATE = "/workspace/x-fixture/sandboxes/{id}/files/{filePath}";
const EXEC_SBX1 = "/workspace/x-fixture/sandboxes/sbx-1/exec";
const EXEC_SBX2 = "/workspace/x-fixture/sandboxes/sbx-2/exec";
const FILE_SBX1_A = "/workspace/x-fixture/sandboxes/sbx-1/files/src-a.txt";
const FILE_SBX1_B = "/workspace/x-fixture/sandboxes/sbx-1/files/src-b.txt";

const manifest = fixtureManifest((raw) => ({
  ...raw,
  params: { ...raw.params, filePath: "[a-z0-9._-]{1,64}" },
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
      method: "PUT",
      path: FILES_TEMPLATE,
      role: "member",
      body: "json",
      timeout: "write",
      rate: "write",
    },
  ],
}));

const routePolicy = compileRoutePolicy({
  schemaVersion: "omega-gateway-route-policy/v1",
  about: "assertion pool test policy",
  products: {
    schemaVersion: "omega-route-products/v1",
    about: "assertion pool test products",
    products: ["sandboxes"],
    routes: [{ prefix: "/workspace/x-fixture/sandboxes", product: "sandboxes" }],
    whilePaused: [],
  },
  sessionOnly: [],
  rateClasses: {
    [`POST ${EXEC_TEMPLATE}`]: "sandbox-exec",
    [`PUT ${FILES_TEMPLATE}`]: "sandbox-exec",
  },
  triggerSignature: [],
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

const makeBatchExchangeResponse = (init, claimOverrides = {}) => {
  const reqBody = JSON.parse(init?.body || "{}");
  const count =
    Number.isInteger(reqBody.count) && reqBody.count > 1 ? reqBody.count : 1;
  const tokens = Array.from({ length: count }, () =>
    mintKeyAssertion({
      sub: IDENTITY_A.sub,
      org_id: IDENTITY_A.orgId,
      workspace_id: IDENTITY_A.workspaceId,
      role: "member",
      plan: "pro",
      products: { sandboxes: "active" },
      ...claimOverrides,
    }),
  );
  return new Response(
    JSON.stringify({
      accessToken: tokens[0],
      tokenType: "Bearer",
      expiresIn: 45,
      ...(reqBody.count !== undefined ? { accessTokens: tokens } : {}),
    }),
    { status: 200, headers: { "content-type": "application/json" } },
  );
};

test("apiKeyAssertionPoolKey isolates every tenant, key, target, rate-class, and explicit scope dimension without leaking raw keys", () => {
  const rawKey = "ak_live_raw_key_must_never_appear";
  const rawSecret = "sk_live_raw_secret_must_never_appear";
  const digestA = hashApiKeyCredential(rawKey, rawSecret);
  const digestB = hashApiKeyCredential("ak_live_other_key", rawSecret);

  const base = {
    apiKeyDigest: digestA,
    request: {
      headers: {
        "x-organization-id": IDENTITY_A.orgId,
        "x-workspace-id": IDENTITY_A.workspaceId,
      },
    },
    scoped: [["org_id", IDENTITY_A.orgId]],
    routeTemplate: EXEC_TEMPLATE,
    routePath: EXEC_SBX1,
    rateClass: "sandbox-exec",
    issuer: "https://issuer.example.test/omega",
  };

  const kBase = apiKeyAssertionPoolKey(base);
  assert.equal(kBase.length, 64);
  assert.equal(kBase.includes(rawKey), false);
  assert.equal(kBase.includes(rawSecret), false);

  // Different API key / secret -> isolated
  assert.notEqual(
    kBase,
    apiKeyAssertionPoolKey({ ...base, apiKeyDigest: digestB }),
  );
  // Different org header -> isolated
  assert.notEqual(
    kBase,
    apiKeyAssertionPoolKey({
      ...base,
      request: {
        headers: {
          "x-organization-id": IDENTITY_B.orgId,
          "x-workspace-id": IDENTITY_A.workspaceId,
        },
      },
    }),
  );
  // Different workspace header -> isolated
  assert.notEqual(
    kBase,
    apiKeyAssertionPoolKey({
      ...base,
      request: {
        headers: {
          "x-organization-id": IDENTITY_A.orgId,
          "x-workspace-id": IDENTITY_B.workspaceId,
        },
      },
    }),
  );
  // Different sandbox target -> isolated
  assert.notEqual(
    kBase,
    apiKeyAssertionPoolKey({ ...base, routePath: EXEC_SBX2 }),
  );
  // Different rate class -> isolated
  assert.notEqual(
    kBase,
    apiKeyAssertionPoolKey({ ...base, rateClass: "write" }),
  );
  // Different route-scoped tenant param -> isolated
  assert.notEqual(
    kBase,
    apiKeyAssertionPoolKey({
      ...base,
      scoped: [["org_id", IDENTITY_B.orgId]],
    }),
  );
  // Different explicit scope header -> isolated
  assert.notEqual(
    kBase,
    apiKeyAssertionPoolKey({
      ...base,
      request: {
        headers: {
          ...base.request.headers,
          "x-omega-scope": "restricted",
        },
      },
    }),
  );
  // Different issuer -> isolated
  assert.notEqual(
    kBase,
    apiKeyAssertionPoolKey({
      ...base,
      issuer: "https://other-issuer.example.test/omega",
    }),
  );

  // File sub-paths inside the same sandbox share that sandbox's pool key.
  const kFileA = apiKeyAssertionPoolKey({
    ...base,
    routeTemplate: FILES_TEMPLATE,
    routePath: FILE_SBX1_A,
  });
  const kFileB = apiKeyAssertionPoolKey({
    ...base,
    routeTemplate: FILES_TEMPLATE,
    routePath: FILE_SBX1_B,
  });
  assert.equal(kFileA, kFileB);
});

test("createAssertionPool enforces single-use pop, strict TTL clamping below exp - refreshSkewMs, fail-closed filtering, and bounded LRU eviction", () => {
  let clockMs = 1_700_000_000_000;
  const nowSec = () => Math.floor(clockMs / 1000);
  const makeCred = (expOffsetSec, overrides = {}) => {
    const token = mintKeyAssertion({
      sub: IDENTITY_A.sub,
      org_id: IDENTITY_A.orgId,
      workspace_id: IDENTITY_A.workspaceId,
      iat: nowSec(),
      exp: nowSec() + expOffsetSec,
      ...overrides,
    });
    return { token, claims: claimsOf(token) };
  };

  const pool = createAssertionPool({
    maxEntries: 2,
    batchSize: 4,
    ttlMs: 15_000,
    refreshSkewMs: 20_000,
    now: () => clockMs,
  });

  // Never stores non-api_key assertions or tokens within refreshSkewMs of exp.
  const browserTok = mintAssertion({
    iat: nowSec(),
    exp: nowSec() + 45,
  });
  assert.equal(
    pool.push("scope-a", { token: browserTok, claims: claimsOf(browserTok) }),
    0,
  );
  assert.equal(pool.push("scope-a", makeCred(20)), 0); // 20s - 20s skew = 0ms
  assert.equal(pool.push("scope-a", makeCred(10)), 0); // below skew
  assert.equal(pool.size(), 0);

  // Token with 25s left -> effective TTL clamped to min(15s, 25s - 20s) = 5s!
  const shortCred = makeCred(25);
  assert.equal(pool.push("scope-short", shortCred), 1);
  clockMs += 4_999;
  const hitShort = pool.pop("scope-short");
  assert.ok(hitShort);
  assert.equal(hitShort.token, shortCred.token);
  assert.equal(hitShort.fromPool, true);
  // Single-use: second pop MUST miss (never replay the same jti)!
  assert.equal(pool.pop("scope-short"), null);

  // Verify clamped expiry past 5s boundary evicts unused token.
  const expCred = makeCred(25);
  assert.equal(pool.push("scope-exp", expCred), 1);
  clockMs += 5_000;
  assert.equal(pool.pop("scope-exp"), null);
  assert.equal(pool.has("scope-exp"), false);

  // Bounded LRU maxEntries=2: touching scope-1 keeps it MRU while scope-2 is evicted.
  const c1a = makeCred(45);
  const c1b = makeCred(45);
  const c2 = makeCred(45);
  const c3 = makeCred(45);
  assert.equal(pool.push("scope-1", [c1a, c1b]), 2);
  assert.equal(pool.push("scope-2", [c2]), 1);
  assert.equal(pool.size(), 2);
  // Pop one from scope-1 so scope-1 moves to MRU (still has c1b).
  assert.equal(pool.pop("scope-1")?.token, c1a.token);
  // Insert scope-3 -> evicts LRU (scope-2).
  assert.equal(pool.push("scope-3", [c3]), 1);
  assert.equal(pool.size(), 2);
  assert.equal(pool.has("scope-2"), false);
  assert.equal(pool.has("scope-1"), true);
  assert.equal(pool.has("scope-3"), true);
  assert.equal(pool.stats.evictions, 1);

  // ttlMs=0 disables pooling cleanly.
  const disabled = createAssertionPool({ ttlMs: 0 });
  assert.equal(disabled.push("scope-x", makeCred(45)), 0);
  assert.equal(disabled.pop("scope-x"), null);
});

test("in-flight invalidation prevents a stale batch mint from repopulating an invalidated scope", async () => {
  const pool = createAssertionPool({
    maxEntries: 16,
    batchSize: 4,
    ttlMs: 15_000,
    refreshSkewMs: 20_000,
  });

  let releaseMint;
  const gate = new Promise((resolve) => {
    releaseMint = resolve;
  });

  const pending = pool.acquire("scope-race", async (count) => {
    await gate;
    const tokens = Array.from({ length: count }, () => {
      const token = mintKeyAssertion({
        sub: IDENTITY_A.sub,
        org_id: IDENTITY_A.orgId,
        workspace_id: IDENTITY_A.workspaceId,
      });
      return { token, claims: claimsOf(token) };
    });
    return { token: tokens[0].token, claims: tokens[0].claims, tokens };
  });

  // Invalidate while the mint is still in flight.
  assert.equal(pool.delete("scope-race"), true);
  releaseMint();
  await pending;

  // Leftover 3 tokens from the invalidated flight MUST NOT be retained in the pool.
  assert.equal(pool.has("scope-race"), false);
  assert.equal(pool.tokenCount("scope-race"), 0);
});

test("live gateway enforces strict cross-org, cross-key, and cross-sandbox pool isolation with zero leaks", async (t) => {
  const consumedJtis = new Set();
  const seenUpstreams = [];
  const gateway = await startGateway(t, {
    config: loadConfig(cloudEnv(t)),
    manifest,
    routePolicy,
    rateLimiter: createRateLimiter({ store: createMemoryStore() }),
    handler: {
      exchange: (init) => {
        const key = init.headers["x-api-key"];
        const org = init.headers["x-organization-id"];
        const identity =
          key === "key-tenant-b" || org === IDENTITY_B.orgId
            ? IDENTITY_B
            : IDENTITY_A;
        return makeBatchExchangeResponse(init, {
          sub: identity.sub,
          org_id: org || identity.orgId,
          workspace_id:
            init.headers["x-workspace-id"] || identity.workspaceId,
          key_id: `kid-${key}`,
        });
      },
      upstream: (url, init) => {
        const token = bearerTokenOf(init);
        const claims = claimsOf(token);
        assert.equal(consumedJtis.has(claims.jti), false, "jti replayed");
        consumedJtis.add(claims.jti);
        seenUpstreams.push({ url, claims });
        return new Response(
          JSON.stringify({
            sub: claims.sub,
            orgId: claims.org_id,
            workspaceId: claims.workspace_id,
            keyId: claims.key_id,
          }),
          { status: 200, headers: { "content-type": "application/json" } },
        );
      },
    },
  });

  const call = (path, headers) =>
    fetch(`${gateway.base}${path}`, {
      method: "POST",
      headers: { "content-type": "application/json", ...headers },
      body: JSON.stringify({ command: "echo hi" }),
    });

  // 1. Key A on Org A / Sandbox 1 -> warms pool (1 exchange for 2 calls).
  const a1 = await (
    await call(EXEC_SBX1, {
      "x-api-key": "key-tenant-a",
      "x-secret-key": "secret-a",
      "x-organization-id": IDENTITY_A.orgId,
      "x-workspace-id": IDENTITY_A.workspaceId,
    })
  ).json();
  const a2 = await (
    await call(EXEC_SBX1, {
      "x-api-key": "key-tenant-a",
      "x-secret-key": "secret-a",
      "x-organization-id": IDENTITY_A.orgId,
      "x-workspace-id": IDENTITY_A.workspaceId,
    })
  ).json();
  assert.equal(a1.orgId, IDENTITY_A.orgId);
  assert.equal(a2.orgId, IDENTITY_A.orgId);
  assert.equal(a2.keyId, "kid-key-tenant-a");
  assert.equal(gateway.calls.exchange.length, 1);

  // 2. Key B on Org B / Sandbox 1 -> MUST miss Key A's pool and mint its own!
  const b1 = await (
    await call(EXEC_SBX1, {
      "x-api-key": "key-tenant-b",
      "x-secret-key": "secret-b",
      "x-organization-id": IDENTITY_B.orgId,
      "x-workspace-id": IDENTITY_B.workspaceId,
    })
  ).json();
  assert.equal(b1.orgId, IDENTITY_B.orgId);
  assert.equal(b1.sub, IDENTITY_B.sub);
  assert.equal(b1.keyId, "kid-key-tenant-b");
  assert.equal(gateway.calls.exchange.length, 2);

  // 3. Key A on Org A / Sandbox 2 (different target scope) -> MUST miss Sandbox 1's pool!
  const aSbx2 = await (
    await call(EXEC_SBX2, {
      "x-api-key": "key-tenant-a",
      "x-secret-key": "secret-a",
      "x-organization-id": IDENTITY_A.orgId,
      "x-workspace-id": IDENTITY_A.workspaceId,
    })
  ).json();
  assert.equal(aSbx2.orgId, IDENTITY_A.orgId);
  assert.equal(aSbx2.keyId, "kid-key-tenant-a");
  assert.equal(gateway.calls.exchange.length, 3);

  // 4. Key A on Org B header (same key, different org header) -> MUST miss Org A's pool!
  const aOrgB = await (
    await call(EXEC_SBX1, {
      "x-api-key": "key-tenant-a",
      "x-secret-key": "secret-a",
      "x-organization-id": IDENTITY_B.orgId,
      "x-workspace-id": IDENTITY_B.workspaceId,
    })
  ).json();
  assert.equal(aOrgB.orgId, IDENTITY_B.orgId);
  assert.equal(gateway.calls.exchange.length, 4);
  assert.equal(consumedJtis.size, 5);
});

test("singleflight dedupe collapses 8 concurrent first-burst API-key calls into 1 upstream exchange with 8 unique single-use jtis", async (t) => {
  const consumedJtis = new Set();
  const pool = createAssertionPool();
  const gateway = await startGateway(t, {
    config: loadConfig(cloudEnv(t)),
    manifest,
    routePolicy,
    rateLimiter: createRateLimiter({ store: createMemoryStore() }),
    apiKeyAssertionPool: pool,
    handler: {
      exchange: async (init) => {
        await new Promise((resolve) => setTimeout(resolve, 40));
        return makeBatchExchangeResponse(init);
      },
      upstream: (_url, init) => {
        const token = bearerTokenOf(init);
        const { jti } = claimsOf(token);
        if (!jti || consumedJtis.has(jti)) {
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

  const responses = await Promise.all(
    Array.from({ length: 8 }, () =>
      fetch(`${gateway.base}${EXEC_SBX1}`, {
        method: "POST",
        headers: {
          "x-api-key": "singleflight-key",
          "x-secret-key": "singleflight-secret",
          "content-type": "application/json",
        },
        body: JSON.stringify({ command: "echo ok" }),
      }),
    ),
  );
  assert.deepEqual(
    responses.map((r) => r.status),
    Array.from({ length: 8 }, () => 200),
  );
  assert.equal(
    gateway.calls.exchange.length,
    1,
    `expected 8 concurrent cold burst calls to collapse into 1 exchange, saw ${gateway.calls.exchange.length}`,
  );
  assert.equal(gateway.calls.upstream.length, 8);
  assert.equal(consumedJtis.size, 8);
});

test("downstream 401 and 403 evict pooled assertions immediately and transparently retry once with a fresh mint", async (t) => {
  const pool = createAssertionPool();
  let upstreamMode = "ok";
  let upstreamAttempts = 0;

  const gateway = await startGateway(t, {
    config: loadConfig(cloudEnv(t)),
    manifest,
    routePolicy,
    rateLimiter: createRateLimiter({ store: createMemoryStore() }),
    apiKeyAssertionPool: pool,
    handler: {
      exchange: (init) => makeBatchExchangeResponse(init),
      upstream: (_url, init) => {
        upstreamAttempts += 1;
        if (upstreamMode === "reject-401-once") {
          upstreamMode = "ok";
          return new Response(JSON.stringify({ error: "assertion_revoked" }), {
            status: 401,
            headers: { "content-type": "application/json" },
          });
        }
        if (upstreamMode === "reject-403-once") {
          upstreamMode = "ok";
          return new Response(JSON.stringify({ error: "role_out_of_date" }), {
            status: 403,
            headers: { "content-type": "application/json" },
          });
        }
        if (upstreamMode === "always-403") {
          return new Response(JSON.stringify({ error: "forbidden" }), {
            status: 403,
            headers: { "content-type": "application/json" },
          });
        }
        const token = bearerTokenOf(init);
        return new Response(
          JSON.stringify({ ok: true, jti: claimsOf(token).jti }),
          { status: 200, headers: { "content-type": "application/json" } },
        );
      },
    },
  });

  const execCall = () =>
    fetch(`${gateway.base}${EXEC_SBX1}`, {
      method: "POST",
      headers: {
        "x-api-key": "retry-key",
        "x-secret-key": "retry-secret",
        "content-type": "application/json",
      },
      body: JSON.stringify({ command: "echo retry" }),
    });

  // 1. Warm the pool (1 exchange -> 8 tokens; 1 used, 7 pooled).
  const r1 = await execCall();
  assert.equal(r1.status, 200);
  assert.equal(gateway.calls.exchange.length, 1);
  assert.equal(pool.tokenCount(), 7);

  // 2. Downstream returns 401 on pooled assertion -> gateway evicts pool, mints fresh single
  // token, retries EE once, and returns 200 transparently!
  upstreamMode = "reject-401-once";
  upstreamAttempts = 0;
  const r2 = await execCall();
  assert.equal(r2.status, 200);
  assert.equal(upstreamAttempts, 2, "expected initial attempt + 1 transparent retry");
  assert.equal(gateway.calls.exchange.length, 2, "expected fresh single-token mint on retry");
  assert.equal(pool.tokenCount(), 0, "pool must be evicted immediately on 401");
  assert.equal(pool.stats.invalidations, 1);

  // 3. Re-warm pool, then test downstream 403 -> evict + single transparent retry -> 200.
  const r3 = await execCall();
  assert.equal(r3.status, 200);
  assert.equal(gateway.calls.exchange.length, 3);
  assert.equal(pool.tokenCount(), 7);

  upstreamMode = "reject-403-once";
  upstreamAttempts = 0;
  const r4 = await execCall();
  assert.equal(r4.status, 200);
  assert.equal(upstreamAttempts, 2);
  assert.equal(gateway.calls.exchange.length, 4);
  assert.equal(pool.tokenCount(), 0, "pool must be evicted immediately on 403");

  // 4. Re-warm pool, then persistent 403 -> retries AT MOST ONCE and returns 403 to caller.
  upstreamMode = "ok";
  assert.equal((await execCall()).status, 200);
  assert.equal(pool.tokenCount(), 7);

  upstreamMode = "always-403";
  upstreamAttempts = 0;
  const exchangesBefore = gateway.calls.exchange.length;
  const r5 = await execCall();
  assert.equal(r5.status, 403);
  assert.equal(upstreamAttempts, 2, "must stop after 1 retry on persistent 403");
  assert.equal(gateway.calls.exchange.length, exchangesBefore + 1);
  assert.equal(pool.tokenCount(), 0);
});

test("downstream 401 on a revoked key stops immediately when fresh mint fails, without retrying EE", async (t) => {
  const pool = createAssertionPool();
  let keyRevoked = false;
  let eeCalls = 0;

  const gateway = await startGateway(t, {
    config: loadConfig(cloudEnv(t)),
    manifest,
    routePolicy,
    rateLimiter: createRateLimiter({ store: createMemoryStore() }),
    apiKeyAssertionPool: pool,
    handler: {
      exchange: (init) => {
        if (keyRevoked) {
          return new Response(JSON.stringify({ code: "invalid_api_key" }), {
            status: 401,
            headers: { "content-type": "application/json" },
          });
        }
        return makeBatchExchangeResponse(init);
      },
      upstream: () => {
        eeCalls += 1;
        if (keyRevoked) {
          return new Response(JSON.stringify({ error: "assertion_revoked" }), {
            status: 401,
            headers: { "content-type": "application/json" },
          });
        }
        return new Response(JSON.stringify({ ok: true }), {
          status: 200,
          headers: { "content-type": "application/json" },
        });
      },
    },
  });

  const execCall = () =>
    fetch(`${gateway.base}${EXEC_SBX1}`, {
      method: "POST",
      headers: {
        "x-api-key": "revoked-key",
        "x-secret-key": "revoked-secret",
        "content-type": "application/json",
      },
      body: JSON.stringify({ command: "echo ok" }),
    });

  assert.equal((await execCall()).status, 200);
  assert.equal(pool.tokenCount(), 7);

  keyRevoked = true;
  eeCalls = 0;
  const res = await execCall();
  assert.equal(res.status, 401);
  assert.equal(eeCalls, 1, "revoked fresh mint must not forward a retry to EE");
  assert.equal(pool.tokenCount(), 0);
});

test("rolling-deploy fallback: 400 on batched exchange falls back cleanly to single-token exchange, and mismatched batch identity is refused", async (t) => {
  let rejectBatch = true;
  const gateway = await startGateway(t, {
    config: loadConfig(cloudEnv(t)),
    manifest,
    routePolicy,
    rateLimiter: createRateLimiter({ store: createMemoryStore() }),
    handler: {
      exchange: (init) => {
        const body = JSON.parse(init?.body || "{}");
        if (rejectBatch && body.count !== undefined) {
          return new Response(
            JSON.stringify({
              count: ["Batch assertions require a browser session."],
            }),
            { status: 400, headers: { "content-type": "application/json" } },
          );
        }
        if (!rejectBatch) {
          // Return a corrupted batch mixing two different org_ids -> must fail closed.
          const tokA = mintKeyAssertion({
            sub: IDENTITY_A.sub,
            org_id: IDENTITY_A.orgId,
            workspace_id: IDENTITY_A.workspaceId,
          });
          const tokB = mintKeyAssertion({
            sub: IDENTITY_B.sub,
            org_id: IDENTITY_B.orgId,
            workspace_id: IDENTITY_B.workspaceId,
          });
          return new Response(
            JSON.stringify({
              accessToken: tokA,
              tokenType: "Bearer",
              expiresIn: 45,
              accessTokens: [tokA, tokB],
            }),
            { status: 200, headers: { "content-type": "application/json" } },
          );
        }
        return makeBatchExchangeResponse(init);
      },
    },
  });

  const call = (apiKey) =>
    fetch(`${gateway.base}${EXEC_SBX1}`, {
      method: "POST",
      headers: {
        "x-api-key": apiKey,
        "x-secret-key": "fallback-secret",
        "content-type": "application/json",
      },
      body: JSON.stringify({ command: "echo fallback" }),
    });

  const ok = await call("legacy-issuer-key");
  assert.equal(ok.status, 200);
  assert.equal(gateway.calls.exchange.length, 2, "400 batch -> 1 single-token fallback");

  rejectBatch = false;
  const bad = await call("mismatched-batch-key");
  assert.equal(bad.status, 401);
  const badBody = await bad.json();
  assert.equal(badBody.reason, "minted_batch_identity_mismatch");
});

test("loadConfig parses and bounds assertionCache environment settings", (t) => {
  const defaults = loadConfig(cloudEnv(t));
  assert.deepEqual(defaults.assertionCache, {
    maxEntries: ASSERTION_POOL_DEFAULTS.maxEntries,
    batchSize: ASSERTION_POOL_DEFAULTS.batchSize,
    ttlMs: ASSERTION_POOL_DEFAULTS.ttlMs,
    refreshSkewMs: ASSERTION_POOL_DEFAULTS.refreshSkewMs,
  });

  const custom = loadConfig({
    ...cloudEnv(t),
    OMEGA_GATEWAY_ASSERTION_CACHE_MAX_ENTRIES: "512",
    OMEGA_GATEWAY_ASSERTION_CACHE_BATCH_SIZE: "6",
    OMEGA_GATEWAY_ASSERTION_CACHE_TTL_MS: "10000",
    OMEGA_GATEWAY_ASSERTION_CACHE_REFRESH_SKEW_MS: "15000",
  });
  assert.deepEqual(custom.assertionCache, {
    maxEntries: 512,
    batchSize: 6,
    ttlMs: 10_000,
    refreshSkewMs: 15_000,
  });

  // Out-of-range values are clamped cleanly.
  const clamped = loadConfig({
    ...cloudEnv(t),
    OMEGA_GATEWAY_ASSERTION_CACHE_BATCH_SIZE: "99",
    OMEGA_GATEWAY_ASSERTION_CACHE_TTL_MS: "999999",
  });
  assert.equal(clamped.assertionCache.batchSize, 8);
  assert.equal(clamped.assertionCache.ttlMs, 45_000);
});

test("20-worker concurrency benchmark sustains >= 25 exec/s and p50 < 500ms against a one-use-jti EE even with a slow 160ms serialized exchange", async (t) => {
  const consumedJtis = new Set();
  let replayed = 0;
  // Serialize exchanges at 160ms each (~6.25 exchanges/s max — unpooled 1-per-req would
  // cap at ~6 exec/s and fail AC1!). With bounded batching (count=8), 80 commands need
  // only 10 exchanges (~1.6s total) -> ~45-50 exec/s and p50 << 500ms with 0 replays!
  let exchangeTail = Promise.resolve();
  const pool = createAssertionPool();
  const gateway = await startGateway(t, {
    config: loadConfig(cloudEnv(t)),
    manifest,
    routePolicy,
    rateLimiter: createRateLimiter({
      store: createMemoryStore(),
      classes: {
        ...RATE_CLASSES,
        "sandbox-exec": [
          { scope: "user", capacity: 200, perSecond: 100 },
          { scope: "workspace", capacity: 600, perSecond: 300 },
        ],
      },
    }),
    apiKeyAssertionPool: pool,
    handler: {
      exchange: (init) => {
        const run = exchangeTail.then(async () => {
          await new Promise((resolve) => setTimeout(resolve, 160));
          return makeBatchExchangeResponse(init);
        });
        exchangeTail = run.catch(() => {});
        return run;
      },
      upstream: (_url, init) => {
        const token = bearerTokenOf(init);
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

  const workers = 20;
  const perWorker = 4; // 80 total commands across 20 concurrent workers
  const latenciesMs = [];
  const started = performance.now();
  await Promise.all(
    Array.from({ length: workers }, async () => {
      for (let i = 0; i < perWorker; i += 1) {
        const reqStart = performance.now();
        const res = await fetch(`${gateway.base}${EXEC_SBX1}`, {
          method: "POST",
          headers: {
            "x-api-key": "bench-20w-key",
            "x-secret-key": "bench-20w-secret",
            "content-type": "application/json",
          },
          body: JSON.stringify({ command: "echo bench" }),
        });
        assert.equal(res.status, 200);
        await res.arrayBuffer();
        latenciesMs.push(performance.now() - reqStart);
      }
    }),
  );
  const elapsedSec = (performance.now() - started) / 1000;
  latenciesMs.sort((a, b) => a - b);
  const p50Ms = latenciesMs[Math.floor(latenciesMs.length * 0.5)];
  const p95Ms = latenciesMs[Math.floor(latenciesMs.length * 0.95)];
  const throughput = latenciesMs.length / elapsedSec;

  t.diagnostic(
    `20-worker serialized-160ms-exchange benchmark: ${latenciesMs.length} execs in ${elapsedSec.toFixed(3)}s = ${throughput.toFixed(1)} exec/s, p50=${p50Ms.toFixed(1)}ms, p95=${p95Ms.toFixed(1)}ms, exchanges=${gateway.calls.exchange.length}, unique_jtis=${consumedJtis.size}, replayed=${replayed}`,
  );

  assert.equal(latenciesMs.length, 80);
  assert.equal(replayed, 0, "zero assertion_replayed errors on one-use-jti EE");
  assert.equal(consumedJtis.size, 80, "every request must carry a unique jti");
  assert.ok(
    gateway.calls.exchange.length <= 12,
    `expected <= 12 batched exchanges for 80 execs, saw ${gateway.calls.exchange.length}`,
  );
  assert.ok(
    throughput >= 25,
    `expected >= 25 exec/s across 20 workers, measured ${throughput.toFixed(1)} exec/s`,
  );
  assert.ok(
    p50Ms < 500,
    `expected p50 < 500ms across 20 workers, measured ${p50Ms.toFixed(1)}ms`,
  );
});

test("sandbox file writes share their sandbox's scoped pool across file paths while preserving unique single-use jtis", async (t) => {
  const consumedJtis = new Set();
  const gateway = await startGateway(t, {
    config: loadConfig(cloudEnv(t)),
    manifest,
    routePolicy,
    rateLimiter: createRateLimiter({ store: createMemoryStore() }),
    handler: {
      exchange: (init) => makeBatchExchangeResponse(init),
      upstream: (_url, init) => {
        const token = bearerTokenOf(init);
        const { jti } = claimsOf(token);
        assert.equal(consumedJtis.has(jti), false, "jti replayed");
        consumedJtis.add(jti);
        return new Response(JSON.stringify({ ok: true }), {
          status: 200,
          headers: { "content-type": "application/json" },
        });
      },
    },
  });

  for (const filePath of [FILE_SBX1_A, FILE_SBX1_B, "/workspace/x-fixture/sandboxes/sbx-1/files/src-c.txt"]) {
    const res = await fetch(`${gateway.base}${filePath}`, {
      method: "PUT",
      headers: {
        "x-api-key": "file-write-key",
        "x-secret-key": "file-write-secret",
        "content-type": "application/json",
      },
      body: JSON.stringify({ content: "hello" }),
    });
    assert.equal(res.status, 200);
  }
  assert.equal(gateway.calls.exchange.length, 1);
  assert.equal(consumedJtis.size, 3);
});

test("20-worker parallel-exchange benchmark sustains >> 25 exec/s and p50 << 500ms with 0 jti replays", async (t) => {
  const consumedJtis = new Set();
  let replayed = 0;
  const gateway = await startGateway(t, {
    config: loadConfig(cloudEnv(t)),
    manifest,
    routePolicy,
    rateLimiter: createRateLimiter({
      store: createMemoryStore(),
      classes: {
        ...RATE_CLASSES,
        "sandbox-exec": [
          { scope: "user", capacity: 300, perSecond: 200 },
          { scope: "workspace", capacity: 900, perSecond: 600 },
        ],
      },
    }),
    handler: {
      exchange: async (init) => {
        await new Promise((resolve) => setTimeout(resolve, 40));
        return makeBatchExchangeResponse(init);
      },
      upstream: (_url, init) => {
        const token = bearerTokenOf(init);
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

  const workers = 20;
  const perWorker = 8; // 160 total commands across 20 concurrent workers
  const latenciesMs = [];
  const started = performance.now();
  await Promise.all(
    Array.from({ length: workers }, async () => {
      for (let i = 0; i < perWorker; i += 1) {
        const reqStart = performance.now();
        const res = await fetch(`${gateway.base}${EXEC_SBX1}`, {
          method: "POST",
          headers: {
            "x-api-key": "bench-20w-parallel-key",
            "x-secret-key": "bench-20w-parallel-secret",
            "content-type": "application/json",
          },
          body: JSON.stringify({ command: "echo bench-parallel" }),
        });
        assert.equal(res.status, 200);
        await res.arrayBuffer();
        latenciesMs.push(performance.now() - reqStart);
      }
    }),
  );
  const elapsedSec = (performance.now() - started) / 1000;
  latenciesMs.sort((a, b) => a - b);
  const p50Ms = latenciesMs[Math.floor(latenciesMs.length * 0.5)];
  const p95Ms = latenciesMs[Math.floor(latenciesMs.length * 0.95)];
  const throughput = latenciesMs.length / elapsedSec;

  t.diagnostic(
    `20-worker parallel-40ms-exchange benchmark: ${latenciesMs.length} execs in ${elapsedSec.toFixed(3)}s = ${throughput.toFixed(1)} exec/s, p50=${p50Ms.toFixed(1)}ms, p95=${p95Ms.toFixed(1)}ms, exchanges=${gateway.calls.exchange.length}, unique_jtis=${consumedJtis.size}, replayed=${replayed}`,
  );

  assert.equal(latenciesMs.length, 160);
  assert.equal(replayed, 0);
  assert.equal(consumedJtis.size, 160);
  assert.ok(
    gateway.calls.exchange.length <= 24,
    `expected <= 24 batched exchanges for 160 execs, saw ${gateway.calls.exchange.length}`,
  );
  assert.ok(
    throughput >= 100,
    `expected >= 100 exec/s across 20 workers with 40ms parallel exchange, measured ${throughput.toFixed(1)} exec/s`,
  );
  assert.ok(
    p50Ms < 200,
    `expected p50 < 200ms across 20 workers, measured ${p50Ms.toFixed(1)}ms`,
  );
});
