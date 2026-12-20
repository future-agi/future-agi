// Deterministic fake-clock unit tests for bounded stale-window manifest caching in manifest-source.mjs.
import assert from "node:assert/strict";
import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { EMPTY_ROUTE_MANIFEST } from "../src/manifest.mjs";
import { createManifestSource } from "../src/manifest-source.mjs";
import { loadRoutePolicy } from "../src/route-policy.mjs";

const here = path.dirname(fileURLToPath(import.meta.url));
const FIXTURE_BYTES = fs.readFileSync(
  path.join(here, "fixtures", "console-route-manifest.fixture.json"),
);
const FIXTURE_SHA256 = crypto
  .createHash("sha256")
  .update(FIXTURE_BYTES)
  .digest("hex");
const { policy: POLICY } = loadRoutePolicy(
  path.join(here, "fixtures", "route-policy.fixture.json"),
);
const KEY_ID = "stale-window-key-1";

function writeSecretsFile(t) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "omega-gw-stale-"));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const file = path.join(dir, "host-events-secrets.json");
  const secret = crypto.randomBytes(32).toString("hex");
  fs.writeFileSync(
    file,
    JSON.stringify({
      schemaVersion: "omega-host-events-secrets/v1",
      keys: [{ keyId: KEY_ID, secret }],
    }),
    { mode: 0o600 },
  );
  fs.chmodSync(file, 0o600);
  return file;
}

function envelope200() {
  const head = `{"schemaVersion":"console-route-manifest/v1","sha256":"${FIXTURE_SHA256}","manifest":`;
  const body = Buffer.concat([
    Buffer.from(head, "utf8"),
    FIXTURE_BYTES,
    Buffer.from("}", "utf8"),
  ]);
  return new Response(body, {
    status: 200,
    headers: {
      "content-type": "application/json",
      etag: `"${FIXTURE_SHA256}"`,
    },
  });
}

function timeoutError() {
  const err = new Error("The operation was aborted due to timeout");
  err.name = "TimeoutError";
  return err;
}

test("single transient refresh timeout serves last-known-good manifest within stale window and resets grace after recovery", async (t) => {
  const secretsFile = writeSecretsFile(t);
  let clock = 1_700_000_000_000;
  const logs = [];
  const outcomes = [
    async () => envelope200(),
    async () => {
      throw timeoutError();
    },
    async () => new Response(null, { status: 304 }),
    async () => {
      throw timeoutError();
    },
  ];

  const source = createManifestSource({
    baseUrl: "http://127.0.0.1:8787",
    secretsFile,
    keyId: KEY_ID,
    policy: POLICY,
    maxStaleMs: 60_000,
    now: () => clock,
    log: (record) => logs.push(record),
    fetchImpl: async () => outcomes.shift()(),
  });

  // Initial load succeeds.
  await source.refresh();
  const initialManifest = source.current();
  assert.equal(source.state().status, "loaded");
  assert.ok(initialManifest.routes.length > 0);

  // Single transient timeout enters bounded stale grace and keeps serving the exact cached manifest.
  clock += 30_000;
  await source.refresh();
  assert.equal(source.state().status, "stale");
  assert.equal(source.current(), initialManifest);
  assert.equal(source.state().etag, `"${FIXTURE_SHA256}"`);

  // Next 304 recovers to unchanged and clears staleSince.
  clock += 45_000;
  await source.refresh();
  assert.equal(source.state().status, "unchanged");
  assert.equal(source.current(), initialManifest);

  // A subsequent transient timeout starts a fresh full 60s grace window (staleMs = 0).
  clock += 120_000;
  await source.refresh();
  assert.equal(source.state().status, "stale");
  assert.equal(source.current(), initialManifest);
  assert.equal(logs.at(-1).staleMs, 0);
});

