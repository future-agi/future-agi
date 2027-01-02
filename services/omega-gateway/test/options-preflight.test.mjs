// CORS preflight (OPTIONS) through the real handler: a path the route manifest refuses gets the
// typed 403 every other method gets there; an admitted path keeps the local 204 preflight.
import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { loadConfig } from "../src/config.mjs";
import { CSP_REPORT_PATH, LEGACY_CSP_REPORT_PATH } from "../src/console-origin.mjs";
import { decidePreflight, decideRoute } from "../src/routes.mjs";
import {
  fixtureManifest,
  fixtureManifestSource,
  startGateway,
  writeJwks,
} from "./helpers.mjs";

const FA = "http://127.0.0.1:3031";
const CONSOLE = "http://127.0.0.1:3032";
// The synthetic fixture manifest the gateway is started with (test/fixtures/), as the route tests use it.
const raw = fixtureManifestSource();
const manifest = fixtureManifest();
// A path whose only route is GET, an admitted path with GET and POST, and an eeOnly path.
const GET_ONLY = "/workspace/x-fixture/stream";
const ADMITTED = "/workspace/x-fixture/sandboxes";
const EE_ONLY = "/x-fixture-ee/gamma";

// Today's preflight answer, header for header and in order (the Date and Connection framing aside).
const CORS_204 = [
  ["access-control-allow-origin", FA],
  ["access-control-allow-credentials", "true"],
  [
    "access-control-allow-headers",
    "authorization, content-type, idempotency-key, if-match, if-none-match, last-event-id, mcp-protocol-version, mcp-session-id, x-api-key, x-secret-key, x-organization-id, x-workspace-id, traceparent, tracestate, x-omega-event-id, x-omega-timestamp, x-omega-trigger-signature",
  ],
  ["access-control-allow-methods", "GET,POST,PATCH,PUT,DELETE,OPTIONS"],
  [
    "access-control-expose-headers",
    "retry-after, server-timing, x-request-id, x-upstream-request-id, etag, x-omega-operation-id, x-omega-receipt-id, x-omega-idempotency-key, content-disposition, mcp-protocol-version, mcp-session-id",
  ],
  ["timing-allow-origin", FA],
  ["vary", "Origin"],
];
const CONSOLE_204 = [
  ["x-content-type-options", "nosniff"],
  ["referrer-policy", "no-referrer"],
  ["cross-origin-resource-policy", "same-site"],
  [
    "permissions-policy",
    'camera=(), microphone=(), geolocation=(), payment=(self "https://js.stripe.com"), usb=(), interest-cohort=()',
  ],
];
const PREFLIGHT = {
  "access-control-request-method": "GET",
  "access-control-request-headers": "authorization",
};

// One value per manifest path parameter, each matching its pattern (as in wall.test.mjs).
const SAMPLE = {
  id: "id-1",
  workspaceId: "33333333-3333-4333-8333-333333333333",
};
function sample(template) {
  return template.replace(/\{([a-zA-Z0-9]+)\}/g, (_, name) => {
    assert.ok(Object.hasOwn(SAMPLE, name), `no sample for {${name}}`);
    return SAMPLE[name];
  });
}

async function gateway(t, { basePath = "/omega/api", manifest } = {}) {
  const staticDir = fs.mkdtempSync(path.join(os.tmpdir(), "omega-preflight-"));
  fs.writeFileSync(
    path.join(staticDir, "index.html"),
    "<!doctype html><title>Console</title>",
  );
  t.after(() => fs.rmSync(staticDir, { recursive: true, force: true }));
  const refusals = [];
  const config = loadConfig({
    OMEGA_GATEWAY_MODE: "local",
    OMEGA_REMOTE_BASE_URL: "http://127.0.0.1:4318",
    OMEGA_SESSION_EXCHANGE_URL:
      "http://127.0.0.1:8000/accounts/omega/session-exchange/",
    OMEGA_ALLOWED_ORIGINS: FA,
    OMEGA_GATEWAY_BASE_PATH: basePath,
    OMEGA_ASSERTION_JWKS_FILE: writeJwks(t),
    OMEGA_CONSOLE_ORIGIN: CONSOLE,
    OMEGA_CONSOLE_STATIC_DIR: staticDir,
  });
  const started = await startGateway(t, {
    config,
    manifest,
    refusalLog: (entry) => refusals.push(entry),
  });
  return { ...started, refusals };
}

function send(base, method, target, headers = {}) {
  const { port } = new URL(base);
  return new Promise((resolve, reject) => {
    const request = http.request(
      { host: "127.0.0.1", port, method, path: target, headers },
      (response) => {
        const chunks = [];
        response.on("data", (chunk) => chunks.push(chunk));
        response.on("error", reject);
        response.on("end", () => {
          const pairs = [];
          for (let i = 0; i < response.rawHeaders.length; i += 2)
            pairs.push([
              response.rawHeaders[i].toLowerCase(),
              response.rawHeaders[i + 1],
            ]);
          resolve({
            status: response.statusCode,
            headers: pairs.filter(
              ([name]) =>
                ![
                  "date",
                  "connection",
                  "keep-alive",
                  "transfer-encoding",
                  "content-length",
                ].includes(name),
            ),
            text: Buffer.concat(chunks).toString("utf8"),
          });
        });
      },
    );
    request.on("error", reject);
    request.end();
  });
}

