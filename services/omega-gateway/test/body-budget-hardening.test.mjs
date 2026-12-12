import test from "node:test";
import assert from "node:assert/strict";
import http from "node:http";
import { Readable } from "node:stream";
import {
  BodyBudgetExceeded,
  BodyReadTimeout,
  BodyRefused,
  createBodyBufferBudget,
  readBody,
} from "../src/upstream.mjs";
import { assertTriggerBudgetContract, TRIGGER_BUDGETS } from "../src/trigger-budget-contract.mjs";
import { readCspReport } from "../src/console-origin.mjs";
import { loadConfig } from "../src/policy.mjs";
import {
  cloudEnv,
  fixtureManifest,
  fixturePolicy,
  json,
  mintAssertion,
  startGateway,
} from "./helpers.mjs";

test("assertTriggerBudgetContract rejects bundle body class on trigger-signature routes", () => {
  assert.throws(
    () =>
      assertTriggerBudgetContract({
        credential: "trigger-signature",
        rate: "trigger-ingress",
        body: "bundle",
        budgets: { ...TRIGGER_BUDGETS },
      }),
    /json or none/,
  );
  assert.doesNotThrow(() =>
    assertTriggerBudgetContract({
      credential: "trigger-signature",
      rate: "trigger-ingress",
      body: "json",
      budgets: { ...TRIGGER_BUDGETS },
    }),
  );
});

test("readBody enforces tight trigger body cap (maxTriggerBytes)", async () => {
  const req = Readable.from([Buffer.alloc(2048, 0x61)]);
  req.method = "POST";
  req.headers = {};
  await assert.rejects(
    () => readBody(req, "trigger", { maxTriggerBytes: 1024, maxBodyBytes: 1_048_576 }),
    BodyRefused,
  );
});

test("readBody enforces global in-flight body buffer budget and releases on completion/error", async () => {
  const budget = createBodyBufferBudget(1024);
  const releaseRef = { release: () => {} };
  const req1 = Readable.from([Buffer.alloc(800, 0x61)]);
  req1.method = "POST";
  req1.headers = {};
  const buf1 = await readBody(req1, "json", { maxBodyBytes: 4096 }, { budget, releaseRef });
  assert.equal(buf1.length, 800);
  assert.equal(budget.inFlight, 800);

  // Second concurrent body exceeding remaining budget fails closed with BodyBudgetExceeded
  const req2 = Readable.from([Buffer.alloc(400, 0x62)]);
  req2.method = "POST";
  req2.headers = {};
  await assert.rejects(
    () => readBody(req2, "json", { maxBodyBytes: 4096 }, { budget }),
    BodyBudgetExceeded,
  );
  // Budget still accounts only for req1 (req2's partial reservation rolled back)
  assert.equal(budget.inFlight, 800);

  // After req1 releases, budget returns to 0
  releaseRef.release();
  assert.equal(budget.inFlight, 0);
});

test("readBody enforces per-request body read timeout", async () => {
  const req = new Readable({ read() {} });
  req.method = "POST";
  req.headers = {};
  // readBody's timeout timer is .unref()'d so it never blocks shutdown; keep a
  // ref'd guard handle alive for Node 22's test runner when req is synthetic.
  const keepAlive = setTimeout(() => {}, 1_000);
  try {
    await assert.rejects(
      () => readBody(req, "json", { maxBodyBytes: 4096 }, { timeoutMs: 50 }),
      BodyReadTimeout,
    );
  } finally {
    clearTimeout(keepAlive);
  }
});

test("readCspReport truncates oversized parseable blocked-uri origin to 64 chars", async () => {
  const longHost = "a".repeat(200) + ".example.com";
  const payload = JSON.stringify({
    "csp-report": {
      "violated-directive": "script-src",
      "blocked-uri": `https://${longHost}/evil.js`,
      disposition: "enforce",
    },
  });
  const req = Readable.from([Buffer.from(payload, "utf8")]);
  const parsed = await readCspReport(req);
  assert.ok(parsed);
  assert.ok(parsed.blocked.length <= 64, `expected <= 64 chars, got ${parsed.blocked.length}`);
});

