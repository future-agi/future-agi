// Self-host compose, env template, and nginx configuration validation.
import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { loadConfig } from "../src/config.mjs";
import { writeJwks } from "./helpers.mjs";

const here = path.dirname(fileURLToPath(import.meta.url));
const gatewayDir = path.resolve(here, "..");
const COMPOSE_FILE = path.join(gatewayDir, "docker-compose.selfhost.yml");
const NGINX_FILE = path.join(gatewayDir, "config", "nginx.conf.example");
const LOCAL_ENV_FILE = path.join(gatewayDir, "config", "local.env.example");
const SELFHOST_POLICY_FILE = path.join(
  gatewayDir,
  "config",
  "selfhost-route-policy.json",
);

/**
 * Extracts the `omega-gateway` service's `environment:` map from
 * docker-compose.selfhost.yml and resolves `${VAR:-default}` expressions.
 */
function parseComposeEnvironment(yamlText) {
  const lines = yamlText.split("\n");
  let inGateway = false;
  let inEnv = false;
  const env = {};
  for (const line of lines) {
    if (/^  omega-gateway:\s*$/.test(line)) {
      inGateway = true;
      continue;
    }
    if (inGateway && /^  [a-z0-9_-]+:\s*$/.test(line)) {
      break;
    }
    if (!inGateway) continue;
    if (/^    environment:\s*$/.test(line)) {
      inEnv = true;
      continue;
    }
    if (inEnv && /^    [a-z0-9_-]+:\s*/.test(line)) {
      break;
    }
    if (!inEnv) continue;
    const match = /^      ([A-Z0-9_]+):\s*(.+?)\s*$/.exec(line);
    if (!match) continue;
    let value = match[2].replace(/^["']|["']$/g, "");
    value = value.replace(/\$\{[A-Z0-9_]+:-([^}]*)\}/g, "$1");
    env[match[1]] = value;
  }
  return env;
}

test("docker-compose.selfhost.yml defaults load cleanly in local-container mode and do not bind loopback", (t) => {
  const yamlText = fs.readFileSync(COMPOSE_FILE, "utf8");
  const env = parseComposeEnvironment(yamlText);
  assert.equal(env.OMEGA_GATEWAY_MODE, "local-container");
  assert.equal(env.HOST, "0.0.0.0");

  // Substitute container mount paths with readable host files for loadConfig().
  const jwks = writeJwks(t);
  const config = loadConfig({
    ...env,
    OMEGA_ASSERTION_JWKS_FILE: jwks,
    OMEGA_GATEWAY_ROUTE_POLICY_FILE: SELFHOST_POLICY_FILE,
  });

  assert.equal(config.mode, "local-container");
  assert.notEqual(
    config.host,
    "127.0.0.1",
    "container listener must not force loopback 127.0.0.1",
  );
  assert.equal(config.host, "0.0.0.0");
  assert.equal(config.port, 8088);
  assert.equal(config.remoteBaseUrl, "http://host.docker.internal:8787");
  assert.equal(
    config.exchangeUrl,
    "http://host.docker.internal:8000/accounts/omega/session-exchange/",
  );
  assert.equal(config.rateLimitStore.kind, "redis");
  assert.equal(config.rateLimitStore.host, "redis");
  assert.ok(config.trustedProxies.length >= 2);
  assert.ok(config.consoleOrigin);
  assert.equal(config.consoleOrigin.host, "0.0.0.0");
  assert.equal(config.consoleOrigin.port, 8089);

  // Compose must require JWKS and host-events secrets and publish ports on 127.0.0.1 only.
  assert.match(yamlText, /\$\{OMEGA_ASSERTION_JWKS_FILE:\?/);
  assert.match(yamlText, /\$\{OMEGA_HOST_EVENTS_SECRETS_FILE:\?/);
  assert.match(yamlText, /127\.0\.0\.1:\$\{OMEGA_GATEWAY_PORT:-8088\}:8088/);
  assert.match(yamlText, /127\.0\.0\.1:\$\{OMEGA_CONSOLE_PORT:-8089\}:8089/);
});

test("local-container mode still requires JWKS and route policy and rejects unlisted remote hosts", (t) => {
  const jwks = writeJwks(t);
  const base = {
    OMEGA_GATEWAY_MODE: "local-container",
    OMEGA_REMOTE_BASE_URL: "http://host.docker.internal:8787",
    OMEGA_SESSION_EXCHANGE_URL:
      "http://host.docker.internal:8000/accounts/omega/session-exchange/",
    OMEGA_ASSERTION_JWKS_FILE: jwks,
    OMEGA_GATEWAY_ROUTE_POLICY_FILE: SELFHOST_POLICY_FILE,
  };
  assert.doesNotThrow(() => loadConfig(base));
  assert.throws(
    () => loadConfig({ ...base, OMEGA_ASSERTION_JWKS_FILE: "" }),
    /OMEGA_ASSERTION_JWKS_FILE is required in local-container mode/,
  );
  assert.throws(
    () => loadConfig({ ...base, OMEGA_GATEWAY_ROUTE_POLICY_FILE: "" }),
    /OMEGA_GATEWAY_ROUTE_POLICY_FILE is required in local-container mode/,
  );
  assert.throws(
    () =>
      loadConfig({
        ...base,
        OMEGA_REMOTE_BASE_URL: "http://evil.example.com:8787",
      }),
    /OMEGA_GATEWAY_LOCAL_HOSTS/,
  );
});

test("local-container mode takes a public address and an Omega EE on another machine over https", (t) => {
  const base = {
    OMEGA_GATEWAY_MODE: "local-container",
    OMEGA_REMOTE_BASE_URL: "https://omega.example.com",
    OMEGA_SESSION_EXCHANGE_URL:
      "http://host.docker.internal:8000/accounts/omega/session-exchange/",
    OMEGA_ALLOWED_ORIGINS: "https://futureagi.example.com",
    OMEGA_ASSERTION_JWKS_FILE: writeJwks(t),
    OMEGA_GATEWAY_ROUTE_POLICY_FILE: SELFHOST_POLICY_FILE,
  };
  const config = loadConfig(base);
  assert.equal(config.remoteBaseUrl, "https://omega.example.com");
  assert.deepEqual(config.allowedOrigins, ["https://futureagi.example.com"]);

  // Plain http to another machine is a decision of the operator's.
  for (const plain of [
    { OMEGA_ALLOWED_ORIGINS: "http://192.0.2.10:3000" },
    { OMEGA_REMOTE_BASE_URL: "http://192.0.2.10:8787" },
  ]) {
    assert.throws(
      () => loadConfig({ ...base, ...plain }),
      /must use https, or .*OMEGA_GATEWAY_LOCAL_HOSTS/,
    );
    assert.doesNotThrow(() =>
      loadConfig({
        ...base,
        ...plain,
        OMEGA_GATEWAY_LOCAL_HOSTS: "app,omega-ee,192.0.2.10",
      }),
    );
  }
});

test("nginx.conf.example preserves /omega/console prefix on its own origin and lowers /omega/api error_log to crit", () => {
  const nginx = fs.readFileSync(NGINX_FILE, "utf8");
  assert.doesNotMatch(
    nginx,
    /proxy_pass\s+http:\/\/127\.0\.0\.1:8089\/;/,
    "trailing slash on proxy_pass would strip /omega/console",
  );
  assert.match(nginx, /location\s+\/omega\/console\/\s*\{[^}]*proxy_pass\s+http:\/\/127\.0\.0\.1:8089;/s);
  // Dedicated Console origin server block separated from Future AGI's :3080 server block.
  const serverBlocks = nginx.match(/server\s*\{/g) || [];
  assert.ok(serverBlocks.length >= 2, "Console must have its own server block");
  assert.match(nginx, /error_log\s+\/var\/log\/nginx\/omega-api-error\.log\s+crit;/);
});

test("local.env.example enables OMEGA_ASSERTION_JWKS_FILE by default with a placeholder path", () => {
  const envText = fs.readFileSync(LOCAL_ENV_FILE, "utf8");
  assert.match(
    envText,
    /^OMEGA_ASSERTION_JWKS_FILE=\/absolute\/path\/outside\/repo\/omega-issuer\.jwks\.json$/m,
  );
});
