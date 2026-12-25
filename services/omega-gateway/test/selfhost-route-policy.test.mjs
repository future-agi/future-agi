import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { execFileSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import { loadRoutePolicy, checkPolicyAgainstManifest } from "../src/route-policy.mjs";
import { decideProduct, productsForPath } from "../src/product-wall.mjs";
import { compileConsoleRouteManifest } from "../src/manifest.mjs";
import { decideRoute } from "../src/routes.mjs";
import { decideSessionOnly } from "../src/session-only.mjs";
import { readSigningKey } from "../src/manifest-source.mjs";

const here = path.dirname(fileURLToPath(import.meta.url));
const gatewayDir = path.resolve(here, "..");
const POLICY_FILE = path.join(gatewayDir, "config", "selfhost-route-policy.json");
const INIT_SCRIPT = path.join(gatewayDir, "scripts", "init-selfhost.sh");

test("shipped selfhost-route-policy.json compiles cleanly without a /workspace catch-all", () => {
  const { policy, reason } = loadRoutePolicy(POLICY_FILE);
  assert.equal(reason, undefined);
  assert.ok(policy);

  const raw = JSON.parse(fs.readFileSync(POLICY_FILE, "utf8"));
  const prefixes = raw.products.routes.map((r) => r.prefix);
  assert.equal(
    prefixes.includes("/workspace"),
    false,
    "must not ship a catch-all /workspace rule",
  );

  // Explicit per-product isolation: Console admission must NOT admit Sandboxes or Deployments.
  assert.deepEqual(productsForPath(policy.products, "/workspace/sandboxes"), [
    "sandboxes",
  ]);
  assert.deepEqual(productsForPath(policy.products, "/workspace/deployments"), [
    "deployments",
  ]);
  assert.deepEqual(
    productsForPath(policy.products, "/workspace/conversations"),
    ["console"],
  );
  assert.deepEqual(
    productsForPath(policy.products, "/workspace/account-pools/models"),
    ["console"],
  );
  assert.deepEqual(
    productsForPath(policy.products, "/workspace/teammates"),
    ["console"],
  );
  assert.deepEqual(
    productsForPath(policy.products, "/workspace/teammates/123/check-in"),
    ["console"],
  );
  assert.deepEqual(
    productsForPath(policy.products, "/workspace/capabilities"),
    ["platform"],
  );

  const consoleOnly = { products: { console: "active" } };
  assert.equal(
    decideProduct(policy.products, "GET", "/workspace/conversations", consoleOnly, {
      verified: true,
    }).ok,
    true,
  );
  assert.equal(
    decideProduct(policy.products, "GET", "/workspace/sandboxes", consoleOnly, {
      verified: true,
    }).error,
    "product_not_admitted",
  );
  assert.equal(
    decideProduct(policy.products, "GET", "/workspace/deployments", consoleOnly, {
      verified: true,
    }).error,
    "product_not_admitted",
  );
  assert.equal(
    policy.rateClasses["POST /workspace/sandboxes"],
    "sandbox-create",
  );
  assert.equal(
    policy.triggerSignature.has("POST /workspace/triggers/{id}/events"),
    true,
  );
});

test("init-selfhost.sh generates a 0600 host-events secrets file without printing secrets and preserves reruns", (t) => {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "omega-gw-init-"));
  t.after(() => fs.rmSync(tmpDir, { recursive: true, force: true }));
  const outFile = path.join(tmpDir, "omega-host-events-secrets.json");

  const firstOut = execFileSync("/bin/bash", [INIT_SCRIPT, outFile, "selfhost-1"], {
    encoding: "utf8",
  });
  const stat = fs.statSync(outFile);
  assert.equal(stat.mode & 0o777, 0o600);
  const parsed = JSON.parse(fs.readFileSync(outFile, "utf8"));
  assert.equal(parsed.schemaVersion, "omega-host-events-secrets/v1");
  assert.equal(parsed.keys.length, 1);
  assert.equal(parsed.keys[0].keyId, "selfhost-1");
  assert.ok(Buffer.byteLength(parsed.keys[0].secret, "utf8") >= 32);
  // Secret material must never be printed to stdout.
  assert.equal(firstOut.includes(parsed.keys[0].secret), false);
  assert.match(firstOut, /OMEGA_HOST_EVENTS_SECRETS_FILE=/);
  assert.match(firstOut, /OMEGA_GATEWAY_ROUTE_POLICY_FILE=/);

  // Gateway's own strict reader must accept the generated file.
  const loaded = readSigningKey(outFile, "selfhost-1");
  assert.equal(loaded.keyId, "selfhost-1");
  assert.ok(loaded.key);

  // Re-running must preserve the existing file byte-for-byte.
  const beforeBytes = fs.readFileSync(outFile);
  const secondOut = execFileSync("/bin/bash", [INIT_SCRIPT, outFile, "selfhost-1"], {
    encoding: "utf8",
  });
  assert.match(secondOut, /Preserved existing/);
  assert.deepEqual(fs.readFileSync(outFile), beforeBytes);
});