// The refusal headers with the per-request values (trace id, timing) blanked.
function shape(headers) {
  return headers.map(([name, value]) =>
    name === "x-request-id" || name === "server-timing"
      ? [name, "*"]
      : [name, value],
  );
}

test("decidePreflight admits every manifest route's path and refuses every eeOnly path", () => {
  for (const route of raw.routes) {
    const concrete = sample(route.path);
    assert.equal(
      decideRoute(route.method, concrete, manifest).allowed,
      true,
      concrete,
    );
    assert.equal(
      decidePreflight(concrete, manifest).allowed,
      true,
      `OPTIONS ${route.path}`,
    );
  }
  for (const entry of raw.eeOnly)
    assert.deepEqual(
      decidePreflight(sample(entry.path), manifest),
      { allowed: false, reason: "route_not_in_manifest" },
      `OPTIONS ${entry.path}`,
    );
  assert.deepEqual(decidePreflight("/workspace/%2e%2e/billing", manifest), {
    allowed: false,
    reason: "path_refused",
  });
  // A path that admits only GET is still a path a browser may preflight: it is not refused.
  assert.equal(decideRoute("DELETE", GET_ONLY, manifest).allowed, false);
  assert.equal(decidePreflight(GET_ONLY, manifest).allowed, true);
  // With no manifest given, the empty manifest is in force: every preflight is refused.
  assert.deepEqual(decidePreflight(GET_ONLY), {
    allowed: false,
    reason: "route_not_in_manifest",
  });
});

test("OPTIONS on a refused path answers the typed 403 GET gets there, with no exchange or upstream call", async (t) => {
  const { base, calls, refusals } = await gateway(t);
  for (const [target, reason] of [
    [`/omega/api${EE_ONLY}`, "route_not_in_manifest"],
    ["/omega/api/x-fixture-ee/gamma/events", "route_not_in_manifest"],
    ["/omega/api/os/w2-unlisted-probe", "route_not_in_manifest"],
    ["/omega/api/workspace/%2e%2e/billing", "path_refused"],
  ]) {
    for (const headers of [{ origin: FA, ...PREFLIGHT }, {}]) {
      const before = refusals.length;
      const preflight = await send(base, "OPTIONS", target, headers);
      const get = await send(base, "GET", target, headers);
      assert.equal(preflight.status, 403, `OPTIONS ${target}`);
      const body = JSON.parse(preflight.text);
      assert.deepEqual(Object.keys(body), ["error", "reason", "requestId"]);
      assert.equal(body.error, "route_not_allowed");
      assert.equal(body.reason, reason);
      assert.equal(
        body.requestId,
        preflight.headers.find(([name]) => name === "x-request-id")[1],
      );
      assert.equal(get.status, 403);
      assert.deepEqual(
        { ...JSON.parse(get.text), requestId: "*" },
        { ...body, requestId: "*" },
      );
      assert.deepEqual(shape(preflight.headers), shape(get.headers), target);
      assert.deepEqual(
        refusals
          .slice(before)
          .map(({ method, path: logged, status, error, reason: why }) => ({
            method,
            path: logged,
            status,
            error,
            reason: why,
          })),
        ["OPTIONS", "GET"].map((method) => ({
          method,
          path: target,
          status: 403,
          error: "route_not_allowed",
          reason,
        })),
      );
    }
  }
  assert.equal(calls.exchange.length, 0);
  assert.equal(calls.upstream.length, 0);
});

test("OPTIONS on an admitted path keeps the 204 preflight, header for header", async (t) => {
  const { base, calls, refusals } = await gateway(t);
  for (const headers of [
    { origin: FA, ...PREFLIGHT },
    // A preflight for a method the path does not admit still gets the same 204.
    { origin: FA, "access-control-request-method": "DELETE" },
  ]) {
    for (const target of [`/omega/api${GET_ONLY}`, `/omega/api${ADMITTED}`]) {
      const answer = await send(base, "OPTIONS", target, headers);
      assert.equal(answer.status, 204, target);
      assert.deepEqual(answer.headers, CORS_204, target);
      assert.equal(answer.text, "");
    }
  }
  for (const headers of [
    {},
    { origin: "https://elsewhere.example", ...PREFLIGHT },
  ]) {
    const answer = await send(
      base,
      "OPTIONS",
      `/omega/api${GET_ONLY}`,
      headers,
    );
    assert.equal(answer.status, 204);
    assert.deepEqual(answer.headers, []);
    assert.equal(answer.text, "");
  }
  // The gateway's own paths are outside the route decision: unchanged.
  for (const target of [
    "/omega/api/healthz",
    "/omega/api/readyz",
    "/elsewhere",
  ]) {
    const answer = await send(base, "OPTIONS", target, { origin: FA });
    assert.equal(answer.status, 204, target);
    assert.deepEqual(answer.headers, CORS_204, target);
  }
  assert.deepEqual(refusals, []);
  assert.equal(calls.exchange.length, 0);
  assert.equal(calls.upstream.length, 0);
});

