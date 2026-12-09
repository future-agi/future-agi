// Live check: the real gateway entry point (node src/server.mjs) as a child process loads the
// fixture route manifest from a fake EE through the signed runtime manifest endpoint, then
// OPTIONS / GET are sent over loopback. Run: node --test docs/proof/f43-o386/live-options.mjs
import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import http from "node:http";
import {
  answerFixtureManifest,
  startChildGateway,
} from "../../../services/omega-gateway/test/child.mjs";

const ORIGIN = "http://127.0.0.1:3031";
const OUT = process.env.LIVE_OUT;

function send(base, method, target, headers = {}) {
  const { port } = new URL(base);
  return new Promise((resolve, reject) => {
    const request = http.request(
      { host: "127.0.0.1", port, method, path: target, headers },
      (response) => {
        const chunks = [];
        response.on("data", (chunk) => chunks.push(chunk));
        response.on("end", () =>
          resolve({
            status: response.statusCode,
            headers: response.headers,
            text: Buffer.concat(chunks).toString("utf8"),
          }),
        );
        response.on("error", reject);
      },
    );
    request.on("error", reject);
    request.end();
  });
}

test("live: OPTIONS on a refused path is a typed 403 with no upstream call; an admitted path stays 204", async (t) => {
  const ee = { manifest: 0, upstream: [], exchange: 0 };
  const server = http.createServer((request, response) => {
    if (answerFixtureManifest(request, response)) {
      ee.manifest += 1;
      return;
    }
    const url = new URL(request.url, "http://ee.invalid");
    if (url.pathname === "/readyz") {
      response.writeHead(200, { "content-type": "application/json" });
      return response.end(JSON.stringify({ status: "ready", ready: true }));
    }
    if (url.pathname === "/exchange") ee.exchange += 1;
    else ee.upstream.push(`${request.method} ${url.pathname}`);
    response.writeHead(200, { "content-type": "application/json" });
    response.end("{}");
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  t.after(
    () =>
      new Promise((resolve) => {
        server.closeAllConnections();
        server.close(() => resolve());
      }),
  );
  const eeUrl = `http://127.0.0.1:${server.address().port}`;
  const gateway = await startChildGateway(t, {
    OMEGA_REMOTE_BASE_URL: eeUrl,
    OMEGA_SESSION_EXCHANGE_URL: `${eeUrl}/exchange`,
    OMEGA_GATEWAY_BASE_PATH: "/omega/api",
    OMEGA_ALLOWED_ORIGINS: ORIGIN,
  });
  const loaded = await gateway.waitFor(
    (record) =>
      record.event === "omega-gateway.route-manifest" &&
      record.status === "loaded",
  );
  const preflight = {
    origin: ORIGIN,
    "access-control-request-method": "GET",
    "access-control-request-headers": "authorization",
  };
  const rows = [];
  for (const [method, target] of [
    ["OPTIONS", "/omega/api/x-fixture-ee/gamma"],
    ["GET", "/omega/api/x-fixture-ee/gamma"],
    ["OPTIONS", "/omega/api/os/w2-unlisted-probe"],
    ["OPTIONS", "/omega/api/workspace/%2e%2e/x"],
    ["OPTIONS", "/omega/api/workspace/x-fixture/alpha"],
    ["OPTIONS", "/omega/api/workspace/x-fixture/stream"],
    ["OPTIONS", "/omega/api/healthz"],
  ]) {
    const answer = await send(
      gateway.base,
      method,
      target,
      method === "OPTIONS" ? preflight : { origin: ORIGIN },
    );
    rows.push({
      method,
      target,
      status: answer.status,
      body: answer.text,
      allowOrigin: answer.headers["access-control-allow-origin"] ?? null,
    });
  }
  const result = {
    manifestLoaded: { status: loaded.status, routes: loaded.routes ?? null },
    manifestFetches: ee.manifest,
    rows,
    exchangeCalls: ee.exchange,
    upstreamCalls: ee.upstream,
  };
  if (OUT) fs.writeFileSync(OUT, `${JSON.stringify(result, null, 2)}\n`);
  t.diagnostic(JSON.stringify(result));
  const by = (method, target) =>
    rows.find((row) => row.method === method && row.target === target);
  for (const [target, reason] of [
    ["/omega/api/x-fixture-ee/gamma", "route_not_in_manifest"],
    ["/omega/api/os/w2-unlisted-probe", "route_not_in_manifest"],
    ["/omega/api/workspace/%2e%2e/x", "path_refused"],
  ]) {
    const row = by("OPTIONS", target);
    assert.equal(row.status, 403, target);
    assert.equal(JSON.parse(row.body).error, "route_not_allowed");
    assert.equal(JSON.parse(row.body).reason, reason);
  }
  assert.equal(by("GET", "/omega/api/x-fixture-ee/gamma").status, 403);
  for (const target of [
    "/omega/api/workspace/x-fixture/alpha",
    "/omega/api/workspace/x-fixture/stream",
    "/omega/api/healthz",
  ]) {
    const row = by("OPTIONS", target);
    assert.equal(row.status, 204, target);
    assert.equal(row.body, "");
    assert.equal(row.allowOrigin, ORIGIN);
  }
  assert.equal(ee.exchange, 0);
  assert.deepEqual(ee.upstream, []);
});