test("selfhost-route-policy admits deployment /scaling and /playground/invoke under deployments product (OME-1937)", () => {
  const { policy, reason } = loadRoutePolicy(POLICY_FILE);
  assert.equal(reason, undefined);
  assert.ok(policy);

  const scalingPath = "/workspace/deployments/dep-abc123/scaling";
  const playgroundPath = "/workspace/deployments/dep-abc123/playground/invoke";

  assert.deepEqual(productsForPath(policy.products, scalingPath), ["deployments"]);
  assert.deepEqual(productsForPath(policy.products, playgroundPath), ["deployments"]);

  const deploymentsActive = { products: { deployments: "active" } };
  const consoleOnly = { products: { console: "active" } };

  for (const [method, routePath] of [
    ["GET", scalingPath],
    ["POST", scalingPath],
    ["POST", playgroundPath],
  ]) {
    assert.equal(
      decideProduct(policy.products, method, routePath, deploymentsActive, {
        verified: true,
      }).ok,
      true,
      `${method} ${routePath} must be admitted when deployments is active`,
    );
    assert.equal(
      decideProduct(policy.products, method, routePath, consoleOnly, {
        verified: true,
      }).error,
      "product_not_admitted",
      `${method} ${routePath} must be denied when deployments is not admitted`,
    );
  }

  // Neither /scaling nor /playground/invoke is restricted to human-only sessionOnly.
  assert.equal(
    policy.sessionOnly.has("POST /workspace/deployments/{deployment}/scaling"),
    false,
  );
  assert.equal(
    policy.sessionOnly.has("POST /workspace/deployments/{deployment}/playground/invoke"),
    false,
  );

  // When EE's runtime manifest declares these routes, the gateway compiles,
  // validates against selfhost-route-policy, and admits them without 403 route_not_in_manifest.
  const manifest = compileConsoleRouteManifest({
    schemaVersion: "console-route-manifest/v1",
    about: "deployment scaling and playground admission test",
    params: { deployment: "[a-z0-9][a-z0-9-]{0,62}" },
    scopeParams: {},
    classes: {
      role: ["member", "admin", "owner"],
      body: ["none", "json"],
      timeout: ["read", "write", "model"],
      rate: ["read", "write", "model-start"],
    },
    hidden: {},
    routes: [
      {
        method: "GET",
        path: "/workspace/deployments/{deployment}/scaling",
        role: "member",
        body: "none",
        timeout: "read",
        rate: "read",
      },
      {
        method: "POST",
        path: "/workspace/deployments/{deployment}/scaling",
        role: "admin",
        body: "json",
        timeout: "write",
        rate: "write",
      },
      {
        method: "POST",
        path: "/workspace/deployments/{deployment}/playground/invoke",
        role: "member",
        body: "json",
        timeout: "model",
        rate: "model-start",
      },
    ],
    eeOnly: [],
  });
  checkPolicyAgainstManifest(policy, manifest);

  assert.equal(decideRoute("GET", scalingPath, manifest).allowed, true);
  assert.equal(decideRoute("POST", scalingPath, manifest).allowed, true);
  assert.equal(decideRoute("POST", playgroundPath, manifest).allowed, true);
});

test("selfhost-route-policy lets only a person in a session make the code that links a Slack account", () => {
  const { policy, reason } = loadRoutePolicy(POLICY_FILE);
  assert.equal(reason, undefined);
  const link = "/workspace/teammates/slack/link";
  const route = (method, body) => ({
    method,
    path: link,
    role: "member",
    body,
    timeout: "write",
    rate: "write",
  });
  const manifest = compileConsoleRouteManifest({
    schemaVersion: "console-route-manifest/v1",
    about: "slack account link test",
    params: {},
    scopeParams: {},
    classes: {
      role: ["member"],
      body: ["none", "json"],
      timeout: ["write"],
      rate: ["write"],
    },
    hidden: {},
    routes: [route("POST", "json"), route("DELETE", "none")],
    eeOnly: [],
  });
  checkPolicyAgainstManifest(policy, manifest);

  // Both belong to the Console, and reach EE once its manifest lists them.
  assert.deepEqual(productsForPath(policy.products, link), ["console"]);
  const answer = (method, auth_method) =>
    decideSessionOnly(
      decideRoute(method, link, manifest).route,
      { auth_method },
      policy.sessionOnly,
    );
  assert.equal(answer("POST", "session"), null);
  assert.equal(answer("POST", "api_key").reason, "session_only_verb");
  // Ending the link takes access away, so a key of that person may do it, as in EE.
  assert.equal(answer("DELETE", "api_key"), null);
});