test("createBodyBufferBudget caps per-workspace share without blocking other workspaces", () => {
  const budget = createBodyBufferBudget(4096, { maxPerKeyBytes: 1024 });
  assert.equal(budget.tryReserve(1024, "org-a:ws-a"), true);
  assert.equal(budget.inFlightFor("org-a:ws-a"), 1024);
  // Workspace A exceeds its per-workspace cap -> refused for A only
  assert.equal(budget.tryReserve(1, "org-a:ws-a"), false);
  assert.equal(budget.canReserve(1, "org-a:ws-a"), false);
  // Workspace B can still reserve up to its own share
  assert.equal(budget.canReserve(1024, "org-b:ws-b"), true);
  assert.equal(budget.tryReserve(1024, "org-b:ws-b"), true);
  assert.equal(budget.inFlight, 2048);
  assert.equal(budget.inFlightFor("org-b:ws-b"), 1024);
  // Releasing A frees A's share cleanly
  budget.release(1024, "org-a:ws-a");
  assert.equal(budget.inFlightFor("org-a:ws-a"), 0);
  assert.equal(budget.inFlight, 1024);
  assert.equal(budget.tryReserve(512, "org-a:ws-a"), true);
  budget.release(512, "org-a:ws-a");
  budget.release(1024, "org-b:ws-b");
  assert.equal(budget.inFlight, 0);
});

test("readBody aborts trickled bundle uploads below minimum upload rate well before 120s", async () => {
  const req = new Readable({ read() {} });
  req.method = "PUT";
  req.headers = {};
  // Push a tiny 100-byte chunk, then stall (well below 64 KiB/s)
  req.push(Buffer.alloc(100, 0x61));
  const startedAt = Date.now();
  const keepAlive = setTimeout(() => {}, 2_000);
  try {
    await assert.rejects(
      () =>
        readBody(
          req,
          "bundle",
          { maxBundleBytes: 10_485_760 },
          { timeoutMs: 120_000, minBytesPerSec: 65_536, rateWindowMs: 120 },
        ),
      BodyReadTimeout,
    );
  } finally {
    clearTimeout(keepAlive);
  }
  const elapsedMs = Date.now() - startedAt;
  assert.ok(elapsedMs < 2_000, `expected fast rate abort, took ${elapsedMs}ms`);
});

test("readBody allows bundle uploads that sustain the minimum upload rate", async () => {
  const req = new Readable({ read() {} });
  req.method = "PUT";
  req.headers = {};
  const chunk = Buffer.alloc(16_384, 0x62);
  let sent = 0;
  const pump = setInterval(() => {
    sent += 1;
    req.push(chunk);
    if (sent === 3) {
      clearInterval(pump);
      req.push(null);
    }
  }, 40);
  const buf = await readBody(
    req,
    "bundle",
    { maxBundleBytes: 10_485_760 },
    { timeoutMs: 5_000, minBytesPerSec: 65_536, rateWindowMs: 120 },
  );
  assert.equal(buf.length, 16_384 * 3);
});

