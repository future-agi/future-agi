// End-to-end self-host boot test: boots real server.mjs using config/local.env.example
// + shipped config/selfhost-route-policy.json against a signed stub EE manifest,
// verifies route-manifest status=loaded, non-403 on an admitted Fleet route, 403 on an
// unlisted route, Compose policy mount, and Helm chart policy parity.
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
const gatewayDir = path.resolve(here, "..");
const repoRoot = path.resolve(gatewayDir, "..", "..");
const LOCAL_ENV_FILE = path.join(gatewayDir, "config", "local.env.example");
const SELFHOST_POLICY_FILE = path.join(
  gatewayDir,
  "config",
  "selfhost-route-policy.json",
);
const COMPOSE_FILE = path.join(gatewayDir, "docker-compose.selfhost.yml");
const HELM_POLICY_FILE = path.join(
  repoRoot,
  "deploy",
  "helm",
  "futureagi",
  "files",
  "omega-gateway-route-policy.json",
);
const MANIFEST_ENDPOINT = "/host/console-route-manifest";
const KEY_ID = "selfhost-1";

function parseDotEnv(text) {
  const env = {};
  for (const rawLine of text.split(/\r?\n/)) {
    const line = rawLine.trim();
    if (!line || line.startsWith("#")) continue;
    const eq = line.indexOf("=");
    if (eq <= 0) continue;
    env[line.slice(0, eq).trim()] = line.slice(eq + 1).trim();
  }
  return env;
}

function writeSecretsFile(t, secret) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "omega-gw-selfhost-e2e-"));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const file = path.join(dir, "host-events-secrets.json");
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

test("docker-compose.selfhost.yml mounts selfhost-route-policy.json and Helm copy matches", () => {
  const compose = fs.readFileSync(COMPOSE_FILE, "utf8");
  assert.match(
    compose,
    /OMEGA_GATEWAY_ROUTE_POLICY_FILE:\s*\/etc\/omega-gateway\/route-policy\.json/,
  );
  assert.match(
    compose,
    /\$\{OMEGA_GATEWAY_ROUTE_POLICY_FILE:-\.\/config\/selfhost-route-policy\.json\}:\/etc\/omega-gateway\/route-policy\.json:ro/,
  );
  assert.equal(
    fs.readFileSync(HELM_POLICY_FILE, "utf8"),
    fs.readFileSync(SELFHOST_POLICY_FILE, "utf8"),
    "Helm chart route policy must stay byte-identical to services/omega-gateway/config/selfhost-route-policy.json",
  );
});

test("real server.mjs boots from local.env.example + shipped selfhost-route-policy.json, loads manifest, and admits Fleet route", async (t) => {
  const exampleEnv = parseDotEnv(fs.readFileSync(LOCAL_ENV_FILE, "utf8"));
  assert.equal(
    exampleEnv.OMEGA_GATEWAY_ROUTE_POLICY_FILE,
    "services/omega-gateway/config/selfhost-route-policy.json",
  );
  const resolvedPolicyPath = path.resolve(
    repoRoot,
    exampleEnv.OMEGA_GATEWAY_ROUTE_POLICY_FILE,
  );
  assert.equal(resolvedPolicyPath, SELFHOST_POLICY_FILE);

  const secret = crypto.randomBytes(32).toString("hex");
  const secretsFile = writeSecretsFile(t, secret);

  const manifestDoc = {
    schemaVersion: "console-route-manifest/v1",
    about: "Self-host boot e2e test manifest.",
    params: { id: "[a-z0-9][a-z0-9-]{0,62}" },
    scopeParams: {},
    classes: {
      role: ["viewer", "member", "admin", "owner"],
      body: ["none", "json", "bundle"],
      timeout: ["read", "write", "model", "stream"],
      rate: ["read", "write", "model-start", "channel", "trigger-ingress"],
    },
    hidden: {},
    routes: [
      {
        method: "GET",
        path: "/workspace/fleet/slo",
        role: "viewer",
        body: "none",
        timeout: "read",
        rate: "read",
      },
      {
        method: "GET",
        path: "/workspace/fleet/agents",
        role: "viewer",
        body: "none",
        timeout: "read",
        rate: "read",
      },
    ],
    eeOnly: [],
  };
  const manifestBytes = Buffer.from(JSON.stringify(manifestDoc), "utf8");
  const manifestSha256 = crypto
    .createHash("sha256")
    .update(manifestBytes)
    .digest("hex");

  const fakeEe = http.createServer((req, res) => {
    const url = new URL(req.url, "http://127.0.0.1");
    if (url.pathname === "/readyz") {
      res.writeHead(200, { "content-type": "application/json" });
      res.end(JSON.stringify({ ok: true }));
      return;
    }
    if (url.pathname === MANIFEST_ENDPOINT) {
      res.writeHead(200, {
        "content-type": "application/json",
        "cache-control": "no-store",
        etag: `"${manifestSha256}"`,
      });
      res.end(
        `{"schemaVersion":"console-route-manifest/v1","sha256":"${manifestSha256}","manifest":${manifestBytes.toString("utf8")}}`,
      );
      return;
    }
    if (url.pathname === "/workspace/fleet/slo") {
      res.writeHead(200, { "content-type": "application/json" });
      res.end(JSON.stringify({ ok: true, slo: "healthy" }));
      return;
    }
    res.writeHead(404, { "content-type": "application/json" });
    res.end(JSON.stringify({ error: "not_found" }));
  });
  await new Promise((resolve) => fakeEe.listen(0, "127.0.0.1", resolve));
  t.after(
    () =>
      new Promise((resolve) => {
        fakeEe.closeAllConnections();
        fakeEe.close(() => resolve());
      }),
  );
  const eeUrl = `http://127.0.0.1:${fakeEe.address().port}`;

  const documentedEnv = { ...exampleEnv };
  delete documentedEnv.PORT;
  delete documentedEnv.HOST;
  delete documentedEnv.OMEGA_ASSERTION_JWKS_FILE;
  delete documentedEnv.OMEGA_HOST_EVENTS_SECRETS_FILE;
  const gw = await startChildGateway(t, {
    ...documentedEnv,
    OMEGA_REMOTE_BASE_URL: eeUrl,
    OMEGA_SESSION_EXCHANGE_URL: `${eeUrl}/exchange`,
    OMEGA_GATEWAY_ROUTE_POLICY_FILE: resolvedPolicyPath,
    OMEGA_HOST_EVENTS_SECRETS_FILE: secretsFile,
    OMEGA_GATEWAY_HOST_EVENTS_KEY_ID: KEY_ID,
    OMEGA_GATEWAY_ROUTE_MANIFEST_REFRESH_MS: "1000",
  });

  const loaded = await gw.waitFor(
    (rec) =>
      rec.event === "omega-gateway.route-manifest" && rec.status === "loaded",
    10_000,
  );
  assert.equal(loaded.status, "loaded");

  const token = mintAssertion();

  const basePath = (documentedEnv.OMEGA_GATEWAY_BASE_PATH || "").replace(/\/$/, "");
  const admitted = await fetch(`${gw.base}${basePath}/workspace/fleet/slo`, {
    headers: { authorization: `Bearer ${token}` },
  });
  assert.equal(admitted.status, 200);
  const body = await admitted.json();
  assert.equal(body.ok, true);

  const unlisted = await fetch(`${gw.base}${basePath}/workspace/nope`, {
    headers: { authorization: `Bearer ${token}` },
  });
  assert.equal(unlisted.status, 403);
  const refused = await unlisted.json();
  assert.equal(refused.reason, "route_not_in_manifest");
});
