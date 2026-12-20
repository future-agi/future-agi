// Exercise the public policy facade with the fixture manifest and mocked config.
import test from "node:test";
import assert from "node:assert/strict";
import { randomBytes } from "node:crypto";
import {
  isAllowedPath,
  isAllowedRoute,
  loadConfig,
  normalizeRemoteBaseUrl,
  parseAllowedOrigins,
} from "../src/policy.mjs";
import { fixtureManifest, writeJwks } from "./helpers.mjs";

const fakeCredential = () => randomBytes(16).toString("hex");

test("requires a remote HTTPS deployment", () => {
  assert.equal(
    normalizeRemoteBaseUrl("https://omega.example.com/"),
    "https://omega.example.com",
  );
  assert.throws(() => normalizeRemoteBaseUrl("http://localhost:9"));
  assert.throws(() =>
    normalizeRemoteBaseUrl(
      `https://omega.example.com/?token=${fakeCredential()}`,
    ),
  );
  assert.throws(() =>
    normalizeRemoteBaseUrl(
      `https://user:${fakeCredential()}@omega.example.com`,
    ),
  );
});

test("the route helpers refuse unlisted reads and writes and EE-only paths", () => {
  const manifest = fixtureManifest();
  const eeOnly = "/x-fixture-ee/gamma";
  const unlistedEe = "/x-fixture-ee/delta";
  const alpha = "/workspace/x-fixture/alpha";
  for (const [method, path] of [
    ["GET", eeOnly],
    ["POST", eeOnly],
    ["GET", `${eeOnly}/id-1`],
    ["POST", `${eeOnly}/id-1`],
    ["DELETE", `${eeOnly}/id-1`],
    ["GET", unlistedEe],
    ["POST", unlistedEe],
    ["GET", "/workspace/x-fixture/delta"],
    ["POST", "/workspace/x-fixture/delta"],
    ["GET", `${alpha}/id-1`],
    ["POST", `${alpha}/id-1`],
    ["PATCH", `${alpha}/id-1`],
    ["DELETE", `${alpha}/id-1`],
    ["PATCH", alpha],
    ["DELETE", alpha],
  ]) {
    assert.equal(
      isAllowedRoute(method, path, manifest),
      false,
      `${method} ${path}`,
    );
  }
  assert.equal(isAllowedPath(eeOnly, manifest), false);
  assert.equal(isAllowedPath(unlistedEe, manifest), false);
  assert.equal(isAllowedRoute("GET", alpha, manifest), true);
  assert.equal(isAllowedPath(alpha, manifest), true);
});

test("fails closed without a tenant-bound credential exchange", () => {
  assert.throws(() =>
    loadConfig({ OMEGA_REMOTE_BASE_URL: "https://omega.example.com" }),
  );
});

test("bounds gateway dependency timeouts", (t) => {
  const required = {
    OMEGA_ASSERTION_JWKS_FILE: writeJwks(t),
    OMEGA_ASSERTION_ISSUER: "https://host.example.test/omega",
    OMEGA_GATEWAY_RATE_LIMIT_REDIS_URL: "rediss://redis.example.test:6380",
  };
  const defaults = loadConfig({
    OMEGA_REMOTE_BASE_URL: "https://omega.example.com",
    OMEGA_SESSION_EXCHANGE_URL:
      "https://futureagi.example.com/workspace/x-fixture/exchange",
    ...required,
  });
  assert.equal(defaults.requestTimeoutMs, 15_000);
  assert.equal(defaults.agentDraftTimeoutMs, 35_000);
  assert.equal(
    loadConfig({
      OMEGA_REMOTE_BASE_URL: "https://omega.example.com",
      OMEGA_SESSION_EXCHANGE_URL:
        "https://futureagi.example.com/workspace/x-fixture/exchange",
      OMEGA_AGENT_DRAFT_TIMEOUT_MS: "200000",
      ...required,
    }).agentDraftTimeoutMs,
    120_000,
  );
  assert.equal(
    loadConfig({
      OMEGA_REMOTE_BASE_URL: "https://omega.example.com",
      OMEGA_SESSION_EXCHANGE_URL:
        "https://futureagi.example.com/workspace/x-fixture/exchange",
      OMEGA_REQUEST_TIMEOUT_MS: "5000",
      ...required,
    }).requestTimeoutMs,
    5_000,
  );
  assert.equal(
    loadConfig({
      OMEGA_REMOTE_BASE_URL: "https://omega.example.com",
      OMEGA_SESSION_EXCHANGE_URL:
        "https://futureagi.example.com/workspace/x-fixture/exchange",
      OMEGA_REQUEST_TIMEOUT_MS: "10",
      ...required,
    }).requestTimeoutMs,
    1_000,
  );
  assert.equal(
    loadConfig({
      OMEGA_REMOTE_BASE_URL: "https://omega.example.com",
      OMEGA_SESSION_EXCHANGE_URL:
        "https://futureagi.example.com/workspace/x-fixture/exchange",
      OMEGA_REQUEST_TIMEOUT_MS: "invalid",
      ...required,
    }).requestTimeoutMs,
    15_000,
  );
});

test("rejects static operator credentials for the tenant gateway", () => {
  assert.throws(
    () =>
      loadConfig({
        OMEGA_REMOTE_BASE_URL: "https://omega.example.com",
        OMEGA_SESSION_EXCHANGE_URL:
          "https://futureagi.example.com/workspace/x-fixture/exchange",
        OMEGA_UPSTREAM_TOKEN: fakeCredential(),
      }),
    /not supported/,
  );
  assert.throws(
    () =>
      loadConfig({
        OMEGA_REMOTE_BASE_URL: "https://omega.example.com",
        OMEGA_SESSION_EXCHANGE_URL:
          "https://localhost/workspace/x-fixture/exchange",
      }),
    /remote cloud deployment/,
  );
  assert.throws(
    () =>
      loadConfig({
        OMEGA_REMOTE_BASE_URL: "https://omega.example.com",
        OMEGA_SESSION_EXCHANGE_URL: `https://futureagi.example.com/workspace/x-fixture/exchange?token=${fakeCredential()}`,
      }),
    /query parameters/,
  );
  assert.throws(
    () =>
      loadConfig({
        OMEGA_REMOTE_BASE_URL: "https://omega.example.com",
        OMEGA_SESSION_EXCHANGE_URL: `https://user:${fakeCredential()}@futureagi.example.com/workspace/x-fixture/exchange`,
      }),
    /credentials/,
  );
});

test("requires HTTPS browser origins", () => {
  assert.deepEqual(parseAllowedOrigins("https://app.example.com"), [
    "https://app.example.com",
  ]);
  assert.throws(
    () => parseAllowedOrigins("http://app.example.com"),
    /non-HTTPS/,
  );
  assert.throws(() => parseAllowedOrigins("https://localhost"), /local origin/);
  assert.throws(
    () =>
      parseAllowedOrigins("https://app.example.com/workspace/x-fixture/alpha"),
    /without paths/,
  );
});
