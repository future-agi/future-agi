// Comprehensive tests for bounded, scope-isolated, short-TTL single-use API-key assertion
// pooling, HMAC-authenticated gateway-only batching, zero-lag multi-scope revocation
// (Redis durable markers + Pub/Sub + signed /revocations + identity-cache coupling),
// narrowed 400 rolling-deploy fallback, 401-only retry (no retry on genuine 403), and
// 20-worker concurrency throughput against a strict one-use-jti EE.
import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import assert from "node:assert/strict";
import {
  ASSERTION_POOL_DEFAULTS,
  apiKeyAssertionPoolKey,
  createAssertionPool,
} from "../src/assertion-pool.mjs";
import {
  GATEWAY_BATCH_SIGNATURE_HEADER,
  isBatchUnsupported400,
} from "../src/credential.mjs";
import { loadConfig } from "../src/policy.mjs";
import {
  createMemoryStore,
  createRateLimiter,
  hashApiKeyCredential,
  RATE_CLASSES,
} from "../src/ratelimit.mjs";
import { createRedisClient } from "../src/ratelimit-redis.mjs";
import {
  API_KEY_REVOCATION_PREFIX,
  createApiKeyRevocationTracker,
  FI_AUTH_REVOKE_CHANNEL,
  FI_AUTH_REVOKE_HEARTBEAT_KEY,
  FI_AUTH_REVOKE_KEY_PREFIX,
  hashApiKeyPublic,
  REVOCATION_ENDPOINT,
  REVOCATION_SIGNATURE_HEADER,
  signRevocationFeedHeartbeat,
  signRevocationRequest,
  verifyRevocationFeedHeartbeat,
} from "../src/revocation.mjs";
import { compileRoutePolicy } from "../src/route-policy.mjs";
import { defaultRateLimiter } from "../src/server.mjs";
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

const HOST_KEY_ID = "gw-batch-1";
const HOST_SECRET = "s".repeat(48);

function writeHostEventsSecrets(t, keys = [{ keyId: HOST_KEY_ID, secret: HOST_SECRET }]) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "omega-gateway-secrets-"));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const file = path.join(dir, "host-events-secrets.json");
  fs.writeFileSync(
    file,
    JSON.stringify({ schemaVersion: "omega-host-events-secrets/v1", keys }),
    { mode: 0o600 },
  );
  fs.chmodSync(file, 0o600);
  return file;
}

function poolEnv(t, extra = {}) {
  return cloudEnv(t, {
    OMEGA_HOST_EVENTS_SECRETS_FILE: writeHostEventsSecrets(t),
    OMEGA_GATEWAY_HOST_EVENTS_KEY_ID: HOST_KEY_ID,
    ...extra,
  });
}

function makeVerifiedRevocationRedis({
  store = new Map(),
  keyId = HOST_KEY_ID,
  secret = HOST_SECRET,
  heartbeat = true,
  shouldFail = () => false,
} = {}) {
  const currentHeartbeat = () => {
    if (typeof heartbeat === "function") return heartbeat();
    if (heartbeat === false || heartbeat === null) return null;
    if (typeof heartbeat === "string") return heartbeat;
    return signRevocationFeedHeartbeat({
      keyId,
      key: Buffer.from(secret, "utf8"),
    });
  };
  const readKey = (key) => {
    if (store.has(key)) return store.get(key);
    if (key === FI_AUTH_REVOKE_HEARTBEAT_KEY) return currentHeartbeat();
    return null;
  };
  return {
    store,
    async command(args) {
      if (shouldFail()) throw new Error("redis unavailable");
      if (args[0] === "GET") return readKey(args[1]);
      if (args[0] === "MGET") return args.slice(1).map((k) => readKey(k));
      throw new Error(`unexpected redis command ${args[0]}`);
    },
    close() {},
  };
}

function verifyGatewayBatchSignature(init, { keyId = HOST_KEY_ID, secret = HOST_SECRET } = {}) {
  const reqBody = JSON.parse(init?.body || "{}");
  if (reqBody.count === undefined) return true;
  const sig = init?.headers?.[GATEWAY_BATCH_SIGNATURE_HEADER];
  if (typeof sig !== "string") return false;
  const match = /^t=(\d+),kid=([A-Za-z0-9][A-Za-z0-9_.-]{0,63}),v1=([0-9a-f]{64})$/.exec(sig);
  if (!match) return false;
  const [, t, kid, v1] = match;
  if (kid !== keyId) return false;
  const apiKey = init?.headers?.["x-api-key"] || "";
  const apiKeySha = crypto.createHash("sha256").update(apiKey, "utf8").digest("hex");
  const expected = crypto
    .createHmac("sha256", Buffer.from(secret, "utf8"))
    .update(`omega-gateway-api-key-batch/v1\n${t}.${reqBody.audience}.${reqBody.count}.${apiKeySha}`, "ascii")
    .digest("hex");
  return expected === v1;
}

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

const makeBatchExchangeResponse = (init, claimOverrides = {}, signingOpts = {}) => {
  const reqBody = JSON.parse(init?.body || "{}");
  if (reqBody.count !== undefined && !verifyGatewayBatchSignature(init, signingOpts)) {
    return new Response(
      JSON.stringify({ count: ["Batch assertions require a browser session."] }),
      { status: 400, headers: { "content-type": "application/json" } },
    );
  }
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

  assert.notEqual(
    kBase,
    apiKeyAssertionPoolKey({ ...base, apiKeyDigest: digestB }),
  );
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
  assert.notEqual(
    kBase,
    apiKeyAssertionPoolKey({ ...base, routePath: EXEC_SBX2 }),
  );
  assert.notEqual(
    kBase,
    apiKeyAssertionPoolKey({ ...base, rateClass: "write" }),
  );
  assert.notEqual(
    kBase,
    apiKeyAssertionPoolKey({
      ...base,
      scoped: [["org_id", IDENTITY_B.orgId]],
    }),
  );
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
  assert.notEqual(
    kBase,
    apiKeyAssertionPoolKey({
      ...base,
      issuer: "https://other-issuer.example.test/omega",
    }),
  );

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

  const browserTok = mintAssertion({
    iat: nowSec(),
    exp: nowSec() + 45,
  });
  assert.equal(
    pool.push("scope-a", { token: browserTok, claims: claimsOf(browserTok) }),
    0,
  );
  assert.equal(pool.push("scope-a", makeCred(20)), 0);
  assert.equal(pool.push("scope-a", makeCred(10)), 0);
  assert.equal(pool.size(), 0);

  const shortCred = makeCred(25);
  assert.equal(pool.push("scope-short", shortCred), 1);
  clockMs += 4_999;
  const hitShort = pool.pop("scope-short");
  assert.ok(hitShort);
  assert.equal(hitShort.token, shortCred.token);
  assert.equal(hitShort.fromPool, true);
  assert.equal(pool.pop("scope-short"), null);

  const expCred = makeCred(25);
  assert.equal(pool.push("scope-exp", expCred), 1);
  clockMs += 5_000;
  assert.equal(pool.pop("scope-exp"), null);
  assert.equal(pool.has("scope-exp"), false);

  const c1a = makeCred(45);
  const c1b = makeCred(45);
  const c2 = makeCred(45);
  const c3 = makeCred(45);
  assert.equal(pool.push("scope-1", [c1a, c1b]), 2);
  assert.equal(pool.push("scope-2", [c2]), 1);
  assert.equal(pool.size(), 2);
  assert.equal(pool.pop("scope-1")?.token, c1a.token);
  assert.equal(pool.push("scope-3", [c3]), 1);
  assert.equal(pool.size(), 2);
  assert.equal(pool.has("scope-2"), false);
  assert.equal(pool.has("scope-1"), true);
  assert.equal(pool.has("scope-3"), true);
  assert.equal(pool.stats.evictions, 1);

  const disabled = createAssertionPool({ ttlMs: 0 });
  assert.equal(disabled.push("scope-x", makeCred(45)), 0);
  assert.equal(disabled.pop("scope-x"), null);
});

