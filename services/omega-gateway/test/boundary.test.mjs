// Server-level boundary: what reaches the issuer and what reaches EE.
import test from "node:test";
import assert from "node:assert/strict";
import { randomBytes } from "node:crypto";
import { loadConfig } from "../src/policy.mjs";
import {
  claimsOf,
  cloudEnv,
  fixtureManifest,
  foreignKey,
  json,
  mintAssertion,
  REMOTE,
  startGateway,
} from "./helpers.mjs";

const configFor = (t, extra = {}) => loadConfig(cloudEnv(t, extra));
const BROWSER_TOKEN = randomBytes(32).toString("hex");
const BROWSER_AUTHORIZATION = `Bearer ${BROWSER_TOKEN}`;
const SESSION_COOKIE = `sessionid=${randomBytes(32).toString("hex")}`;
const TRACE_KEYS = ["traceparent", "x-request-id"];
const withoutTrace = (headers) =>
  Object.fromEntries(
    Object.entries(headers).filter(([name]) => !TRACE_KEYS.includes(name)),
  );

test("operator and EE-only routes answer 403 before any issuer or EE call", async (t) => {
  const { base, calls } = await startGateway(t, { config: configFor(t) });
  for (const [method, path] of [
    // The first two are declared in the fixture, but only for direct EE clients.
    ["GET", "/x-fixture-ee/gamma"],
    ["POST", "/x-fixture-ee/gamma"],
    ["GET", "/x-fixture-ee/ops"],
    ["POST", "/x-fixture-ee/ops"],
    ["GET", "/x-fixture-ee/ops/item-1/details"],
    ["DELETE", "/x-fixture-ee/ops/item-1"],
    ["GET", "/x-fixture-ee/ops/dispatch-board"],
    ["GET", "/x-fixture-ee/ops/dispatch-board/detail"],
    ["GET", "/x-fixture-ee/unknown"],
  ]) {
    for (const authorization of [
      BROWSER_AUTHORIZATION,
      `Bearer ${mintAssertion({ role: "owner" })}`,
    ]) {
      const response = await fetch(`${base}${path}`, {
        method,
        headers: { authorization },
      });
      assert.equal(response.status, 403, `${method} ${path}`);
      const body = await response.json();
      assert.equal(body.error, "route_not_allowed");
      assert.equal(body.reason, "route_not_in_manifest");
      assert.equal(body.requestId, response.headers.get("x-request-id"));
    }
  }
  assert.equal(calls.exchange.length, 0);
  assert.equal(calls.upstream.length, 0);
});

test("a pre-minted customer assertion is forwarded once, unchanged, without an exchange", async (t) => {
  const { base, calls } = await startGateway(t, { config: configFor(t) });
  const assertion = mintAssertion({ role: "admin" });
  const response = await fetch(`${base}/workspace/x-fixture/alpha?limit=5`, {
    headers: {
      authorization: `Bearer ${assertion}`,
      "x-workspace-id": claimsOf(assertion).workspace_id,
      "x-organization-id": claimsOf(assertion).org_id,
      "x-omega-workspace": "spoofed",
      "x-omega-principal-roles": "operator",
      "x-forwarded-for": "10.0.0.1",
      cookie: SESSION_COOKIE,
      "idempotency-key": "k-1",
      "if-match": '"3"',
    },
  });
  assert.equal(response.status, 200);
  assert.equal(calls.exchange.length, 0);
  assert.equal(calls.upstream.length, 1);
  assert.equal(
    calls.upstream[0].url,
    `${REMOTE}/workspace/x-fixture/alpha?limit=5`,
  );
  const forwardedHeaders = withoutTrace(calls.upstream[0].init.headers);
  const forwardedIp = forwardedHeaders["x-forwarded-for"];
  assert.match(forwardedIp, /^(::ffff:)?127\.0\.0\.1$|^::1$/);
  assert.notEqual(forwardedIp, "10.0.0.1");
  delete forwardedHeaders["x-forwarded-for"];
  assert.deepEqual(forwardedHeaders, {
    accept: "*/*",
    authorization: `Bearer ${assertion}`,
    "idempotency-key": "k-1",
    "if-match": '"3"',
  });
});

