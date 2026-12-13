import { Buffer } from "node:buffer";
import { execFile } from "node:child_process";
import {
  existsSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  rmSync,
  writeFileSync,
} from "node:fs";
import { createServer } from "node:http";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import process from "node:process";
import { afterEach, expect } from "vitest";
import { catalogEntry } from "../catalog";
import { harnessScript } from "../snippets/harness";
import { traceUploadScript } from "../snippets/python";
import { traceUploadScriptTs } from "../snippets/typescript";

export const uuid = (suffix) => `abcdef00-0000-4000-8000-0000000000${suffix}`;
export const IDS = {
  datasetId: uuid("01"),
  experimentId: uuid("02"),
  runId: uuid("03"),
};
const VERSION = uuid("04");
export const ROWS = [uuid("11"), uuid("12"), uuid("13")];
const COLUMNS = [
  { id: "c1", name: "question" },
  { id: "c2", name: "label" },
];
const LABELS = ["First", "Second", "Third"];
export const RUNNERS = ["Python", "TypeScript", "Harness"];
const SCRIPTS = {
  Python: traceUploadScript({ entry: catalogEntry("custom_python"), ids: IDS }),
  TypeScript: traceUploadScriptTs({
    entry: catalogEntry("custom_typescript"),
    ids: IDS,
  }),
  Harness: harnessScript({ entry: catalogEntry("claude_code"), ids: IDS }),
};

const PY_DRIVER = `
import contextlib, importlib.util, os, sys, types

def module(name, **attrs):
    m = sys.modules[name] = types.ModuleType(name)
    vars(m).update(attrs)
    return m

@contextlib.contextmanager
def span(*args, **kwargs):
    yield types.SimpleNamespace(get_span_context=lambda: types.SimpleNamespace(trace_id=1))

provider = types.SimpleNamespace(
    get_tracer=lambda name: types.SimpleNamespace(start_as_current_span=span),
    force_flush=lambda: None,
)
module("fi_instrumentation", register=lambda **kw: provider)
module("fi_instrumentation.fi_types", ProjectType=types.SimpleNamespace(EXPERIMENT="experiment"))
module("opentelemetry", baggage=types.SimpleNamespace(set_baggage=lambda *a, **kw: {}),
       context=types.SimpleNamespace(attach=lambda ctx: None, detach=lambda token: None),
       trace=types.SimpleNamespace())
runner, kind, *args = sys.argv[1:]
spec = importlib.util.spec_from_file_location("runner", runner)
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
if kind == "Harness":
    def run_try(tracer, row, trial, *args):
        with open("agent-loaded", "w") as marker:
            marker.write("ran")
        output = (
            [1, float("nan"), float("inf"), -float("inf")]
            if os.environ.get("TEST_NON_FINITE") == "array"
            else {"a": {"b": float("nan")}}
        ) if os.environ.get("TEST_NON_FINITE") else "done"
        return {"example_id": row["id"], "trial": trial, "output": output, "error": None,
                "latency_ms": 1, "trace_id": "t1", "cost_usd": None, "artifacts": []}
    m.run_try = run_try
    sys.argv = [runner, *args]
    m.main()
else:
    m.main(args)
`;
const PY_AGENT = `
with open("agent-loaded", "w") as marker:
    marker.write("loaded")

def target(row):
    return {"answer": row["question"]}
`;
export const TS_AGENT = `
import { writeFileSync } from "node:fs";
writeFileSync("agent-loaded", "loaded");
export const target = (row) => ({ answer: row.question });
`;
const FI_CORE = `
export const ProjectType = { EXPERIMENT: "experiment" };
const span = { spanContext: () => ({ traceId: "1".repeat(32) }), end() {} };
export const register = () => ({
  getTracer: () => ({ startActiveSpan: (_name, _opts, fn) => fn(span) }),
  forceFlush: async () => {},
});
`;
const OTEL_API = `
export const context = { active: () => ({}), with: (_ctx, fn) => fn() };
export const propagation = { createBaggage: (entries) => entries, setBaggage: (ctx) => ctx };
`;