test("bounded stale window stays open below maxStaleMs on timeout/502/503/504 and fails closed with transient=true once elapsed", async (t) => {
  const secretsFile = writeSecretsFile(t);
  let clock = 1_700_000_000_000;
  const outcomes = [
    async () => envelope200(),
    async () => {
      throw timeoutError();
    },
    async () => new Response(null, { status: 502 }),
    async () => new Response(null, { status: 503 }),
    async () => new Response(null, { status: 504 }),
  ];

  const source = createManifestSource({
    baseUrl: "http://127.0.0.1:8787",
    secretsFile,
    keyId: KEY_ID,
    policy: POLICY,
    maxStaleMs: 60_000,
    now: () => clock,
    fetchImpl: async () => outcomes.shift()(),
  });

  await source.refresh();
  const cached = source.current();

  // First timeout at t=0 sets staleSince.
  await source.refresh();
  assert.equal(source.state().status, "stale");
  assert.equal(source.current(), cached);

  // 502 at +30s and 503 at +59_999ms stay in stale grace.
  clock += 30_000;
  await source.refresh();
  assert.equal(source.state().status, "stale");
  assert.equal(source.current(), cached);

  clock += 29_999;
  await source.refresh();
  assert.equal(source.state().status, "stale");
  assert.equal(source.current(), cached);

  // 504 at +60_000ms reaches maxStaleMs and closes with retryable transient=true.
  clock += 1;
  await source.refresh();
  assert.equal(source.state().status, "closed");
  assert.equal(source.state().transient, true);
  assert.match(source.state().reason, /stale grace window exceeded/);
  assert.equal(source.current(), EMPTY_ROUTE_MANIFEST);
});

test("authoritative 401/404 closes immediately with transient=false even inside an active stale grace window", async (t) => {
  const secretsFile = writeSecretsFile(t);
  let clock = 1_700_000_000_000;
  const outcomes = [
    async () => envelope200(),
    async () => {
      throw timeoutError();
    },
    async () =>
      new Response(JSON.stringify({ error: "signature_invalid" }), {
        status: 401,
        headers: { "content-type": "application/json" },
      }),
  ];

  const source = createManifestSource({
    baseUrl: "http://127.0.0.1:8787",
    secretsFile,
    keyId: KEY_ID,
    policy: POLICY,
    maxStaleMs: 300_000,
    now: () => clock,
    fetchImpl: async () => outcomes.shift()(),
  });

  await source.refresh();
  await source.refresh();
  assert.equal(source.state().status, "stale");

  // Authoritative 401 never stays stale.
  clock += 1_000;
  await source.refresh();
  assert.equal(source.state().status, "closed");
  assert.equal(source.state().transient, false);
  assert.equal(source.current(), EMPTY_ROUTE_MANIFEST);
});

test("maxStaleMs=0 and cold-start timeouts both fail closed immediately with transient=true", async (t) => {
  const secretsFile = writeSecretsFile(t);

  // Cold-start transient timeout never opens.
  const cold = createManifestSource({
    baseUrl: "http://127.0.0.1:8787",
    secretsFile,
    keyId: KEY_ID,
    policy: POLICY,
    maxStaleMs: 300_000,
    fetchImpl: async () => {
      throw timeoutError();
    },
  });
  await cold.refresh();
  assert.equal(cold.state().status, "closed");
  assert.equal(cold.state().transient, true);
  assert.equal(cold.current(), EMPTY_ROUTE_MANIFEST);

  // maxStaleMs=0 disables stale serving after a loaded manifest.
  const outcomes = [
    async () => envelope200(),
    async () => {
      throw timeoutError();
    },
  ];
  const zeroStale = createManifestSource({
    baseUrl: "http://127.0.0.1:8787",
    secretsFile,
    keyId: KEY_ID,
    policy: POLICY,
    maxStaleMs: 0,
    fetchImpl: async () => outcomes.shift()(),
  });
  await zeroStale.refresh();
  assert.equal(zeroStale.state().status, "loaded");
  await zeroStale.refresh();
  assert.equal(zeroStale.state().status, "closed");
  assert.equal(zeroStale.state().transient, true);
  assert.equal(zeroStale.current(), EMPTY_ROUTE_MANIFEST);
});
