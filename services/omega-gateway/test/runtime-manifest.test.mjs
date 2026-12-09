// The Console route manifest is loaded at runtime from the EE daemon the gateway fronts
// (GET /host/console-route-manifest, signed like EE's host events), never from a copy in this
// repository. A fake EE serves the synthetic fixture (test/fixtures/), whose routes are made up.
//
// Each case runs the real entry point as a child process with only environment settings, so it
// states the behaviour the deployed gateway has: the fixture's routes are admitted only while a
// manifest EE signed for and whose sha256 matches is loaded; absent, unreachable, unsigned, signed
// wrong or a sha256 mismatch all fail closed (403 route_not_in_manifest) with a logged reason; a
// 304 refresh keeps what is loaded; a path in no manifest stays refused (default deny).
import assert from "node:assert/strict";
import crypto from "node:crypto";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { startChildGateway } from "./child.mjs";
import { mintAssertion } from "./helpers.mjs";

const here = path.dirname(fileURLToPath(import.meta.url));
const FIXTURE_BYTES = fs.readFileSync(
  path.join(here, "fixtures", "console-route-manifest.fixture.json"),
);
const FIXTURE_SHA256 = crypto
  .createHash("sha256")
  .update(FIXTURE_BYTES)
  .digest("hex");
const POLICY_FILE = path.join(here, "fixtures", "route-policy.fixture.json");
const MANIFEST_ENDPOINT = "/host/console-route-manifest";
const SIGNATURE_HEADER = "x-omega-host-signature";
const ALPHA = "/workspace/x-fixture/alpha";
const UNLISTED = "/workspace/x-fixture/not-listed";
const KEY_ID = "fixture-key-1";
const MANIFEST_EVENT = "omega-gateway.route-manifest";

/** A made-up secret, created per test and never written anywhere but a 0600 temp file. */
const freshSecret = () => crypto.randomBytes(32).toString("hex");

function writeSecretsFile(t, keys, mode = 0o600) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "omega-gateway-hostev-"));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const file = path.join(dir, "host-events-secrets.json");
  fs.writeFileSync(
    file,
    JSON.stringify({ schemaVersion: "omega-host-events-secrets/v1", keys }),
    { mode },
  );
  fs.chmodSync(file, mode);
  return file;
}

/** EE's check, as omega-console specified it: the MAC first, in constant time, then the clock. */
function verifySignature(header, secrets) {
  if (typeof header !== "string") return "signature_missing";
  const match =
    /^t=(\d{1,12}),kid=([A-Za-z0-9][A-Za-z0-9_.-]{0,63}),v1=([0-9a-f]{64})$/.exec(
      header,
    );
  if (!match) return "signature_invalid";
  const [, t, kid, v1] = match;
  const secret = secrets.find((key) => key.keyId === kid)?.secret;
  if (secret === undefined) return "signature_invalid";
  const expected = crypto
    .createHmac("sha256", Buffer.from(secret, "utf8"))
    .update(`${t}.GET ${MANIFEST_ENDPOINT}`)
    .digest();
  if (!crypto.timingSafeEqual(expected, Buffer.from(v1, "hex")))
    return "signature_invalid";
  if (Math.abs(Math.floor(Date.now() / 1000) - Number(t)) > 300)
    return "signature_expired";
  return null;
}

/**
 * A fake EE daemon: the signed manifest endpoint under the contract, and a plain answer for every
 * forwarded route. `state.mode` picks what the manifest endpoint does.
 */
