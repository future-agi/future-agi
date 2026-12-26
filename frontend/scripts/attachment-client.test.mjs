import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { stripTypeScriptTypes } from "node:module";
import test from "node:test";

// Loads the generated fetch helpers on their own and swaps the mutator for one
// that returns the request options, so no browser or network is needed.
const generatedApi = readFileSync(
  new URL("../src/generated/api-contracts/api.ts", import.meta.url),
  "utf8",
);

function exportedConst(name) {
  const start = generatedApi.indexOf(`export const ${name} =`);
  assert.notEqual(start, -1);
  const end = generatedApi.indexOf("\nexport ", start + 1);
  return generatedApi.slice(start, end);
}

async function loadHelper(name, urlBuilder) {
  const code = stripTypeScriptTypes(
    [
      "const apiMutator = (url, options) => options;",
      exportedConst(urlBuilder),
      exportedConst(name),
    ].join("\n"),
  );
  const encoded = Buffer.from(code).toString("base64");
  const loaded = await import(`data:text/javascript;base64,${encoded}`);
  return loaded[name];
}

test("upload passes the original Blob to the transport", async () => {
  const upload = await loadHelper(
    "streamAttachmentContent",
    "getStreamAttachmentContentUrl",
  );
  const bytes = new Blob([new Uint8Array([0, 255, 97])]);
  const request = await upload("project", "upload", bytes);
  assert.equal(request.body, bytes);
  assert.equal(
    new Headers(request.headers).get("Content-Type"),
    "application/octet-stream",
  );
});

test("bootstrap forwards the caller's replay key and existing headers", async () => {
  const bootstrap = await loadHelper(
    "bootstrapAttachmentSession",
    "getBootstrapAttachmentSessionUrl",
  );
  const body = { schema_versions: [1] };
  // A retry of the same attempt sends the same key and keeps other headers.
  for (let attempt = 0; attempt < 2; attempt++) {
    const request = await bootstrap(body, "same-attempt", {
      headers: new Headers({ "X-Correlation": "test" }),
    });
    const headers = new Headers(request.headers);
    assert.equal(headers.get("Idempotency-Key"), "same-attempt");
    assert.equal(headers.get("X-Correlation"), "test");
    assert.deepEqual(JSON.parse(request.body), body);
  }
  // Without a key the helper refuses before any request is made.
  await assert.rejects(() => bootstrap(body), /Idempotency-Key/);
});

test("media GET explicitly requests a binary Axios response", async () => {
  const media = await loadHelper(
    "getAttachmentMedia",
    "getGetAttachmentMediaUrl",
  );
  const request = await media("session", "occurrence", "grant");
  assert.equal(request.responseType, "blob");
});
