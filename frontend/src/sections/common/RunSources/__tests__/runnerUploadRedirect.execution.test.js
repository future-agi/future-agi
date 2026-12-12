// Both generated runners (run_and_upload.py with the real `requests`, and
// run_and_upload.ts with node's own fetch) are run against two real local
// servers: the configured FI_BASE_URL, and a second address on another port
// that one of its answers redirects to. The keys must reach the first only.
import { spawn } from "node:child_process";
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { createServer } from "node:http";
import { tmpdir } from "node:os";
import process from "node:process";
import { dirname, join } from "node:path";
import { afterAll, beforeAll, beforeEach, describe, expect, it } from "vitest";
import { catalogEntry } from "../catalog";
import { traceUploadScript } from "../snippets/python";
import { traceUploadScriptTs } from "../snippets/typescript";

// synthetic values only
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
};
const API_KEY = "fi_redirect_test_key";
const SECRET_KEY = "fs_redirect_test_secret";
const QUERY = "sig=redirect_test_query";
const IDS = {
  datasetId: FAKE.dataset_id,
  datasetName: "Runner redirect",
  experimentId: FAKE.experiment_id,
  runId: FAKE.run_id,
  runLabel: "#1",
  inputColumn: "question",
  tries: 1,
  agentName: "my_agent",
};

const PY_AGENT = `
def target(row):
    return {"answer": "4"}
`;
const TS_AGENT = `
export async function target(row: { id: string }) {
  return { answer: "4" };
}
`;

// Stand-ins for the tracing packages only; requests is the real one.
const PY_DRIVER = `
import importlib.util, sys, types, contextlib

class Span:
    def get_span_context(self):
        return types.SimpleNamespace(trace_id=0xABC)
class Tracer:
    @contextlib.contextmanager
    def start_as_current_span(self, name, attributes=None):
        yield Span()
class Provider:
    def get_tracer(self, name):
        return Tracer()
    def force_flush(self):
        pass

def module(name, **attrs):
    mod = types.ModuleType(name)
    for k, v in attrs.items():
        setattr(mod, k, v)
    sys.modules[name] = mod

module("fi_instrumentation", register=lambda **kw: Provider())
module("fi_instrumentation.fi_types",
       ProjectType=types.SimpleNamespace(EXPERIMENT="experiment"))
module(
    "opentelemetry",
    trace=types.SimpleNamespace(NoOpTracer=Tracer),
    baggage=types.SimpleNamespace(
        set_baggage=lambda k, v, context=None: {**(context or {}), k: v}),
    context=types.SimpleNamespace(attach=lambda ctx: 1,
                                  detach=lambda token: None),
)

spec = importlib.util.spec_from_file_location("runner", sys.argv[1])
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)
runner.main(sys.argv[2:])
`;

const FI_CORE = `
export const ProjectType = { EXPERIMENT: "EXPERIMENT" };
const span = () => ({ spanContext: () => ({ traceId: "0".repeat(32) }), end() {} });
export function register() {
  return {
    getTracer: () => ({ startActiveSpan: (_name, _opts, fn) => fn(span()) }),
    forceFlush: async () => {},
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

const ROWS_PATH = `/model-hub/develops/${FAKE.dataset_id}/get-dataset-table/`;
const RESULTS_PATH = `/model-hub/experiment-runs/${FAKE.run_id}/results/`;

/** The configured host: the registered routes, one of them answering a redirect. */
function fiAnswer(req, body, redirect, elsewhere) {
  const path = req.url.split("?")[0];
  if (redirect && req.method === redirect.method && path === redirect.path)
    return {
      status: redirect.status,
      headers: { Location: `${elsewhere}${path}?${QUERY}` },
      body: "",
    };
  const ok = (result) => ({
    status: 200,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ status: true, result }),
  });
  const ds = `/model-hub/datasets/${FAKE.dataset_id}/`;
  const columns = [{ id: "c1", name: "question" }];
  if (req.method === "GET" && path === ROWS_PATH)
    return ok({
      column_config: columns,
      table: FAKE.rows.map((rowId) => ({
        row_id: rowId,
        c1: { cell_value: "What is 2+2?" },
      })),
      metadata: { total_pages: 1 },
    });
  if (req.method === "GET" && path === `${ds}versions/resolve/`)
    return ok({ version: { id: FAKE.version_id } });
  if (req.method === "GET" && path === `${ds}versions/${FAKE.version_id}/`)
    return ok({
      version: {
        id: FAKE.version_id,
        metadata: { snapshot_format: "dataset-rows-v1", columns },
      },
      items: FAKE.rows.map((legacy_row, i) => ({
        legacy_row,
        example_id: FAKE.example_ids[i],
        input: { values: { c1: "What is 2+2?" } },
      })),
      has_more: false,
    });
  if (req.method === "POST" && path === "/model-hub/experiment-runs/") {
    const run = JSON.parse(body);
    return ok({ id: run.run_id, label: "#1", app_url: null, status: "draft" });
  }
  if (req.method === "POST" && path === RESULTS_PATH) {
    // experiment_run_api.py:274–291: run header and the accepted tries.
    const { items } = JSON.parse(body);
    return ok({ run: { id: FAKE.run_id }, items });
  }
  if (req.method === "POST" && path.endsWith("/record/"))
    // experiment_recording.py:126–135: run id and recorded flag.
    return ok({ run_id: FAKE.run_id, recorded: true, listed: true });
  return {
    status: 404,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ status: false, message: "no route" }),
  };
}

function listen(answer) {
  const seen = [];
  const server = createServer((req, res) => {
    let body = "";
    req.on("data", (chunk) => {
      body += chunk;
    });
    req.on("end", () => {
      seen.push({
        method: req.method,
        path: req.url.split("?")[0],
        apiKey: req.headers["x-api-key"],
        secretKey: req.headers["x-secret-key"],
        body,
      });
      const out = answer(req, body);
      res.writeHead(out.status, out.headers);
      res.end(out.body);
    });
  });
  return new Promise((done) => {
    server.listen(0, "127.0.0.1", () =>
      done({ server, seen, url: `http://127.0.0.1:${server.address().port}` }),
    );
  });
}