test("forged, expired, viewer and foreign-scope assertions never reach EE", async (t) => {
  const { base, calls } = await startGateway(t, { config: configFor(t) });
  const now = Math.floor(Date.now() / 1000);
  const genuine = mintAssertion();
  for (const [token, status, error] of [
    [
      mintAssertion({ role: "owner" }, { privateKey: foreignKey.privateKey }),
      401,
      "omega_assertion_rejected",
    ],
    [
      mintAssertion({ iat: now - 60, exp: now - 15 }),
      401,
      "omega_assertion_rejected",
    ],
    [mintAssertion({ role: "viewer" }), 401, "omega_assertion_rejected"],
    [mintAssertion({ aud: "omega-operator" }), 401, "omega_assertion_rejected"],
  ]) {
    const response = await fetch(`${base}/workspace/x-fixture/alpha`, {
      headers: { authorization: `Bearer ${token}` },
    });
    assert.equal(response.status, status);
    assert.equal((await response.json()).error, error);
  }
  const mismatch = await fetch(`${base}/workspace/x-fixture/alpha`, {
    headers: {
      authorization: `Bearer ${genuine}`,
      "x-workspace-id": "44444444-4444-4444-8444-444444444444",
    },
  });
  assert.equal(mismatch.status, 403);
  assert.equal((await mismatch.json()).error, "omega_scope_mismatch");
  const anonymous = await fetch(`${base}/workspace/x-fixture/alpha`);
  assert.equal(anonymous.status, 401);
  assert.equal(calls.upstream.length, 0);
  assert.equal(calls.exchange.length, 0);
});

test("an issuer answer that is not a customer assertion is refused", async (t) => {
  for (const accessToken of [
    randomBytes(32).toString("hex"),
    mintAssertion({ role: "viewer" }),
    mintAssertion({}, { privateKey: foreignKey.privateKey }),
  ]) {
    const { base, calls } = await startGateway(t, {
      config: configFor(t),
      handler: { exchange: () => json({ accessToken }) },
    });
    const response = await fetch(`${base}/workspace/x-fixture/alpha`, {
      headers: { authorization: BROWSER_AUTHORIZATION },
    });
    assert.equal(response.status, 401);
    assert.equal((await response.json()).error, "omega_session_unavailable");
    assert.equal(calls.exchange.length, 1);
    assert.equal(calls.upstream.length, 0);
  }
  // Not a token at all: the issuer is broken, not the session (Future AGI is unavailable).
  const { base, calls } = await startGateway(t, {
    config: configFor(t),
    handler: { exchange: () => json({ accessToken: "" }) },
  });
  const response = await fetch(`${base}/workspace/x-fixture/alpha`, {
    headers: { authorization: BROWSER_AUTHORIZATION },
  });
  assert.equal(response.status, 503);
  assert.equal((await response.json()).error, "omega_issuer_unavailable");
  assert.equal(calls.upstream.length, 0);
});

test("the browser token goes only to the issuer, never to EE; cookies go nowhere", async (t) => {
  const { base, calls } = await startGateway(t, { config: configFor(t) });
  const response = await fetch(`${base}/workspace/x-fixture/beta/item-1`, {
    headers: {
      authorization: BROWSER_AUTHORIZATION,
      cookie: SESSION_COOKIE,
      "x-workspace-id": "ws-selected",
    },
  });
  assert.equal(response.status, 200);
  assert.ok(
    calls.exchange[0].init.headers.authorization === BROWSER_AUTHORIZATION,
  );
  assert.equal(calls.exchange[0].init.headers["x-workspace-id"], "ws-selected");
  assert.equal(calls.exchange[0].init.headers.cookie, undefined);
  const forwarded = calls.upstream[0].init.headers;
  assert.match(forwarded.authorization, /^Bearer omega_delegate_/);
  assert.equal(JSON.stringify(forwarded).includes(BROWSER_TOKEN), false);
  assert.equal(forwarded["x-workspace-id"], undefined);
  assert.equal(forwarded.cookie, undefined);
});