const dirs = [];
afterEach(() => {
  for (const dir of dirs.splice(0))
    rmSync(dir, { recursive: true, force: true });
});
export const reply = (result) => ({
  status: 200,
  json: { status: true, result },
});
export const history = [
  { example_id: ROWS[0], status: "failed", trial_number: 1 },
];
const pairs = (items) =>
  items.map(({ example_id, trial_number }) => ({ example_id, trial_number }));

export async function execute(
  kind,
  { args = [], override, agent, trials = 1, nonFinite } = {},
) {
  const dir = mkdtempSync(join(tmpdir(), "runner-i23-"));
  dirs.push(dir);
  const receipt = join(dir, "receipt");
  const files =
    kind === "TypeScript"
      ? {
          "package.json": '{"type":"module"}',
          "src/agent.ts": agent ?? TS_AGENT,
          "runner.ts": SCRIPTS[kind],
        }
      : {
          "driver.py": PY_DRIVER,
          "runner.py": SCRIPTS[kind],
          "agent.py": agent ?? PY_AGENT,
        };
  if (kind === "TypeScript") {
    for (const [name, source] of Object.entries({
      "@traceai/fi-core": FI_CORE,
      "@opentelemetry/api": OTEL_API,
    })) {
      files[`node_modules/${name}/package.json`] =
        '{"type":"module","main":"index.js"}';
      files[`node_modules/${name}/index.js`] = source;
    }
  }
  for (const [name, source] of Object.entries(files)) {
    const path = join(dir, name);
    mkdirSync(dirname(path), { recursive: true });
    writeFileSync(path, source);
  }

  const calls = [];
  const server = createServer(async (req, res) => {
    const url = new URL(req.url, "http://127.0.0.1");
    const path = url.pathname;
    const chunks = [];
    for await (const chunk of req) chunks.push(chunk);
    const raw = Buffer.concat(chunks).toString();
    const body = raw ? JSON.parse(raw) : null;
    const call = (name) => ({ name, body, url });
    let route, response;
    if (path.endsWith("/get-dataset-table/")) {
      route = "table";
      // views/develop_dataset.py:3844 and serializers/develop_dataset_contracts.py:355-367:
      // every runner, the harness included, reads this snake case shape.
      response = reply({
        table: ROWS.map((row_id, i) => ({
          row_id,
          c1: { cell_value: `question ${i + 1}` },
          c2: { cell_value: LABELS[i] },
        })),
        column_config: COLUMNS,
        metadata: { total_pages: 1 },
      });
    } else if (path.endsWith("/versions/resolve/")) {
      route = "resolve";
      response = reply({ version: { id: VERSION } });
    } else if (path.endsWith(`/versions/${VERSION}/`)) {
      route = "version";
      response = reply({
        version: {
          id: VERSION,
          metadata: { snapshot_format: "dataset-rows-v1", columns: COLUMNS },
        },
        items: ROWS.map((id, i) => ({
          legacy_row: id,
          example_id: id,
          input: { values: { c1: `question ${i + 1}`, c2: LABELS[i] } },
        })),
        has_more: false,
      });
    } else if (req.method === "GET" && path.endsWith(`/${IDS.runId}/`)) {
      route = "run";
      response = reply({
        id: IDS.runId,
        dataset_id: IDS.datasetId,
        dataset_version_id: VERSION,
        plan_size: ROWS.length * trials,
        expected_items: ROWS.flatMap((example_id) =>
          Array.from({ length: trials }, (_, i) => ({
            example_id,
            trial_number: i + 1,
          })),
        ),
      });
    } else if (path.endsWith(`/${IDS.runId}/items/`)) {
      route = "history";
      // ExperimentRunItemsResultSerializer includes the answering run's id.
      response = reply({ run_id: IDS.runId, items: history, has_more: false });
    } else if (path.endsWith("/external-metrics/")) {
      route = "metric";
      response = reply({
        metric_id: uuid("05"),
        evaluator_version_id: uuid("06"),
      });
    } else if (path.endsWith("/experiment-runs/")) {
      route = "create";
      response = reply({
        id: body.run_id,
        status: "draft",
        dataset_version_id: body.dataset_version_id,
        experiment_id: body.experiment_id,
        expected_items: body.expected_items,
      });
    } else if (path.endsWith("/results/")) {
      route = "results";
      // experiment_run_api.py:274–291 returns the header and acknowledged tries.
      response = reply({
        run: { id: path.split("/").at(-3).toUpperCase() },
        items: pairs(body.items)
          .reverse()
          .map((item) => ({
            ...item,
            example_id: item.example_id.toUpperCase(),
          })),
      });
    } else if (path.endsWith("/record/")) {
      route = "record";
      // experiment_recording.py:126–135 returns the run id and recorded flag.
      response = reply({
        run_id: path.split("/").at(-3).toUpperCase(),
        recorded: true,
        listed: true,
      });
    } else {
      route = path;
      response = { status: 404 };
    }
    const observed = call(route);
    calls.push(observed);
    const answer = override?.(observed, response) ?? response;
    res.writeHead(answer.status, answer.headers);
    res.end(
      answer.raw ??
        (answer.json === undefined ? undefined : JSON.stringify(answer.json)),
    );
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const argv = [...(trials === 1 ? [] : ["--trials", String(trials)]), ...args];
  try {
    const options = {
      cwd: dir,
      env: {
        PATH: process.env.PATH,
        FI_BASE_URL: `http://127.0.0.1:${server.address().port}`,
        FI_API_KEY: "k",
        FI_SECRET_KEY: "s",
        FI_UPLOADED_RUN_FILE: receipt,
        ...(nonFinite ? { TEST_NON_FINITE: nonFinite } : {}),
      },
      timeout: 5000,
    };
    const result = await new Promise((resolve) => {
      const done = (error, stdout, stderr) =>
        resolve({ code: error?.code ?? 0, stdout, stderr });
      if (kind === "TypeScript") {
        execFile(
          process.execPath,
          ["--experimental-strip-types", "--no-warnings", "runner.ts", ...argv],
          options,
          done,
        );
      } else {
        execFile(
          "python3",
          ["-I", "driver.py", "runner.py", kind, ...argv],
          options,
          done,
        );
      }
    });
    return {
      ...result,
      calls,
      writes: calls.filter(({ name }) =>
        ["create", "results", "record"].includes(name),
      ),
      receipt: existsSync(receipt) ? readFileSync(receipt, "utf8") : null,
      loaded: existsSync(join(dir, "agent-loaded")),
    };
  } finally {
    await new Promise((resolve) => server.close(resolve));
  }
}

export function expectRefusal(done, stderr) {
  expect({
    code: done.code,
    stderr: done.stderr,
    receipt: done.receipt,
  }).toEqual({ code: 1, stderr: `${stderr}\n`, receipt: null });
}

export const resultsRefusal = (why, batches = 1) =>
  `run ${IDS.runId} did not acknowledge batch 1 of ${batches} (${why}); nothing was recorded and no receipt was written`;
export const recordRefusal = (why) =>
  `run ${IDS.runId} was not confirmed as recorded (${why}); no receipt was written`;

export const uploadedItems = (done) =>
  done.writes.find(({ name }) => name === "results")?.body.items ?? [];

export function expectOneFailedTry(done, reason) {
  expect(done.code, done.stderr).toBe(0);
  expect(done.receipt).toBe(`${IDS.runId}\n`);
  expect(uploadedItems(done)).toEqual([
    expect.objectContaining({
      example_id: ROWS[0],
      status: "failed",
      error: reason,
    }),
    expect.objectContaining({
      example_id: ROWS[1],
      status: "completed",
      output: { answer: "question 2" },
    }),
    expect.objectContaining({
      example_id: ROWS[2],
      status: "completed",
      output: { answer: "question 3" },
    }),
  ]);
}