test("Console listener: OPTIONS refuses a refused path with its security headers and keeps the 204 elsewhere", async (t) => {
  const { consoleBase, calls, refusals } = await gateway(t);
  const refused = await send(consoleBase, "OPTIONS", `/omega/api${EE_ONLY}`, {
    origin: CONSOLE,
    ...PREFLIGHT,
  });
  const get = await send(consoleBase, "GET", `/omega/api${EE_ONLY}`, {
    origin: CONSOLE,
  });
  assert.equal(refused.status, 403);
  assert.equal(JSON.parse(refused.text).error, "route_not_allowed");
  assert.equal(JSON.parse(refused.text).reason, "route_not_in_manifest");
  assert.deepEqual(shape(refused.headers), shape(get.headers));
  for (const [name, value] of CONSOLE_204)
    assert.ok(
      refused.headers.some(([n, v]) => n === name && v === value),
      name,
    );
  for (const target of [`/omega/api${GET_ONLY}`, "/omega/console/"]) {
    const answer = await send(consoleBase, "OPTIONS", target, {
      origin: CONSOLE,
      ...PREFLIGHT,
    });
    assert.equal(answer.status, 204, target);
    assert.deepEqual(answer.headers, CONSOLE_204, target);
    assert.equal(answer.text, "");
  }
  assert.equal(
    refusals.filter((entry) => entry.method === "OPTIONS").length,
    1,
  );
  assert.equal(calls.exchange.length, 0);
  assert.equal(calls.upstream.length, 0);
});

test("OPTIONS with a target that is not origin-form answers the 400 GET gets", async (t) => {
  const { base, calls, refusals } = await gateway(t);
  for (const target of [
    `/omega/api${EE_ONLY}#fragment`,
    `/omega/api${GET_ONLY}#fragment`,
    `http://example.test/omega/api${EE_ONLY}`,
  ]) {
    const preflight = await send(base, "OPTIONS", target, {
      origin: FA,
      ...PREFLIGHT,
    });
    const get = await send(base, "GET", target, { origin: FA });
    assert.equal(preflight.status, 400, target);
    assert.equal(JSON.parse(preflight.text).error, "bad_request_target");
    assert.equal(get.status, 400, target);
    assert.deepEqual(shape(preflight.headers), shape(get.headers), target);
  }
  assert.deepEqual(
    refusals.map((entry) => [entry.method, entry.status, entry.error]),
    Array.from({ length: 3 }, () => [
      ["OPTIONS", 400, "bad_request_target"],
      ["GET", 400, "bad_request_target"],
    ]).flat(),
  );
  assert.equal(calls.exchange.length, 0);
  assert.equal(calls.upstream.length, 0);
});

test("a manifest given as its matcher alone decides preflights the same way", async (t) => {
  const { base, calls } = await gateway(t, {
    manifest: { match: manifest.match },
  });
  const allowed = await send(base, "OPTIONS", `/omega/api${GET_ONLY}`, {
    origin: FA,
    ...PREFLIGHT,
  });
  assert.equal(allowed.status, 204);
  assert.deepEqual(allowed.headers, CORS_204);
  const refused = await send(base, "OPTIONS", `/omega/api${EE_ONLY}`, {
    origin: FA,
    ...PREFLIGHT,
  });
  assert.equal(refused.status, 403);
  assert.deepEqual(JSON.parse(refused.text).reason, "route_not_in_manifest");
  assert.equal(calls.exchange.length, 0);
  assert.equal(calls.upstream.length, 0);
});

for (const reportPath of [CSP_REPORT_PATH, LEGACY_CSP_REPORT_PATH]) {
  test(`Console listener: ${reportPath} keeps the 204 preflight even inside the base path`, async (t) => {
    const basePath = reportPath.slice(0, reportPath.lastIndexOf("/"));
    const { consoleBase, refusals } = await gateway(t, { basePath });
    const answer = await send(consoleBase, "OPTIONS", reportPath, {
      origin: CONSOLE,
    });
    assert.equal(answer.status, 204);
    assert.deepEqual(answer.headers, CONSOLE_204);
    // Its sibling under the same base path is a refused route.
    const sibling = await send(consoleBase, "OPTIONS", `${basePath}/elsewhere`, {
      origin: CONSOLE,
    });
    assert.equal(sibling.status, 403);
    assert.deepEqual(
      refusals.map((entry) => [entry.method, entry.path, entry.status]),
      [["OPTIONS", `${basePath}/elsewhere`, 403]],
    );
  });
}
