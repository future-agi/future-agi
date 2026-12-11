import test from "node:test";
import assert from "node:assert/strict";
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
  await assert.rejects(
    () => readBody(req, "json", { maxBodyBytes: 4096 }, { timeoutMs: 50 }),
    BodyReadTimeout,
  );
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