test("in-flight invalidation (including deleteByApiKeyHash) prevents a stale batch mint from repopulating an invalidated scope", async () => {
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

  const pending = pool.acquire(
    "scope-race",
    async (count) => {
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
    },
    { apiKeyHash: "a".repeat(64) },
  );

  assert.equal(pool.deleteByApiKeyHash("a".repeat(64)), 1);
  releaseMint();
  await pending;

  assert.equal(pool.has("scope-race"), false);
  assert.equal(pool.tokenCount("scope-race"), 0);
});

test("gateway without OMEGA_HOST_EVENTS_SECRETS_FILE fails closed to single-token exchange (never sends unsigned batches)", async (t) => {
  const gateway = await startGateway(t, {
    config: loadConfig(cloudEnv(t)),
    manifest,
    routePolicy,
    rateLimiter: createRateLimiter({ store: createMemoryStore() }),
    handler: {
      exchange: (init) => makeBatchExchangeResponse(init),
    },
  });

  for (let i = 0; i < 2; i += 1) {
    const res = await fetch(`${gateway.base}${EXEC_SBX1}`, {
      method: "POST",
      headers: {
        "x-api-key": "unsigned-gw-key",
        "x-secret-key": "unsigned-gw-secret",
        "content-type": "application/json",
      },
      body: JSON.stringify({ command: "echo single" }),
    });
    assert.equal(res.status, 200);
  }
  assert.equal(gateway.calls.exchange.length, 2);
  for (const call of gateway.calls.exchange) {
    const body = JSON.parse(call.init.body);
    assert.equal(body.count, undefined);
    assert.equal(call.init.headers[GATEWAY_BATCH_SIGNATURE_HEADER], undefined);
  }
});

