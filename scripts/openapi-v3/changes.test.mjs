import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { compare, reviewedChanges } from "./changes.mjs";
import { mcp, snapshot, publicOperations } from "./catalog.mjs";
import test from "node:test";
import { convert } from "./generate.mjs";

const publicOps = new Set(["GET /public/"]);
async function contract(fields, paths = ["/public/", "/internal/"]) {
  const schema = { $ref: "#/definitions/Shared" };
  const get = { responses: { 200: { description: "OK", schema } } };
  return convert(
    JSON.stringify({
      swagger: "2.0",
      info: { title: "Regression", version: "1" },
      produces: ["application/json"],
      paths: Object.fromEntries(paths.map((path) => [path, { get }])),
      definitions: {
        Shared: {
          type: "object",
          properties: Object.fromEntries(
            fields.map((name) => [name, { type: "string" }]),
          ),
        },
      },
    }),
  );
}

const before = await contract(["id", "label"]);
const after = await contract(["id"]);
test("removing a shared optional response field blocks only the public operation", async () => {
  const { blocked, report } = compare(before, after, publicOps);
  assert.equal(blocked.length, 1);
  assert.match(blocked[0], /GET \/public\/.*label/);
  assert.match(report, /GET \/internal\/.*label/);
});
test("adding an optional field passes and is reported", async () => {
  const { blocked, report } = compare(after, before, publicOps);
  assert.deepEqual(blocked, []);
  assert.match(report, /label/);
});
test("internal removal is report only", async () => {
  const { blocked, report } = compare(
    before,
    await contract(["id", "label"], ["/public/"]),
    publicOps,
  );
  assert.deepEqual(blocked, []);
  assert.match(report, /GET \/internal\//);
});
test("only the exact accepted change passes", async () => {
  const { blocked } = compare(before, after, publicOps);
  const accepted = [
    { change: blocked[0], reason: "Migration completed in #123" },
  ];
  assert.deepEqual(compare(before, after, publicOps, accepted).blocked, []);
  const deleted = await contract(["id"], ["/internal/"]);
  assert.equal(compare(before, deleted, publicOps, accepted).blocked.length, 1);
});
test("tool failures cannot pass as empty results", async () => {
  assert.throws(() => compare(before, "invalid", publicOps), /oasdiff/);
});

test("a PR cannot approve its own break or silently amend the reason", () => {
  const entries = [
    { change: "GET /test/ | rule | detail", reason: "Approved in #123" },
  ];
  assert.deepEqual(reviewedChanges([], entries), []);
  assert.deepEqual(reviewedChanges(entries, entries), entries);
  assert.deepEqual(
    reviewedChanges(entries, [{ ...entries[0], reason: "changed" }]),
    [],
  );
  assert.throws(() => reviewedChanges([], [{ change: "*" }]), /reason/);
});
test("real MCP, CLI and SDK catalogs contribute method-specific routes", () => {
  const read = (path) =>
    readFileSync(new URL("../../" + path, import.meta.url), "utf8");
  const clients = JSON.parse(read(snapshot));
  const operations = publicOperations(read(mcp), clients);
  assert.ok(operations.has("GET /accounts/user-info/"));
  for (const keys of [clients.cli, clients.sdk]) {
    assert.deepEqual(keys, [...new Set(keys)].sort());
    assert.ok(keys.every((key) => operations.has(key)));
  }
  assert.ok(!operations.has("DELETE /accounts/user-info/"));
});
