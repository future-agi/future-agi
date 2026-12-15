// What EE's socket receives is what the route wall matched: a `#` in the target is refused
// before fetch could cut it and send EE another method and path.
// Raw request targets go through the real gateway with the real fetch to a loopback EE.
import test from "node:test";
import assert from "node:assert/strict";
import http from "node:http";
import { loadConfig } from "../src/policy.mjs";
import { createGateway } from "../src/server.mjs";
import { createRateLimiter } from "../src/ratelimit.mjs";
import { upstreamUrl } from "../src/upstream.mjs";
import {
  fixtureManifest,
  fixturePolicy,
  mintAssertion,
  writeJwks,
} from "./helpers.mjs";

const listen = (server) =>
  new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));

const targetManifest = () =>
  fixtureManifest((raw) => {
    // The wall matches encoded names and nested suffixes without decoding them.
    raw.params.tail = "[^/]+(?:/[^/]+)*";
    raw.params.nonLiteral = "(?!settings(?:/|$))[^/]+";
    raw.routes.push(
      {
        method: "GET",
        path: "/workspace/x-fixture/cabinet/{id}/leaf/{tail}",
        role: "member",
        body: "none",
        timeout: "read",
        rate: "read",
      },
      {
        method: "POST",
        path: "/workspace/x-fixture/beta/{id}/notes",
        role: "member",
        body: "json",
        timeout: "write",
        rate: "write",
      },
      {
        method: "PATCH",
        path: "/workspace/x-fixture/beta/{nonLiteral}",
        role: "member",
        body: "json",
        timeout: "write",
        rate: "write",
      },
    );
    return raw;
  });

async function startPair(t, manifest = targetManifest()) {
  const received = [];
  const ee = http.createServer((request, response) => {
    request.resume();
    request.on("end", () => {
      received.push(`${request.method} ${request.url}`);
      response.writeHead(200, { "content-type": "application/json" });
      response.end('{"ok":true}');
    });
  });
  await listen(ee);
  const config = loadConfig({
    OMEGA_GATEWAY_MODE: "local",
    OMEGA_REMOTE_BASE_URL: `http://127.0.0.1:${ee.address().port}`,
    OMEGA_SESSION_EXCHANGE_URL: "http://127.0.0.1:9/x-fixture-ee/gamma",
    OMEGA_ASSERTION_JWKS_FILE: writeJwks(t),
    OMEGA_GATEWAY_BASE_PATH: "/omega/api",
  });
  const gateway = createGateway({
    config,
    rateLimiter: createRateLimiter(),
    log: () => {},
    fetchImpl: globalThis.fetch,
    manifest,
    routePolicy: fixturePolicy(),
  });
  await listen(gateway.app);
  t.after(async () => {
    for (const server of [gateway.app, ee]) {
      server.closeAllConnections();
      await new Promise((resolve) => server.close(resolve));
    }
    gateway.rateLimiter.close();
    await gateway.exporter.shutdown?.();
  });
  return { port: gateway.app.address().port, received };
}

/** Send an exact request target (no client-side URL parsing). */
function rawRequest(port, method, path) {
  const role = method === "DELETE" ? "owner" : "member";
  return new Promise((resolve, reject) => {
    const request = http.request(
      {
        host: "127.0.0.1",
        port,
        method,
        path,
        headers: {
          authorization: `Bearer ${mintAssertion({ role })}`,
          "content-type": "application/json",
        },
      },
      (response) => {
        const chunks = [];
        response.on("data", (chunk) => chunks.push(chunk));
        response.on("end", () =>
          resolve({
            status: response.statusCode,
            body: JSON.parse(Buffer.concat(chunks).toString("utf8") || "{}"),
          }),
        );
      },
    );
    request.on("error", reject);
    request.end(method === "GET" || method === "DELETE" ? undefined : "{}");
  });
}