test("serves under a base path and refuses paths outside it", async (t) => {
  const { base, calls } = await startGateway(t, {
    config: configFor(t, { OMEGA_GATEWAY_BASE_PATH: "/x-fixture-ee/edge/" }),
  });
  const ok = await fetch(
    `${base}/x-fixture-ee/edge/workspace/x-fixture/beta/item-1`,
    { headers: { authorization: `Bearer ${mintAssertion()}` } },
  );
  assert.equal(ok.status, 200);
  assert.equal(
    calls.upstream[0].url,
    `${REMOTE}/workspace/x-fixture/beta/item-1`,
  );
  const outside = await fetch(`${base}/workspace/x-fixture/beta/item-1`, {
    headers: { authorization: `Bearer ${mintAssertion()}` },
  });
  assert.equal(outside.status, 404);
  const sneaky = await fetch(
    `${base}/x-fixture-ee/edgex/workspace/x-fixture/beta/item-1`,
    { headers: { authorization: `Bearer ${mintAssertion()}` } },
  );
  assert.equal(sneaky.status, 404);
  assert.equal((await fetch(`${base}/x-fixture-ee/edge/healthz`)).status, 200);
  assert.equal(calls.upstream.length, 1);
});

test("bundle routes get the bundle cap, JSON routes the JSON cap, and body-less routes forward nothing", async (t) => {
  const { base, calls } = await startGateway(t, {
    config: configFor(t, {
      OMEGA_MAX_BODY_BYTES: "1024",
      OMEGA_MAX_BUNDLE_BYTES: "2097152",
    }),
    handler: {
      upstream: (url, init) =>
        json({ received: init.body ? init.body.length : 0 }, 202),
    },
  });
  const bundle = Buffer.alloc(1_500_000, 7);
  const upload = await fetch(`${base}/workspace/x-fixture/bundles`, {
    method: "POST",
    body: bundle,
    headers: {
      authorization: `Bearer ${mintAssertion({ role: "admin" })}`,
      "content-type": "application/x-tar",
    },
  });
  assert.equal(upload.status, 202);
  assert.deepEqual(await upload.json(), { received: 1_500_000 });
  assert.equal(
    calls.upstream[0].init.headers["content-type"],
    "application/x-tar",
  );
  const tooBig = await fetch(`${base}/workspace/x-fixture/alpha`, {
    method: "POST",
    body: JSON.stringify({ pad: "x".repeat(4096) }),
    headers: {
      authorization: `Bearer ${mintAssertion()}`,
      "content-type": "application/json",
    },
  });
  assert.equal(tooBig.status, 413);
  assert.equal((await tooBig.json()).error, "request_body_too_large");
  const stray = await fetch(`${base}/workspace/x-fixture/beta/item-1`, {
    method: "DELETE",
    body: "{}",
    headers: { authorization: `Bearer ${mintAssertion({ role: "owner" })}` },
  });
  assert.equal(stray.status, 202);
  assert.equal(calls.upstream.at(-1).init.body, undefined);
  assert.equal(calls.upstream.length, 2);
});

test("POST streams pass through as SSE with receipt headers and no EE location", async (t) => {
  const { base } = await startGateway(t, {
    config: configFor(t),
    // Exercise a JSON POST as well as streaming the response.
    manifest: fixtureManifest((raw) => {
      const stream = raw.routes.find(
        ({ path }) => path === "/workspace/x-fixture/stream",
      );
      raw.routes.push({
        ...stream,
        method: "POST",
        body: "json",
        rate: "write",
      });
      return raw;
    }),
    handler: {
      upstream: () =>
        new Response(
          new ReadableStream({
            start(controller) {
              controller.enqueue(
                new TextEncoder().encode(
                  'id: 1\nevent: stdout\ndata: {"text":"hi"}\n\n',
                ),
              );
              controller.close();
            },
          }),
          {
            headers: {
              "content-type": "text/event-stream",
              "x-request-id": "req-9",
              location: "https://omega.internal/x-fixture-ee/redirect",
              etag: '"7"',
            },
          },
        ),
    },
  });
  const response = await fetch(`${base}/workspace/x-fixture/stream`, {
    method: "POST",
    body: JSON.stringify({ command: ["echo", "hi"] }),
    headers: {
      authorization: `Bearer ${mintAssertion()}`,
      "content-type": "application/json",
      accept: "text/event-stream",
    },
  });
  assert.equal(response.status, 200);
  assert.equal(response.headers.get("content-type"), "text/event-stream");
  assert.equal(response.headers.get("cache-control"), "no-store");
  assert.match(response.headers.get("x-request-id"), /^[0-9a-f]{32}$/);
  assert.equal(response.headers.get("x-upstream-request-id"), "req-9");
  assert.equal(response.headers.get("etag"), '"7"');
  assert.equal(response.headers.get("location"), null);
  assert.match(await response.text(), /event: stdout/);
});