test("one workspace holding stalled bundle uploads cannot starve another workspace's JSON or bundle writes (OME-1842)", async (t) => {
  const BUNDLE_PATH = "/workspace/x-fixture/parcels";
  const JSON_WRITE_PATH = "/workspace/x-fixture/json-writes";
  const policy = fixturePolicy((raw) => {
    raw.products.routes.push(
      { prefix: BUNDLE_PATH, product: "sandboxes" },
      { prefix: JSON_WRITE_PATH, product: "console" },
    );
    return raw;
  });
  const manifest = fixtureManifest((raw) => {
    raw.routes.push(
      {
        method: "PUT",
        path: `${BUNDLE_PATH}/{id}`,
        role: "member",
        body: "bundle",
        timeout: "write",
        rate: "write",
      },
      {
        method: "POST",
        path: JSON_WRITE_PATH,
        role: "member",
        body: "json",
        timeout: "write",
        rate: "write",
      },
    );
    return raw;
  }, policy);

  const config = loadConfig(
    cloudEnv(t, {
      // 4 MiB global bundle pool, 1 MiB bundle cap & per-workspace share ->
      // workspace A can hold at most 1 MiB, leaving 3 MiB for other workspaces
      // plus a completely separate JSON write pool.
      OMEGA_MAX_BUNDLE_BYTES: String(1_048_576),
      OMEGA_MAX_BUFFERED_BYTES: String(4 * 1_048_576),
      OMEGA_MAX_WORKSPACE_BUFFERED_BYTES: String(1_048_576),
      OMEGA_BODY_RATE_WINDOW_MS: "5000",
    }),
  );

  const gateway = await startGateway(t, {
    config,
    manifest,
    routePolicy: policy,
    fetchImpl: async () => json(200, { ok: true }),
  });

  const wsA = mintAssertion({
    org_id: "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
    workspace_id: "11111111-1111-4111-8111-111111111111",
    role: "admin",
  });
  const wsB = mintAssertion({
    org_id: "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
    workspace_id: "22222222-2222-4222-8222-222222222222",
    role: "member",
  });

  const baseUrl = new URL(gateway.base);
  const basePrefix = baseUrl.pathname.replace(/\/+$/, "");
  const openStalledUpload = (token, id, bytesToSend) =>
    new Promise((resolve) => {
      const req = http.request(
        {
          hostname: baseUrl.hostname,
          port: baseUrl.port,
          method: "PUT",
          path: `${basePrefix}${BUNDLE_PATH}/${id}`,
          headers: {
            authorization: `Bearer ${token}`,
            "content-type": "application/octet-stream",
            "transfer-encoding": "chunked",
          },
        },
        (res) => {
          let body = "";
          res.on("data", (c) => {
            body += c;
          });
          res.on("end", () => {
            resolve({ req, status: res.statusCode, body });
          });
        },
      );
      req.on("error", () => resolve({ req, status: 0, body: "" }));
      req.write(Buffer.alloc(bytesToSend, 0x41));
      // Resolve once bytes are flushed onto the socket if not immediately refused
      setTimeout(() => resolve({ req, status: null, body: "" }), 120);
    });

  // Workspace A opens 4 stalled bundle uploads of ~1 MiB - 1 KiB each:
  // upload #1 fills A's 1 MiB share; uploads #2-#4 are refused for A only with 503.
  const stalled = [];
  t.after(() => {
    for (const s of stalled) s.req.destroy();
  });
  const resultsA = [];
  for (let i = 0; i < 4; i += 1) {
    const r = await openStalledUpload(wsA, `stall-${i}`, 1_048_576 - 1024);
    stalled.push(r);
    resultsA.push(r);
  }
  const refusedA = resultsA.filter((r) => r.status === 503);
  assert.ok(
    refusedA.length >= 3,
    `expected workspace A uploads beyond its share to return 503, got statuses: ${resultsA.map((r) => r.status).join(",")}`,
  );
  for (const r of refusedA) {
    assert.equal(JSON.parse(r.body).error, "omega_body_budget_exceeded");
  }

  // While Workspace A is holding its stalled upload, Workspace B's 10 KiB JSON POST returns 200
  const jsonPayload = JSON.stringify({ data: "x".repeat(10_240) });
  const jsonRes = await fetch(`${gateway.base}${JSON_WRITE_PATH}`, {
    method: "POST",
    headers: {
      authorization: `Bearer ${wsB}`,
      "content-type": "application/json",
    },
    body: jsonPayload,
  });
  assert.equal(jsonRes.status, 200);
  assert.deepEqual(await jsonRes.json(), { ok: true });

  // Workspace B's own bundle upload also succeeds while Workspace A stalls
  const bundleRes = await fetch(`${gateway.base}${BUNDLE_PATH}/ok-b`, {
    method: "PUT",
    headers: {
      authorization: `Bearer ${wsB}`,
      "content-type": "application/octet-stream",
    },
    body: Buffer.alloc(256 * 1024, 0x42),
  });
  assert.equal(bundleRes.status, 200);

  // Cleanly tear down stalled uploads
  for (const s of stalled) s.req.destroy();
});

