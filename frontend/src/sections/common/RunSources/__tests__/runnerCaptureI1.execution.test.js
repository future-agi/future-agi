// Run the generated programs with real HTTP and a model-hub fake on loopback.
import { Buffer } from "node:buffer";
import { execFile } from "node:child_process";
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { createServer } from "node:http";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import process from "node:process";
import { promisify } from "node:util";
import { afterAll, beforeAll, describe, expect, it } from "vitest";
import { catalogEntry } from "../catalog";
import { traceUploadScript } from "../snippets/python";
import { traceUploadScriptTs } from "../snippets/typescript";

const execute = promisify(execFile);
const uuid = (n) => `10000000-0000-4000-8000-${String(n).padStart(12, "0")}`;
const IDS = { datasetId: uuid(1), experimentId: uuid(2), tries: 1 };
const [EARLIER, PINNED, CAPTURE, ROW, OLD_EXAMPLE, NEW_EXAMPLE] = [
  3, 4, 5, 6, 7, 8,
].map(uuid);
const VERSIONS = `/model-hub/datasets/${IDS.datasetId}/versions/`;
const TABLE = `/model-hub/develops/${IDS.datasetId}/get-dataset-table/`;
const RUNS = "/model-hub/experiment-runs/";
const CAPTURE_KIND = "external-runner-v1";
const VALUES = {
  expected: "4",
  question: "What is 2+2?",
  label: "T1",
  evidence: "2+2=4",
};
const column = (name) => ({ id: `col-${name}`, name });
const inputIn = (order, values = VALUES) =>
  Object.fromEntries(order.map((name) => [name, values[name]]));
const captureMetadata = (order) => ({
  capture: CAPTURE_KIND,
  column_order: order,
});

// Like jsonb, the fake returns input object's keys in its own order. It saves
// metadata from the actual POST without reordering the column_order array.
function storeVersion(id, metadata, input, exampleId) {
  const names = Object.keys(input).sort(
    (a, b) => a.length - b.length || a.localeCompare(b),
  );
  return {
    version: { id, metadata },
    items: [
      { legacy_row: ROW, example_id: exampleId, input: inputIn(names, input) },
    ],
    has_more: false,
  };
}

function loopback({ order, pinned, retry }) {
  const calls = [];
  let capture;
  let runId;
  const server = createServer(async (req, res) => {
    const parts = [];
    for await (const chunk of req) parts.push(chunk);
    const body = parts.length ? JSON.parse(Buffer.concat(parts)) : undefined;
    const [path] = req.url.split("?");
    const route = `${req.method} ${path}`;
    calls.push({ route, body });
    function reply(result, status = 200) {
      res.writeHead(status, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ status: status < 400, result }));
    }
    switch (route) {
      case `GET ${TABLE}`:
        return reply({
          column_config: order.map(column),
          table: [
            {
              row_id: ROW,
              ...Object.fromEntries(
                order.map((name) => [
                  column(name).id,
                  { cell_value: VALUES[name] },
                ]),
              ),
            },
          ],
          metadata: { total_pages: 1 },
        });
      case `GET ${VERSIONS}resolve/`:
        if (!retry) return reply({ version: { id: PINNED } });
        break;
      case `GET ${RUNS}${EARLIER}/`:
        return reply({ dataset_id: IDS.datasetId, dataset_version_id: PINNED });
      case `GET ${RUNS}${EARLIER}/items/`:
        return reply({
          run_id: EARLIER,
          items: [
            { example_id: OLD_EXAMPLE, status: "failed", trial_number: 1 },
          ],
          has_more: false,
        });
      case `GET ${VERSIONS}${PINNED}/`:
        return reply(pinned);
      // views/dataset_versions.py:184-191 returns explicit-item version creation
      // as result.id (201); :326-333 returns detail as result.version and items.
      case `POST ${VERSIONS}`:
        capture = storeVersion(
          CAPTURE,
          body.metadata,
          body.items[0].input,
          NEW_EXAMPLE,
        );
        return reply(capture.version, 201);
      case `GET ${VERSIONS}${CAPTURE}/`:
        if (capture) return reply(capture);
        break;
      case `POST ${RUNS}`:
        runId = body.run_id;
        return reply({ id: runId, status: "draft" }, 201);
      // views/experiment_run_api.py:274-291 and views/experiment_recording.py:121-131.
      case `POST ${RUNS}${runId}/results/`:
        return reply({ run: { id: runId }, items: body.items });
      case `POST /model-hub/experiments/v2/${IDS.experimentId}/runs/${runId}/record/`:
        return reply({ run_id: runId, recorded: true });
    }
    return reply("unexpected request", 404);
  });
  return new Promise((resolve) => {
    server.listen(0, "127.0.0.1", () =>
      resolve({
        calls,
        url: `http://127.0.0.1:${server.address().port}`,
        close: () => new Promise((done) => server.close(done)),
      }),
    );
  });
}

