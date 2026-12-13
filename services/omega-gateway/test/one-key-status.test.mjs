// A model connection status read through the gateway: a member's request reaches EE as a
// Console route, and EE's response comes back unchanged. EE, not the gateway, decides whether
// the connection is ready, not set up, or unavailable.
import test from "node:test";
import assert from "node:assert/strict";
import { loadConfig } from "../src/policy.mjs";
import {
  cloudEnv,
  fixtureManifest,
  json,
  mintAssertion,
  startGateway,
} from "./helpers.mjs";

const STATUS_PATH = "/workspace/x-fixture/model-status";
const manifest = fixtureManifest((raw) => {
  raw.routes.push({
    method: "GET",
    path: STATUS_PATH,
    role: "member",
    body: "none",
    timeout: "read",
    rate: "read",
  });
  return raw;
});
// Opaque payloads from the synthetic EE handler. The gateway must not interpret them.
const NO_KEY_STATUS = Object.freeze({
  schema: "x-fixture/model-status/v1",
  mode: "hosted",
  moneyAuthority: "fixture_ledger",
  role: "member",
  key: "unavailable",
});
const EE_UNAVAILABLE = Object.freeze({
  schemaVersion: "x-fixture/model-error/v1",
  error: {
    code: "fixture_model_unavailable",
    message: "The fixture model connection is unavailable.",
    detail: {
      connectionRefusal: {
        schema: "x-fixture/model-refusal/v1",
        code: "fixture_model_unavailable",
        httpStatus: 503,
        retryable: true,
        remedy: "retry_later",
        memberRemedy: "retry_later",
        phase: "before_inference",
        fundingFixes: false,
        reference: "fixture-connection",
      },
    },
  },
});

async function gateway(t, eeAnswer) {
  const refusals = [];
  const { base, calls } = await startGateway(t, {
    config: loadConfig(cloudEnv(t)),
    manifest,
    refusalLog: (line) => refusals.push(line),
    handler: { upstream: eeAnswer },
  });
  const call = async (method, path, claims = {}) => {
    const response = await fetch(`${base}${path}`, {
      method,
      headers: { authorization: `Bearer ${mintAssertion(claims)}` },
    });
    return {
      status: response.status,
      body: await response.json().catch(() => null),
    };
  };
  return { call, upstream: calls.upstream, refusals };
}

test("a member's model connection status reaches EE and EE's status comes back unchanged", async (t) => {
  const { call, upstream, refusals } = await gateway(t, () =>
    json(NO_KEY_STATUS),
  );
  const answer = await call("GET", STATUS_PATH, { role: "member" });
  assert.equal(answer.status, 200);
  assert.deepEqual(answer.body, NO_KEY_STATUS);
  assert.deepEqual(
    upstream.map(({ url, init }) => `${init.method} ${new URL(url).pathname}`),
    [`GET ${STATUS_PATH}`],
  );
  assert.equal(refusals.length, 0);
});

test("EE's answer from a deployment without a model connection passes back as EE gave it, status and body", async (t) => {
  const { call, upstream, refusals } = await gateway(t, () =>
    json(EE_UNAVAILABLE, 503),
  );
  const answer = await call("GET", STATUS_PATH, { role: "member" });
  assert.equal(answer.status, 503);
  assert.deepEqual(answer.body, EE_UNAVAILABLE);
  assert.equal(upstream.length, 1);
  assert.equal(refusals.length, 0, "the gateway gave no answer of its own");
});

test("the status read belongs to the Console product: a workspace without the Console is not admitted", async (t) => {
  const { call, upstream } = await gateway(t, () => json(NO_KEY_STATUS));
  const dark = await call("GET", STATUS_PATH, {
    products: { sandboxes: "active" },
  });
  assert.equal(dark.status, 404);
  assert.equal(dark.body.error, "product_not_admitted");
  const paused = await call("GET", STATUS_PATH, {
    products: { console: "paused" },
  });
  assert.equal(paused.status, 200, "a paused Console still reads its status");
  assert.equal(upstream.length, 1);
});

test("no other method reaches the status path, and the key intake and recovery stay closed", async (t) => {
  const { call, upstream } = await gateway(t, () => json(NO_KEY_STATUS));
  for (const [method, path] of [
    ["POST", STATUS_PATH],
    ["PUT", STATUS_PATH],
    ["DELETE", STATUS_PATH],
    ["POST", `${STATUS_PATH}/enrollment`],
    ["POST", `${STATUS_PATH}/repair`],
  ]) {
    const answer = await call(method, path, { role: "owner" });
    assert.equal(answer.status, 403, `${method} ${path}`);
    assert.equal(answer.body.error, "route_not_allowed", `${method} ${path}`);
  }
  assert.equal(upstream.length, 0);
});
