// Run the real gateway entry point (`node src/server.mjs`) as a child process on loopback, for
// the tests that need its own memory, signals and exit: piping and drain.
import { spawn, execFileSync } from "node:child_process";
import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import {
  FIXTURE_MANIFEST_FILE,
  FIXTURE_POLICY_FILE,
  suiteJwksFile,
} from "./helpers.mjs";

const ENTRY = path.join(
  path.dirname(fileURLToPath(import.meta.url)),
  "..",
  "src",
  "server.mjs",
);
// The product wall trusts only claims the gateway verified itself, so the child
// gets the test issuer's public key unless a test names its own.
const JWKS = suiteJwksFile();

// The child loads its Console route manifest from EE at runtime, like the deployed gateway. A
// test's fake EE answers that signed request with the synthetic fixture through
// `answerFixtureManifest`; the key below is made up per test process and lives only in a 0600
// temp file removed at exit.
const MANIFEST_ENDPOINT = "/host/console-route-manifest";
const CHILD_KEY = Object.freeze({
  keyId: "fixture-child-key",
  secret: crypto.randomBytes(32).toString("hex"),
});
const SECRETS_FILE = (() => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "omega-gateway-hostev-"));
  process.once("exit", () => fs.rmSync(dir, { recursive: true, force: true }));
  const file = path.join(dir, "host-events-secrets.json");
  fs.writeFileSync(
    file,
    JSON.stringify({
      schemaVersion: "omega-host-events-secrets/v1",
      keys: [CHILD_KEY],
    }),
    { mode: 0o600 },
  );
  return file;
})();
const FIXTURE_BYTES = fs.readFileSync(FIXTURE_MANIFEST_FILE);
const FIXTURE_SHA256 = crypto
  .createHash("sha256")
  .update(FIXTURE_BYTES)
  .digest("hex");

/** The settings a child needs to load the fixture from a fake EE (merged first by startChildGateway). */
export const fixtureChildEnv = () => ({
  OMEGA_HOST_EVENTS_SECRETS_FILE: SECRETS_FILE,
  OMEGA_GATEWAY_ROUTE_POLICY_FILE: FIXTURE_POLICY_FILE,
});

/**
 * For a test's own fake EE handler: answers the signed manifest endpoint with the fixture (401 on
 * a missing or wrong signature, 304 to a matching If-None-Match) and returns true; returns false
 * for any other request, which the handler answers itself.
 */
export function answerFixtureManifest(request, response) {
  if (new URL(request.url, "http://ee.invalid").pathname !== MANIFEST_ENDPOINT)
    return false;
  const header = request.headers["x-omega-host-signature"];
  const match =
    typeof header === "string" &&
    /^t=(\d{1,12}),kid=([A-Za-z0-9][A-Za-z0-9_.-]{0,63}),v1=([0-9a-f]{64})$/.exec(
      header,
    );
  const expected =
    match &&
    match[2] === CHILD_KEY.keyId &&
    crypto
      .createHmac("sha256", Buffer.from(CHILD_KEY.secret, "utf8"))
      .update(`${match[1]}.GET ${MANIFEST_ENDPOINT}`)
      .digest();
  if (
    !expected ||
    !crypto.timingSafeEqual(expected, Buffer.from(match[3], "hex"))
  ) {
    response.writeHead(401, { "content-type": "application/json" });
    response.end(JSON.stringify({ error: "signature_invalid" }));
    return true;
  }
  const etag = `"${FIXTURE_SHA256}"`;
  if (request.headers["if-none-match"] === etag) {
    response.writeHead(304, { etag, "cache-control": "no-store" });
    response.end();
    return true;
  }
  response.writeHead(200, {
    "content-type": "application/json",
    "cache-control": "no-store",
    etag,
  });
  response.end(
    `{"schemaVersion":"console-route-manifest/v1","sha256":"${FIXTURE_SHA256}","manifest":${FIXTURE_BYTES.toString("utf8")}}`,
  );
  return true;
}

export async function startChildGateway(t, env) {
  const child = spawn(process.execPath, [ENTRY], {
    env: {
      PATH: process.env.PATH,
      OMEGA_GATEWAY_MODE: "local",
      PORT: "0",
      OMEGA_ASSERTION_JWKS_FILE: JWKS,
      ...fixtureChildEnv(),
      ...(process.env.CHILD_NODE_OPTIONS
        ? { NODE_OPTIONS: process.env.CHILD_NODE_OPTIONS }
        : {}),
      ...env,
    },
    stdio: ["ignore", "pipe", "pipe"],
  });
  const lines = [];
  let buffer = "";
  const listeners = [];
  child.stdout.on("data", (chunk) => {
    buffer += chunk.toString("utf8");
    let index;
    while ((index = buffer.indexOf("\n")) !== -1) {
      const line = buffer.slice(0, index);
      buffer = buffer.slice(index + 1);
      try {
        const record = JSON.parse(line);
        lines.push(record);
        for (const listener of listeners) listener(record);
      } catch {}
    }
  });
  let stderr = "";
  child.stderr.on("data", (chunk) => {
    stderr += chunk.toString("utf8");
  });
  const exited = new Promise((resolve) =>
    child.once("exit", (code, signal) =>
      resolve({ code, signal, at: performance.now() }),
    ),
  );
  t.after(() => {
    if (child.exitCode === null) child.kill("SIGKILL");
  });
  const listening = await new Promise((resolve, reject) => {
    const timer = setTimeout(
      () => reject(new Error(`gateway did not start: ${stderr}`)),
      10_000,
    );
    listeners.push((record) => {
      if (
        record.event === "omega-gateway.listening" &&
        record.listener === "app"
      ) {
        clearTimeout(timer);
        resolve(record);
      }
    });
    child.once("exit", () => reject(new Error(`gateway exited: ${stderr}`)));
  });
  return {
    child,
    base: listening.url,
    lines,
    exited,
    rssKb: () =>
      Number(
        execFileSync("ps", ["-o", "rss=", "-p", String(child.pid)])
          .toString()
          .trim(),
      ),
    waitFor: (predicate, ms = 15_000) =>
      new Promise((resolve, reject) => {
        const found = lines.find(predicate);
        if (found) return resolve(found);
        const timer = setTimeout(
          () => reject(new Error("log line not seen")),
          ms,
        );
        listeners.push((record) => {
          if (predicate(record)) {
            clearTimeout(timer);
            resolve(record);
          }
        });
      }),
  };
}
