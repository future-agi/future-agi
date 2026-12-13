import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

import { readSigningKey, SECRETS_SCHEMA, signManifestRequest } from "../src/manifest-source.mjs";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const REPO_ROOT = path.resolve(__dirname, "../../..");

test("Helm omega gateway template writes omega-host-events-secrets/v1 keyring with mode 0600", () => {
  const gatewayTpl = fs.readFileSync(
    path.join(REPO_ROOT, "deploy/helm/futureagi/templates/omega/gateway.yaml"),
    "utf8",
  );
  assert.match(gatewayTpl, /schemaVersion:\s*"omega-host-events-secrets\/v1"/);
  assert.match(gatewayTpl, /mode:\s*0o600/);
  assert.doesNotMatch(gatewayTpl, /schemaVersion:\s*1/);

  const helmPolicy = fs.readFileSync(
    path.join(REPO_ROOT, "deploy/helm/futureagi/files/omega-gateway-route-policy.json"),
    "utf8",
  );
  const selfhostPolicy = fs.readFileSync(
    path.join(REPO_ROOT, "services/omega-gateway/config/selfhost-route-policy.json"),
    "utf8",
  );
  assert.equal(
    helmPolicy,
    selfhostPolicy,
    "Helm bundled route policy must match services/omega-gateway/config/selfhost-route-policy.json",
  );

  // Execute the exact formatting logic the initContainer runs for a raw secret
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "omega-helm-keyring-"));
  try {
    const outPath = path.join(tmpDir, "keyring.json");
    const rawSecret = "test-signing-key-" + "a".repeat(32);
    const script = `
      const fs = require("node:fs");
      const raw = process.env.TEST_RAW.trim();
      const outPath = process.env.TEST_OUT;
      const keyId = process.env.OMEGA_GATEWAY_HOST_EVENTS_KEY_ID || "default";
      let payload;
      if (raw.startsWith("{")) {
        const parsed = JSON.parse(raw);
        if (parsed && parsed.schemaVersion === "${SECRETS_SCHEMA}" && Array.isArray(parsed.keys)) {
          payload = JSON.stringify(parsed);
        } else {
          throw new Error("omega host-events secret JSON must use schemaVersion ${SECRETS_SCHEMA}");
        }
      } else {
        payload = JSON.stringify({ schemaVersion: "${SECRETS_SCHEMA}", keys: [{ keyId, secret: raw }] });
      }
      fs.writeFileSync(outPath, payload, { mode: 0o600 });
      fs.chmodSync(outPath, 0o600);
    `;
    execFileSync(process.execPath, ["-e", script], {
      env: {
        ...process.env,
        TEST_RAW: rawSecret,
        TEST_OUT: outPath,
        OMEGA_GATEWAY_HOST_EVENTS_KEY_ID: "host-2026-10",
      },
    });
    const stat = fs.statSync(outPath);
    assert.equal(stat.mode & 0o077, 0, "keyring file must not be group/other accessible");
    const loaded = readSigningKey(outPath, "host-2026-10");
    assert.equal(loaded.keyId, "host-2026-10");
    assert.equal(loaded.key.toString("utf8"), rawSecret);
    const sig = signManifestRequest(loaded, 1_700_000_000_000);
    assert.match(sig, /^t=\d+,kid=host-2026-10,v1=[0-9a-f]{64}$/);
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});
