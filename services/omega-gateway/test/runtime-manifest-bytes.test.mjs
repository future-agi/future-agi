// EE's sha256 is over the manifest's RAW bytes as received: everything between the
// `"manifest":` prefix and the body's final closing brace. EE's file is hand-formatted, so a
// re-serialised copy never matches; the gateway must hash the bytes it got, never JSON it rebuilt.
// It only ever sends GET (EE answers 405 to anything else, HEAD included) and sends back the exact
// ETag it holds. Every route here is made up.
import assert from "node:assert/strict";
import crypto from "node:crypto";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { test } from "node:test";
import { startChildGateway } from "./child.mjs";
import { fixtureManifestSource, mintAssertion } from "./helpers.mjs";
import {
  checkManifestAnswer,
  rawManifestBytes,
} from "../src/manifest-source.mjs";

const MANIFEST_ENDPOINT = "/host/console-route-manifest";
const ALPHA = "/workspace/x-fixture/alpha";
const sha256 = (value) =>
  crypto.createHash("sha256").update(value).digest("hex");

/** The fixture manifest, hand-formatted: tabs, spaces around colons, CRLF lines, a non-ASCII note, two trailing newlines. */
function handFormatted() {
  const source = fixtureManifestSource();
  source.about = `${source.about} Hand-formatted — not canonical.`;
  const pretty = JSON.stringify(source, null, "\t")
    .replace(/":/g, '" :  ')
    .replace(/\n/g, "\r\n");
  return Buffer.from(`${pretty}\n\n`, "utf8");
}

const envelope = (raw, declared = sha256(raw)) =>
  Buffer.concat([
    Buffer.from(
      `{"schemaVersion":"console-route-manifest/v1","sha256":"${declared}","manifest":`,
    ),
    raw,
    Buffer.from("}"),
  ]);

test("the raw manifest bytes are everything between the manifest prefix and the final closing brace", () => {
  const raw = handFormatted();
  assert.ok(rawManifestBytes(envelope(raw)).equals(raw));
  // Whitespace the envelope puts after the prefix belongs to the manifest's bytes too.
  const spaced = Buffer.concat([Buffer.from(" \n"), raw]);
  assert.ok(rawManifestBytes(envelope(spaced)).equals(spaced));
});

test("a hand-formatted manifest with a trailing newline passes the sha256 check over its raw bytes", () => {
  const raw = handFormatted();
  const checked = checkManifestAnswer(envelope(raw), null);
  assert.equal(checked.sha256, sha256(raw));
  assert.deepEqual(checked.manifest, JSON.parse(raw.toString("utf8")));
  assert.equal(checked.etag, `"${sha256(raw)}"`);
});

test("a sha256 of the re-serialised manifest is refused: only the raw bytes count", () => {
  const raw = handFormatted();
  const canonical = sha256(JSON.stringify(JSON.parse(raw.toString("utf8"))));
  assert.notEqual(canonical, sha256(raw));
  assert.throws(
    () => checkManifestAnswer(envelope(raw, canonical), null),
    /do not match the declared sha256/,
  );
});

test("the ETag must name the declared sha256, exact or weak, and is kept exactly as received", () => {
  const raw = handFormatted();
  const digest = sha256(raw);
  assert.equal(
    checkManifestAnswer(envelope(raw), `W/"${digest}"`).etag,
    `W/"${digest}"`,
  );
  assert.equal(
    checkManifestAnswer(envelope(raw), `"${digest}"`).etag,
    `"${digest}"`,
  );
  assert.throws(
    () => checkManifestAnswer(envelope(raw), `"${"1".repeat(64)}"`),
    /ETag/,
  );
});

test("a manifest that is not the body's last member, or is given twice, is refused", () => {
  const raw = handFormatted();
  const digest = sha256(raw);
  const notLast = Buffer.concat([
    Buffer.from('{"schemaVersion":"console-route-manifest/v1","manifest":'),
    raw,
    Buffer.from(`,"sha256":"${digest}"}`),
  ]);
  assert.equal(rawManifestBytes(notLast), undefined);
  assert.throws(() => checkManifestAnswer(notLast, null), /does not end/);
  const twice = Buffer.concat([
    Buffer.from(
      `{"schemaVersion":"console-route-manifest/v1","sha256":"${digest}","manifest":{},"manifest":`,
    ),
    raw,
    Buffer.from("}"),
  ]);
  assert.equal(rawManifestBytes(twice), undefined);
});

function writeSecretsFile(t, keys) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "omega-gateway-hostev-"));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const file = path.join(dir, "host-events-secrets.json");
  fs.writeFileSync(
    file,
    JSON.stringify({ schemaVersion: "omega-host-events-secrets/v1", keys }),
    { mode: 0o600 },
  );
  return file;
}