test("live gateway enforces strict cross-org, cross-key, and cross-sandbox pool isolation with signed batches and zero leaks", async (t) => {
  const consumedJtis = new Set();
  const gateway = await startGateway(t, {
    config: loadConfig(poolEnv(t)),
    manifest,
    routePolicy,
    rateLimiter: createRateLimiter({ store: createMemoryStore() }),
    revocationRedisClient: makeVerifiedRevocationRedis(),
    handler: {
      exchange: (init) => {
        assert.equal(
          verifyGatewayBatchSignature(init),
          true,
          "gateway batch exchange must carry a valid HMAC signature",
        );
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
      upstream: (_url, init) => {
        const token = bearerTokenOf(init);
        const claims = claimsOf(token);
        assert.equal(consumedJtis.has(claims.jti), false, "jti replayed");
        consumedJtis.add(claims.jti);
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

  const call = (pathStr, headers) =>
    fetch(`${gateway.base}${pathStr}`, {
      method: "POST",
      headers: { "content-type": "application/json", ...headers },
      body: JSON.stringify({ command: "echo hi" }),
    });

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

test("singleflight dedupe collapses 8 concurrent first-burst API-key calls into 1 signed upstream exchange with 8 unique single-use jtis", async (t) => {
  const consumedJtis = new Set();
  const pool = createAssertionPool();
  const gateway = await startGateway(t, {
    config: loadConfig(poolEnv(t)),
    manifest,
    routePolicy,
    rateLimiter: createRateLimiter({ store: createMemoryStore() }),
    apiKeyAssertionPool: pool,
    revocationRedisClient: makeVerifiedRevocationRedis(),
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
  assert.equal(gateway.calls.exchange.length, 1);
  assert.equal(gateway.calls.upstream.length, 8);
  assert.equal(consumedJtis.size, 8);
});

test("downstream 401 evicts all scopes and retries once; genuine 403 streams directly with zero retry", async (t) => {
  const pool = createAssertionPool();
  let upstreamMode = "ok";
  let upstreamAttempts = 0;

  const gateway = await startGateway(t, {
    config: loadConfig(poolEnv(t)),
    manifest,
    routePolicy,
    rateLimiter: createRateLimiter({ store: createMemoryStore() }),
    apiKeyAssertionPool: pool,
    revocationRedisClient: makeVerifiedRevocationRedis(),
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
        if (upstreamMode === "genuine-403") {
          return new Response(JSON.stringify({ error: "sandbox_forbidden" }), {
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

  const execCall = (pathStr = EXEC_SBX1) =>
    fetch(`${gateway.base}${pathStr}`, {
      method: "POST",
      headers: {
        "x-api-key": "retry-key",
        "x-secret-key": "retry-secret",
        "content-type": "application/json",
      },
      body: JSON.stringify({ command: "echo retry" }),
    });

  // 1. Warm pool on TWO scopes (sbx-1 and sbx-2 -> 14 pooled tokens).
  assert.equal((await execCall(EXEC_SBX1)).status, 200);
  assert.equal((await execCall(EXEC_SBX2)).status, 200);
  assert.equal(gateway.calls.exchange.length, 2);
  assert.equal(pool.tokenCount(), 14);

  // 2. Downstream 401 on sbx-1 -> evicts ALL scopes for this key (both sbx-1 and sbx-2),
  //    mints 1 fresh token, retries EE once, returns 200 transparently!
  upstreamMode = "reject-401-once";
  upstreamAttempts = 0;
  const r2 = await execCall(EXEC_SBX1);
  assert.equal(r2.status, 200);
  assert.equal(upstreamAttempts, 2, "expected initial attempt + 1 transparent retry on 401");
  assert.equal(gateway.calls.exchange.length, 3);
  assert.equal(pool.tokenCount(), 0, "all scopes for the key must be evicted immediately on 401");

  // 3. Re-warm pool, then genuine 403 -> MUST NOT retry EE or waste an exchange!
  upstreamMode = "ok";
  assert.equal((await execCall(EXEC_SBX1)).status, 200);
  assert.equal(pool.tokenCount(), 7);

  upstreamMode = "genuine-403";
  upstreamAttempts = 0;
  const exchangesBefore = gateway.calls.exchange.length;
  const r3 = await execCall(EXEC_SBX1);
  assert.equal(r3.status, 403);
  assert.deepEqual(await r3.json(), { error: "sandbox_forbidden" });
  assert.equal(upstreamAttempts, 1, "genuine 403 must NOT retry EE");
  assert.equal(
    gateway.calls.exchange.length,
    exchangesBefore,
    "genuine 403 must NOT trigger an extra session exchange",
  );
  assert.equal(pool.tokenCount(), 0, "scope pool evicted after 403 without retrying");
});

test("zero-lag revocation via durable Redis fi:auth:revoked marker forwards 0 calls to permissive mock EE across all scopes", async (t) => {
  const pool = createAssertionPool();
  const fakeRedis = new Map();
  let keyRevoked = false;
  let eeCalls = 0;
  let redisShouldFail = false;

  const revocationRedisClient = makeVerifiedRevocationRedis({
    store: fakeRedis,
    shouldFail: () => redisShouldFail,
  });

  const gateway = await startGateway(t, {
    config: loadConfig(poolEnv(t)),
    manifest,
    routePolicy,
    rateLimiter: createRateLimiter({ store: createMemoryStore() }),
    apiKeyAssertionPool: pool,
    revocationRedisClient,
    handler: {
      exchange: (init) => {
        if (keyRevoked) {
          return new Response(JSON.stringify({ code: "exchange_refused" }), {
            status: 401,
            headers: { "content-type": "application/json" },
          });
        }
        return makeBatchExchangeResponse(init);
      },
      // Permissive EE: ALWAYS accepts any valid JWT with 200 (has NO revocation signal!).
      // Proves the gateway itself stops revoked keys before forwarding!
      upstream: () => {
        eeCalls += 1;
        return new Response(JSON.stringify({ ok: true }), {
          status: 200,
          headers: { "content-type": "application/json" },
        });
      },
    },
  });

  const apiKey = "revoked-redis-key";
  const execCall = (pathStr) =>
    fetch(`${gateway.base}${pathStr}`, {
      method: "POST",
      headers: {
        "x-api-key": apiKey,
        "x-secret-key": "revoked-redis-secret",
        "content-type": "application/json",
      },
      body: JSON.stringify({ command: "echo ok" }),
    });

  // Warm pool across TWO sandboxes (14 pooled tokens total).
  assert.equal((await execCall(EXEC_SBX1)).status, 200);
  assert.equal((await execCall(EXEC_SBX2)).status, 200);
  assert.equal(pool.tokenCount(), 14);

  // Fail-closed check: if Redis errors while checking revocation, bypass pool and hit Django.
  redisShouldFail = true;
  const exchangesBeforeOutage = gateway.calls.exchange.length;
  assert.equal((await execCall(EXEC_SBX1)).status, 200);
  assert.equal(
    gateway.calls.exchange.length,
    exchangesBeforeOutage + 1,
    "Redis error must fail closed to synchronous Django exchange",
  );
  redisShouldFail = false;

  // Now revoke the key in Django + write Django's exact durable Redis marker.
  keyRevoked = true;
  const token = `${API_KEY_REVOCATION_PREFIX}${hashApiKeyPublic(apiKey)}`;
  fakeRedis.set(`${FI_AUTH_REVOKE_KEY_PREFIX}${token}`, String(Date.now() + 10));

  // Permissive mock EE would return 200 if contacted — gateway MUST forward 0 calls to EE!
  eeCalls = 0;
  const res1 = await execCall(EXEC_SBX1);
  assert.equal(res1.status, 401);
  assert.equal(eeCalls, 0, "revoked key MUST forward 0 pooled assertions to permissive EE");
  assert.equal(pool.tokenCount(), 0, "all scopes for revoked key must be dropped immediately");

  // Second sandbox scope must also forward 0 calls to EE.
  const res2 = await execCall(EXEC_SBX2);
  assert.equal(res2.status, 401);
  assert.equal(eeCalls, 0);
});

test("authenticated POST /revocations drops all pooled scopes immediately (0 forwarded calls to permissive EE) and refuses unsigned calls", async (t) => {
  const pool = createAssertionPool();
  const secretsFile = writeHostEventsSecrets(t);
  let keyRevoked = false;
  let eeCalls = 0;

  const gateway = await startGateway(t, {
    config: loadConfig(
      cloudEnv(t, {
        OMEGA_HOST_EVENTS_SECRETS_FILE: secretsFile,
        OMEGA_GATEWAY_HOST_EVENTS_KEY_ID: HOST_KEY_ID,
      }),
    ),
    manifest,
    routePolicy,
    rateLimiter: createRateLimiter({ store: createMemoryStore() }),
    apiKeyAssertionPool: pool,
    revocationRedisClient: makeVerifiedRevocationRedis(),
    handler: {
      exchange: (init) => {
        if (keyRevoked) {
          return new Response(JSON.stringify({ code: "exchange_refused" }), {
            status: 401,
            headers: { "content-type": "application/json" },
          });
        }
        return makeBatchExchangeResponse(init);
      },
      // Permissive mock EE always returns 200!
      upstream: () => {
        eeCalls += 1;
        return new Response(JSON.stringify({ ok: true }), {
          status: 200,
          headers: { "content-type": "application/json" },
        });
      },
    },
  });

  const apiKey = "webhook-revoked-key";
  const execCall = (pathStr) =>
    fetch(`${gateway.base}${pathStr}`, {
      method: "POST",
      headers: {
        "x-api-key": apiKey,
        "x-secret-key": "webhook-revoked-secret",
        "content-type": "application/json",
      },
      body: JSON.stringify({ command: "echo ok" }),
    });

  // Warm pool across two sandboxes.
  assert.equal((await execCall(EXEC_SBX1)).status, 200);
  assert.equal((await execCall(EXEC_SBX2)).status, 200);
  assert.equal(pool.tokenCount(), 14);

  const revokeBody = JSON.stringify({
    tokens: [`${API_KEY_REVOCATION_PREFIX}${hashApiKeyPublic(apiKey)}`],
  });

  // 1. Unsigned / wrong-signature call is refused 401 and leaves pool untouched.
  const unauth = await fetch(`${gateway.base}${REVOCATION_ENDPOINT}`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: revokeBody,
  });
  assert.equal(unauth.status, 401);
  assert.equal(pool.tokenCount(), 14);

  // 2. Properly HMAC-signed revocation drops ALL scopes immediately.
  keyRevoked = true;
  const sig = signRevocationRequest(
    { keyId: HOST_KEY_ID, key: Buffer.from(HOST_SECRET, "utf8") },
    revokeBody,
  );
  const okRevoke = await fetch(`${gateway.base}${REVOCATION_ENDPOINT}`, {
    method: "POST",
    headers: {
      "content-type": "application/json",
      [REVOCATION_SIGNATURE_HEADER]: sig,
    },
    body: revokeBody,
  });
  assert.equal(okRevoke.status, 200);
  assert.deepEqual(await okRevoke.json(), { ok: true, revoked: 1 });
  assert.equal(pool.tokenCount(), 0);

  // 3. Subsequent calls forward 0 requests to permissive EE!
  eeCalls = 0;
  assert.equal((await execCall(EXEC_SBX1)).status, 401);
  assert.equal((await execCall(EXEC_SBX2)).status, 401);
  assert.equal(eeCalls, 0);
});

test("evicting apiKeyIdentityCache drops pooled assertions so revoked key forwards 0 calls to permissive EE", async (t) => {
  const pool = createAssertionPool();
  const identityCache = new Map();
  let keyRevoked = false;
  let eeCalls = 0;

  const gateway = await startGateway(t, {
    config: loadConfig(poolEnv(t)),
    manifest,
    routePolicy,
    rateLimiter: createRateLimiter({ store: createMemoryStore() }),
    apiKeyIdentityCache: identityCache,
    apiKeyAssertionPool: pool,
    revocationRedisClient: makeVerifiedRevocationRedis(),
    handler: {
      exchange: (init) => {
        if (keyRevoked) {
          return new Response(JSON.stringify({ code: "exchange_refused" }), {
            status: 401,
            headers: { "content-type": "application/json" },
          });
        }
        return makeBatchExchangeResponse(init);
      },
      upstream: () => {
        eeCalls += 1;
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
        "x-api-key": "idcache-revoked-key",
        "x-secret-key": "idcache-revoked-secret",
        "content-type": "application/json",
      },
      body: JSON.stringify({ command: "echo ok" }),
    });

  assert.equal((await execCall()).status, 200);
  assert.equal(pool.tokenCount(), 7);
  assert.equal(identityCache.size, 1);

  // Evict identity cache entry + revoke key in Django.
  identityCache.clear();
  keyRevoked = true;
  eeCalls = 0;

  const res = await execCall();
  assert.equal(res.status, 401);
  assert.equal(eeCalls, 0, "evicted identity cache must never serve stale pooled assertions");
  assert.equal(pool.tokenCount(), 0);
});

test(
  "real Redis verified Django revocation feed (dedicated URL + signed heartbeat + fi:auth:revoke pub/sub + durable marker) enables pooling and evicts with 0 lag",
  { skip: !process.env.REDIS_URL },
  async (t) => {
    const pool = createAssertionPool();
    const baseRedis = process.env.REDIS_URL.replace(/\/\d+$/, "");
    const rateLimitRedisUrl = `${baseRedis}/10`;
    const authRevocationRedisUrl = `${baseRedis}/11`;
    const cfg = loadConfig(
      poolEnv(t, {
        OMEGA_GATEWAY_RATE_LIMIT_REDIS_URL: rateLimitRedisUrl,
        OMEGA_GATEWAY_AUTH_REVOCATION_REDIS_URL: authRevocationRedisUrl,
        OMEGA_GATEWAY_ALLOW_INSECURE_REDIS_IN_CLOUD: "on",
      }),
    );
    const adminRedis = createRedisClient(cfg.authRevocationStore);
    t.after(() => adminRedis.close());

    // Publish Django's signed revocation feed heartbeat onto Django's Redis DB 11.
    const signedHeartbeat = signRevocationFeedHeartbeat({
      keyId: HOST_KEY_ID,
      key: Buffer.from(HOST_SECRET, "utf8"),
    });
    await adminRedis.command([
      "SET",
      FI_AUTH_REVOKE_HEARTBEAT_KEY,
      signedHeartbeat,
      "EX",
      "60",
    ]);

    let keyRevoked = false;
    let eeCalls = 0;
    const gateway = await startGateway(t, {
      config: cfg,
      manifest,
      routePolicy,
      rateLimiter: defaultRateLimiter(cfg, () => {}),
      apiKeyAssertionPool: pool,
      handler: {
        exchange: (init) => {
          if (keyRevoked) {
            return new Response(JSON.stringify({ code: "exchange_refused" }), {
              status: 401,
              headers: { "content-type": "application/json" },
            });
          }
          return makeBatchExchangeResponse(init);
        },
        upstream: () => {
          eeCalls += 1;
          return new Response(JSON.stringify({ ok: true }), {
            status: 200,
            headers: { "content-type": "application/json" },
          });
        },
      },
    });
    assert.equal(await gateway.gateway.revocationTracker.waitUntilSubscribed(2_000), true);

    const apiKey = `real-redis-revoke-${crypto.randomUUID()}`;
    const token = `${API_KEY_REVOCATION_PREFIX}${hashApiKeyPublic(apiKey)}`;
    const durableKey = `${FI_AUTH_REVOKE_KEY_PREFIX}${token}`;
    t.after(async () => {
      await adminRedis.command(["DEL", durableKey, FI_AUTH_REVOKE_HEARTBEAT_KEY]).catch(() => {});
    });

    const execCall = (pathStr) =>
      fetch(`${gateway.base}${pathStr}`, {
        method: "POST",
        headers: {
          "x-api-key": apiKey,
          "x-secret-key": "real-redis-secret",
          "content-type": "application/json",
        },
        body: JSON.stringify({ command: "echo redis" }),
      });

    assert.equal((await execCall(EXEC_SBX1)).status, 200);
    assert.equal((await execCall(EXEC_SBX2)).status, 200);
    assert.equal(pool.tokenCount(), 14);

    // Emit the exact Django publish_key_revocation Redis commands on DB 11!
    keyRevoked = true;
    await adminRedis.command(["SET", durableKey, String(Date.now() + 10), "EX", "60"]);
    await adminRedis.command(["PUBLISH", FI_AUTH_REVOKE_CHANNEL, token]);

    // Give Pub/Sub a brief moment, though even without waiting durable MGET catches it.
    await new Promise((resolve) => setTimeout(resolve, 25));

    eeCalls = 0;
    assert.equal((await execCall(EXEC_SBX1)).status, 401);
    assert.equal((await execCall(EXEC_SBX2)).status, 401);
    assert.equal(eeCalls, 0);
    assert.equal(pool.tokenCount(), 0);
  },
);

test("rolling-deploy 400 fallback triggers ONLY for batch-unsupported 400s (not unrelated 400s), and mismatched batch identity is refused", async (t) => {
  assert.equal(
    isBatchUnsupported400({ count: ["Batch assertions require a browser session."] }),
    true,
  );
  assert.equal(
    isBatchUnsupported400({
      status: false,
      details: { count: ["Batch assertions require a browser session."] },
      detail: "Batch assertions require a browser session.",
    }),
    true,
  );
  assert.equal(isBatchUnsupported400({ detail: "Invalid organization header" }), false);
  assert.equal(
    isBatchUnsupported400({ count: ["Ensure this value is less than or equal to 8."] }),
    false,
  );

  let mode = "legacy-batch-400";
  const gateway = await startGateway(t, {
    config: loadConfig(poolEnv(t)),
    manifest,
    routePolicy,
    rateLimiter: createRateLimiter({ store: createMemoryStore() }),
    revocationRedisClient: makeVerifiedRevocationRedis(),
    handler: {
      exchange: (init) => {
        const body = JSON.parse(init?.body || "{}");
        if (mode === "legacy-batch-400" && body.count !== undefined) {
          return new Response(
            JSON.stringify({
              count: ["Batch assertions require a browser session."],
            }),
            { status: 400, headers: { "content-type": "application/json" } },
          );
        }
        if (mode === "unrelated-400") {
          return new Response(
            JSON.stringify({ detail: "Invalid organization header" }),
            { status: 400, headers: { "content-type": "application/json" } },
          );
        }
        if (mode === "mismatched-batch") {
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

  // 1. Legacy batch-unsupported 400 falls back once to single-token exchange.
  const ok = await call("legacy-issuer-key");
  assert.equal(ok.status, 200);
  assert.equal(gateway.calls.exchange.length, 2, "batch-unsupported 400 -> 1 single-token fallback");

  // 2. Unrelated 400 MUST NOT fall back (exactly 1 exchange call).
  mode = "unrelated-400";
  const exchangesBefore = gateway.calls.exchange.length;
  const unrelated = await call("unrelated-400-key");
  assert.equal(unrelated.status, 401);
  assert.equal(
    gateway.calls.exchange.length,
    exchangesBefore + 1,
    "unrelated 400 must NOT retry with single-token fallback",
  );

  // 3. Mismatched batch identity fails closed.
  mode = "mismatched-batch";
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
  let exchangeTail = Promise.resolve();
  const pool = createAssertionPool();
  const gateway = await startGateway(t, {
    config: loadConfig(poolEnv(t)),
    manifest,
    routePolicy,
    revocationRedisClient: makeVerifiedRevocationRedis(),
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
  const perWorker = 4;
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
  assert.equal(replayed, 0);
  assert.equal(consumedJtis.size, 80);
  assert.ok(gateway.calls.exchange.length <= 12);
  assert.ok(throughput >= 25);
  assert.ok(p50Ms < 500);
});

test("sandbox file writes share their sandbox's scoped pool across file paths while preserving unique single-use jtis", async (t) => {
  const consumedJtis = new Set();
  const gateway = await startGateway(t, {
    config: loadConfig(poolEnv(t)),
    manifest,
    routePolicy,
    rateLimiter: createRateLimiter({ store: createMemoryStore() }),
    revocationRedisClient: makeVerifiedRevocationRedis(),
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
    config: loadConfig(poolEnv(t)),
    manifest,
    routePolicy,
    revocationRedisClient: makeVerifiedRevocationRedis(),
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
  const perWorker = 8;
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
  assert.ok(gateway.calls.exchange.length <= 24);
  assert.ok(throughput >= 100);
  assert.ok(p50Ms < 200);
});


test("memory-store mode (no revocation Redis) disables API-key assertion pooling (count=1, 0 cached assertions)", async (t) => {
  const pool = createAssertionPool();
  let keyRevoked = false;
  let eeCalls = 0;

  const gateway = await startGateway(t, {
    config: loadConfig(poolEnv(t)),
    manifest,
    routePolicy,
    rateLimiter: createRateLimiter({ store: createMemoryStore() }),
    apiKeyAssertionPool: pool,
    handler: {
      exchange: (init) => {
        if (keyRevoked) {
          return new Response(JSON.stringify({ code: "exchange_refused" }), {
            status: 401,
            headers: { "content-type": "application/json" },
          });
        }
        return makeBatchExchangeResponse(init);
      },
      upstream: () => {
        eeCalls += 1;
        return new Response(JSON.stringify({ ok: true }), {
          status: 200,
          headers: { "content-type": "application/json" },
        });
      },
    },
  });

  assert.equal(gateway.gateway.revocationTracker.hasRedis, false);

  const execCall = () =>
    fetch(`${gateway.base}${EXEC_SBX1}`, {
      method: "POST",
      headers: {
        "x-api-key": "memory-mode-key",
        "x-secret-key": "memory-mode-secret",
        "content-type": "application/json",
      },
      body: JSON.stringify({ command: "echo mem" }),
    });

  for (let i = 0; i < 3; i += 1) {
    assert.equal((await execCall()).status, 200);
  }
  assert.equal(gateway.calls.exchange.length, 3, "every exec must exchange fresh in memory mode");
  assert.equal(pool.tokenCount(), 0, "pool must remain empty in memory mode");
  for (const call of gateway.calls.exchange) {
    const body = JSON.parse(call.init.body);
    assert.equal(body.count, undefined, "memory mode must never request batch count");
  }

  // Disabling the key stops access on the very next call with 0 forwarded EE calls.
  keyRevoked = true;
  eeCalls = 0;
  assert.equal((await execCall()).status, 401);
  assert.equal(eeCalls, 0);
});

test("dedicated revocation Redis without active Django heartbeat (missing, stale, or wrong secret) fails closed to count=1", async (t) => {
  const secretsFile = writeHostEventsSecrets(t);
  let activeHeartbeat = null;
  const pool = createAssertionPool();
  let keyRevoked = false;
  let eeCalls = 0;

  const gateway = await startGateway(t, {
    config: loadConfig(
      cloudEnv(t, {
        OMEGA_HOST_EVENTS_SECRETS_FILE: secretsFile,
        OMEGA_GATEWAY_HOST_EVENTS_KEY_ID: HOST_KEY_ID,
      }),
    ),
    manifest,
    routePolicy,
    rateLimiter: createRateLimiter({ store: createMemoryStore() }),
    apiKeyAssertionPool: pool,
    revocationRedisClient: makeVerifiedRevocationRedis({
      heartbeat: () => activeHeartbeat,
    }),
    handler: {
      exchange: (init) => {
        if (keyRevoked) {
          return new Response(JSON.stringify({ code: "exchange_refused" }), {
            status: 401,
            headers: { "content-type": "application/json" },
          });
        }
        return makeBatchExchangeResponse(init);
      },
      upstream: () => {
        eeCalls += 1;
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
        "x-api-key": "hb-gated-key",
        "x-secret-key": "hb-gated-secret",
        "content-type": "application/json",
      },
      body: JSON.stringify({ command: "echo hb" }),
    });

  // 1. Missing heartbeat -> count=1, 0 pooled assertions.
  assert.equal((await execCall()).status, 200);
  assert.equal(pool.tokenCount(), 0);
  assert.equal(JSON.parse(gateway.calls.exchange.at(-1).init.body).count, undefined);

  // 2. Stale heartbeat (> 60s old) -> count=1, 0 pooled assertions.
  activeHeartbeat = signRevocationFeedHeartbeat(
    { keyId: HOST_KEY_ID, key: Buffer.from(HOST_SECRET, "utf8") },
    Date.now() - 120_000,
  );
  assert.equal((await execCall()).status, 200);
  assert.equal(pool.tokenCount(), 0);
  assert.equal(JSON.parse(gateway.calls.exchange.at(-1).init.body).count, undefined);

  // 3. Wrong-secret heartbeat -> count=1, 0 pooled assertions.
  activeHeartbeat = signRevocationFeedHeartbeat({
    keyId: HOST_KEY_ID,
    key: Buffer.from("w".repeat(48), "utf8"),
  });
  assert.equal((await execCall()).status, 200);
  assert.equal(pool.tokenCount(), 0);
  assert.equal(JSON.parse(gateway.calls.exchange.at(-1).init.body).count, undefined);

  // 4. Valid fresh Django heartbeat -> pooling activates cleanly!
  activeHeartbeat = signRevocationFeedHeartbeat({
    keyId: HOST_KEY_ID,
    key: Buffer.from(HOST_SECRET, "utf8"),
  });
  assert.equal((await execCall()).status, 200);
  assert.equal(pool.tokenCount(), 7);
  assert.equal(JSON.parse(gateway.calls.exchange.at(-1).init.body).count, 8);

  // 5. Heartbeat disappears mid-flight + key is revoked -> MUST fail closed (0 EE calls)!
  activeHeartbeat = null;
  keyRevoked = true;
  eeCalls = 0;
  assert.equal((await execCall()).status, 401);
  assert.equal(eeCalls, 0, "missing heartbeat must bypass pool and never forward stale assertions");
});

test(
  "live Redis: setting ONLY OMEGA_GATEWAY_RATE_LIMIT_REDIS_URL (without OMEGA_GATEWAY_AUTH_REVOCATION_REDIS_URL) disables pooling (count=1)",
  { skip: !process.env.REDIS_URL },
  async (t) => {
    const pool = createAssertionPool();
    const redisUrl = `${process.env.REDIS_URL.replace(/\/\d+$/, "")}/12`;
    const cfg = loadConfig(
      poolEnv(t, {
        OMEGA_GATEWAY_RATE_LIMIT_REDIS_URL: redisUrl,
        OMEGA_GATEWAY_ALLOW_INSECURE_REDIS_IN_CLOUD: "on",
      }),
    );
    assert.equal(cfg.authRevocationStore, null);

    let keyRevoked = false;
    let eeCalls = 0;
    const gateway = await startGateway(t, {
      config: cfg,
      manifest,
      routePolicy,
      rateLimiter: defaultRateLimiter(cfg, () => {}),
      apiKeyAssertionPool: pool,
      handler: {
        exchange: (init) => {
          if (keyRevoked) {
            return new Response(JSON.stringify({ code: "exchange_refused" }), {
              status: 401,
              headers: { "content-type": "application/json" },
            });
          }
          return makeBatchExchangeResponse(init);
        },
        upstream: () => {
          eeCalls += 1;
          return new Response(JSON.stringify({ ok: true }), {
            status: 200,
            headers: { "content-type": "application/json" },
          });
        },
      },
    });

    assert.equal(gateway.gateway.revocationTracker.hasRedis, false);
    const execCall = () =>
      fetch(`${gateway.base}${EXEC_SBX1}`, {
        method: "POST",
        headers: {
          "x-api-key": "split-redis-key",
          "x-secret-key": "split-redis-secret",
          "content-type": "application/json",
        },
        body: JSON.stringify({ command: "echo split" }),
      });

    assert.equal((await execCall()).status, 200);
    assert.equal((await execCall()).status, 200);
    assert.equal(gateway.calls.exchange.length, 2);
    assert.equal(pool.tokenCount(), 0);
    for (const call of gateway.calls.exchange) {
      assert.equal(JSON.parse(call.init.body).count, undefined);
    }

    // Disabling the key in Django takes effect immediately (0 calls forwarded to EE).
    keyRevoked = true;
    eeCalls = 0;
    assert.equal((await execCall()).status, 401);
    assert.equal(eeCalls, 0);
  },
);

test(
  "live Redis: dedicated OMEGA_GATEWAY_AUTH_REVOCATION_REDIS_URL fails closed when Django heartbeat is absent or removed",
  { skip: !process.env.REDIS_URL },
  async (t) => {
    const pool = createAssertionPool();
    const baseRedis = process.env.REDIS_URL.replace(/\/\d+$/, "");
    const authRevocationRedisUrl = `${baseRedis}/13`;
    const cfg = loadConfig(
      poolEnv(t, {
        OMEGA_GATEWAY_RATE_LIMIT_REDIS_URL: `${baseRedis}/12`,
        OMEGA_GATEWAY_AUTH_REVOCATION_REDIS_URL: authRevocationRedisUrl,
        OMEGA_GATEWAY_ALLOW_INSECURE_REDIS_IN_CLOUD: "on",
      }),
    );
    const adminRedis = createRedisClient(cfg.authRevocationStore);
    t.after(() => adminRedis.close());
    await adminRedis.command(["DEL", FI_AUTH_REVOKE_HEARTBEAT_KEY]);
    t.after(async () => {
      await adminRedis.command(["DEL", FI_AUTH_REVOKE_HEARTBEAT_KEY]).catch(() => {});
    });

    let keyRevoked = false;
    let eeCalls = 0;
    const gateway = await startGateway(t, {
      config: cfg,
      manifest,
      routePolicy,
      rateLimiter: defaultRateLimiter(cfg, () => {}),
      apiKeyAssertionPool: pool,
      handler: {
        exchange: (init) => {
          if (keyRevoked) {
            return new Response(JSON.stringify({ code: "exchange_refused" }), {
              status: 401,
              headers: { "content-type": "application/json" },
            });
          }
          return makeBatchExchangeResponse(init);
        },
        upstream: () => {
          eeCalls += 1;
          return new Response(JSON.stringify({ ok: true }), {
            status: 200,
            headers: { "content-type": "application/json" },
          });
        },
      },
    });
    assert.equal(await gateway.gateway.revocationTracker.waitUntilSubscribed(2_000), true);

    const execCall = () =>
      fetch(`${gateway.base}${EXEC_SBX1}`, {
        method: "POST",
        headers: {
          "x-api-key": "live-no-hb-key",
          "x-secret-key": "live-no-hb-secret",
          "content-type": "application/json",
        },
        body: JSON.stringify({ command: "echo no-hb" }),
      });

    // Without Django's heartbeat on DB 13 (e.g. pointed at the wrong Redis), pooling MUST stay disabled!
    assert.equal((await execCall()).status, 200);
    assert.equal((await execCall()).status, 200);
    assert.equal(gateway.calls.exchange.length, 2);
    assert.equal(pool.tokenCount(), 0);
    for (const call of gateway.calls.exchange) {
      assert.equal(JSON.parse(call.init.body).count, undefined);
    }

    // Once Django publishes a valid signed heartbeat on DB 13, pooling activates.
    const hb = signRevocationFeedHeartbeat({
      keyId: HOST_KEY_ID,
      key: Buffer.from(HOST_SECRET, "utf8"),
    });
    await adminRedis.command(["SET", FI_AUTH_REVOKE_HEARTBEAT_KEY, hb, "EX", "60"]);
    assert.equal((await execCall()).status, 200);
    assert.equal(pool.tokenCount(), 7);
    assert.equal(JSON.parse(gateway.calls.exchange.at(-1).init.body).count, 8);

    // Deleting the heartbeat mid-flight causes immediate fail-closed bypass (0 pooled assertions forwarded).
    await adminRedis.command(["DEL", FI_AUTH_REVOKE_HEARTBEAT_KEY]);
    keyRevoked = true;
    eeCalls = 0;
    assert.equal((await execCall()).status, 401);
    assert.equal(eeCalls, 0);
  },
);

test("loadConfig parses OMEGA_GATEWAY_AUTH_REVOCATION_REDIS_URL independently of rate-limit Redis and enforces mode fences", (t) => {
  const withoutAuthRedis = loadConfig(cloudEnv(t));
  assert.equal(withoutAuthRedis.authRevocationStore, null);

  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "omega-gw-auth-redis-pw-"));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const pwFile = path.join(dir, "redis.pass");
  fs.writeFileSync(pwFile, "super-secret-redis-pw\n", { mode: 0o600 });

  const withAuthRedis = loadConfig(
    cloudEnv(t, {
      OMEGA_GATEWAY_AUTH_REVOCATION_REDIS_URL: "rediss://django-redis.example.test:6381/4",
      OMEGA_GATEWAY_AUTH_REVOCATION_REDIS_PASSWORD_FILE: pwFile,
    }),
  );
  assert.deepEqual(withAuthRedis.authRevocationStore, {
    kind: "redis",
    tls: true,
    host: "django-redis.example.test",
    port: 6381,
    username: "",
    password: "super-secret-redis-pw",
    db: 4,
  });

  // Cloud mode refuses plain redis:// unless OMEGA_GATEWAY_ALLOW_INSECURE_REDIS_IN_CLOUD=on.
  assert.throws(
    () =>
      loadConfig(
        cloudEnv(t, {
          OMEGA_GATEWAY_AUTH_REVOCATION_REDIS_URL: "redis://django-redis.example.test:6379/0",
        }),
      ),
    /OMEGA_GATEWAY_AUTH_REVOCATION_REDIS_URL must use rediss:\/\//,
  );

  // Verify revocation heartbeat helper round-trip + rejection of malformed/stale/wrong-secret values.
  const secretsFile = writeHostEventsSecrets(t);
  const nowMs = 1_700_000_000_000;
  const good = signRevocationFeedHeartbeat(
    { keyId: HOST_KEY_ID, key: Buffer.from(HOST_SECRET, "utf8") },
    nowMs,
  );
  assert.equal(
    verifyRevocationFeedHeartbeat({ secretsFile, value: good, now: nowMs + 5_000 }).ok,
    true,
  );
  assert.equal(
    verifyRevocationFeedHeartbeat({ secretsFile, value: good, now: nowMs + 61_000 }).reason,
    "heartbeat_stale",
  );
  assert.equal(
    verifyRevocationFeedHeartbeat({ secretsFile, value: null, now: nowMs }).reason,
    "heartbeat_missing",
  );

  // Unit check: tracker without Redis fails closed on BOTH verifyFeed and checkRevoked.
  const noRedisTracker = createApiKeyRevocationTracker({ secretsFile });
  assert.equal(noRedisTracker.hasRedis, false);
  assert.equal(noRedisTracker.isSubscriberReady(), false);
  return Promise.all([
    noRedisTracker.verifyFeed().then((r) => assert.deepEqual(r, { ok: false, reason: "no_redis" })),
    noRedisTracker
      .checkRevoked({ apiKeyHash: "a".repeat(64), mintedAt: 1 })
      .then((r) => assert.deepEqual(r, { revoked: false, unavailable: true, source: "no-redis" })),
  ]);
});

test(
  "live Redis: reference-install default cloud env (stack Redis + insecure flag + shared keyring) enables pooling automatically after Django heartbeat and sustains >= 25 exec/s",
  { skip: !process.env.REDIS_URL },
  async (t) => {
    const pool = createAssertionPool();
    const baseRedis = process.env.REDIS_URL.replace(/\/\d+$/, "");
    const authRevocationRedisUrl = `${baseRedis}/13`;
    const secretsFile = writeHostEventsSecrets(t);

    // Reference Helm default env on non-TLS stack Redis: no OMEGA_GATEWAY_ASSERTION_CACHE_*
    // overrides needed; pooling activates automatically once Django's first exchange writes
    // the signed heartbeat into the shared revocation Redis.
    const config = loadConfig(
      cloudEnv(t, {
        OMEGA_GATEWAY_RATE_LIMIT_REDIS_URL: `${baseRedis}/14`,
        OMEGA_GATEWAY_AUTH_REVOCATION_REDIS_URL: authRevocationRedisUrl,
        OMEGA_GATEWAY_ALLOW_INSECURE_REDIS_IN_CLOUD: "on",
        OMEGA_HOST_EVENTS_SECRETS_FILE: secretsFile,
        OMEGA_GATEWAY_HOST_EVENTS_KEY_ID: HOST_KEY_ID,
      }),
    );
    assert.equal(config.authRevocationStore?.kind, "redis");
    assert.equal(config.assertionCache.batchSize, 8);
    assert.equal(config.assertionCache.ttlMs, 15_000);

    const adminRedis = createRedisClient(config.authRevocationStore);
    t.after(() => adminRedis.close());
    await adminRedis.command(["DEL", FI_AUTH_REVOKE_HEARTBEAT_KEY]);
    t.after(async () => {
      await adminRedis.command(["DEL", FI_AUTH_REVOKE_HEARTBEAT_KEY]).catch(() => {});
    });

    const consumedJtis = new Set();
    let replayed = 0;
    let exchangeCount = 0;
    let exchangeTail = Promise.resolve();

    const gateway = await startGateway(t, {
      config,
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
          return new Response(JSON.stringify({ ok: true, jti }), {
            status: 200,
            headers: { "content-type": "application/json" },
          });
        },
        exchange: async (init) => {
          const run = async () => {
            exchangeCount += 1;
            // Simulate 160ms Django session-exchange latency (~6 req/s unpooled ceiling).
            await new Promise((r) => setTimeout(r, 160));
            // Django publishes the signed heartbeat on API-key session exchange.
            const hb = signRevocationFeedHeartbeat({
              keyId: HOST_KEY_ID,
              key: Buffer.from(HOST_SECRET, "utf8"),
            });
            await adminRedis.command([
              "SET",
              FI_AUTH_REVOKE_HEARTBEAT_KEY,
              hb,
              "EX",
              "60",
            ]);
            return makeBatchExchangeResponse(init);
          };
          const result = exchangeTail.then(run, run);
          exchangeTail = result.then(() => {}, () => {});
          return result;
        },
      },
    });

    assert.equal(await gateway.gateway.revocationTracker.waitUntilSubscribed(2_000), true);

    // Warm-up single command triggers Django's first exchange + signed heartbeat write.
    const warmup = await fetch(`${gateway.base}${EXEC_SBX1}`, {
      method: "POST",
      headers: {
        "x-api-key": "ref-install-key",
        "x-secret-key": "ref-install-secret",
        "content-type": "application/json",
      },
      body: JSON.stringify({ command: "echo warmup" }),
    });
    assert.equal(warmup.status, 200);
    assert.equal(exchangeCount, 1);

    // Sustained 20-worker burst of 80 sandbox commands must pool by default (>= 25 exec/s).
    const totalRequests = 80;
    const workers = 20;
    const perWorker = totalRequests / workers;
    const t0 = performance.now();
    await Promise.all(
      Array.from({ length: workers }, async () => {
        for (let i = 0; i < perWorker; i += 1) {
          const res = await fetch(`${gateway.base}${EXEC_SBX1}`, {
            method: "POST",
            headers: {
              "x-api-key": "ref-install-key",
              "x-secret-key": "ref-install-secret",
              "content-type": "application/json",
            },
            body: JSON.stringify({ command: `echo ${i}` }),
          });
          assert.equal(res.status, 200);
        }
      }),
    );
    const elapsedSec = (performance.now() - t0) / 1000;
    const throughput = totalRequests / elapsedSec;
    t.diagnostic(
      `reference-install default-on benchmark: ${totalRequests} execs in ${elapsedSec.toFixed(3)}s = ${throughput.toFixed(1)} exec/s, exchanges=${exchangeCount}, unique_jtis=${consumedJtis.size}, replayed=${replayed}`,
    );
    assert.equal(replayed, 0, "must never replay a single-use jti");
    assert.equal(consumedJtis.size, totalRequests + 1);
    assert.ok(
      exchangeCount <= 12,
      `expected batched exchanges (<= 12) instead of unpooled (${exchangeCount})`,
    );
    assert.ok(
      throughput >= 25,
      `expected default-on pooled throughput >= 25 exec/s, got ${throughput.toFixed(1)} exec/s`,
    );
  },
);

test(
  "live Redis: Standalone local-container default env (app Redis + shared keyring) enables pooling automatically after Django heartbeat and sustains >= 25 exec/s across 20 workers",
  { skip: !process.env.REDIS_URL },
  async (t) => {
    const pool = createAssertionPool();
    const baseRedis = process.env.REDIS_URL.replace(/\/\d+$/, "");
    const authRevocationRedisUrl = `${baseRedis}/12`;
    const secretsFile = writeHostEventsSecrets(t, [
      { keyId: "selfhost-1", secret: HOST_SECRET },
    ]);
    const baseCloud = cloudEnv(t);

    // Exact Standalone compose overlay defaults: local-container mode, dedicated
    // stack revocation Redis DB 0 (using DB 12 in test for isolation), shared
    // host-events keyring with selfhost-1, and NO OMEGA_GATEWAY_ASSERTION_CACHE_* overrides.
    const config = loadConfig({
      OMEGA_GATEWAY_MODE: "local-container",
      HOST: "127.0.0.1",
      PORT: "0",
      OMEGA_GATEWAY_BASE_PATH: "/omega/api",
      OMEGA_GATEWAY_LOCAL_HOSTS: "host.docker.internal,app,omega-ee,127.0.0.1,localhost",
      OMEGA_REMOTE_BASE_URL: "http://127.0.0.1:8787",
      OMEGA_SESSION_EXCHANGE_URL: "http://127.0.0.1:8000/accounts/omega/session-exchange/",
      OMEGA_ALLOWED_ORIGINS: "http://localhost:3000",
      OMEGA_ASSERTION_ISSUER: baseCloud.OMEGA_ASSERTION_ISSUER,
      OMEGA_ASSERTION_JWKS_FILE: baseCloud.OMEGA_ASSERTION_JWKS_FILE,
      OMEGA_GATEWAY_ROUTE_POLICY_FILE: path.resolve(import.meta.dirname, "../config/selfhost-route-policy.json"),
      OMEGA_HOST_EVENTS_SECRETS_FILE: secretsFile,
      OMEGA_GATEWAY_HOST_EVENTS_KEY_ID: "selfhost-1",
      OMEGA_GATEWAY_AUTH_REVOCATION_REDIS_URL: authRevocationRedisUrl,
    });
    assert.equal(config.mode, "local-container");
    assert.equal(config.authRevocationStore?.kind, "redis");
    assert.equal(config.assertionCache.batchSize, 8);
    assert.equal(config.assertionCache.ttlMs, 15_000);

    const adminRedis = createRedisClient(config.authRevocationStore);
    t.after(() => adminRedis.close());
    await adminRedis.command(["DEL", FI_AUTH_REVOKE_HEARTBEAT_KEY]);
    t.after(async () => {
      await adminRedis.command(["DEL", FI_AUTH_REVOKE_HEARTBEAT_KEY]).catch(() => {});
    });

    const consumedJtis = new Set();
    let replayed = 0;
    let exchangeCount = 0;
    let exchangeTail = Promise.resolve();

    const gateway = await startGateway(t, {
      config,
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
          return new Response(JSON.stringify({ ok: true, jti }), {
            status: 200,
            headers: { "content-type": "application/json" },
          });
        },
        exchange: async (init) => {
          const run = async () => {
            exchangeCount += 1;
            assert.equal(
              verifyGatewayBatchSignature(init, {
                keyId: "selfhost-1",
                secret: HOST_SECRET,
              }),
              true,
              "Standalone gateway batch exchange must carry valid selfhost-1 HMAC signature",
            );
            // Simulate 160ms Django session-exchange latency (~6 req/s unpooled ceiling).
            await new Promise((r) => setTimeout(r, 160));
            // Standalone Django app writes the signed heartbeat to its bundled Redis.
            const hb = signRevocationFeedHeartbeat({
              keyId: "selfhost-1",
              key: Buffer.from(HOST_SECRET, "utf8"),
            });
            await adminRedis.command([
              "SET",
              FI_AUTH_REVOKE_HEARTBEAT_KEY,
              hb,
              "EX",
              "60",
            ]);
            return makeBatchExchangeResponse(init, {}, { keyId: "selfhost-1", secret: HOST_SECRET });
          };
          const result = exchangeTail.then(run, run);
          exchangeTail = result.then(() => {}, () => {});
          return result;
        },
      },
    });

    assert.equal(await gateway.gateway.revocationTracker.waitUntilSubscribed(2_000), true);

    // Warm-up single command triggers Django's first exchange + signed heartbeat write.
    const warmup = await fetch(`${gateway.base}/omega/api${EXEC_SBX1}`, {
      method: "POST",
      headers: {
        "x-api-key": "standalone-default-key",
        "x-secret-key": "standalone-default-secret",
        "content-type": "application/json",
      },
      body: JSON.stringify({ command: "echo warmup" }),
    });
    assert.equal(warmup.status, 200);
    assert.equal(exchangeCount, 1);

    // Sustained 20-worker burst of 80 sandbox commands must pool by default (>= 25 exec/s).
    const totalRequests = 80;
    const workers = 20;
    const perWorker = totalRequests / workers;
    const t0 = performance.now();
    await Promise.all(
      Array.from({ length: workers }, async () => {
        for (let i = 0; i < perWorker; i += 1) {
          const res = await fetch(`${gateway.base}/omega/api${EXEC_SBX1}`, {
            method: "POST",
            headers: {
              "x-api-key": "standalone-default-key",
              "x-secret-key": "standalone-default-secret",
              "content-type": "application/json",
            },
            body: JSON.stringify({ command: `echo ${i}` }),
          });
          assert.equal(res.status, 200);
        }
      }),
    );
    const elapsedSec = (performance.now() - t0) / 1000;
    const throughput = totalRequests / elapsedSec;
    t.diagnostic(
      `standalone local-container default-on 20-worker benchmark: ${totalRequests} execs in ${elapsedSec.toFixed(3)}s = ${throughput.toFixed(1)} exec/s, exchanges=${exchangeCount}, unique_jtis=${consumedJtis.size}, replayed=${replayed}`,
    );
    assert.equal(replayed, 0, "must never replay a single-use jti");
    assert.equal(consumedJtis.size, totalRequests + 1);
    assert.ok(
      exchangeCount <= 12,
      `expected batched exchanges (<= 12) instead of unpooled (${exchangeCount})`,
    );
    assert.ok(
      throughput >= 25,
      `expected Standalone default-on pooled throughput >= 25 exec/s, got ${throughput.toFixed(1)} exec/s`,
    );
  },
);
