// Regression test for --limit N snapshot poisoning:
// Running run_and_upload.py or run_and_upload.ts with --limit 1 on a dataset
// with no saved versions must snapshot ALL live dataset rows (not just the 1
// limited row), while still planning and executing only the 1 limited row.
// Otherwise GET /versions/?limit=1 returns a 1-row snapshot and subsequent
// full-dataset uploads fail with 409 ("example outside the dataset version").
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
const uuid = (n) => `30000000-0000-4000-8000-${String(n).padStart(12, "0")}`;
const IDS = { datasetId: uuid(1), experimentId: uuid(2), tries: 1 };
const ROWS = [uuid(11), uuid(12), uuid(13)];
const VERSIONS = `/model-hub/datasets/${IDS.datasetId}/versions/`;
const TABLE = `/model-hub/develops/${IDS.datasetId}/get-dataset-table/`;
const RUNS = "/model-hub/experiment-runs/";

function loopback() {
  const calls = [];
  const versions = [];
  const server = createServer(async (req, res) => {
    const parts = [];
    for await (const chunk of req) parts.push(chunk);
    const body = parts.length ? JSON.parse(Buffer.concat(parts)) : undefined;
    const [path] = req.url.split("?");
    const route = `${req.method} ${path}`;
    calls.push({ route, body });
    const reply = (result, status = 200) => {
      res.writeHead(status, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ status: status < 400, result }));
    };
    if (route === `GET ${TABLE}`) {
      return reply({
        column_config: [{ id: "col-q", name: "question" }],
        table: ROWS.map((id, i) => ({
          row_id: id,
          "col-q": { cell_value: `Q${i + 1}` },
        })),
        metadata: { total_pages: 1 },
      });
    }
    if (route === `GET ${VERSIONS}resolve/`) {
      return reply("Dataset version not found", 404);
    }
    if (route === `POST ${VERSIONS}`) {
      const id = uuid(100 + versions.length);
      const stored = {
        version: { id, metadata: body.metadata },
        items: body.items.map((item, i) => ({
          legacy_row: item.legacy_row_id,
          example_id: uuid(200 + i),
          input: item.input,
        })),
        has_more: false,
      };
      versions.push(stored);
      return reply(stored.version, 201);
    }
    const verMatch =
      req.method === "GET" &&
      versions.find((v) => path === `${VERSIONS}${v.version.id}/`);
    if (verMatch) return reply(verMatch);
    if (route === `POST ${RUNS}`) {
      const ver = versions.find(
        (v) => v.version.id === body.dataset_version_id,
      );
      const allowed = new Set((ver?.items ?? []).map((i) => i.example_id));
      const outside = (body.expected_items ?? []).some(
        (i) => !allowed.has(i.example_id),
      );
      if (outside)
        return reply(
          "run plan contains an example outside the dataset version",
          409,
        );
      return reply(
        { id: body.run_id, dataset_version_id: body.dataset_version_id },
        201,
      );
    }
    if (req.method === "POST" && path.endsWith("/results/")) {
      return reply({
        run: { id: path.split("/").at(-3) },
        items: body.items,
      });
    }
    if (req.method === "POST" && path.endsWith("/record/")) {
      return reply({ run_id: path.split("/").at(-3), recorded: true });
    }
    return reply(`unexpected ${route}`, 500);
  });
  return new Promise((resolve) =>
    server.listen(0, "127.0.0.1", () =>
      resolve({
        url: `http://127.0.0.1:${server.address().port}`,
        calls,
        versions,
        close: () => new Promise((done) => server.close(done)),
      }),
    ),
  );
}

const PY_DRIVER = `
import contextlib, runpy, sys, types
def module(name, **attrs):
    m = sys.modules[name] = types.ModuleType(name)
    vars(m).update(attrs)
    return m
@contextlib.contextmanager
def span(*a, **kw):
    yield types.SimpleNamespace(get_span_context=lambda: types.SimpleNamespace(trace_id=1))
module("fi_instrumentation", register=lambda **kw: types.SimpleNamespace(
    get_tracer=lambda name: types.SimpleNamespace(start_as_current_span=span),
    force_flush=lambda: None,
))
module("fi_instrumentation.fi_types", ProjectType=types.SimpleNamespace(EXPERIMENT="experiment"))
module("opentelemetry",
    baggage=types.SimpleNamespace(set_baggage=lambda *a, **kw: {}),
    context=types.SimpleNamespace(attach=lambda ctx: None, detach=lambda tok: None),
    trace=types.SimpleNamespace(NoOpTracer=lambda: None),
)
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name="__main__")
`;

