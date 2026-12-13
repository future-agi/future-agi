// Run the generated scripts with real HTTP clients and local tracing stubs.
import { spawn } from "node:child_process";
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
import { join } from "node:path";
import process from "node:process";
import { describe, expect, it } from "vitest";
import { catalogEntry } from "../catalog";
import { traceUploadScript } from "../snippets/python";
import { traceUploadScriptTs } from "../snippets/typescript";

const uuid = (n) => `10000000-0000-4000-8000-${String(n).padStart(12, "0")}`;
const IDS = { datasetId: uuid(1), experimentId: uuid(2), runId: uuid(3) };
const VERSION = uuid(4);
const ROWS = [
  { id: uuid(5), example: uuid(6), question: "First?", evidence: "One" },
  { id: uuid(7), example: uuid(8), question: "Second?", evidence: "Two" },
];
const COLUMNS = [
  { id: "c1", name: "question" },
  { id: "c2", name: "evidence" },
];
const TABLE = `GET /model-hub/develops/${IDS.datasetId}/get-dataset-table/`;
const VERSIONS = `/model-hub/datasets/${IDS.datasetId}/versions/`;
const CREATE = "POST /model-hub/experiment-runs/";
const RESULTS = `POST /model-hub/experiment-runs/${IDS.runId}/results/`;
const RECORD = `POST /model-hub/experiments/v2/${IDS.experimentId}/runs/${IDS.runId}/record/`;

function reply(route, body, columns) {
  switch (route) {
    case TABLE:
      // views/develop_dataset.py:3220-3226,3603-3628,3844 emits entries in column order.
      return {
        column_config: columns,
        table: ROWS.map(({ id, question, evidence }) => ({
          row_id: id,
          c1: { cell_value: question },
          c2: { cell_value: evidence },
        })),
        metadata: { total_pages: 1 },
      };
    case `GET ${VERSIONS}resolve/`:
      return { version: { id: VERSION } };
    case `GET ${VERSIONS}${VERSION}/`:
      return {
        version: {
          id: VERSION,
          metadata: { snapshot_format: "dataset-rows-v1", columns: COLUMNS },
        },
        items: ROWS.map(({ id, example, question, evidence }) => ({
          legacy_row: id,
          example_id: example,
          input: { values: { c1: question, c2: evidence } },
        })),
        has_more: false,
      };
    case CREATE:
      return { id: body.run_id, status: "draft", label: "#1" };
    case RESULTS:
      // views/experiment_run_api.py:274-291 returns the run and accepted tries.
      return {
        run: { id: IDS.runId },
        items: body.items.map(({ example_id, trial_number }) => ({
          example_id,
          trial_number,
        })),
      };
    case RECORD:
      // views/experiment_recording.py:126-135 returns recording confirmation.
      return { run_id: IDS.runId, recorded: true, listed: true, label: "#1" };
    default:
      return null;
  }
}