let dir;
let fi;
let elsewhere;
let redirect = null;

/** Runs one command without blocking the servers; resolves with its result. */
function run(command, args) {
  return new Promise((done, failed) => {
    const child = spawn(command, args, {
      cwd: dir,
      env: {
        PATH: process.env.PATH,
        FI_BASE_URL: fi.url,
        FI_API_KEY: API_KEY,
        FI_SECRET_KEY: SECRET_KEY,
      },
      stdio: ["ignore", "pipe", "pipe"],
    });
    let output = "";
    child.stdout.on("data", (chunk) => {
      output += chunk;
    });
    child.stderr.on("data", (chunk) => {
      output += chunk;
    });
    const timer = setTimeout(() => child.kill("SIGKILL"), 60000);
    child.on("error", failed);
    child.on("close", (code) => {
      clearTimeout(timer);
      done({ code, output });
    });
  });
}

const RUNNERS = {
  python: () =>
    run("python3", [
      "-I",
      join(dir, "driver.py"),
      join(dir, "run_and_upload.py"),
      "--agent",
      `${join(dir, "agent.py")}:target`,
    ]),
  typescript: () =>
    run(process.execPath, [
      "--experimental-strip-types",
      "--no-warnings",
      join(dir, "run_and_upload.ts"),
      "--agent",
      "src/agent.ts:target",
    ]),
};

beforeAll(async () => {
  dir = mkdtempSync(join(tmpdir(), "runner-redirect-"));
  const files = {
    "run_and_upload.py": traceUploadScript({
      entry: catalogEntry("custom_python"),
      ids: IDS,
    }),
    "driver.py": PY_DRIVER,
    "agent.py": PY_AGENT,
    "run_and_upload.ts": traceUploadScriptTs({
      entry: catalogEntry("custom_typescript"),
      ids: IDS,
    }),
    "package.json": JSON.stringify({ type: "module" }),
    "src/agent.ts": TS_AGENT,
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
  };
  Object.entries(files).forEach(([path, text]) => {
    mkdirSync(dirname(join(dir, path)), { recursive: true });
    writeFileSync(join(dir, path), text);
  });
  // the second address answers like the first would, so following it works
  elsewhere = await listen((req, body) => fiAnswer(req, body, null, ""));
  fi = await listen((req, body) =>
    fiAnswer(req, body, redirect, elsewhere.url),
  );
});
beforeEach(() => {
  fi.seen.length = 0;
  elsewhere.seen.length = 0;
  redirect = null;
});
afterAll(async () => {
  await Promise.all(
    [fi, elsewhere]
      .filter(Boolean)
      .map((s) => new Promise((done) => s.server.close(done))),
  );
  if (dir) rmSync(dir, { recursive: true, force: true });
});

const CASES = [
  { status: 307, method: "POST", path: RESULTS_PATH, what: "results upload" },
  { status: 302, method: "GET", path: ROWS_PATH, what: "rows read" },
];

describe.each(Object.keys(RUNNERS))(
  "the %s runner keeps the keys on FI_BASE_URL",
  (language) => {
    it("runs through with no redirect (the servers answer)", async () => {
      const done = await RUNNERS[language]();
      expect(done.code, done.output).toBe(0);
      expect(fi.seen.map((c) => c.path)).toContain(RESULTS_PATH);
      fi.seen.forEach((c) => {
        expect(c.apiKey).toBe(API_KEY);
        expect(c.secretKey).toBe(SECRET_KEY);
      });
      expect(elsewhere.seen).toEqual([]);
    }, 90000);

    it.each(CASES)(
      "a $status on the $what stops the run; the other port gets no request",
      async ({ status, method, path }) => {
        redirect = { status, method, path };
        const done = await RUNNERS[language]();
        // the configured host got the request, with the keys
        const asked = fi.seen.filter(
          (c) => c.method === method && c.path === path,
        );
        expect(asked).toHaveLength(1);
        expect(asked[0].apiKey).toBe(API_KEY);
        // the address it pointed to got nothing: no keys, no replayed body
        expect(elsewhere.seen).toEqual([]);
        expect(done.code).toBe(1);
        expect(done.output).toContain(
          path === RESULTS_PATH
            ? `run ${FAKE.run_id} did not acknowledge batch 1 of 1 (HTTP ${status}); nothing was recorded and no receipt was written\n`
            : `FI_BASE_URL answered ${status} with a redirect to ${elsewhere.url}; ` +
                "set FI_BASE_URL to the address it points to",
        );
        expect(done.output).not.toContain(API_KEY);
        expect(done.output).not.toContain(SECRET_KEY);
        expect(done.output).not.toContain(QUERY);
        expect(done.output).not.toContain("Traceback");
      },
      90000,
    );
  },
);