test("the gateway loads a hand-formatted manifest end to end, sends only GET and echoes the exact weak ETag", async (t) => {
  const key = {
    keyId: "fixture-bytes-key",
    secret: crypto.randomBytes(32).toString("hex"),
  };
  const raw = handFormatted();
  const etag = `W/"${sha256(raw)}"`;
  const seen = [];
  const ee = http.createServer((request, response) => {
    const url = new URL(request.url, "http://ee.invalid");
    if (url.pathname === MANIFEST_ENDPOINT) {
      seen.push({
        method: request.method,
        ifNoneMatch: request.headers["if-none-match"],
      });
      if (request.method !== "GET") {
        response.writeHead(405, { allow: "GET" });
        return response.end();
      }
      const match = /^t=(\d{1,12}),kid=([^,]+),v1=([0-9a-f]{64})$/.exec(
        request.headers["x-omega-host-signature"] ?? "",
      );
      const expected =
        match &&
        match[2] === key.keyId &&
        crypto
          .createHmac("sha256", Buffer.from(key.secret, "utf8"))
          .update(`${match[1]}.GET ${MANIFEST_ENDPOINT}`)
          .digest("hex");
      if (!expected || expected !== match[3]) {
        response.writeHead(401, { "content-type": "application/json" });
        return response.end('{"error":"signature_invalid"}');
      }
      if (request.headers["if-none-match"] === etag) {
        response.writeHead(304, { etag, "cache-control": "no-store" });
        return response.end();
      }
      response.writeHead(200, {
        "content-type": "application/json",
        "cache-control": "no-store",
        etag,
      });
      return response.end(envelope(raw));
    }
    response.writeHead(200, { "content-type": "application/json" });
    response.end(JSON.stringify({ fixture: url.pathname }));
  });
  await new Promise((resolve) => ee.listen(0, "127.0.0.1", resolve));
  t.after(
    () =>
      new Promise((resolve) => {
        ee.closeAllConnections();
        ee.close(() => resolve());
      }),
  );
  const eeUrl = `http://127.0.0.1:${ee.address().port}`;
  const gateway = await startChildGateway(t, {
    OMEGA_REMOTE_BASE_URL: eeUrl,
    OMEGA_SESSION_EXCHANGE_URL: `${eeUrl}/exchange`,
    OMEGA_HOST_EVENTS_SECRETS_FILE: writeSecretsFile(t, [key]),
    OMEGA_GATEWAY_ROUTE_MANIFEST_REFRESH_MS: "1000",
  });
  const loaded = await gateway.waitFor(
    (record) =>
      record.event === "omega-gateway.route-manifest" &&
      record.status === "loaded",
  );
  assert.equal(loaded.sha256, sha256(raw));
  await gateway.waitFor(
    (record) =>
      record.event === "omega-gateway.route-manifest" &&
      record.status === "unchanged",
  );
  const answer = await fetch(`${gateway.base}${ALPHA}`, {
    headers: { authorization: `Bearer ${mintAssertion()}` },
  });
  assert.equal(answer.status, 200);
  assert.ok(seen.length >= 2);
  assert.ok(seen.every((request) => request.method === "GET"));
  assert.equal(seen[0].ifNoneMatch, undefined);
  assert.ok(seen.slice(1).every((request) => request.ifNoneMatch === etag));
});
