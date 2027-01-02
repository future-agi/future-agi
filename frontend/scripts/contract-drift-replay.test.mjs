/* eslint-env node */
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

import { issuePath, normalizePath } from "./contract-drift-replay.mjs";

// Each case runs the harness in its own node process, as CI does: the
// validator module binds its contract once per process, and the fixture
// contract replaces the generated one only through the harness's hook.

const scriptsDir = path.dirname(fileURLToPath(import.meta.url));
const harness = path.join(scriptsDir, "contract-drift-replay.mjs");

const FIXTURE_CONTRACT = `export const OPENAPI_CONTRACT = Object.freeze({
  endpoints: {
    "/widgets/": {
      get: {
        responses: {
          200: {
            type: "object",
            required: ["results"],
            properties: {
              results: { type: "array", items: { $ref: "#/definitions/Widget" } },
            },
          },
        },
      },
    },
    "/widgets/{id}/": {
      get: { responses: { 200: { $ref: "#/definitions/Widget" } } },
      delete: { responses: { 204: { $ref: "#/definitions/Widget" } } },
    },
  },
  definitions: {
    Widget: {
      type: "object",
      required: ["id", "price"],
      properties: { id: { type: "integer" }, price: { type: "string" } },
    },
  },
});
`;

function withTempDir(callback) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "contract-drift-replay-"));
  try {
    return callback(dir);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

function line(method, requestPath, status, body) {
  return JSON.stringify({ method, path: requestPath, status, body });
}

// Runs the harness over one shard directory; returns exit status, stdout and the report.
function replay(dir, lines, { fixture = true, env = {}, extraArgs = [] } = {}) {
  const shard = path.join(dir, "contract-responses-main-1");
  fs.mkdirSync(shard, { recursive: true });
  fs.writeFileSync(
    path.join(shard, "contract-responses-main-1.jsonl"),
    lines.map((entry) => `${entry}\n`).join(""),
  );
  const reportPath = path.join(dir, "report", "drift.json");
  const args = [harness, "--report", reportPath, ...extraArgs];
  if (fixture) {
    const contract = path.join(dir, "contract.mjs");
    fs.writeFileSync(contract, FIXTURE_CONTRACT);
    args.push("--contract-module", contract);
  }
  args.push(dir);
  const childEnv = { ...process.env, ...env };
  if (!env.GITHUB_STEP_SUMMARY) delete childEnv.GITHUB_STEP_SUMMARY;
  const result = spawnSync(process.execPath, args, {
    encoding: "utf8",
    env: childEnv,
  });
  const report = fs.existsSync(reportPath)
    ? JSON.parse(fs.readFileSync(reportPath, "utf8"))
    : null;
  return { status: result.status, stdout: result.stdout, stderr: result.stderr, report };
}

test("a response that matches the contract passes", () => {
  withTempDir((dir) => {
    const { status, stderr, report } = replay(dir, [
      line("GET", "/widgets/7/", 200, { id: 7, price: "9.50" }),
      line("GET", "/widgets/", 200, { results: [{ id: 1, price: "1.00" }] }),
      line("DELETE", "/widgets/7/", 204, null),
    ]);
    assert.equal(status, 0, stderr);
    assert.equal(report.mode, "report-only");
    assert.equal(report.totals.records, 3);
    assert.equal(report.totals.validated, 2);
    assert.equal(report.totals.passed, 2);
    assert.equal(report.totals.skipped_no_schema, 1);
    assert.equal(report.totals.drift_records, 0);
    assert.deepEqual(report.drift, []);
    assert.equal(report.operations_seen, 2);
  });
});

test("a number where the contract says string is reported with its path", () => {
  withTempDir((dir) => {
    const { status, stderr, stdout, report } = replay(dir, [
      line("GET", "/widgets/7/", 200, { id: 7, price: 9.5 }),
      line("GET", "/widgets/8/", 200, { id: 8, price: 10 }),
      line("GET", "/widgets/", 200, {
        results: [
          { id: 1, price: "1.00" },
          { id: 2, price: 2 },
        ],
      }),
    ]);
    // Report-only: drift never fails the step.
    assert.equal(status, 0, stderr);
    assert.equal(report.totals.drift_records, 3);
    assert.deepEqual(
      report.drift.map(({ key, error_path, code, count, example_path }) => ({
        key,
        error_path,
        code,
        count,
        example_path,
      })),
      [
        {
          key: "GET /widgets/ 200 results[].price",
          error_path: "results[].price",
          code: "invalid_type",
          count: 1,
          example_path: "/widgets/",
        },
        {
          key: "GET /widgets/{id}/ 200 price",
          error_path: "price",
          code: "invalid_type",
          count: 2,
          example_path: "/widgets/{id}/",
        },
      ],
    );
    assert.match(stdout, /\| GET \| \/widgets\/\{id\}\/ \| 200 \| price \| .* \| 2 \|/);
  });
});

test("an unmatched route is counted, not reported as drift", () => {
  withTempDir((dir) => {
    const { status, stderr, report } = replay(dir, [
      line("GET", "/nowhere/12/", 200, { anything: true }),
      line("GET", "/nowhere/13/", 200, { anything: true }),
      line("POST", "/widgets/7/", 200, { id: "not checked" }),
    ]);
    assert.equal(status, 0, stderr);
    assert.equal(report.totals.unmatched_records, 3);
    assert.equal(report.unmatched_routes, 2);
    assert.deepEqual(report.unmatched, [
      { method: "GET", path: "/nowhere/{id}/", count: 2 },
      { method: "POST", path: "/widgets/{id}/", count: 1 },
    ]);
    assert.deepEqual(report.drift, []);
    assert.equal(report.totals.drift_records, 0);
  });
});

test("a templated {seg} path segment matches a {param} route", () => {
  withTempDir((dir) => {
    const { status, stderr, report } = replay(dir, [
      line("GET", "/widgets/{seg}/", 200, { id: 7, price: "xxxx" }),
      line("GET", "/widgets/{seg}/", 200, { id: 8, price: 10 }),
      line("DELETE", "/widgets/{seg}/", 204, null),
      line("GET", "/nowhere/{seg}/", 200, {}),
    ]);
    assert.equal(status, 0, stderr);
    assert.equal(report.totals.records, 4);
    assert.equal(report.totals.passed, 1);
    assert.equal(report.totals.skipped_no_schema, 1);
    assert.equal(report.totals.drift_records, 1);
    assert.deepEqual(
      report.drift.map(({ key, example_path }) => ({ key, example_path })),
      [{ key: "GET /widgets/{id}/ 200 price", example_path: "/widgets/{seg}/" }],
    );
    assert.deepEqual(report.unmatched, [
      { method: "GET", path: "/nowhere/{seg}/", count: 1 },
    ]);
  });
});

test("malformed lines are counted and the rest still replays", () => {
  withTempDir((dir) => {
    const { status, stderr, report } = replay(dir, [
      "not json",
      JSON.stringify({ method: "GET", path: "/widgets/7/" }),
      JSON.stringify([1, 2]),
      '{"method":"GET","path":"/widgets/7/","status":200,"body":{"id":7,', // cut short
      line("GET", "/widgets/7/", 200, { id: 7, price: "9.50" }),
    ]);
    assert.equal(status, 0, stderr);
    assert.equal(report.totals.malformed_lines, 4);
    assert.equal(report.totals.records, 1);
    assert.equal(report.totals.passed, 1);
  });
});

test("recorder counts are summed and the summary reaches the step summary", () => {
  withTempDir((dir) => {
    const shard = path.join(dir, "contract-responses-main-2");
    fs.mkdirSync(shard);
    for (const name of ["a", "b"]) {
      fs.writeFileSync(
        path.join(shard, `contract-responses-${name}.stats.json`),
        JSON.stringify({ records: "x.jsonl", recorded: 2, too_large: 3, max_body_bytes: 262144 }),
      );
    }
    const summary = path.join(dir, "step-summary.md");
    const { status, stderr, report } = replay(
      dir,
      [line("GET", "/widgets/7/", 200, { id: 7, price: 1 })],
      { env: { GITHUB_STEP_SUMMARY: summary } },
    );
    assert.equal(status, 0, stderr);
    assert.equal(report.recorder.files, 2);
    assert.equal(report.recorder.recorded, 4);
    assert.equal(report.recorder.too_large, 6);
    assert.equal(report.recorder.max_body_bytes, undefined);
    const text = fs.readFileSync(summary, "utf8");
    assert.match(text, /### API response drift \(report-only\)/);
    assert.match(text, /Drifted from the contract \| 1 \(1 distinct\)/);
  });
});

test("missing or empty inputs exit 2 so a broken pipeline is visible", () => {
  withTempDir((dir) => {
    const run = (...args) =>
      spawnSync(process.execPath, [harness, ...args], { encoding: "utf8" }).status;
    assert.equal(run(), 2);
    assert.equal(run(path.join(dir, "absent")), 2);
    fs.mkdirSync(path.join(dir, "empty"));
    assert.equal(run(path.join(dir, "empty")), 2);
    assert.equal(run("--bogus", dir), 2);
  });
});

test("the real validator and generated contract load under plain node", () => {
  withTempDir((dir) => {
    const { status, stderr, report } = replay(
      dir,
      [line("GET", "/__contract_drift_replay_unmatched__/", 200, {})],
      { fixture: false },
    );
    assert.equal(status, 0, stderr);
    assert.equal(report.totals.records, 1);
    assert.equal(report.totals.unmatched_records, 1);
  });
});

test("paths and issue paths are keyed without row indexes or ids", () => {
  assert.equal(issuePath(["results", 3, "price"]), "results[].price");
  assert.equal(issuePath([0, "id"]), "[].id");
  assert.equal(issuePath([]), "<root>");
  assert.equal(
    normalizePath("/model-hub/12/runs/0b8a6c1e-2f3d-4a5b-9c8d-7e6f5a4b3c2d/"),
    "/model-hub/{id}/runs/{id}/",
  );
  assert.equal(normalizePath("/accounts/2fa/status/"), "/accounts/2fa/status/");
});