test("separate JSON pool lets JSON writes succeed even when global bundle pool is 100% full (OME-1842)", async (t) => {
  const BUNDLE_PATH = "/workspace/x-fixture/parcels";
  const JSON_WRITE_PATH = "/workspace/x-fixture/json-writes";
  const policy = fixturePolicy((raw) => {
    raw.products.routes.push(
      { prefix: BUNDLE_PATH, product: "sandboxes" },
      { prefix: JSON_WRITE_PATH, product: "console" },
    );
    return raw;
  });
  const manifest = fixtureManifest((raw) => {
    raw.routes.push(
      {
        method: "PUT",
        path: `${BUNDLE_PATH}/{id}`,
        role: "member",
        body: "bundle",
        timeout: "write",
        rate: "write",
      },
      {
        method: "POST",
        path: JSON_WRITE_PATH,
        role: "member",
        body: "json",
        timeout: "write",
        rate: "write",
      },
    );
    return raw;
  }, policy);

  const config = loadConfig(
    cloudEnv(t, {
      // 2 MiB global bundle pool, 1 MiB per-workspace share: 2 workspaces fill 100% of bundle pool
      OMEGA_MAX_BUNDLE_BYTES: String(1_048_576),
      OMEGA_MAX_BUFFERED_BYTES: String(2 * 1_048_576),
      OMEGA_MAX_WORKSPACE_BUFFERED_BYTES: String(1_048_576),
      OMEGA_BODY_RATE_WINDOW_MS: "5000",
    }),
  );

  const gateway = await startGateway(t, {
    config,
    manifest,
    routePolicy: policy,
    fetchImpl: async () => json(200, { ok: true }),
  });

  const baseUrl = new URL(gateway.base);
  const basePrefix = baseUrl.pathname.replace(/\/+$/, "");
  const openStalled = (wsNum) => {
    const token = mintAssertion({
      org_id: `0000000${wsNum}-0000-4000-8000-000000000000`,
      workspace_id: `0000000${wsNum}-0000-4000-8000-000000000001`,
      role: "member",
    });
    return new Promise((resolve) => {
      const req = http.request({
        hostname: baseUrl.hostname,
        port: baseUrl.port,
        method: "PUT",
        path: `${basePrefix}${BUNDLE_PATH}/full-${wsNum}`,
        headers: {
          authorization: `Bearer ${token}`,
          "content-type": "application/octet-stream",
          "transfer-encoding": "chunked",
        },
      });
      req.on("error", () => {});
      req.write(Buffer.alloc(1_048_576 - 512, 0x41));
      setTimeout(() => resolve(req), 120);
    });
  };

  const req1 = await openStalled(1);
  const req2 = await openStalled(2);
  t.after(() => {
    req1.destroy();
    req2.destroy();
  });

  // Global bundle pool is now effectively full: a 3rd workspace's bundle upload gets 503,
  // while its 10 KiB JSON POST STILL returns 200 via the separate JSON pool.
  const wsC = mintAssertion({
    org_id: "cccccccc-cccc-4ccc-8ccc-cccccccccccc",
    workspace_id: "33333333-3333-4333-8333-333333333333",
    role: "member",
  });
  const blockedBundle = await fetch(`${gateway.base}${BUNDLE_PATH}/blocked-c`, {
    method: "PUT",
    headers: {
      authorization: `Bearer ${wsC}`,
      "content-type": "application/octet-stream",
    },
    body: Buffer.alloc(64 * 1024, 0x43),
  });
  assert.equal(blockedBundle.status, 503);
  assert.equal((await blockedBundle.json()).error, "omega_body_budget_exceeded");

  const jsonRes = await fetch(`${gateway.base}${JSON_WRITE_PATH}`, {
    method: "POST",
    headers: {
      authorization: `Bearer ${wsC}`,
      "content-type": "application/json",
    },
    body: JSON.stringify({ payload: "y".repeat(10_240) }),
  });
  assert.equal(jsonRes.status, 200);
  assert.deepEqual(await jsonRes.json(), { ok: true });

  req1.destroy();
  req2.destroy();
});