test("every admitted target reaches EE's socket byte for byte as matched", async (t) => {
  const { port, received } = await startPair(t);
  const admitted = [
    ["GET", "/workspace/x-fixture/cabinet/c1/leaf/my%20file.txt"],
    [
      "GET",
      `/workspace/x-fixture/cabinet/c1/leaf/nested/${encodeURIComponent("naïve plan (v2)!.md")}`,
    ],
    ["POST", "/workspace/x-fixture/alpha"],
    ["POST", "/workspace/x-fixture/beta/b1/notes"],
    ["DELETE", "/workspace/x-fixture/beta/b1"],
    ["POST", "/workspace/x-fixture/person-only/p1"],
    ["GET", "/workspace/x-fixture/alpha?limit=20&cursor=a%2Fb"],
  ];
  for (const [method, path] of admitted) {
    const answer = await rawRequest(port, method, `/omega/api${path}`);
    assert.equal(
      answer.status,
      200,
      `${method} ${path}: ${JSON.stringify(answer.body)}`,
    );
    assert.equal(received.at(-1), `${method} ${path}`);
  }
  assert.equal(received.length, admitted.length);
});

test("a target with `#` or a disguised literal is refused, and EE's socket receives nothing", async (t) => {
  const { port, received } = await startPair(t);
  for (const [method, path, status] of [
    // Four fragment targets.
    ["POST", "/omega/api/workspace/x-fixture/beta/b1#/notes", 400],
    ["POST", "/omega/api/workspace/x-fixture/person-only/#x", 400],
    ["DELETE", "/omega/api/workspace/x-fixture/beta/b1#", 400],
    ["GET", "/omega/api/workspace/x-fixture/cabinet/c1/leaf/a#b", 400],
    // Truncating at the fragment would deliver a different, admitted write.
    ["POST", "/omega/api/workspace/x-fixture/alpha#/feedback", 400],
    ["GET", "/omega/api/workspace/x-fixture/alpha?x=1#frag", 400],
    // %73ettings would match the PATCH parameter but decodes to the excluded literal.
    ["PATCH", "/omega/api/workspace/x-fixture/beta/%73ettings", 403],
  ]) {
    const answer = await rawRequest(port, method, path);
    assert.equal(answer.status, status, `${method} ${path}`);
    assert.ok(
      ["bad_request_target", "route_not_allowed"].includes(answer.body.error),
      `${method} ${path}: ${answer.body.error}`,
    );
  }
  assert.deepEqual(received, []);
});

test("if a URL parser would change a matched path, the gateway sends nothing (the class, not just `#`)", async (t) => {
  // A test manifest whose parameter admits a raw `{`, which fetch re-encodes as %7B.
  const manifest = fixtureManifest((raw) => {
    raw.params.rawSegment = "[^/]+";
    raw.routes.push({
      method: "GET",
      path: "/workspace/x-fixture/odd/{rawSegment}",
      role: "member",
      body: "none",
      timeout: "read",
      rate: "read",
    });
    return raw;
  });
  const { port, received } = await startPair(t, manifest);
  const answer = await rawRequest(
    port,
    "GET",
    "/omega/api/workspace/x-fixture/odd/a{b",
  );
  assert.equal(answer.status, 400);
  assert.equal(answer.body.error, "bad_request_target");
  assert.deepEqual(received, []);
  assert.equal(
    (await rawRequest(port, "GET", "/omega/api/workspace/x-fixture/odd/a%7Bb"))
      .status,
    200,
  );
  assert.deepEqual(received, ["GET /workspace/x-fixture/odd/a%7Bb"]);
});

test("upstreamUrl keeps EE's base path and refuses any path the parser would rewrite", () => {
  assert.equal(
    upstreamUrl("https://ee.internal", "/workspace/x-fixture/x", "?a=1"),
    "https://ee.internal/workspace/x-fixture/x?a=1",
  );
  assert.equal(
    upstreamUrl("https://ee.internal/api", "/workspace/x-fixture/x", ""),
    "https://ee.internal/api/workspace/x-fixture/x",
  );
  assert.equal(
    upstreamUrl(
      "https://ee.internal/api",
      "/workspace/x-fixture/my%20file",
      "",
    ),
    "https://ee.internal/api/workspace/x-fixture/my%20file",
  );
  for (const path of [
    "/workspace/x-fixture/a#b",
    "/workspace/x-fixture/a{b",
    "/workspace/x-fixture/a/../b",
    "/workspace/x-fixture/a/./b",
    "/workspace/x-fixture/a`b",
    '/workspace/x-fixture/a"b',
    "/workspace/x-fixture/a<b",
  ]) {
    assert.equal(upstreamUrl("https://ee.internal/api", path, ""), null, path);
  }
  assert.equal(
    upstreamUrl("https://ee.internal", "/workspace/x-fixture/x", "?a=1#frag"),
    null,
  );
});