let dir;
beforeAll(() => {
  dir = mkdtempSync(join(tmpdir(), "runner-limit-snap-"));
  const files = {
    "package.json": JSON.stringify({ type: "module" }),
    "driver.py": PY_DRIVER,
    "agent.py": "def target(row):\n    return f\"ans:{row['question']}\"\n",
    "run_and_upload.py": traceUploadScript({
      entry: catalogEntry("custom_python"),
      ids: IDS,
    }),
    "src/agent.ts":
      "export const target = (row: any) => `ans:${row.question}`;",
    "run_and_upload.ts": traceUploadScriptTs({
      entry: catalogEntry("custom_typescript"),
      ids: IDS,
    }),
    "node_modules/@traceai/fi-core/package.json": JSON.stringify({
      name: "@traceai/fi-core",
      type: "module",
      main: "index.js",
    }),
    "node_modules/@traceai/fi-core/index.js": `
      export const ProjectType = { EXPERIMENT: "experiment" };
      const span = { spanContext: () => ({ traceId: "1".repeat(32) }), end() {} };
      export const register = () => ({
        getTracer: () => ({ startActiveSpan: (_n, _o, fn) => fn(span) }),
        forceFlush: async () => {},
      });
    `,
    "node_modules/@opentelemetry/api/package.json": JSON.stringify({
      name: "@opentelemetry/api",
      type: "module",
      main: "index.js",
    }),
    "node_modules/@opentelemetry/api/index.js": `
      export const context = { active: () => ({}), with: (_c, fn) => fn() };
      export const propagation = { createBaggage: (e) => e, setBaggage: (c) => c };
    `,
  };
  for (const [rel, text] of Object.entries(files)) {
    mkdirSync(dirname(join(dir, rel)), { recursive: true });
    writeFileSync(join(dir, rel), text);
  }
});

afterAll(() => rmSync(dir, { recursive: true, force: true }));

const runners = {
  Python: () => [
    "python3",
    "-I",
    "driver.py",
    "run_and_upload.py",
    "--agent",
    join(dir, "agent.py:target"),
    "--limit",
    "1",
  ],
  TypeScript: () => [
    process.execPath,
    "--no-warnings",
    "--experimental-strip-types",
    "run_and_upload.ts",
    "--agent",
    join(dir, "src/agent.ts:target"),
    "--limit",
    "1",
  ],
};

describe.each(Object.keys(runners))(
  "%s --limit 1 snapshot completeness",
  (lang) => {
    it("snapshots all dataset rows while planning and uploading only the 1 limited row", async () => {
      const server = await loopback();
      try {
        const [cmd, ...args] = runners[lang]();
        await execute(cmd, args, {
          cwd: dir,
          env: {
            PATH: process.env.PATH,
            FI_BASE_URL: server.url,
            FI_API_KEY: "mock",
            FI_SECRET_KEY: "mock",
          },
          timeout: 10000,
        });

        const snapshots = server.calls.filter(
          ({ route }) => route === `POST ${VERSIONS}`,
        );
        expect(snapshots).toHaveLength(1);
        // All 3 live rows must be in the snapshot so later full-dataset runs via
        // CLI / SDK (GET /versions/?limit=1) do not hit 409 on rows 2 and 3.
        expect(snapshots[0].body.items.map((i) => i.legacy_row_id)).toEqual(
          ROWS,
        );

        const created = server.calls.find(
          ({ route }) => route === `POST ${RUNS}`,
        ).body;
        // Only 1 row was planned & executed for the --limit 1 run.
        expect(created.expected_items).toHaveLength(1);
        const uploaded = server.calls.find(
          ({ route }) => route === `POST ${RUNS}${created.run_id}/results/`,
        ).body;
        expect(uploaded.items).toHaveLength(1);
        expect(uploaded.items[0].output).toBe("ans:Q1");

        // A subsequent full-dataset run using that latest snapshot version sees
        // all 3 rows as valid examples (no 409).
        const latest = server.versions.at(-1);
        expect(latest.items.map((i) => i.legacy_row)).toEqual(ROWS);
        const fullCreate = await fetch(`${server.url}${RUNS}`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            run_id: uuid(99),
            dataset_version_id: latest.version.id,
            expected_items: latest.items.map((i) => ({
              example_id: i.example_id,
              trial_number: 1,
            })),
          }),
        });
        expect(fullCreate.status).toBe(201);
      } finally {
        await server.close();
      }
    });
  },
);
