// The generated run_and_upload.ts is executed, not read: node strips its types
// (--experimental-strip-types), tiny stub packages stand in for traceAI and
// OpenTelemetry, and a preloaded fake `fetch` answers like the registered
// external-run routes and records every request. The requests it records are
// the protocol the runner speaks; they must match what the Python runner sends
// (futureagi/model_hub/tests/fixtures/your_code_runner_requests.json).
import { spawnSync } from "node:child_process";
import {
  existsSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  rmSync,
  writeFileSync,
} from "node:fs";
import { Buffer } from "node:buffer";
import { tmpdir } from "node:os";
import process from "node:process";
import { dirname, join, relative, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { afterAll, beforeAll, describe, expect, it } from "vitest";
import { catalogEntry } from "../catalog";
import { traceUploadScriptTs } from "../snippets/typescript";

const HERE = dirname(fileURLToPath(import.meta.url));
const FIXTURE = resolve(
  HERE,
  "../../../../../../futureagi/model_hub/tests/fixtures/your_code_runner_requests.json",
);

// The fixture's ids (SPEC: shared fixture); synthetic values only.
const FAKE = {
  dataset_id: "d0000000-0000-4000-8000-000000000101",
  experiment_id: "e0000000-0000-4000-8000-000000000102",
  run_id: "a0000000-0000-4000-8000-000000000103",
  version_id: "f0000000-0000-4000-8000-000000000104",
  rows: [
    "10000000-0000-4000-8000-000000000001",
    "10000000-0000-4000-8000-000000000002",
  ],
  example_ids: [
    "20000000-0000-4000-8000-000000000001",
    "20000000-0000-4000-8000-000000000002",
  ],
  metric_id: "30000000-0000-4000-8000-000000000001",
  evaluator_version_id: "40000000-0000-4000-8000-000000000001",
  questions: ["What is 2+2?", "Capital of France?"],
};
const IDS = {
  datasetId: FAKE.dataset_id,
  datasetName: "Runner routes",
  experimentId: FAKE.experiment_id,
  runId: FAKE.run_id,
  runLabel: "#1",
  inputColumn: "question",
  tries: 1,
  agentName: "my_agent",
};
const BASE = "http://fake.test";
const UUID =
  /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;

const FI_CORE = `
export const ProjectType = { EXPERIMENT: "EXPERIMENT" };
let n = 0;
const span = () => {
  const traceId = String(++n).padStart(32, "0");
  return { spanContext: () => ({ traceId }), end() {} };
};
export function register() {
  return {
    getTracer: () => ({ startActiveSpan: (_name, _opts, fn) => fn(span()) }),
    forceFlush: async () => {
      if (process.env.FAKE_FLUSH_FAILS) throw new Error("OTLPExporterError: Not Found");
    },
  };
}
`;

const OTEL_API = `
export const context = { active: () => ({}), with: (_ctx, fn) => fn() };
export const propagation = {
  createBaggage: (entries) => entries,
  setBaggage: (ctx) => ctx,
};
export const trace = {
  getTracer: () => ({
    startActiveSpan: (_n, _o, fn) =>
      fn({ spanContext: () => ({ traceId: "0".repeat(32) }), end() {} }),
  }),
};
`;

// The escaped canonical length for fixtures that only use integer numbers.
const asciiLength = (value) =>
  JSON.stringify(value).replace(/[\u007f-\uffff]/g, "\\u0000").length;

// SPEC fake server: 2 rows, a resolvable version mapping rows[i] to
// example_ids[i], external-metrics answering the fixture's metric pair. A
// scenario bends one route the way the real views answer (status, envelope).
const FAKE_FETCH = `
import { writeFileSync } from "node:fs";
const ids = JSON.parse(process.env.FAKE_IDS);
const scenario = process.env.FAKE_SCENARIO || "plain";
const calls = [];
const asciiLength = ${asciiLength.toString()};
// Pin latency_ms so the combined-limit fixture is exactly one byte over.
if (scenario === "strict-item-limits") Date.now = () => 0;
const questionColumn = { id: "c1", name: "question" };
const columns = [
  questionColumn,
  ...(scenario === "id-column" ? [{ id: "c2", name: "id" }] : []),
];
const savedMetadata = { snapshot_format: "dataset-rows-v1", columns };
let snapshot;
const reply = (status, result) =>
  new Response(JSON.stringify({ status: status < 400, result }), {
    status,
    headers: { "Content-Type": "application/json" },
  });
// the error envelope the real views send (build_error_envelope)
const refuse = (status, message) =>
  new Response(
    JSON.stringify({ status: false, detail: message, message, result: message }),
    { status, headers: { "Content-Type": "application/json" } },
  );
// FAKE_STATE (optional): a dataset with its own rows, versions, latest version
// and earlier run, for the routes --rows failed | new reads; a snapshot POST
// adds a version holding the posted rows.
const state = process.env.FAKE_STATE ? JSON.parse(process.env.FAKE_STATE) : null;
const stateful = (method, p, params, json) => {
  const D = ids.dataset_id;
  if (method === "GET" && p === "develops/" + D + "/get-dataset-table/") {
    const pages = state.livePages ?? [
      state.rows.map((r) => ({ row_id: r.id, c1: { cell_value: r.question } })),
    ];
    return reply(200, {
      table: pages[Number(params.current_page_index)],
      column_config: state.liveColumns ?? [questionColumn],
      metadata: { total_pages: pages.length },
    });
  }
  if (method === "GET" && p === "datasets/" + D + "/versions/resolve/")
    return state.latest
      ? reply(200, { version: { id: state.latest } })
      : reply(404, { detail: "no version" });
  const version = p.match(/^datasets\\/[^/]+\\/versions\\/([^/]+)\\/$/);
  if (method === "GET" && version) {
    const items = state.versions[version[1]];
    if (!items) return refuse(404, "Dataset version not found");
    const metadata = state.versionMetadata?.[version[1]] ?? savedMetadata;
    return reply(200, { version: { id: version[1], metadata }, items, has_more: false });
  }
  if (method === "POST" && p === "datasets/" + D + "/versions/") {
    state.versions[state.snapshot] = json.items.map((item) => ({
      legacy_row: item.legacy_row_id,
      example_id: state.example_ids[item.legacy_row_id],
      input: item.input,
    }));
    state.versionMetadata ??= {};
    state.versionMetadata[state.snapshot] = json.metadata;
    return reply(201, { id: state.snapshot });
  }
  const run = p.match(/^experiment-runs\\/([^/]+)\\/$/);
  if (method === "GET" && run) {
    const earlier = state.earlier;
    if (!earlier || earlier.id !== run[1])
      return refuse(404, "Experiment run not found");
    if ("rawBody" in earlier)
      return new Response(earlier.rawBody, { status: earlier.code ?? 200 });
    if ("body" in earlier)
      return new Response(JSON.stringify(earlier.body), { status: earlier.code });
    if (earlier.code) return refuse(earlier.code, "Method not allowed");
    return reply(200, "result" in earlier ? earlier.result : earlier);
  }
  if (method === "GET" && /^experiment-runs\\/[^/]+\\/items\\/$/.test(p))
    return reply(200, {
      run_id: p.split("/")[1], items: state.items, has_more: false,
    });
  return null;
};
globalThis.fetch = async (input, init = {}) => {
  const url = new URL(String(input));
  const method = (init.method || "GET").toUpperCase();
  const params = url.search ? Object.fromEntries(url.searchParams) : null;
  const json = init.body === undefined ? null : JSON.parse(init.body);
  calls.push({ method, path: url.pathname, params, json, headers: init.headers });
  writeFileSync(process.env.FAKE_OUT, JSON.stringify(calls));
  const p = url.pathname.replace(/^\\/model-hub\\//, "");
  const D = ids.dataset_id;
  const answer = state && stateful(method, p, params, json);
  if (answer) return answer;
  if (method === "GET" && /^experiment-runs\\/[^/]+\\/$/.test(p))
    // the earlier run's header: it ran on the version this fake resolves
    return reply(200, {
      id: p.split("/")[1],
      dataset_id: D,
      dataset_version_id: ids.version_id,
      status: "partial",
    });
  if (method === "GET" && p === "develops/" + D + "/get-dataset-table/")
    return reply(200, {
      table: ids.rows.map((rowId, i) => ({
        row_id: rowId,
        c1: { cell_value: ids.questions[i] },
        c2: { cell_value: "column-" + i },
      })),
      column_config: columns,
      metadata: { total_pages: 1 },
    });
  if (method === "GET" && p === "datasets/" + D + "/versions/resolve/")
    return scenario === "no-version"
      ? reply(404, { detail: "no version" })
      : reply(200, { version: { id: ids.version_id } });
  if (method === "GET" && p === "datasets/" + D + "/versions/" + ids.version_id + "/")
    return reply(200, {
      version: { id: ids.version_id, metadata: snapshot?.metadata ?? savedMetadata },
      items: snapshot?.items ?? ids.rows.map((legacy_row, i) => ({
        example_id: ids.example_ids[i],
        legacy_row,
        input: { values: {
          c1: ids.questions[i],
          ...(scenario === "id-column" ? { c2: "column-" + i } : {}),
        } },
      })),
      limit: 500,
      offset: 0,
      has_more: false,
    });
  if (method === "POST" && p === "datasets/" + D + "/versions/") {
    snapshot = { metadata: json.metadata, items: json.items.map((item) => ({
      legacy_row: item.legacy_row_id,
      example_id: ids.example_ids[ids.rows.indexOf(item.legacy_row_id)],
      input: item.input,
    })) };
    return reply(201, { id: ids.version_id });
  }
  if (method === "POST" && p === "datasets/" + D + "/external-metrics/")
    return reply(200, {
      metric_id: ids.metric_id,
      evaluator_version_id: ids.evaluator_version_id,
    });
  if (method === "POST" && p === "experiment-runs/") {
    if (scenario === "conflict")
      return refuse(409, "run id reused with another plan");
    if (scenario === "create-404") return refuse(404, "Dataset version not found");
    // a replay of a run whose tries are all in answers its header as it is now
    const status = scenario === "replay" ? "completed" : "draft";
    return reply(200, { id: json.run_id, label: "#7", app_url: null, status });
  }
  if (method === "GET" && /^experiment-runs\\/[^/]+\\/items\\/$/.test(p))
    return reply(200, {
      run_id: p.split("/")[1],
      items: [
        { example_id: ids.example_ids[0], trial_number: 1, status: "failed" },
      ],
      has_more: false,
    });
  if (method === "POST" && /^experiment-runs\\/[^/]+\\/results\\/$/.test(p)) {
    if (scenario === "results-conflict")
      return refuse(409, "terminal run item cannot be overwritten");
    if (scenario === "strict-item-limits") {
      for (const item of json.items) {
        if (asciiLength(item) > 1_048_576)
          return refuse(400, "Result item exceeds 1 MiB");
        if (item.score_refs.some((ref) => Array.from(ref.explanation ?? "").length > 16_384))
          return refuse(400, "Score explanation exceeds 16384 code points");
      }
    }
    // experiment_run_api.py:274–291: run header and the accepted tries.
    return reply(200, {
      run: { id: p.split("/")[1] },
      items: json.items.map(({ example_id, trial_number }) => ({ example_id, trial_number })),
    });
  }
  // experiment_recording.py:126–135: run id and recorded flag.
  if (method === "POST" && /^experiments\\/v2\\/[^/]+\\/runs\\/[^/]+\\/record\\/$/.test(p))
    return reply(200, { run_id: p.split("/").at(-3), recorded: true, listed: true });
  return reply(404, { detail: "no route " + method + " " + p });
};
`;

const AGENT = `
type Row = { id: string; question?: unknown };
export async function target(row: Row) {
  return { answer: row.question === "What is 2+2?" ? "4" : "Paris" };
}
export const SCORES = { exact_match: "pass_fail" };
export function score(row: Row, output: unknown) {
  return { exact_match: row.question === "What is 2+2?" };
}
`;
const PLAIN_AGENT = `
export async function target(row: { id: string }) {
  return { answer: "4" };
}
`;
const BROKEN_SCORE_AGENT = `
export async function target(row: { id: string }) {
  return { answer: "4" };
}
export const SCORES = { exact_match: "pass_fail" };
export function score() {
  throw new RangeError("no reference answer");
}
`;

let dir;

function writeTree(root, files) {
  Object.entries(files).forEach(([path, text]) => {
    mkdirSync(dirname(join(root, path)), { recursive: true });
    writeFileSync(join(root, path), text);
  });
}

/** Runs one generated runner; returns its exit code, output and requests. */
function execute(
  file,
  args = [],
  {
    scenario = "plain",
    keys = true,
    flushFails = false,
    state = null,
    receiptPath = null,
  } = {},
) {
  const runner = join(dir, file);
  const out = join(dir, `${file}.calls.json`);
  rmSync(out, { force: true });
  const env = {
    PATH: process.env.PATH,
    FI_BASE_URL: BASE,
    FAKE_IDS: JSON.stringify(FAKE),
    FAKE_OUT: out,
    FAKE_SCENARIO: scenario,
    ...(flushFails ? { FAKE_FLUSH_FAILS: "1" } : {}),
    ...(state ? { FAKE_STATE: JSON.stringify(state) } : {}),
    ...(receiptPath ? { FI_UPLOADED_RUN_FILE: receiptPath } : {}),
    ...(keys
      ? { FI_API_KEY: "fi_test_key", FI_SECRET_KEY: "fs_test_key" }
      : {}),
  };
  const argv = [
    "--experimental-strip-types",
    "--no-warnings",
    "--import",
    join(dir, "fake-fetch.mjs"),
    runner,
    ...args,
  ];
  const done = spawnSync(process.execPath, argv, {
    cwd: dir,
    env,
    encoding: "utf8",
    stdio: ["ignore", "pipe", "pipe"],
  });
  const status = done.status;
  const stdout = String(done.stdout ?? "");
  const stderr = String(done.stderr ?? "");
  const calls = existsSync(out) ? JSON.parse(readFileSync(out, "utf8")) : [];
  return { status, stdout, stderr, calls };
}

const route = (c) => `${c.method} ${c.path}`;
const P = (tail) => `/model-hub/${tail}`;
const D = FAKE.dataset_id;
const SEQUENCE = [
  `GET ${P(`develops/${D}/get-dataset-table/`)}`,
  `GET ${P(`datasets/${D}/versions/resolve/`)}`,
  `GET ${P(`datasets/${D}/versions/${FAKE.version_id}/`)}`,
  `POST ${P(`datasets/${D}/external-metrics/`)}`,
  `POST ${P("experiment-runs/")}`,
  `POST ${P(`experiment-runs/${FAKE.run_id}/results/`)}`,
  `POST ${P(`experiments/v2/${FAKE.experiment_id}/runs/${FAKE.run_id}/record/`)}`,
];

/**
 * The SPEC normalisation: latency_ms 0, trace_id 32 zeros, as_of fixed; and,
 * between the two languages, query values as strings (a query string has no
 * types), the runner's file name and the score source hash.
 */
function normalise(calls) {
  return calls.map((c) => {
    const params = c.params
      ? Object.fromEntries(
          Object.entries(c.params).map(([k, v]) => [
            k,
            k === "as_of" ? "2026-01-01T00:00:00+00:00" : String(v),
          ]),
        )
      : null;
    const json = c.json === null ? null : structuredClone(c.json);
    if (json?.metadata?.runner) json.metadata.runner = "run_and_upload";
    if (json?.source_hash) json.source_hash = "HASH";
    (json?.items ?? []).forEach((item) => {
      if ("latency_ms" in item) item.latency_ms = 0;
      if ("trace_id" in item) item.trace_id = "0".repeat(32);
    });
    return { method: c.method, path: c.path, params, json };
  });
}

let plain;
beforeAll(() => {
  dir = mkdtempSync(join(tmpdir(), "runner-upload-ts-"));
  const entry = catalogEntry("custom_typescript");
  const sandbox = {
    name: "Acme sandbox",
    envVar: "ACME_SANDBOX_URL",
    tools: [],
  };
  writeTree(dir, {
    "package.json": JSON.stringify({ type: "module" }),
    "node_modules/@traceai/fi-core/package.json": JSON.stringify({
      name: "@traceai/fi-core",
      type: "module",
      main: "index.js",
    }),
    "node_modules/@traceai/fi-core/index.js": FI_CORE,
    "node_modules/@opentelemetry/api/package.json": JSON.stringify({
      name: "@opentelemetry/api",
      type: "module",
      main: "index.js",
    }),
    "node_modules/@opentelemetry/api/index.js": OTEL_API,
    "fake-fetch.mjs": FAKE_FETCH,
    "src/agent.ts": AGENT,
    "src/plain.ts": PLAIN_AGENT,
    "src/broken.ts": BROKEN_SCORE_AGENT,
    "src/no_score.ts": `${PLAIN_AGENT}export const SCORES = { exact_match: "pass_fail" };\n`,
    "src/bad_kind.ts": `${PLAIN_AGENT}export const SCORES = { ok: "boolean" };\nexport const score = () => ({ ok: true });\n`,
    "src/numeric.ts": `${PLAIN_AGENT}export const SCORES = { closeness: "numeric" };\nexport const score = (row: { question?: unknown }) => ({\n  closeness: row.question === "What is 2+2?" ? 0.25 : 0.75,\n});\n`,
    "src/big.ts": `export const target = async () => ({ blob: "x".repeat(240000) });\n`,
    "src/huge.ts": `export const target = async () => ({ blob: "y".repeat(300000) });\n`,
    "src/accented.ts": `export const target = async () => "é".repeat(130000);\n`,
    "src/huge_error.ts": `export const target = async () => {\n  throw new Error("z".repeat(300000));\n};\n`,
    "src/quotes.ts": `export const target = async () => '"'.repeat(150000);\n`,
    "rows_failed.yml": "rows:\n  - failed\n",
    "sample_rows.jsonl": FAKE.rows
      .map((id, i) => JSON.stringify({ id, question: FAKE.questions[i] }))
      .join("\n"),
    "run_and_upload.ts": traceUploadScriptTs({ entry, ids: IDS }),
    "no_run_id.ts": traceUploadScriptTs({ entry, ids: { ...IDS, runId: "" } }),
    "no_experiment.ts": traceUploadScriptTs({
      entry,
      ids: { ...IDS, experimentId: "" },
    }),
    "sandboxed.ts": traceUploadScriptTs({ entry, ids: { ...IDS, sandbox } }),
  });
  plain = execute("run_and_upload.ts");
}, 60000);
afterAll(() => dir && rmSync(dir, { recursive: true, force: true }));

describe("run_and_upload.ts, executed against a fake of the registered routes", () => {
  it("exits 0 and sends the SPEC sequence, in order", () => {
    expect(plain.stderr).toBe("");
    expect(plain.status).toBe(0);
    expect(plain.calls.map(route)).toEqual(SEQUENCE);
    expect(plain.stdout).toContain(`run ${FAKE.run_id} · #7`);
  });

  it("uploads the results when the trace export fails", () => {
    const run = execute("run_and_upload.ts", [], { flushFails: true });
    expect(run.status).toBe(0);
    expect(run.stderr).toContain(
      "traces not all sent (Error: OTLPExporterError: Not Found); uploading the results anyway",
    );
    expect(run.calls.map(route)).toEqual(plain.calls.map(route));
  });

  it("sends the API keys on every request", () => {
    plain.calls.forEach((c) => {
      expect(c.headers["X-Api-Key"]).toBe("fi_test_key");
      expect(c.headers["X-Secret-Key"]).toBe("fs_test_key");
    });
  });

  it("pages the rows and the version's items with the SPEC params", () => {
    const [rows, resolveVersion, items] = plain.calls;
    expect(rows.params).toEqual({ page_size: "100", current_page_index: "0" });
    expect(Object.keys(resolveVersion.params)).toEqual(["as_of"]);
    expect(
      Number.isNaN(Date.parse(resolveVersion.params.as_of)),
      resolveVersion.params.as_of,
    ).toBe(false);
    expect(items.params).toEqual({ limit: "500", offset: "0" });
  });

  it("pins the score as an external metric with a sha256 source hash", () => {
    const metric = plain.calls[3].json;
    expect(metric).toEqual({
      name: "exact_match",
      output_type: "pass_fail",
      higher_is_better: true,
      source_hash: expect.stringMatching(/^[0-9a-f]{64}$/),
    });
  });

  it("creates the run with exactly the SPEC body", () => {
    expect(plain.calls[4].json).toEqual({
      run_id: FAKE.run_id,
      dataset_version_id: FAKE.version_id,
      expected_items: FAKE.example_ids.map((example_id) => ({
        example_id,
        trial_number: 1,
      })),
      experiment_id: FAKE.experiment_id,
      evaluator_metric_ids: [FAKE.metric_id],
      model_config: {},
      metadata: { runner: "run_and_upload.ts", label: "#1" },
    });
  });

  it("uploads items keyed by example id, with score refs and no complete flag", () => {
    const body = plain.calls[5].json;
    expect(Object.keys(body)).toEqual(["items"]);
    const ref = (value) => ({
      metric_id: FAKE.metric_id,
      evaluator_version_id: FAKE.evaluator_version_id,
      status: "assessed",
      value,
    });
    expect(normalise([plain.calls[5]])[0].json.items).toEqual(
      FAKE.example_ids.map((example_id, i) => ({
        example_id,
        trial_number: 1,
        receipt_key: `${example_id}:1`,
        status: "completed",
        output: { answer: i === 0 ? "4" : "Paris" },
        error: null,
        trace_id: "0".repeat(32),
        latency_ms: 0,
        cost: null,
        score_refs: [ref(i === 0 ? 1 : 0)],
      })),
    );
    body.items.forEach((item) => {
      expect(item.trace_id).toMatch(/^[0-9a-f]{32}$/);
      expect(item.latency_ms).toBeGreaterThanOrEqual(0);
    });
  });

  it("records the run in the experiment with an empty body", () => {
    expect(plain.calls[6].json).toEqual({});
  });

  it("the pass_fail score drives the pass rate", () => {
    expect(plain.stdout).toContain("pass rate 0.50");
    const gated = execute("run_and_upload.ts", ["--fail-under", "0.9"]);
    expect(gated.status).toBe(1);
    expect(gated.stderr).toContain("is below --fail-under 0.9");
  });

  it("without SCORES: no metric call, no metric ids, empty score refs", () => {
    const r = execute("run_and_upload.ts", ["--agent", "src/plain.ts:target"]);
    expect(r.status).toBe(0);
    expect(r.calls.map(route)).toEqual(
      SEQUENCE.filter((s) => !s.includes("external-metrics")),
    );
    const create = r.calls.find((c) => c.path === P("experiment-runs/"));
    expect(create.json.evaluator_metric_ids).toEqual([]);
    const upload = r.calls.find((c) => c.path.endsWith("/results/"));
    upload.json.items.forEach((item) => expect(item.score_refs).toEqual([]));
    expect(r.stdout).toContain("pass rate 1.00");
  });

  it("a score() exception becomes an error score ref with its type", () => {
    const r = execute("run_and_upload.ts", ["--agent", "src/broken.ts:target"]);
    expect(r.status).toBe(0);
    const upload = r.calls.find((c) => c.path.endsWith("/results/"));
    upload.json.items.forEach((item) => {
      expect(item.status).toBe("completed");
      expect(item.score_refs).toEqual([
        {
          metric_id: FAKE.metric_id,
          evaluator_version_id: FAKE.evaluator_version_id,
          status: "error",
          explanation: "RangeError: no reference answer",
        },
      ]);
    });
  });

  it("no version yet: saves a snapshot of the rows, then reads its items", () => {
    const r = execute("run_and_upload.ts", [], { scenario: "no-version" });
    expect(r.status).toBe(0);
    expect(r.calls.map(route)).toEqual([
      SEQUENCE[0],
      SEQUENCE[1],
      `POST ${P(`datasets/${D}/versions/`)}`,
      ...SEQUENCE.slice(2),
    ]);
    expect(r.calls[2].json).toEqual({
      items: FAKE.rows.map((legacy_row_id, i) => ({
        input: { question: FAKE.questions[i] },
        legacy_row_id,
      })),
      description: "run_and_upload.ts snapshot",
      metadata: CAPTURE_METADATA,
    });
    expect(r.stdout).toContain("saved the 2 rows as a snapshot version");
  });

  it("a 409 on create exits 1 with a plain message and uploads nothing", () => {
    const r = execute("run_and_upload.ts", [], { scenario: "conflict" });
    expect(r.status).toBe(1);
    expect(r.stderr.trim()).toBe(
      `Run ${FAKE.run_id} was already used with a different plan: pass a new --run (or omit it).`,
    );
    expect(r.calls.map(route)).toEqual(SEQUENCE.slice(0, 5));
  });

  it("no run id: one fresh uuid4 names the create, the upload and the record", () => {
    const r = execute("no_run_id.ts");
    expect(r.status).toBe(0);
    const create = r.calls.find((c) => c.path === P("experiment-runs/"));
    const fresh = create.json.run_id;
    expect(fresh).toMatch(UUID);
    expect(r.calls.slice(-2).map(route)).toEqual([
      `POST ${P(`experiment-runs/${fresh}/results/`)}`,
      `POST ${P(`experiments/v2/${FAKE.experiment_id}/runs/${fresh}/record/`)}`,
    ]);
  });

  it("no experiment: experiment_id null and no record call", () => {
    const r = execute("no_experiment.ts");
    expect(r.status).toBe(0);
    expect(r.calls.map(route)).toEqual([...SEQUENCE.slice(0, 5), SEQUENCE[5]]);
    expect(r.calls[4].json.experiment_id).toBeNull();
  });

  it("--rows failed reads the earlier run's items and retries into a new run", () => {
    const r = execute("run_and_upload.ts", ["--rows", "failed"]);
    expect(r.status).toBe(0);
    const items = r.calls.find((c) => c.path.endsWith("/items/"));
    expect(route(items)).toBe(
      `GET ${P(`experiment-runs/${FAKE.run_id}/items/`)}`,
    );
    expect(items.params).toEqual({
      limit: "500",
      offset: "0",
      max_value_bytes: "0",
    });
    const create = r.calls.find((c) => c.path === P("experiment-runs/"));
    const fresh = create.json.run_id;
    expect(fresh).toMatch(UUID);
    expect(fresh).not.toBe(FAKE.run_id);
    expect(create.json.expected_items).toEqual([
      { example_id: FAKE.example_ids[0], trial_number: 1 },
    ]);
    expect(r.stdout).toContain(
      `retrying 1 rows of run ${FAKE.run_id} as run ${fresh}`,
    );
    const upload = r.calls.find((c) => c.path.endsWith("/results/"));
    expect(upload.path).toBe(P(`experiment-runs/${fresh}/results/`));
  });

  it("--rows new keeps only rows the earlier run has no item for", () => {
    const r = execute("run_and_upload.ts", ["--rows", "new"]);
    expect(r.status).toBe(0);
    const create = r.calls.find((c) => c.path === P("experiment-runs/"));
    expect(create.json.expected_items).toEqual([
      { example_id: FAKE.example_ids[1], trial_number: 1 },
    ]);
  });

  it("--rows failed without a run id exits with the SPEC message", () => {
    const r = execute("no_run_id.ts", ["--rows", "failed"]);
    expect(r.status).toBe(1);
    expect(r.stderr).toContain("--rows failed needs --run <earlier run id>");
    expect(r.calls.map(route)).toEqual(SEQUENCE.slice(0, 3));
  });

  it("--trials 2 plans and uploads every row × try", () => {
    const r = execute("run_and_upload.ts", ["--trials", "2"]);
    expect(r.status).toBe(0);
    const create = r.calls.find((c) => c.path === P("experiment-runs/"));
    expect(create.json.expected_items).toHaveLength(4);
    const upload = r.calls.find((c) => c.path.endsWith("/results/"));
    const keys = upload.json.items.map((i) => i.receipt_key).sort();
    expect(keys).toEqual(
      FAKE.example_ids.flatMap((e) => [`${e}:1`, `${e}:2`]).sort(),
    );
  });

  it("--dry-run sends nothing and prints the metric, create, upload and record", () => {
    const r = execute("run_and_upload.ts", ["--dry-run"], { keys: false });
    expect(r.status).toBe(0);
    expect(r.calls).toEqual([]);
    const printed = r.stdout.match(/^\[dry-run\] (GET|POST) \S+/gm);
    expect(printed).toEqual([
      `[dry-run] POST ${BASE}${P(`datasets/${D}/external-metrics/`)}`,
      `[dry-run] POST ${BASE}${P("experiment-runs/")}`,
      `[dry-run] POST ${BASE}${P(`experiment-runs/${FAKE.run_id}/results/`)}`,
      `[dry-run] POST ${BASE}${P(
        `experiments/v2/${FAKE.experiment_id}/runs/${FAKE.run_id}/record/`,
      )}`,
    ]);
    expect(r.stdout).toContain('"dataset_version_id": "dry-run"');
    expect(r.stdout).toContain(`"example_id": "${FAKE.rows[0]}"`);
    expect(r.stdout).toContain('"metric_id": "dry-run-exact_match"');
  });

  it("--dry-run --rows failed reads nothing and plans every row in a new run", () => {
    const r = execute("run_and_upload.ts", ["--dry-run", "--rows", "failed"], {
      keys: false,
    });
    expect(r.status).toBe(0);
    expect(r.calls).toEqual([]);
    expect(r.stdout).toContain(
      `[dry-run] GET ${BASE}${P(`experiment-runs/${FAKE.run_id}/items/`)}`,
    );
    const fresh = r.stdout.match(/as run (\S+)/)[1];
    expect(fresh).toMatch(UUID);
    expect(r.stdout).toContain(`retrying 2 rows of run ${FAKE.run_id}`);
    expect(r.stdout).toContain(`"run_id": "${fresh}"`);
  });

  it("SCORES without score() exits before any metric or run is made", () => {
    const r = execute("run_and_upload.ts", [
      "--agent",
      "src/no_score.ts:target",
    ]);
    expect(r.status).toBe(1);
    expect(r.stderr.trim()).toBe(
      "SCORES needs a score(row, output) function in the same file.",
    );
    expect(r.calls).toEqual([]);
  });

  it("an unknown SCORES type exits with the allowed types", () => {
    const r = execute("run_and_upload.ts", [
      "--agent",
      "src/bad_kind.ts:target",
    ]);
    expect(r.status).toBe(1);
    expect(r.stderr.trim()).toBe(
      "SCORES values are pass_fail, percentage or numeric, not boolean",
    );
    expect(r.calls).toEqual([]);
  });

  it("numeric scores are sent as numbers and leave the pass rate alone", () => {
    const r = execute("run_and_upload.ts", [
      "--agent",
      "src/numeric.ts:target",
    ]);
    expect(r.status).toBe(0);
    const metric = r.calls.find((c) => c.path.endsWith("/external-metrics/"));
    expect(metric.json.output_type).toBe("numeric");
    const upload = r.calls.find((c) => c.path.endsWith("/results/"));
    expect(upload.json.items.map((i) => i.score_refs[0].value)).toEqual([
      0.25, 0.75,
    ]);
    expect(r.stdout).toContain("pass rate 1.00");
  });

  it("a sandbox suite uploads {answer, end_state} as the output", () => {
    const r = execute("sandboxed.ts", [
      "--no-sandbox",
      "--agent",
      "src/plain.ts:target",
    ]);
    expect(r.status).toBe(0);
    const upload = r.calls.find((c) => c.path.endsWith("/results/"));
    upload.json.items.forEach((item) =>
      expect(item.output).toEqual({ answer: { answer: "4" }, end_state: null }),
    );
  });
});

const TRUNCATED = " … (truncated)";
const results = (r) => r.calls.filter((c) => c.path.endsWith("/results/"));
const bytesOf = (json) => Buffer.byteLength(JSON.stringify(json));
const NO_STACK = /^\s+at /m;

describe("run_and_upload.ts against the real routes' limits and answers", () => {
  it("the same --run and plan again: exits before any row runs", () => {
    const r = execute("run_and_upload.ts", [], { scenario: "replay" });
    expect(r.status).toBe(1);
    expect(r.stderr.trim()).toBe(
      `run ${FAKE.run_id} already has results (completed); omit --run for a new run,` +
        ` or pass --rows failed --run ${FAKE.run_id} to retry its failed rows`,
    );
    expect(r.calls.map(route)).toEqual(SEQUENCE.slice(0, 5));
    expect(r.stdout).not.toMatch(/ try 1: /);
  });

  it("a 409 from the results route exits with a plain message naming the run", () => {
    const r = execute("run_and_upload.ts", [], {
      scenario: "results-conflict",
    });
    expect(r.status).toBe(1);
    expect(r.stderr.trim()).toBe(
      `run ${FAKE.run_id} did not take batch 1 of 1:` +
        " terminal run item cannot be overwritten; omit --run for a new run," +
        ` or pass --rows failed --run ${FAKE.run_id} to retry its failed rows`,
    );
    expect(r.stderr).not.toMatch(NO_STACK);
    expect(r.calls.map(route)).toEqual(SEQUENCE.slice(0, 6));
  });

  it("a 404 on create exits with the not-found message, no stack trace", () => {
    const r = execute("run_and_upload.ts", [], { scenario: "create-404" });
    expect(r.status).toBe(1);
    expect(r.stderr.trim()).toBe(
      "the dataset version or experiment was not found for these keys" +
        " (check FI_BASE_URL and the keys' workspace)",
    );
    expect(r.calls.map(route)).toEqual(SEQUENCE.slice(0, 5));
  });

  it("more than 100 tries go up 100 per request", () => {
    const r = execute("run_and_upload.ts", ["--trials", "101"]);
    expect(r.status).toBe(0);
    expect(results(r).map((c) => c.json.items.length)).toEqual([100, 100, 2]);
    const keys = results(r).flatMap((c) =>
      c.json.items.map((i) => i.receipt_key),
    );
    expect(new Set(keys).size).toBe(202);
  }, 30000);

  it("large outputs split the upload so each request stays under 1.9 MB", () => {
    const r = execute("run_and_upload.ts", [
      "--agent",
      "src/big.ts:target",
      "--trials",
      "5",
    ]);
    expect(r.status).toBe(0);
    const sent = results(r);
    expect(sent.length).toBeGreaterThan(1);
    sent.forEach((c) => expect(bytesOf(c.json)).toBeLessThan(1_900_000));
    const items = sent.flatMap((c) => c.json.items);
    expect(items).toHaveLength(10);
    items.forEach((i) =>
      expect(i.output).toEqual({ blob: "x".repeat(240000) }),
    );
    expect(r.stdout).not.toContain("(truncated)");
  }, 30000);

  it("an output over 250000 bytes of JSON goes up cut, one line per try", () => {
    const r = execute("run_and_upload.ts", ["--agent", "src/huge.ts:target"]);
    expect(r.status).toBe(0);
    const [upload] = results(r);
    const whole = JSON.stringify({ blob: "y".repeat(300000) });
    upload.json.items.forEach((item) => {
      expect(item.status).toBe("completed");
      expect(item.output).toBe(whole.slice(0, 200_000) + TRUNCATED);
    });
    FAKE.rows.forEach((id) =>
      expect(r.stdout).toContain(
        `${id} try 1: over 250000 bytes of JSON, uploaded cut short`,
      ),
    );
    expect(r.stdout.match(/over 250000 bytes of JSON/g)).toHaveLength(2);
  }, 30000);

  it("non-ASCII output is measured escaped and cut until it fits the field cap", () => {
    const r = execute("run_and_upload.ts", [
      "--agent",
      "src/accented.ts:target",
    ]);
    expect(r.status).toBe(0);
    const [upload] = results(r);
    upload.json.items.forEach((item) => {
      expect(item.output.endsWith(TRUNCATED)).toBe(true);
      expect(item.output.startsWith('"éé')).toBe(true);
      // escaped as Python's json.dumps does (é is 6 bytes), still in the cap
      expect(asciiLength(item.output)).toBeLessThan(262144);
    });
  }, 30000);

  it("an output of quotes, which grow when re-encoded, is cut until it fits", () => {
    const r = execute("run_and_upload.ts", ["--agent", "src/quotes.ts:target"]);
    expect(r.status).toBe(0);
    const [upload] = results(r);
    upload.json.items.forEach((item) => {
      expect(item.output.endsWith(TRUNCATED)).toBe(true);
      expect(bytesOf(item.output)).toBeLessThanOrEqual(250_000 + 20);
      expect(bytesOf(item.output)).toBeGreaterThan(150_000);
    });
  }, 30000);

  it("an error over 250000 bytes of JSON goes up cut, as a failed try", () => {
    const r = execute("run_and_upload.ts", [
      "--agent",
      "src/huge_error.ts:target",
    ]);
    expect(r.status).toBe(0);
    const [upload] = results(r);
    const whole = JSON.stringify(`Error: ${"z".repeat(300000)}`);
    upload.json.items.forEach((item) => {
      expect(item.status).toBe("failed");
      expect(item.output).toBeNull();
      expect(item.error).toBe(whole.slice(0, 200_000) + TRUNCATED);
    });
    expect(r.stdout.match(/try 1: over 250000 bytes/g)).toHaveLength(2);
  }, 30000);

  it("the snapshot version holds only the picked rows", () => {
    const r = execute("run_and_upload.ts", ["--limit", "1"], {
      scenario: "no-version",
    });
    expect(r.status).toBe(0);
    const snapshot = r.calls.find(
      (c) => c.path === P(`datasets/${D}/versions/`),
    );
    expect(snapshot.json.items).toEqual([
      { input: { question: FAKE.questions[0] }, legacy_row_id: FAKE.rows[0] },
    ]);
    expect(snapshot.json.metadata).toEqual(CAPTURE_METADATA);
    expect(r.stdout).toContain("saved the 1 rows as a snapshot version");
  });

  it("over 10000 planned tries exits before any write, pointing at --limit", () => {
    const r = execute("run_and_upload.ts", ["--trials", "5001"]);
    expect(r.status).toBe(1);
    expect(r.stderr.trim()).toBe(
      "2 rows × 5001 tries is over 10000 tries for one run: pass --limit 1" +
        " (or fewer --trials)",
    );
    expect(r.stderr).not.toMatch(NO_STACK);
    expect(r.calls.map(route)).toEqual(SEQUENCE.slice(0, 3));
  });

  it("rows listed in experiment.yml work like --rows (a list of failed)", () => {
    const r = execute("run_and_upload.ts", ["--config", "rows_failed.yml"]);
    expect(r.status).toBe(0);
    const items = r.calls.find((c) => c.path.endsWith("/items/"));
    expect(route(items)).toBe(
      `GET ${P(`experiment-runs/${FAKE.run_id}/items/`)}`,
    );
    const create = r.calls.find((c) => c.path === P("experiment-runs/"));
    expect(create.json.run_id).not.toBe(FAKE.run_id);
    expect(create.json.expected_items).toEqual([
      { example_id: FAKE.example_ids[0], trial_number: 1 },
    ]);
    expect(r.stdout).toContain(`retrying 1 rows of run ${FAKE.run_id} as run`);
  });
});

describe("run_and_upload.ts and run_and_upload.py send the same requests", () => {
  it("the shared fixture exists (written from the Python runner)", () => {
    expect(existsSync(FIXTURE), FIXTURE).toBe(true);
  });

  it("matches the fixture request for request after normalising", () => {
    const fixture = JSON.parse(readFileSync(FIXTURE, "utf8"));
    expect(fixture.ids).toMatchObject({
      dataset_id: FAKE.dataset_id,
      experiment_id: FAKE.experiment_id,
      run_id: FAKE.run_id,
      version_id: FAKE.version_id,
      rows: FAKE.rows,
      example_ids: FAKE.example_ids,
      metric_id: FAKE.metric_id,
      evaluator_version_id: FAKE.evaluator_version_id,
    });
    expect(normalise(plain.calls)).toEqual(normalise(fixture.requests));
  });
});

// --rows failed | new after a partial snapshot became the dataset's latest
// version: run R1 ran rows 1 and 2 on version V_R1 (row 2 failed); row 3 came
// later, and a snapshot holding only row 3 is what versions/resolve answers
// now (or no version resolves at all: R1 ran on a runner snapshot).
const EARLIER = "a0000000-0000-4000-8000-000000000199";
const V_R1 = "f0000000-0000-4000-8000-000000000106";
const PARTIAL = "f0000000-0000-4000-8000-000000000107";
const SNAPSHOT = "f0000000-0000-4000-8000-000000000105";
const ROWS3 = [...FAKE.rows, "10000000-0000-4000-8000-000000000003"];
const EXAMPLES3 = [...FAKE.example_ids, "20000000-0000-4000-8000-000000000003"];
const QUESTIONS3 = [...FAKE.questions, "Largest planet?"];
const itemsOf = (...at) =>
  at.map((i) => ({
    legacy_row: ROWS3[i],
    example_id: EXAMPLES3[i],
    input: { values: { c1: QUESTIONS3[i] } },
  }));
const afterSnapshot = (bend = {}) => ({
  rows: ROWS3.map((id, i) => ({ id, question: QUESTIONS3[i] })),
  example_ids: Object.fromEntries(ROWS3.map((id, i) => [id, EXAMPLES3[i]])),
  latest: PARTIAL,
  versions: { [V_R1]: itemsOf(0, 1), [PARTIAL]: itemsOf(2) },
  snapshot: SNAPSHOT,
  earlier: {
    id: EARLIER,
    dataset_id: FAKE.dataset_id,
    dataset_version_id: V_R1,
    status: "partial",
  },
  items: [
    { example_id: EXAMPLES3[0], trial_number: 1, status: "completed" },
    { example_id: EXAMPLES3[1], trial_number: 1, status: "failed" },
  ],
  ...bend,
});
const LATEST = [
  ["a partial snapshot", PARTIAL],
  ["no version", null],
];
/** The row ids the agent ran, from the runner's `<row id> try N: ok` lines. */
const ranRows = (r) =>
  r.stdout
    .split("\n")
    .filter((line) => / try \d+: (ok|error)$/.test(line))
    .map((line) => line.split(" ")[0]);

describe("run_and_upload.ts --rows failed|new maps rows through the --run run's version", () => {
  it.each(LATEST)(
    "--rows failed runs exactly the failed row when latest is %s",
    (_name, latest) => {
      const r = execute(
        "run_and_upload.ts",
        ["--rows", "failed", "--run", EARLIER],
        { state: afterSnapshot({ latest }) },
      );
      expect(r.stdout).not.toContain("No rows to run");
      expect(r.stderr).toBe("");
      expect(r.status).toBe(0);
      expect(ranRows(r)).toEqual([ROWS3[1]]);
      expect(r.calls.map(route)).toContain(
        `GET ${P(`experiment-runs/${EARLIER}/`)}`,
      );
      const create = r.calls.find((c) => c.path === P("experiment-runs/"));
      expect(create.json.dataset_version_id).toBe(V_R1);
      expect(create.json.expected_items).toEqual([
        { example_id: EXAMPLES3[1], trial_number: 1 },
      ]);
      expect(
        r.calls.filter(
          (c) => route(c) === `POST ${P(`datasets/${D}/versions/`)}`,
        ),
      ).toEqual([]);
      const upload = r.calls.find((c) => c.path.endsWith("/results/"));
      expect(upload.json.items.map((i) => i.example_id)).toEqual([
        EXAMPLES3[1],
      ]);
    },
  );

  it.each(LATEST)(
    "--rows new runs exactly the rows the earlier run does not hold when latest is %s",
    (_name, latest) => {
      const r = execute(
        "run_and_upload.ts",
        ["--rows", "new", "--run", EARLIER],
        { state: afterSnapshot({ latest }) },
      );
      expect(r.status).toBe(0);
      expect(ranRows(r)).toEqual([ROWS3[2]]);
      const snapshot = r.calls.find(
        (c) => route(c) === `POST ${P(`datasets/${D}/versions/`)}`,
      );
      expect(snapshot.json.items).toEqual([
        { input: { question: QUESTIONS3[2] }, legacy_row_id: ROWS3[2] },
      ]);
      expect(snapshot.json.parent_version_id).toBe(V_R1);
      const create = r.calls.find((c) => c.path === P("experiment-runs/"));
      expect(create.json.dataset_version_id).toBe(SNAPSHOT);
      expect(create.json.expected_items).toEqual([
        { example_id: EXAMPLES3[2], trial_number: 1 },
      ]);
    },
  );

  it.each([
    [
      "its version is gone between the run read and the version read",
      { versions: { [PARTIAL]: itemsOf(2) } },
      `the dataset version run ${EARLIER} ran on (${V_R1}) is gone, so its rows cannot be matched; pass --rows all for a new run`,
    ],
    [
      "the run is not found (a deleted version 404s its runs too)",
      { earlier: null },
      `run ${EARLIER} was not found for these keys, or the dataset version it ran on was deleted: check --run, or pass --rows all for a new run`,
    ],
    [
      "the run route answers 405 (--run names no run)",
      { earlier: { ...afterSnapshot().earlier, code: 405 } },
      `run ${EARLIER} was not found for these keys, or the dataset version it ran on was deleted: check --run, or pass --rows all for a new run`,
    ],
    [
      "the run is of another dataset",
      {
        earlier: {
          ...afterSnapshot().earlier,
          dataset_id: "d0000000-0000-4000-8000-000000000999",
        },
      },
      `run ${EARLIER} is a run of another dataset, not ${FAKE.dataset_id}: check --run`,
    ],
  ])(
    "--rows failed exits 1 with a plain message when %s, and sends nothing",
    (_name, bend, message) => {
      const r = execute(
        "run_and_upload.ts",
        ["--rows", "failed", "--run", EARLIER],
        { state: afterSnapshot(bend) },
      );
      expect(r.status).toBe(1);
      expect(r.stderr.trim()).toBe(message);
      expect(r.stderr).not.toMatch(NO_STACK);
      expect(r.calls.filter((c) => c.method === "POST")).toEqual([]);
      expect(ranRows(r)).toEqual([]);
    },
  );
});

const V2 = "f0000000-0000-4000-8000-000000000108";
const EDITED = "Capital of Spain?";
const CAPTURE_EXAMPLE = "20000000-0000-4000-8000-000000000004";
const CAPTURE_METADATA = {
  capture: "external-runner-v1",
  column_order: ["question"],
};

it.each(["failed", "new"])(
  "--rows %s snapshots an edit saved after the earlier run",
  (which) => {
    const state = afterSnapshot();
    state.rows = [
      { id: ROWS3[0], question: QUESTIONS3[0] },
      { id: ROWS3[1], question: EDITED },
    ];
    state.latest = V2;
    state.versions[V2] = itemsOf(0, 1);
    state.versions[V2][1].input.values.c1 = EDITED;
    state.example_ids[ROWS3[1]] = CAPTURE_EXAMPLE;
    // Both rows are in V; for --rows new the earlier run never planned row 2.
    if (which === "new") state.items.pop();
    const r = execute(
      "run_and_upload.ts",
      ["--rows", which, "--run", EARLIER],
      { state },
    );
    expect(r.status).toBe(0);
    expect(ranRows(r)).toEqual([ROWS3[1]]);
    expect(r.calls.map((c) => c.path)).not.toContain(
      P(`datasets/${D}/versions/resolve/`),
    );
    const snapshots = r.calls.filter(
      (c) => route(c) === `POST ${P(`datasets/${D}/versions/`)}`,
    );
    expect(snapshots.map((c) => c.json)).toEqual([
      {
        description: "run_and_upload.ts snapshot",
        items: [{ input: { question: EDITED }, legacy_row_id: ROWS3[1] }],
        metadata: CAPTURE_METADATA,
        parent_version_id: V_R1,
      },
    ]);
    const create = r.calls.find((c) => c.path === P("experiment-runs/"));
    expect(create.json.dataset_version_id).toBe(SNAPSHOT);
    expect(create.json.expected_items).toEqual([
      { example_id: CAPTURE_EXAMPLE, trial_number: 1 },
    ]);
    const upload = r.calls.find((c) => c.path.endsWith("/results/"));
    expect(upload.json.items.map((i) => i.example_id)).toEqual([
      CAPTURE_EXAMPLE,
    ]);
  },
);

const savedColumns = [
  { id: "c1", name: "question" },
  { id: "c2", name: "reference" },
];
const swappedColumns = [
  { id: "c1", name: "reference" },
  { id: "c2", name: "question" },
];
const liveRow = (row_id, question, reference) => ({
  row_id,
  c1: { cell_value: question },
  c2: { cell_value: reference },
});
const checkedRows = [
  ["failed", ["--rows", "failed", "--run", EARLIER]],
  [ROWS3[1], ["--rows", ROWS3[1]]],
];

it.each(checkedRows)("--rows %s snapshots swapped column names", (_, argv) => {
  const reference = "Reference text";
  const [item] = itemsOf(1);
  item.input.values.c2 = reference;
  const state = afterSnapshot({
    latest: V_R1,
    versions: { [V_R1]: [item] },
    versionMetadata: {
      [V_R1]: { snapshot_format: "dataset-rows-v1", columns: savedColumns },
    },
    liveColumns: swappedColumns,
    livePages: [[liveRow(ROWS3[1], QUESTIONS3[1], reference)]],
  });
  const r = execute("run_and_upload.ts", argv, { state });
  expect(r.status).toBe(0);
  expect(ranRows(r)).toEqual([ROWS3[1]]);
  const snapshots = r.calls.filter(
    (c) => route(c) === `POST ${P(`datasets/${D}/versions/`)}`,
  );
  expect(snapshots.map((c) => c.json)).toEqual([
    {
      description: "run_and_upload.ts snapshot",
      items: [
        {
          input: { reference: QUESTIONS3[1], question: reference },
          legacy_row_id: ROWS3[1],
        },
      ],
      metadata: {
        ...CAPTURE_METADATA,
        column_order: ["reference", "question"],
      },
      parent_version_id: V_R1,
    },
  ]);
  const create = r.calls.find((c) => c.path === P("experiment-runs/"));
  expect(create.json.dataset_version_id).toBe(SNAPSHOT);
});

it.each(checkedRows)(
  "--rows %s refuses a row repeated across live pages",
  (_, argv) => {
    const state = afterSnapshot({
      latest: V_R1,
      livePages: [
        [liveRow(ROWS3[0], QUESTIONS3[0]), liveRow(ROWS3[1], EDITED)],
        [liveRow(ROWS3[1], QUESTIONS3[1])],
      ],
    });
    const r = execute("run_and_upload.ts", [...argv, "--limit", "1"], {
      state,
    });
    expect(r.stderr).toContain(
      `Dataset rows changed while reading pages (repeated row ${ROWS3[1]}); try again.`,
    );
    expect(r.status).toBe(1);
    expect(r.calls.filter((c) => c.method === "POST")).toEqual([]);
    expect(ranRows(r)).toEqual([]);
  },
);

it("--rows failed reuses an unchanged runner capture", () => {
  const state = afterSnapshot({
    versions: {
      [V_R1]: itemsOf(0, 1).map((item, i) => ({
        ...item,
        input: { question: QUESTIONS3[i] },
      })),
    },
    versionMetadata: { [V_R1]: CAPTURE_METADATA },
  });
  const r = execute(
    "run_and_upload.ts",
    ["--rows", "failed", "--run", EARLIER],
    { state },
  );
  expect(r.status).toBe(0);
  expect(ranRows(r)).toEqual([ROWS3[1]]);
  expect(
    r.calls.filter((c) => route(c) === `POST ${P(`datasets/${D}/versions/`)}`),
  ).toEqual([]);
  const create = r.calls.find((c) => c.path === P("experiment-runs/"));
  expect(create.json.dataset_version_id).toBe(V_R1);
});

it.each(["all", ROWS3[1]])(
  "--rows %s snapshots a live edit not in the latest saved version",
  (which) => {
    const state = afterSnapshot({ latest: V_R1 });
    state.rows = state.rows.slice(0, 2);
    state.rows[1].question = EDITED;
    state.example_ids[ROWS3[1]] = CAPTURE_EXAMPLE;
    const r = execute("run_and_upload.ts", ["--rows", which], { state });
    const picked = which === "all" ? ROWS3.slice(0, 2) : [ROWS3[1]];
    expect(r.status).toBe(0);
    expect(ranRows(r)).toEqual(picked);
    const snapshots = r.calls.filter(
      (c) => route(c) === `POST ${P(`datasets/${D}/versions/`)}`,
    );
    expect(snapshots.map((c) => c.json)).toEqual([
      {
        description: "run_and_upload.ts snapshot",
        items: picked.map((legacy_row_id) => ({
          input: {
            question: legacy_row_id === ROWS3[1] ? EDITED : QUESTIONS3[0],
          },
          legacy_row_id,
        })),
        metadata: CAPTURE_METADATA,
        parent_version_id: V_R1,
      },
    ]);
    const create = r.calls.find((c) => c.path === P("experiment-runs/"));
    expect(create.json.dataset_version_id).toBe(SNAPSHOT);
    expect(create.json.expected_items).toEqual(
      picked.map((id) => ({
        example_id: id === ROWS3[1] ? CAPTURE_EXAMPLE : EXAMPLES3[0],
        trial_number: 1,
      })),
    );
  },
);

it("an ordinary run reuses the latest version when its saved inputs match", () => {
  const text = '{"name": "José"}';
  const state = afterSnapshot({ latest: V2 });
  state.rows = state.rows.slice(0, 2);
  state.rows[1].question = text;
  state.versions[V2] = itemsOf(0, 1);
  state.versions[V2][1].input.values.c1 = text;
  const r = execute("run_and_upload.ts", [], { state });
  expect(r.status).toBe(0);
  expect(
    r.calls.filter((c) => route(c) === `POST ${P(`datasets/${D}/versions/`)}`),
  ).toEqual([]);
  const create = r.calls.find((c) => c.path === P("experiment-runs/"));
  expect(create.json.dataset_version_id).toBe(V2);
});

const LONG_EXPLANATION_AGENT = `
let calls = 0;
export const SCORES = { check: "numeric" };
export const target = async () => ({ answer: "4" });
export function score() {
  if (++calls === 101) throw new RangeError("é😀".repeat(10_000));
  return { check: 1 };
}
`;

const LARGE_ITEM_AGENT = `
let calls = 0;
export const SCORES = Object.fromEntries(
  Array.from({ length: 5 }, (_, i) => ["check_" + i, "numeric"]),
);
export const target = async () => ({
  answer: "x".repeat(++calls >= 101 && calls <= 103 ? 200_000 : 1),
});
export function score() {
  if (calls >= 101 && calls <= 103)
    throw new RangeError("😀".repeat(calls === 101 ? 15_000 : 13_000));
  return Object.fromEntries(Object.keys(SCORES).map((name) => [name, 1]));
}
`;

const DECIMAL_ITEM_AGENT = `
let calls = 0;
export const SCORES = Object.fromEntries(
  Array.from({ length: 5 }, (_, i) => ["check_" + i, "numeric"]),
);
export const target = async () => (++calls === 101 ? Array(27_700).fill(0.000001) : 0);
export function score() {
  if (calls === 101) throw new Error("😀".repeat(14_000));
  return Object.fromEntries(Object.keys(SCORES).map((name) => [name, 1]));
}
`;

const DECIMAL_BATCH_AGENT = `
export const target = async () => Array(40_000).fill(0.000001);
`;

describe("run_and_upload.ts result item limits", () => {
  const runWith = (agent, trials = 201) => {
    writeTree(dir, { "src/item_limits.ts": agent });
    return execute("run_and_upload.ts", [
      "--agent",
      "src/item_limits.ts:target",
      "--limit",
      "1",
      "--trials",
      String(trials),
      "--concurrency",
      "1",
    ]);
  };

  it("cuts a Unicode score explanation and uploads all 201 tries", () => {
    const r = runWith(LONG_EXPLANATION_AGENT);
    expect(r.status).toBe(0);
    const sent = results(r).filter((c) => c.method === "POST");
    expect(sent.map((c) => c.json.items.length)).toEqual([100, 100, 1]);
    const [ref] = sent[1].json.items[0].score_refs;
    expect(ref.status).toBe("error");
    expect(Array.from(ref.explanation)).toHaveLength(16_384);
    expect(ref.explanation.endsWith(TRUNCATED)).toBe(true);
  });

  it("keeps an item that fits with the server's small decimal spelling", () => {
    const r = runWith(DECIMAL_ITEM_AGENT);
    expect(r.status).toBe(0);
    const sent = results(r).filter((c) => c.method === "POST");
    expect(sent.map((c) => c.json.items.length)).toEqual([100, 100, 1]);
    const item = sent[1].json.items[0];
    expect(item.output).toHaveLength(27_700);
    expect(item.score_refs).toHaveLength(5);
    for (const { explanation } of item.score_refs) {
      expect(Array.from(explanation)).toHaveLength(14_007);
      expect(explanation).toBe(`Error: ${"😀".repeat(14_000)}`);
    }
    expect(r.stdout).not.toContain("uploaded cut short");
  });

  it("splits batches by their wire bytes without cutting small decimals", () => {
    const r = runWith(DECIMAL_BATCH_AGENT, 6);
    expect(r.status).toBe(0);
    const sent = results(r).filter((c) => c.method === "POST");
    // All six items fit canonically but the wire budget only fits five.
    expect(sent.map((c) => c.json.items.length)).toEqual([5, 1]);
    for (const { json } of sent) {
      expect(bytesOf(json)).toBeLessThan(1_900_000);
      for (const { output } of json.items) {
        expect(Array.isArray(output)).toBe(true);
        expect(output).toHaveLength(40_000);
        expect(output.every((value) => value === 0.000001)).toBe(true);
      }
    }
    expect(r.stdout).not.toContain("uploaded cut short");
  });

  it("cuts an item over 1 MiB of escaped JSON and uploads all 201 tries", () => {
    const r = runWith(LARGE_ITEM_AGENT);
    expect(r.status).toBe(0);
    const sent = results(r).filter((c) => c.method === "POST");
    const items = sent.flatMap((c) => c.json.items);
    expect(Math.max(...items.map(asciiLength))).toBeLessThanOrEqual(1_048_576);
    // Three large items together would fit on the wire but not after escaping.
    expect(sent.map((c) => c.json.items.length)).toEqual([100, 1, 1, 99]);
    expect(items.map((item) => item.trial_number)).toEqual(
      Array.from({ length: 201 }, (_, i) => i + 1),
    );
    const item = items[100];
    expect(item.output).toEqual({ answer: "x".repeat(200_000) });
    expect(item.score_refs).toHaveLength(5);
    item.score_refs.forEach((ref) => {
      expect(ref.status).toBe("error");
      expect(ref.explanation.endsWith(TRUNCATED)).toBe(true);
    });
    expect(
      r.stdout
        .split("\n")
        .filter((line) => line.includes("uploaded cut short")),
    ).toEqual([
      `${FAKE.rows[0]} try 101: over 1048576 bytes of JSON, uploaded cut short`,
    ]);
  });
});

describe("run_and_upload.ts acknowledges its upload", () => {
  function withAcknowledgement(args, options) {
    const work = mkdtempSync(join(dir, "acknowledged-"));
    const file = join(work, "uploaded");
    writeTree(work, {
      "runner.ts": `process.env.FI_UPLOADED_RUN_FILE = ${JSON.stringify(file)};
await import("../run_and_upload.ts");
`,
    });
    return {
      ...execute(relative(dir, join(work, "runner.ts")), args, options),
      file,
    };
  }

  it("writes the uploaded run id after recording results", () => {
    const r = withAcknowledgement();
    expect(r.status, r.stderr).toBe(0);
    expect(r.calls.map(route)).toContain(
      `POST ${P(`experiments/v2/${FAKE.experiment_id}/runs/${FAKE.run_id}/record/`)}`,
    );
    expect(existsSync(r.file)).toBe(true);
    expect(readFileSync(r.file, "utf8")).toBe(`${FAKE.run_id}\n`);
  });

  it("does not acknowledge a run with no eligible rows", () => {
    const r = withAcknowledgement(["--rows", "no-matching-row"]);
    expect(r.status, r.stderr).toBe(0);
    expect(r.stdout).toContain("No rows to run");
    expect(existsSync(r.file)).toBe(false);
  });

  it("acknowledges the new run id for a failed-row retry", () => {
    const r = withAcknowledgement(["--rows", "failed", "--run", EARLIER], {
      state: afterSnapshot(),
    });
    expect(r.status, r.stderr).toBe(0);
    const created = r.calls.find(
      (c) => route(c) === `POST ${P("experiment-runs/")}`,
    );
    const runId = created.json.run_id;
    expect(runId).toMatch(UUID);
    expect(runId).not.toBe(EARLIER);
    expect(r.calls.map(route)).toContain(
      `POST ${P(`experiment-runs/${runId}/results/`)}`,
    );
    expect(existsSync(r.file)).toBe(true);
    expect(readFileSync(r.file, "utf8")).toBe(`${runId}\n`);
  });

  it("writes the acknowledgement before a failing pass-rate check", () => {
    const r = withAcknowledgement(["--fail-under", "1"]);
    expect(r.status).toBe(1);
    expect(r.stderr).toContain("is below --fail-under");
    expect(existsSync(r.file)).toBe(true);
    expect(readFileSync(r.file, "utf8")).toBe(`${FAKE.run_id}\n`);
  });

  it("does not acknowledge a dry run", () => {
    const r = withAcknowledgement(["--dry-run"], { keys: false });
    expect(r.status, r.stderr).toBe(0);
    expect(r.calls).toEqual([]);
    expect(existsSync(r.file)).toBe(false);
  });
});

describe("run_and_upload.ts refuses unusable run details", () => {
  const retryHint = "check --run, or pass --rows all for a new run";
  const notFound = `run ${EARLIER} was not found for these keys, or the dataset version it ran on was deleted: ${retryHint}`;
  const invalidVersion = `run ${EARLIER} did not return a valid dataset version id: ${retryHint}`;
  const invalidRun = `run ${EARLIER} did not return valid run details: ${retryHint}`;
  const wrongDataset = `run ${EARLIER} is a run of another dataset, not ${D}: check --run`;

  it.each([
    ...[409, 410, 422, 429].map((code) => [`HTTP ${code}`, { code }, notFound]),
    ["HTTP 404 with a null body", { code: 404, body: null }, notFound],
    [
      "HTTP 503",
      { code: 503 },
      `could not read run ${EARLIER} (HTTP 503): try again, or pass --rows all for a new run`,
    ],
    [
      "a missing dataset version id",
      { dataset_version_id: undefined },
      invalidVersion,
    ],
    ["a null dataset version id", { dataset_version_id: null }, invalidVersion],
    [
      "a non-UUID dataset version id",
      { dataset_version_id: "not-a-uuid" },
      invalidVersion,
    ],
    ["a null result", { result: null }, invalidRun],
    ["an array result", { result: [] }, invalidRun],
    [
      "HTTP 200 with an HTML body",
      { rawBody: "<html>bad response</html>" },
      invalidRun,
    ],
    [
      "an array containing the right dataset id",
      { dataset_id: [D] },
      wrongDataset,
    ],
    [
      "a dataset id with a non-callable toString",
      { dataset_id: { toString: 12 } },
      wrongDataset,
    ],
    [
      "HTTP 503 when --run contains a newline",
      { code: 503 },
      "could not read the requested run (HTTP 503): try again, or pass --rows all for a new run",
      `${EARLIER}\n`,
    ],
  ])(
    "stops on %s without reading a version or posting",
    (_name, bend, message, runId = EARLIER) => {
      const state = afterSnapshot();
      state.earlier = { ...state.earlier, ...bend };
      const r = execute(
        "run_and_upload.ts",
        ["--rows", "failed", "--run", runId],
        {
          state,
        },
      );
      expect(r.status).toBe(1);
      expect(r.stderr).not.toMatch(NO_STACK);
      expect(r.stderr).toBe(`${message}\n`);
      expect(r.stdout).toBe("");
      expect(r.calls.filter((c) => c.method === "POST")).toEqual([]);
      expect(r.calls.some((c) => c.path.includes("/versions/"))).toBe(false);
    },
  );
});

describe("run_and_upload.ts input isolation and combined upload limits", () => {
  const runWith = (agent, args = [], opts = {}) => {
    writeTree(dir, { "src/isolated.ts": agent });
    return execute(
      "run_and_upload.ts",
      ["--agent", "src/isolated.ts:target", ...args],
      opts,
    );
  };

  it("keeps both limits on score explanations and records all 201 tries", () => {
    const prefix = "Error: ";
    const astrals = 16_384 - prefix.length;
    const explanation = prefix + "😀".repeat(astrals);
    const item = {
      example_id: FAKE.example_ids[0],
      trial_number: 101,
      receipt_key: `${FAKE.example_ids[0]}:101`,
      status: "completed",
      output: "",
      error: null,
      trace_id: "101".padStart(32, "0"),
      latency_ms: 0,
      cost: null,
      score_refs: Array.from({ length: 5 }, () => ({
        metric_id: FAKE.metric_id,
        evaluator_version_id: FAKE.evaluator_version_id,
        status: "error",
        explanation,
      })),
    };
    const maxItem = 1_048_576;
    const outputSize = maxItem + 1 - asciiLength(item);
    item.output = "x".repeat(outputSize);
    expect(asciiLength(item)).toBe(maxItem + 1);
    const r = runWith(
      `
let calls = 0;
export const SCORES = Object.fromEntries(
  Array.from({ length: 5 }, (_, i) => ["check_" + i, "numeric"]),
);
export const target = async () => (++calls === 101 ? "x".repeat(${outputSize}) : "ok");
export function score() {
  if (calls === 101) throw new Error("😀".repeat(${astrals}));
  return Object.fromEntries(Object.keys(SCORES).map((name) => [name, 1]));
}
`,
      ["--limit", "1", "--trials", "201", "--concurrency", "1"],
      { scenario: "strict-item-limits" },
    );
    expect(r.status, r.stderr).toBe(0);
    const sent = results(r);
    expect(sent.map((c) => c.json.items.length)).toEqual([100, 100, 1]);
    const items = sent.flatMap((c) => c.json.items);
    expect(items.map((result) => result.trial_number)).toEqual(
      Array.from({ length: 201 }, (_, i) => i + 1),
    );
    expect(items[100].output).toBe(item.output);
    expect(items[100].score_refs).toHaveLength(5);
    expect(
      items[100].score_refs.every((ref) => ref.explanation.endsWith(TRUNCATED)),
    ).toBe(true);
    for (const result of items) {
      expect(asciiLength(result)).toBeLessThanOrEqual(maxItem);
      for (const ref of result.score_refs) {
        expect(Array.from(ref.explanation ?? "").length).toBeLessThanOrEqual(
          16_384,
        );
      }
    }
    expect(r.calls.map(route).at(-1)).toBe(SEQUENCE.at(-1));
  });

  it.each([1, 2])(
    "the agent and scorer each see the stored nested input with concurrency %i",
    (concurrency) => {
      const input = { nested: { values: ["stored"] } };
      const state = afterSnapshot({
        rows: [{ id: ROWS3[0], question: input }],
        latest: V_R1,
        versions: {
          [V_R1]: [{ ...itemsOf(0)[0], input: { values: { c1: input } } }],
        },
      });
      const r = runWith(
        `
export async function target(row) {
  const before = [...row.question.nested.values];
  row.question.nested.values.push("agent");
  await new Promise(setImmediate);
  return before;
}
export const SCORES = { original: "pass_fail" };
export function score(row) {
  const values = row.question.nested.values;
  const original = values.length === 1 && values[0] === "stored";
  values.push("scorer");
  return { original };
}
`,
        ["--trials", "2", "--concurrency", String(concurrency)],
        { state },
      );
      expect(r.status).toBe(0);
      const create = r.calls.find((c) => c.path === P("experiment-runs/"));
      expect(create.json.dataset_version_id).toBe(V_R1);
      const items = results(r).flatMap((c) => c.json.items);
      expect(items.map((i) => i.trial_number).sort((a, b) => a - b)).toEqual([
        1, 2,
      ]);
      expect(items.map((i) => i.output)).toEqual([["stored"], ["stored"]]);
      expect(items.map((i) => i.score_refs[0].value)).toEqual([1, 1]);
    },
  );

  it("files and prints tries under their original row when the agent rewrites id", () => {
    const r = runWith(
      `
const rows = ${JSON.stringify(FAKE.rows)};
export async function target(row) {
  const original = row.id;
  row.id = rows.find((id) => id !== original);
  return original;
}
`,
      ["--concurrency", "1"],
    );
    expect(r.status).toBe(0);
    const items = results(r).flatMap((c) => c.json.items);
    expect(items.map((i) => [i.output, i.example_id])).toEqual(
      FAKE.rows.map((id, i) => [id, FAKE.example_ids[i]]),
    );
    expect(ranRows(r)).toEqual(FAKE.rows);
  });

  it('a dataset column named "id" is refused before anything is sent', () => {
    const receiptPath = join(mkdtempSync(join(dir, "receipt-")), "uploaded");
    const r = execute("run_and_upload.ts", [], {
      scenario: "id-column",
      receiptPath,
    });
    expect(r.status).toBe(1);
    expect(r.stderr).toBe(
      'This dataset has a column named "id", which the runner uses for the row id; rename the column and run again.\n',
    );
    expect(r.calls.filter((c) => c.method === "POST")).toEqual([]);
    expect(ranRows(r)).toEqual([]);
    expect(existsSync(receiptPath)).toBe(false);
  });

  const reordered = (columns) => {
    const [item] = itemsOf(0);
    item.input.values.c2 = "Reference text";
    return afterSnapshot({
      latest: V_R1,
      versions: { [V_R1]: [item] },
      versionMetadata: {
        [V_R1]: { snapshot_format: "dataset-rows-v1", columns },
      },
      liveColumns: [...columns].reverse(),
      livePages: [[liveRow(ROWS3[0], QUESTIONS3[0], item.input.values.c2)]],
    });
  };

  it("refuses a reordered dataset with duplicate column names before anything is sent", () => {
    const state = reordered(
      savedColumns.map((c) => ({ ...c, name: "question" })),
    );
    const receiptPath = join(mkdtempSync(join(dir, "receipt-")), "uploaded");
    const r = execute("run_and_upload.ts", [], { state, receiptPath });
    expect(r.status).toBe(1);
    expect(r.stderr).toBe(
      'This dataset has two columns named "question"; rename one and run again.\n',
    );
    expect(r.calls.filter((c) => c.method === "POST")).toEqual([]);
    expect(ranRows(r)).toEqual([]);
    expect(existsSync(receiptPath)).toBe(false);
  });

  it("captures a pure column reorder from the saved version", () => {
    const r = runWith(
      "export const target = async (row) => Object.keys(row);",
      [],
      { state: reordered(savedColumns) },
    );
    expect(r.status).toBe(0);
    const snapshot = r.calls.find(
      (c) => route(c) === `POST ${P(`datasets/${D}/versions/`)}`,
    );
    expect(
      snapshot,
      "no capture was sent for the reordered input",
    ).toBeDefined();
    expect(snapshot.json.parent_version_id).toBe(V_R1);
    expect(Object.entries(snapshot.json.items[0].input)).toEqual([
      ["reference", "Reference text"],
      ["question", QUESTIONS3[0]],
    ]);
    const create = r.calls.find((c) => c.path === P("experiment-runs/"));
    expect(create.json.dataset_version_id).toBe(SNAPSHOT);
    expect(results(r)[0].json.items[0].output).toEqual([
      "reference",
      "question",
      "id",
    ]);
  });
});