// Only tracing is stubbed. Python requests and Node fetch use the real server.
const PY_DRIVER = `
import contextlib, runpy, sys, types

def module(name, **attrs):
    sys.modules[name] = types.SimpleNamespace(**attrs)

@contextlib.contextmanager
def span(*args, **kwargs):
    yield types.SimpleNamespace(get_span_context=lambda: types.SimpleNamespace(trace_id=1))

tracer = types.SimpleNamespace(start_as_current_span=span)
module("fi_instrumentation", register=lambda **kw: types.SimpleNamespace(
    get_tracer=lambda name: tracer, force_flush=lambda: None))
module("fi_instrumentation.fi_types", ProjectType=types.SimpleNamespace(EXPERIMENT="experiment"))
module("opentelemetry", trace=None,
       baggage=types.SimpleNamespace(set_baggage=lambda *a, **kw: None),
       context=types.SimpleNamespace(attach=lambda c: None, detach=lambda t: None))
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name="__main__")
`;
const TS_CORE = `
export const ProjectType = { EXPERIMENT: "EXPERIMENT" };
export const register = () => ({
  getTracer: () => ({ startActiveSpan: (_n, _a, fn) => fn({
    spanContext: () => ({ traceId: "1".repeat(32) }), end() {},
  }) }),
  forceFlush: async () => {},
});
`;
const TS_OTEL = `
export const context = { active: () => ({}), with: (_ctx, fn) => fn() };
export const propagation = { createBaggage: (b) => b, setBaggage: (ctx) => ctx };
`;

let dir;
function write(path, content) {
  const out = join(dir, path);
  mkdirSync(dirname(out), { recursive: true });
  writeFileSync(out, content);
}

beforeAll(() => {
  dir = mkdtempSync(join(tmpdir(), "runner-capture-"));
  write("driver.py", PY_DRIVER);
  write(
    "agent.py",
    'def target(row):\n    return [k for k in row if k != "id"]\n',
  );
  write(
    "run_and_upload.py",
    traceUploadScript({ entry: catalogEntry("custom_python"), ids: IDS }),
  );
  write("package.json", '{"type":"module"}');
  write(
    "src/agent.ts",
    'export const target = async (row) => Object.keys(row).filter((k) => k !== "id");',
  );
  write(
    "run_and_upload.ts",
    traceUploadScriptTs({ entry: catalogEntry("custom_typescript"), ids: IDS }),
  );
  for (const [name, source] of Object.entries({
    "@traceai/fi-core": TS_CORE,
    "@opentelemetry/api": TS_OTEL,
  })) {
    write(
      `node_modules/${name}/package.json`,
      '{"type":"module","main":"index.js"}',
    );
    write(`node_modules/${name}/index.js`, source);
  }
});
afterAll(() => dir && rmSync(dir, { recursive: true, force: true }));

const runners = {
  Python: () => [
    "python3",
    "-I",
    "driver.py",
    "run_and_upload.py",
    "--agent",
    `${join(dir, "agent.py")}:target`,
  ],
  TypeScript: () => [
    process.execPath,
    "--experimental-strip-types",
    "--no-warnings",
    "run_and_upload.ts",
    "--agent",
    "src/agent.ts:target",
  ],
};

