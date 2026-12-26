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
const HELM_POLICY_FILE = path.resolve(
  gatewayDir,
  "../../deploy/helm/futureagi/files/omega-gateway-route-policy.json",
);
const CONSOLE_FAMILIES = path.join(
  here,
  "fixtures",
  "console-families.fixture.json",
);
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

test("every family of paths the Console calls has a row in the table, and the Helm chart ships the same table", () => {
  const { families } = JSON.parse(fs.readFileSync(CONSOLE_FAMILIES, "utf8"));
  const raw = fs.readFileSync(POLICY_FILE, "utf8");
  // Both ways: a family without a row is refused with no_product, and its part
  // of the Console is missing without a word. A row without a family is left over.
  assert.deepEqual(
    JSON.parse(raw)
      .products.routes.map((row) => row.prefix)
      .sort(),
    [...families].sort(),
  );
  assert.equal(fs.readFileSync(HELM_POLICY_FILE, "utf8"), raw);
});

test("repositories follow the rules of credentials: a key reads, and only a person in a session changes them", () => {
  const { policy, reason } = loadRoutePolicy(POLICY_FILE);
  assert.equal(reason, undefined);
  const route = (method, path, role) => ({
    method,
    path,
    role,
    body: method === "POST" || method === "PUT" ? "json" : "none",
    timeout: method === "GET" ? "read" : "write",
    rate: method === "GET" ? "read" : "write",
  });
  const manifest = compileConsoleRouteManifest({
    schemaVersion: "console-route-manifest/v1",
    about: "repositories test",
    params: { id: "[^/]+" },
    scopeParams: {},
    classes: {
      role: ["viewer", "member", "admin"],
      body: ["none", "json"],
      timeout: ["read", "write"],
      rate: ["read", "write"],
    },
    hidden: {},
    routes: [
      route("GET", "/workspace/repositories", "viewer"),
      route("GET", "/workspace/repositories/{id}/branches", "member"),
      route("POST", "/workspace/repositories", "admin"),
      route("PUT", "/workspace/repositories/{id}/key", "admin"),
      route("DELETE", "/workspace/repositories/{id}", "admin"),
      route("GET", "/workspace/credentials", "viewer"),
      route("POST", "/workspace/credentials", "admin"),
      route("DELETE", "/workspace/credentials/{id}", "admin"),
    ],
    eeOnly: [],
  });
  // Every session-only entry for these paths names a route of the list.
  checkPolicyAgainstManifest(policy, manifest);

  const withKey = (method, path) => {
    const { allowed, route: matched } = decideRoute(method, path, manifest);
    assert.equal(allowed, true, `${method} ${path}`);
    assert.equal(
      decideProduct(
        policy.products,
        method,
        path,
        { products: { console: "active" } },
        { verified: true },
      ).ok,
      true,
      `${method} ${path}`,
    );
    assert.equal(
      decideSessionOnly(matched, { auth_method: "session" }, policy.sessionOnly),
      null,
    );
    return decideSessionOnly(
      matched,
      { auth_method: "api_key" },
      policy.sessionOnly,
    )?.reason;
  };
  for (const [method, path, credential] of [
    ["GET", "/workspace/repositories", "/workspace/credentials"],
    ["GET", "/workspace/repositories/cred_1/branches", undefined],
    ["POST", "/workspace/repositories", "/workspace/credentials"],
    ["PUT", "/workspace/repositories/cred_1/key", undefined],
    ["DELETE", "/workspace/repositories/cred_1", "/workspace/credentials/cred_1"],
  ]) {
    const answer = withKey(method, path);
    assert.equal(
      answer,
      method === "GET" ? undefined : "session_only_verb",
      `${method} ${path}`,
    );
    if (credential) assert.equal(answer, withKey(method, credential));
  }
});

test("selfhost-route-policy admits /workspace/swarms/fabric/* under console and keeps halt/pause available while paused", () => {
  const { policy, reason } = loadRoutePolicy(POLICY_FILE);
  assert.equal(reason, undefined);
  assert.ok(policy);

  const fabricPaths = [
    "/workspace/swarms/fabric/swarms",
    "/workspace/swarms/fabric/swarms/sw-1/tree",
    "/workspace/swarms/fabric/swarms/sw-1/stream",
    "/workspace/swarms/fabric/swarms/sw-1/halt",
    "/workspace/swarms/fabric/swarms/sw-1/pause",
    "/workspace/swarms/fabric/mcp",
    "/workspace/swarms/fabric/nodes",
    "/workspace/swarms/fabric/orgs",
    "/workspace/swarms/fabric/fork",
    "/workspace/swarms/fabric/evolve",
    "/workspace/swarms/fabric/race",
    "/workspace/swarms/fabric/merkle-proof",
    "/workspace/swarms/fabric/github/review",
  ];
  for (const routePath of fabricPaths) {
    assert.deepEqual(
      productsForPath(policy.products, routePath),
      ["console"],
      routePath,
    );
  }

  const consoleActive = { products: { console: "active" } };
  const consolePaused = { products: { console: "paused" } };
  const sandboxesOnly = { products: { sandboxes: "active" } };

  assert.equal(
    decideProduct(
      policy.products,
      "POST",
      "/workspace/swarms/fabric/mcp",
      consoleActive,
      { verified: true },
    ).ok,
    true,
  );
  assert.equal(
    decideProduct(
      policy.products,
      "GET",
      "/workspace/swarms/fabric/swarms/sw-1/stream",
      consoleActive,
      { verified: true },
    ).ok,
    true,
  );
  assert.equal(
    decideProduct(
      policy.products,
      "POST",
      "/workspace/swarms/fabric/mcp",
      sandboxesOnly,
      { verified: true },
    ).error,
    "product_not_admitted",
  );

  // While console is paused, read routes and halt/pause controls stay allowed,
  // while starting a new swarm is refused with 503 product_paused.
  assert.equal(
    decideProduct(
      policy.products,
      "POST",
      "/workspace/swarms/fabric/swarms/sw-1/halt",
      consolePaused,
      { verified: true },
    ).ok,
    true,
  );
  assert.equal(
    decideProduct(
      policy.products,
      "POST",
      "/workspace/swarms/fabric/swarms/sw-1/pause",
      consolePaused,
      { verified: true },
    ).ok,
    true,
  );
  assert.equal(
    decideProduct(
      policy.products,
      "POST",
      "/workspace/swarms/fabric/swarms",
      consolePaused,
      { verified: true },
    ).error,
    "product_paused",
  );
  assert.equal(
    policy.sessionOnly.has("POST /workspace/swarms/fabric/mcp"),
    false,
  );
});