async function startFakeEe(t, { secrets, mode = "serve" } = {}) {
  const state = { mode, secrets, manifestRequests: [], forwarded: [] };
  const server = http.createServer((request, response) => {
    const url = new URL(request.url, "http://ee.invalid");
    if (url.pathname === MANIFEST_ENDPOINT) {
      state.manifestRequests.push({
        method: request.method,
        signature: request.headers[SIGNATURE_HEADER],
        ifNoneMatch: request.headers["if-none-match"],
      });
      const send = (status, body, headers = {}) => {
        response.writeHead(status, {
          "content-type": "application/json",
          "cache-control": "no-store",
          ...headers,
        });
        response.end(body === undefined ? undefined : JSON.stringify(body));
      };
      if (state.mode === "not-configured")
        return send(404, { error: "not_found" });
      const refused = verifySignature(
        request.headers[SIGNATURE_HEADER],
        state.secrets ?? [],
      );
      if (refused) return send(401, { error: refused });
      const etag = `"${FIXTURE_SHA256}"`;
      if (request.headers["if-none-match"] === etag) {
        response.writeHead(304, { etag, "cache-control": "no-store" });
        return response.end();
      }
      const declared =
        state.mode === "wrong-sha" ? "0".repeat(64) : FIXTURE_SHA256;
      response.writeHead(200, {
        "content-type": "application/json",
        "cache-control": "no-store",
        etag: `"${declared}"`,
      });
      // The manifest's own bytes, spliced in unchanged: its sha256 is over exactly these.
      return response.end(
        `{"schemaVersion":"console-route-manifest/v1","sha256":"${declared}","manifest":${FIXTURE_BYTES.toString("utf8")}}`,
      );
    }
    if (url.pathname === "/readyz") {
      response.writeHead(200, { "content-type": "application/json" });
      return response.end(JSON.stringify({ status: "ready", ready: true }));
    }
    state.forwarded.push(`${request.method} ${url.pathname}`);
    response.writeHead(200, { "content-type": "application/json" });
    response.end(JSON.stringify({ fixture: url.pathname }));
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  t.after(
    () =>
      new Promise((resolve) => {
        server.closeAllConnections();
        server.close(() => resolve());
      }),
  );
  state.url = `http://127.0.0.1:${server.address().port}`;
  return state;
}

/** A loopback port nothing listens on. */
async function closedPort() {
  const server = http.createServer();
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const { port } = server.address();
  await new Promise((resolve) => server.close(() => resolve()));
  return port;
}

async function startGatewayFor(t, eeUrl, env = {}) {
  return startChildGateway(t, {
    OMEGA_REMOTE_BASE_URL: eeUrl,
    OMEGA_SESSION_EXCHANGE_URL: `${eeUrl}/exchange`,
    OMEGA_GATEWAY_ROUTE_POLICY_FILE: POLICY_FILE,
    OMEGA_GATEWAY_ROUTE_MANIFEST_REFRESH_MS: "1000",
    ...env,
  });
}

const manifestLine = (gateway, status) =>
  gateway.waitFor(
    (record) => record.event === MANIFEST_EVENT && record.status === status,
    10_000,
  );

async function get(gateway, routePath) {
  const response = await fetch(`${gateway.base}${routePath}`, {
    headers: { authorization: `Bearer ${mintAssertion()}` },
  });
  const text = await response.text();
  let body;
  try {
    body = JSON.parse(text);
  } catch {
    body = text;
  }
  return { status: response.status, body };
}

/** The refusal every fail-closed case gives a fixture route. */
async function assertRefused(gateway, routePath = ALPHA) {
  const answer = await get(gateway, routePath);
  assert.equal(answer.status, 403, JSON.stringify(answer.body));
  assert.equal(answer.body.reason, "route_not_in_manifest");
}

/** No log line ever carries the secret or a signature value the gateway sent. */
function assertNoSecretInLogs(gateway, secrets, ee) {
  const text = JSON.stringify(gateway.lines);
  for (const { secret } of secrets) assert.equal(text.includes(secret), false);
  for (const { signature } of ee?.manifestRequests ?? []) {
    const v1 = /v1=([0-9a-f]{64})/.exec(signature ?? "")?.[1];
    if (v1) assert.equal(text.includes(v1), false);
  }
}

test("loaded: a fixture route EE's signed manifest lists is admitted and forwarded", async (t) => {
  const secrets = [{ keyId: KEY_ID, secret: freshSecret() }];
  const ee = await startFakeEe(t, { secrets });
  const gateway = await startGatewayFor(t, ee.url, {
    OMEGA_HOST_EVENTS_SECRETS_FILE: writeSecretsFile(t, secrets),
  });
  // Asked until the first load lands (bounded): before it, and on a gateway that never loads
  // EE's manifest, the fixture route is 403 route_not_in_manifest.
  let answer = await get(gateway, ALPHA);
  for (let tries = 0; answer.status !== 200 && tries < 50; tries += 1) {
    await new Promise((resolve) => setTimeout(resolve, 100));
    answer = await get(gateway, ALPHA);
  }
  assert.equal(
    answer.status,
    200,
    `the fixture route must be admitted once EE's manifest is loaded, got ${answer.status} ${JSON.stringify(answer.body)}`,
  );
  assert.deepEqual(answer.body, { fixture: ALPHA });
  assert.deepEqual(ee.forwarded, [`GET ${ALPHA}`]);
  const loaded = await manifestLine(gateway, "loaded");
  assert.equal(loaded.sha256, FIXTURE_SHA256);
  assert.equal(loaded.routes, 25);
  // One signed GET: t, the key id from the secrets file, a 64-hex HMAC that EE accepted.
  const first = ee.manifestRequests[0];
  assert.equal(first.method, "GET");
  assert.match(
    first.signature,
    /^t=\d{1,12},kid=fixture-key-1,v1=[0-9a-f]{64}$/,
  );
  assertNoSecretInLogs(gateway, secrets, ee);
});

test("default deny: a path in no manifest is refused while the fixture is loaded", async (t) => {
  const secrets = [{ keyId: KEY_ID, secret: freshSecret() }];
  const ee = await startFakeEe(t, { secrets });
  const gateway = await startGatewayFor(t, ee.url, {
    OMEGA_HOST_EVENTS_SECRETS_FILE: writeSecretsFile(t, secrets),
  });
  await manifestLine(gateway, "loaded");
  await assertRefused(gateway, UNLISTED);
  // A listed path under another method is no more admitted than an unlisted one.
  const del = await fetch(`${gateway.base}${ALPHA}`, {
    method: "DELETE",
    headers: { authorization: `Bearer ${mintAssertion()}` },
  });
  assert.equal(del.status, 403);
  assert.equal((await del.json()).reason, "route_not_in_manifest");
  assert.deepEqual(ee.forwarded, []);
});

test("absent: EE without host-event secrets answers 404 and the gateway serves no Console route", async (t) => {
  const secrets = [{ keyId: KEY_ID, secret: freshSecret() }];
  const ee = await startFakeEe(t, { secrets, mode: "not-configured" });
  const gateway = await startGatewayFor(t, ee.url, {
    OMEGA_HOST_EVENTS_SECRETS_FILE: writeSecretsFile(t, secrets),
  });
  const closed = await manifestLine(gateway, "closed");
  assert.equal(closed.reason, "EE manifest endpoint not configured");
  await assertRefused(gateway);
  assert.deepEqual(ee.forwarded, []);
});

test("unreachable: no EE at the forward target fails closed with a logged reason", async (t) => {
  const secrets = [{ keyId: KEY_ID, secret: freshSecret() }];
  const gateway = await startGatewayFor(
    t,
    `http://127.0.0.1:${await closedPort()}`,
    { OMEGA_HOST_EVENTS_SECRETS_FILE: writeSecretsFile(t, secrets) },
  );
  const closed = await manifestLine(gateway, "closed");
  assert.match(closed.reason, /unreachable/);
  await assertRefused(gateway);
});

test("unsigned: without OMEGA_HOST_EVENTS_SECRETS_FILE the gateway asks EE for nothing and serves no Console route", async (t) => {
  const secrets = [{ keyId: KEY_ID, secret: freshSecret() }];
  const ee = await startFakeEe(t, { secrets });
  const gateway = await startGatewayFor(t, ee.url, {
    OMEGA_HOST_EVENTS_SECRETS_FILE: "",
  });
  const closed = await manifestLine(gateway, "closed");
  assert.match(closed.reason, /OMEGA_HOST_EVENTS_SECRETS_FILE/);
  await assertRefused(gateway);
  assert.deepEqual(ee.manifestRequests, []);
});

test("signed wrong: a secret EE does not hold gets 401 and the gateway fails closed", async (t) => {
  const ee = await startFakeEe(t, {
    secrets: [{ keyId: KEY_ID, secret: freshSecret() }],
  });
  const ours = [{ keyId: KEY_ID, secret: freshSecret() }];
  const gateway = await startGatewayFor(t, ee.url, {
    OMEGA_HOST_EVENTS_SECRETS_FILE: writeSecretsFile(t, ours),
  });
  const closed = await manifestLine(gateway, "closed");
  assert.match(closed.reason, /signature/);
  assert.match(closed.reason, /signature_invalid/);
  await assertRefused(gateway);
  assert.ok(ee.manifestRequests.length >= 1);
  assertNoSecretInLogs(gateway, ours, ee);
});

test("a group- or world-readable secrets file, a bad shape or a short key never starts the loader", async (t) => {
  const ee = await startFakeEe(t, {
    secrets: [{ keyId: KEY_ID, secret: freshSecret() }],
  });
  const cases = [
    {
      file: writeSecretsFile(
        t,
        [{ keyId: KEY_ID, secret: freshSecret() }],
        0o640,
      ),
      reason: /group or other/,
    },
    {
      file: writeSecretsFile(t, [{ keyId: KEY_ID, secret: "too-short" }]),
      reason: /32 bytes/,
    },
    {
      file: writeSecretsFile(t, [{ keyId: "-bad id", secret: freshSecret() }]),
      reason: /shape/,
    },
  ];
  for (const { file, reason } of cases) {
    const gateway = await startGatewayFor(t, ee.url, {
      OMEGA_HOST_EVENTS_SECRETS_FILE: file,
    });
    const closed = await manifestLine(gateway, "closed");
    assert.match(closed.reason, reason);
    await assertRefused(gateway);
    gateway.child.kill("SIGKILL");
  }
  assert.deepEqual(ee.manifestRequests, []);
});

test("sha256 mismatch: a manifest whose bytes do not hash to the declared sha256 is refused", async (t) => {
  const secrets = [{ keyId: KEY_ID, secret: freshSecret() }];
  const ee = await startFakeEe(t, { secrets, mode: "wrong-sha" });
  const gateway = await startGatewayFor(t, ee.url, {
    OMEGA_HOST_EVENTS_SECRETS_FILE: writeSecretsFile(t, secrets),
  });
  const closed = await manifestLine(gateway, "closed");
  assert.match(closed.reason, /sha256/);
  await assertRefused(gateway);
});

test("a 304 refresh keeps the loaded manifest; a refresh EE refuses fails closed; a good one reopens", async (t) => {
  const secrets = [{ keyId: KEY_ID, secret: freshSecret() }];
  const ee = await startFakeEe(t, { secrets });
  const gateway = await startGatewayFor(t, ee.url, {
    OMEGA_HOST_EVENTS_SECRETS_FILE: writeSecretsFile(t, secrets),
  });
  await manifestLine(gateway, "loaded");
  await manifestLine(gateway, "unchanged");
  // The refresh asked with the sha256 it holds and EE answered 304.
  assert.ok(
    ee.manifestRequests.some(
      (request) => request.ifNoneMatch === `"${FIXTURE_SHA256}"`,
    ),
  );
  assert.equal((await get(gateway, ALPHA)).status, 200);
  // EE stops accepting the signature: the next refresh closes every Console route.
  ee.secrets = [{ keyId: KEY_ID, secret: freshSecret() }];
  await manifestLine(gateway, "closed");
  await assertRefused(gateway);
  // EE accepts it again: a full load (no stale ETag survives a close) reopens the route.
  ee.secrets = secrets;
  const seen = gateway.lines.filter(
    (record) => record.event === MANIFEST_EVENT && record.status === "loaded",
  ).length;
  await gateway.waitFor(
    () =>
      gateway.lines.filter(
        (record) =>
          record.event === MANIFEST_EVENT && record.status === "loaded",
      ).length > seen,
  );
  assert.equal((await get(gateway, ALPHA)).status, 200);
  assertNoSecretInLogs(gateway, secrets, ee);
});