const PY_DRIVER = `
import contextlib, importlib.util, sys, types

class Tracer:
    @contextlib.contextmanager
    def start_as_current_span(self, *args, **kwargs):
        yield types.SimpleNamespace(get_span_context=lambda: types.SimpleNamespace(trace_id=1))

provider = types.SimpleNamespace(get_tracer=lambda _: Tracer(), force_flush=lambda: None)
sys.modules["fi_instrumentation"] = types.SimpleNamespace(register=lambda **kw: provider)
sys.modules["fi_instrumentation.fi_types"] = types.SimpleNamespace(
    ProjectType=types.SimpleNamespace(EXPERIMENT="experiment"))
sys.modules["opentelemetry"] = types.SimpleNamespace(
    trace=types.SimpleNamespace(NoOpTracer=Tracer),
    baggage=types.SimpleNamespace(set_baggage=lambda *a, **k: {}),
    context=types.SimpleNamespace(attach=lambda ctx: 1, detach=lambda token: None))

spec = importlib.util.spec_from_file_location("runner", sys.argv[1])
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)
runner.main(sys.argv[2:])
`;
const PY_AGENT = `
def target(row):
    with open("seen.txt", "a", encoding="utf8") as f:
        f.write(row["id"] + "\\n")
    return {"columns": list(row), "question": row["question"], "evidence": row["evidence"]}
`;
const TS_AGENT = `
import { appendFileSync } from "node:fs";
export function target(row) {
  appendFileSync("seen.txt", row.id + "\\n");
  return { columns: Object.keys(row), question: row.question, evidence: row.evidence };
}
`;
const TS_CORE = `
export const ProjectType = { EXPERIMENT: "experiment" };
export const register = () => ({
  getTracer: () => ({
    startActiveSpan: (_name, _opts, fn) => fn({
      spanContext: () => ({ traceId: "1".repeat(32) }), end() {},
    }),
  }),
  forceFlush: async () => {},
});
`;
const TS_OTEL = `
export const context = { active: () => ({}), with: (_ctx, fn) => fn() };
export const propagation = {
  createBaggage: (entries) => entries,
  setBaggage: (ctx) => ctx,
};
`;

function setup(dir, language, agent) {
  if (language === "python") {
    writeFileSync(join(dir, "driver.py"), PY_DRIVER);
    writeFileSync(
      join(dir, "run_and_upload.py"),
      traceUploadScript({
        entry: catalogEntry("custom_python"),
        ids: IDS,
      }),
    );
    writeFileSync(join(dir, "agent.py"), agent ?? PY_AGENT);
    return [
      "python3",
      "-I",
      "driver.py",
      "run_and_upload.py",
      "--agent",
      "agent.py:target",
    ];
  }
  writeFileSync(join(dir, "package.json"), JSON.stringify({ type: "module" }));
  for (const [name, stub] of [
    ["@traceai/fi-core", TS_CORE],
    ["@opentelemetry/api", TS_OTEL],
  ]) {
    const home = join(dir, "node_modules", name);
    mkdirSync(home, { recursive: true });
    writeFileSync(
      join(home, "package.json"),
      JSON.stringify({ type: "module", main: "index.js" }),
    );
    writeFileSync(join(home, "index.js"), stub);
  }
  writeFileSync(
    join(dir, "run_and_upload.ts"),
    traceUploadScriptTs({
      entry: catalogEntry("custom_typescript"),
      ids: IDS,
    }),
  );
  writeFileSync(join(dir, "agent.ts"), agent ?? TS_AGENT);
  return [
    process.execPath,
    "--no-warnings",
    "run_and_upload.ts",
    "--agent",
    "agent.ts:target",
  ];
}

async function run(language, { columns = COLUMNS, agent } = {}) {
  const dir = mkdtempSync(join(tmpdir(), "runner-i5-"));
  const calls = [];
  const server = createServer((req, res) => {
    let json = "";
    req.setEncoding("utf8");
    req.on("data", (chunk) => {
      json += chunk;
    });
    req.on("end", () => {
      const route = `${req.method} ${req.url.split("?")[0]}`;
      const body = json ? JSON.parse(json) : null;
      calls.push({ route, body });
      const result = reply(route, body, columns);
      res.writeHead(result === null ? 404 : 200, {
        "Content-Type": "application/json",
      });
      res.end(JSON.stringify({ result }));
    });
  });
  try {
    await new Promise((resolve, reject) => {
      server.once("error", reject);
      server.listen(0, "127.0.0.1", resolve);
    });
    const receiptPath = join(dir, "receipt");
    const seenPath = join(dir, "seen.txt");
    const [command, ...args] = setup(dir, language, agent);
    const { code, stderr } = await new Promise((resolve, reject) => {
      const child = spawn(
        command,
        [...args, "--run", IDS.runId, "--concurrency", "1"],
        {
          cwd: dir,
          env: {
            PATH: process.env.PATH,
            FI_BASE_URL: `http://127.0.0.1:${server.address().port}`,
            FI_API_KEY: "k",
            FI_SECRET_KEY: "s",
            FI_UPLOADED_RUN_FILE: receiptPath,
          },
          stdio: ["ignore", "ignore", "pipe"],
        },
      );
      let stderr = "";
      child.stderr.setEncoding("utf8");
      child.stderr.on("data", (chunk) => {
        stderr += chunk;
      });
      const timer = setTimeout(() => child.kill("SIGKILL"), 5000);
      child.once("error", reject);
      child.once("close", (code) => {
        clearTimeout(timer);
        resolve({ code, stderr });
      });
    });
    return {
      code,
      stderr,
      calls,
      seen: existsSync(seenPath)
        ? readFileSync(seenPath, "utf8").trim().split("\n")
        : [],
      receipt: existsSync(receiptPath)
        ? readFileSync(receiptPath, "utf8")
        : null,
    };
  } finally {
    await new Promise((resolve) => server.close(resolve));
    rmSync(dir, { recursive: true, force: true });
  }
}