async function run(language, fixture) {
  const server = await loopback(fixture);
  try {
    const [command, ...args] = runners[language]();
    if (fixture.retry) args.push("--rows", "failed", "--run", EARLIER);
    await execute(command, args, {
      cwd: dir,
      env: {
        PATH: process.env.PATH,
        FI_BASE_URL: server.url,
        FI_API_KEY: "mock",
        FI_SECRET_KEY: "mock",
      },
      timeout: 5000,
    });
    return server.calls;
  } finally {
    await server.close();
  }
}

function expectFiling(calls, version, example, order) {
  const plan = [{ example_id: example, trial_number: 1 }];
  const created = calls.find(({ route }) => route === `POST ${RUNS}`).body;
  expect(created.dataset_version_id).toBe(version);
  expect(created.expected_items).toEqual(plan);
  const results = calls.find(
    ({ route }) => route === `POST ${RUNS}${created.run_id}/results/`,
  ).body;
  expect(results.items).toEqual([
    expect.objectContaining({ ...plan[0], status: "completed", output: order }),
  ]);
}

function expectCapture(calls, order) {
  const captures = calls.filter(({ route }) => route === `POST ${VERSIONS}`);
  expect(captures).toHaveLength(1);
  expect(captures[0].body).toMatchObject({
    parent_version_id: PINNED,
    items: [{ legacy_row_id: ROW, input: inputIn(order) }],
  });
  expect(captures[0].body.metadata).toEqual(captureMetadata(order));
  expectFiling(calls, CAPTURE, NEW_EXAMPLE, order);
}

describe.each(Object.keys(runners))("%s runner capture order", (language) => {
  const order = ["question", "expected"];
  function earlierCapture(metadata, input = inputIn(order)) {
    return storeVersion(PINNED, metadata, input, OLD_EXAMPLE);
  }

  it("captures a pure column reorder when retrying a failed row", async () => {
    const previous = ["expected", "question"];
    const pinned = earlierCapture(captureMetadata(previous), inputIn(previous));
    const calls = await run(language, { order, pinned, retry: true });
    expectCapture(calls, order);
  });

  it("stores the column order the agent saw in the first capture after a reorder", async () => {
    const order = ["evidence", "question", "label"];
    const columns = ["label", "evidence", "question"].map(column);
    const pinned = storeVersion(
      PINNED,
      { snapshot_format: "dataset-rows-v1", columns },
      {
        values: Object.fromEntries(
          columns.map(({ id, name }) => [id, VALUES[name]]),
        ),
      },
      OLD_EXAMPLE,
    );
    const calls = await run(language, { order, pinned, retry: false });
    expectCapture(calls, order);
  });

  it.each([
    ["missing", undefined],
    ["a string", "question,expected"],
    ["a non-string entry", ["question", 42]],
    ["a repeated entry", ["question", "expected", "question"]],
  ])(
    "refreshes a failed row capture when its column order is %s",
    async (_label, columnOrder) => {
      const metadata =
        columnOrder === undefined
          ? { capture: CAPTURE_KIND }
          : captureMetadata(columnOrder);
      const calls = await run(language, {
        order,
        pinned: earlierCapture(metadata),
        retry: true,
      });
      expectCapture(calls, order);
    },
  );

  it("reuses an unchanged capture even when storage reorders the input object's keys", async () => {
    const pinned = earlierCapture(captureMetadata(order));
    expect(Object.keys(pinned.items[0].input)).toEqual([
      "expected",
      "question",
    ]);
    const calls = await run(language, { order, pinned, retry: true });
    expect(calls.some(({ route }) => route === `POST ${VERSIONS}`)).toBe(false);
    expectFiling(calls, PINNED, OLD_EXAMPLE, order);
  });

  it("refreshes a failed row capture when the order matches but a value changes", async () => {
    const pinned = earlierCapture(captureMetadata(order), {
      ...inputIn(order),
      expected: "5",
    });
    const calls = await run(language, { order, pinned, retry: true });
    expectCapture(calls, order);
  });
});
