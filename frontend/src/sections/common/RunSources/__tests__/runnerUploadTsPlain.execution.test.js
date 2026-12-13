// Run the generated TypeScript with Node; preload a fake for the model-hub
// routes and keep a request log even when the runner exits on a refusal.
import { spawnSync } from "node:child_process";
import {
  existsSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  rmSync,
  writeFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import process from "node:process";
import { afterAll, beforeAll, describe, expect, it } from "vitest";
import { catalogEntry } from "../catalog";
import { traceUploadScriptTs } from "../snippets/typescript";

const uuid = (suffix) => `10000000-0000-4000-8000-0000000000${suffix}`;
const IDS = {
  datasetId: uuid("01"),
  experimentId: uuid("02"),
  runId: uuid("03"),
  inputColumn: "question",
  tries: 1,
};
const VERSION = uuid("04");
const ROW = uuid("05");
const EXAMPLE = uuid("06");
const dataset = `datasets/${IDS.datasetId}/versions/`;
const run = `experiment-runs/${IDS.runId}/`;
const route = (method, path) => `${method} /model-hub/${path}`;
const TABLE = route("GET", `develops/${IDS.datasetId}/get-dataset-table/`);
const RESOLVE = route("GET", `${dataset}resolve/`);
const VERSION_ITEMS = route("GET", `${dataset}${VERSION}/`);
const CAPTURE = route("POST", dataset);
const RUN = route("GET", run);
const RUN_ITEMS = route("GET", `${run}items/`);
const CREATE = route("POST", "experiment-runs/");
const RESULTS = route("POST", `${run}results/`);
const RECORD = route(
  "POST",
  `experiments/v2/${IDS.experimentId}/runs/${IDS.runId}/record/`,
);
const SAVED = [TABLE, RESOLVE, VERSION_ITEMS];
const RETRY = [TABLE, RUN, VERSION_ITEMS];
const UPLOAD = [...SAVED, CREATE, RESULTS];
const UNAVAILABLE =
  `run ${IDS.runId} was not found for these keys, or the dataset version it ran` +
  " on was deleted: check --run, or pass --rows all for a new run";

const FI_CORE = `
export const ProjectType = { EXPERIMENT: "EXPERIMENT" };
const span = { spanContext: () => ({ traceId: "1".repeat(32) }), end() {} };
export const register = () => ({
  getTracer: () => ({ startActiveSpan: (_name, _opts, fn) => fn(span) }),
  forceFlush: async () => {},
});
`;
const OTEL_API = `
export const context = { active: () => ({}), with: (_ctx, fn) => fn() };
export const propagation = {
  createBaggage: (entries) => entries,
  setBaggage: (ctx) => ctx,
};
`;

const FAKE_FETCH = String.raw`
import { writeFileSync } from "node:fs";
const fixture = JSON.parse(process.env.FAKE_FIXTURE);
const fault = JSON.parse(process.env.FAKE_FAULT);
const calls = [];
const realFetch = globalThis.fetch;
const reply = (result) => new Response(JSON.stringify({ result }));
globalThis.fetch = async (input, init) => {
  const url = new URL(String(input));
  const route = init.method + " " + url.pathname;
  const isRunItems = route === fixture.runItems;
  const call = isRunItems ? route + "?offset=" + url.searchParams.get("offset") : route;
  calls.push(call);
  writeFileSync(process.env.FAKE_OUT, JSON.stringify(calls));
  if (call === fault.call) {
    // Node rejects a URL with userinfo before sending any network request.
    if (fault.reject === "userinfo") return realFetch(input, init);
    if (fault.reject === "offline") throw new TypeError("network is offline");
    return new Response(fault.raw ?? JSON.stringify({ message: fault.message }), {
      status: fault.status ?? 200,
    });
  }
  if (route === fixture.resolve && fault.call === fixture.capture)
    return new Response(null, { status: 404 });
  if (isRunItems)
    return reply({
      run_id: url.pathname.split("/").at(-3),
      items: [], has_more: fault.call === route + "?offset=500",
    });
  if (route === fixture.results) {
    // experiment_run_api.py:274–291: run header and the accepted tries.
    const { items } = JSON.parse(init.body);
    return reply({ run: { id: url.pathname.split("/").at(-3) }, items });
  }
  if (route in fixture.replies) return reply(fixture.replies[route]);
  return new Response("unexpected request", { status: 500 });
};
`;

let dir;
let callsPath;
let receiptPath;
beforeAll(() => {
  dir = mkdtempSync(join(tmpdir(), "runner-upload-ts-plain-"));
  callsPath = join(dir, "calls.json");
  receiptPath = join(dir, "receipt");
  const files = {
    "package.json": JSON.stringify({ type: "module" }),
    "fake-fetch.mjs": FAKE_FETCH,
    "src/agent.ts": 'export const target = async () => ({ answer: "4" });',
    "run_and_upload.ts": traceUploadScriptTs({
      entry: catalogEntry("custom_typescript"),
      ids: IDS,
    }),
  };
  for (const [name, source] of Object.entries({
    "@traceai/fi-core": FI_CORE,
    "@opentelemetry/api": OTEL_API,
  })) {
    files[`node_modules/${name}/package.json`] = JSON.stringify({
      name,
      type: "module",
      main: "index.js",
    });
    files[`node_modules/${name}/index.js`] = source;
  }
  for (const [name, source] of Object.entries(files)) {
    const path = join(dir, name);
    mkdirSync(dirname(path), { recursive: true });
    writeFileSync(path, source);
  }
});
afterAll(() => dir && rmSync(dir, { recursive: true, force: true }));

function execute(fault, args = [], base = "http://example.test") {
  rmSync(callsPath, { force: true });
  rmSync(receiptPath, { force: true });
  const done = spawnSync(
    process.execPath,
    [
      "--experimental-strip-types",
      "--no-warnings",
      "--import",
      "./fake-fetch.mjs",
      "run_and_upload.ts",
      ...args,
    ],
    {
      cwd: dir,
      env: {
        PATH: process.env.PATH,
        FI_BASE_URL: base,
        FI_API_KEY: "fi-test-key",
        FI_SECRET_KEY: "fi-test-secret",
        FI_UPLOADED_RUN_FILE: receiptPath,
        FAKE_OUT: callsPath,
        FAKE_FAULT: JSON.stringify(fault),
        FAKE_FIXTURE: JSON.stringify({
          resolve: RESOLVE,
          capture: CAPTURE,
          runItems: RUN_ITEMS,
          results: RESULTS,
          replies: {
            [TABLE]: {
              table: [{ row_id: ROW, c1: { cell_value: "What is 2+2?" } }],
              column_config: [{ id: "c1", name: "question" }],
              metadata: { total_pages: 1 },
            },
            [RESOLVE]: { version: { id: VERSION } },
            [VERSION_ITEMS]: {
              version: {
                id: VERSION,
                metadata: {
                  snapshot_format: "dataset-rows-v1",
                  columns: [{ id: "c1", name: "question" }],
                },
              },
              items: [
                {
                  legacy_row: ROW,
                  example_id: EXAMPLE,
                  input: { values: { c1: "What is 2+2?" } },
                },
              ],
              has_more: false,
            },
            [RUN]: { dataset_id: IDS.datasetId, dataset_version_id: VERSION },
            [CREATE]: { id: IDS.runId, status: "draft" },
            // experiment_recording.py:126–135: run id and recorded flag.
            [RECORD]: { run_id: IDS.runId, recorded: true, listed: true },
          },
        }),
      },
      encoding: "utf8",
      timeout: 5000,
    },
  );
  if (done.error) throw done.error;
  return {
    status: done.status,
    stderr: done.stderr,
    calls: existsSync(callsPath)
      ? JSON.parse(readFileSync(callsPath, "utf8"))
      : [],
    receipt: existsSync(receiptPath),
  };
}

function expectRefusal(result, calls) {
  expect(result.status, result.stderr).toBe(1);
  expect(result.calls).toEqual(calls);
  expect(result.receipt).toBe(false);
  expect(result.stderr).toMatch(/^[^\r\n\u2028\u2029]+\n$/u);
  expect(result.stderr).not.toMatch(/\b\w*Error:| {4}at /u);
}

const resultsRefusal = (why) =>
  `run ${IDS.runId} did not acknowledge batch 1 of 2 (${why}); nothing was recorded and no receipt was written\n`;
const recordRefusal = (why) =>
  `run ${IDS.runId} was not confirmed as recorded (${why}); no receipt was written\n`;

describe("run_and_upload.ts plain refusals", () => {
  it.each([
    ["table read", [TABLE], 403, "Table unavailable", []],
    [
      "capture save",
      [TABLE, RESOLVE, CAPTURE],
      422,
      "Capture was rejected",
      [],
    ],
    [
      "version-items read",
      RETRY,
      503,
      "Version unavailable",
      ["--rows", "failed"],
    ],
    [
      "run-items read",
      [...RETRY, `${RUN_ITEMS}?offset=0`],
      500,
      "Items unavailable",
      ["--rows", "new"],
    ],
    [
      "results upload",
      UPLOAD,
      422,
      "Results were rejected",
      ["--trials", "101"],
    ],
    ["record request", [...UPLOAD, RECORD], 503, "Could not record run", []],
  ])(
    "reports a failed %s without a stack",
    (_, calls, status, message, args) => {
      const result = execute({ call: calls.at(-1), status, message }, args);
      expectRefusal(result, calls);
      const last = calls.at(-1);
      if (last === RESULTS) {
        expect(result.stderr).toBe(resultsRefusal(`HTTP ${status}`));
      } else if (last === RECORD) {
        expect(result.stderr).toBe(recordRefusal(`HTTP ${status}`));
      } else {
        expect(result.stderr).toContain(String(status));
        expect(result.stderr).toContain(message);
      }
    },
  );

  it.each([
    ["failed", 0],
    ["failed", 500],
    ["new", 0],
    ["new", 500],
  ])("reports a missing run on --rows %s at offset %i", (mode, offset) => {
    const calls = [...RETRY, `${RUN_ITEMS}?offset=0`];
    if (offset) calls.push(`${RUN_ITEMS}?offset=${offset}`);
    const result = execute({ call: calls.at(-1), status: 404 }, [
      "--rows",
      mode,
    ]);
    expectRefusal(result, calls);
    expect(result.stderr).toBe(`${UNAVAILABLE}\n`);
  });

  it("flattens a multiline results conflict and stops before the next batch", () => {
    const result = execute(
      {
        call: RESULTS,
        status: 409,
        message:
          "terminal item cannot be changed\r\n  retry a failed row\u2028instead",
      },
      ["--trials", "101"],
    );
    expectRefusal(result, UPLOAD);
    expect(result.stderr).toContain(
      `run ${IDS.runId} did not take batch 1 of 2`,
    );
    expect(result.stderr).toContain(
      "terminal item cannot be changed retry a failed row instead",
    );
  });

  it.each([
    ["a null table body", [TABLE], "null", []],
    ["invalid version-items JSON", SAVED, "{", []],
    [
      "a run-items body with no result",
      [...RETRY, `${RUN_ITEMS}?offset=0`],
      "{}",
      ["--rows", "new"],
    ],
    ["a results body with no result", UPLOAD, "{}", ["--trials", "101"]],
    ["a record body with no result", [...UPLOAD, RECORD], "{}", []],
  ])("refuses %s despite HTTP success", (_, calls, raw, args) => {
    const result = execute({ call: calls.at(-1), raw }, args);
    expectRefusal(result, calls);
    const last = calls.at(-1);
    if (last === RESULTS) {
      expect(result.stderr).toBe(resultsRefusal("the reply is missing result"));
    } else if (last === RECORD) {
      expect(result.stderr).toBe(recordRefusal("the reply is missing result"));
    } else {
      expect(result.stderr).toContain(last.split("?")[0]);
      expect(result.stderr).toMatch(
        /invalid response|invalid JSON|missing result/iu,
      );
    }
  });

  it("reports a network rejection without a stack", () => {
    const result = execute({ call: TABLE, reject: "offline" });
    expectRefusal(result, [TABLE]);
    expect(result.stderr).toContain(
      "Could not reach FI_BASE_URL (http://example.test):",
    );
    expect(result.stderr).toContain("network is offline");
  });

  it("does not print base URL userinfo on a fetch rejection", () => {
    const result = execute(
      { call: TABLE, reject: "userinfo" },
      [],
      "https://demo-user:demo-pass@example.test:8443",
    );
    expect(result.stderr).not.toMatch(/demo-user|demo-pass/u);
    expectRefusal(result, [TABLE]);
    expect(result.stderr).toContain(
      "Could not reach FI_BASE_URL (https://example.test:8443):",
    );
  });
});