const posts = (calls) => calls.filter(({ route }) => route.startsWith("POST "));

describe.each(["python", "typescript"])(
  "%s live table column identities",
  (language) => {
    it("runs each row once and files under its saved example when a column repeats", async () => {
      const result = await run(language, { columns: [...COLUMNS, COLUMNS[0]] });
      expect(result.code, result.stderr).toBe(0);
      expect(result.stderr).toBe("");
      expect(result.seen).toEqual(ROWS.map(({ id }) => id));
      expect(result.receipt).toBe(`${IDS.runId}\n`);
      const sent = posts(result.calls);
      expect(sent.map(({ route }) => route)).toEqual([CREATE, RESULTS, RECORD]);
      const plan = ROWS.map(({ example }) => ({
        example_id: example,
        trial_number: 1,
      }));
      expect(sent[0].body).toMatchObject({
        run_id: IDS.runId,
        dataset_version_id: VERSION,
        expected_items: plan,
      });
      expect(sent[1].body.items).toHaveLength(ROWS.length);
      sent[1].body.items.forEach((item, i) => {
        const { question, evidence } = ROWS[i];
        expect(item).toMatchObject({
          ...plan[i],
          status: "completed",
          output: {
            columns: ["question", "evidence", "id"],
            question,
            evidence,
          },
        });
      });
    });

    it.each([
      {
        scenario: "one column id has conflicting names",
        columns: [...COLUMNS, { id: "c1", name: "renamed" }],
        message:
          "This dataset has one column id with two different names; fix the column and run again.",
      },
      {
        scenario: "distinct column ids share a name",
        columns: [...COLUMNS, { id: "c3", name: "question" }],
        message:
          'This dataset has two columns named "question"; rename one and run again.',
      },
    ])(
      "refuses before any writes when $scenario",
      async ({ columns, message }) => {
        const result = await run(language, { columns });
        expect(result.calls.map(({ route }) => route)).toEqual([TABLE]);
        expect(result.code).toBe(1);
        expect(result.stderr).toBe(`${message}\n`);
        expect(result.seen).toEqual([]);
        expect(result.receipt).toBeNull();
      },
    );
  },
);

describe("typescript agent load diagnostics", () => {
  it.each([
    ["a null-prototype object", "Object.create(null)", "Runner failed"],
    [
      "an object with a throwing toString",
      '({ toString() { throw Error("cannot stringify"); } })',
      "Runner failed",
    ],
    ["a symbol", 'Symbol("agent stopped")', "Symbol(agent stopped)"],
  ])(
    "prints a single plain line when the module throws %s",
    async (_scenario, expression, message) => {
      const result = await run("typescript", { agent: `throw ${expression};` });
      expect(result.code).toBe(1);
      expect(result.stderr).toBe(`${message}\n`);
      expect(posts(result.calls)).toEqual([]);
      expect(result.receipt).toBeNull();
    },
  );
});
