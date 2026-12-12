// The generated harness runner reads its planned rows from the run header and
// the items read, and writes results through the run's results route and the
// record route: no other model-hub route. The route-shape tests use a fake
// `requests`; the redirect and receipt tests use real loopback HTTP servers.
import { execFileSync, spawnSync } from "node:child_process";
import {
  existsSync,
  mkdtempSync,
  readFileSync,
  rmSync,
  writeFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { afterAll, beforeAll, describe, expect, it } from "vitest";
import { catalogEntry } from "../catalog";
import { harnessScript } from "../snippets/harness";

const IDS = {
  datasetId: "d0000000-0000-4000-8000-000000000001",
  experimentId: "e0000000-0000-4000-8000-000000000002",
  runId: "a0000000-0000-4000-8000-000000000003",
};
const BASE = "http://127.0.0.1";
const VERSION_ID = "b0000000-0000-4000-8000-000000000005";
const EXAMPLES = {
  r1: "b0000000-0000-4000-8000-000000000011",
  r2: "b0000000-0000-4000-8000-000000000012",
};

const STUB_INSTRUMENTATION = `
for name, attrs in {
    "fi_instrumentation": {"register": None},
    "fi_instrumentation.fi_types": {"ProjectType": None},
    "opentelemetry": {"baggage": None, "context": None},
}.items():
    mod = types.ModuleType(name)
    for k, v in attrs.items():
        setattr(mod, k, v)
    sys.modules[name] = mod
`;

const DRIVER = `
import importlib.util, json, sys, types

path = sys.argv[1]
calls = []
examples = ${JSON.stringify(EXAMPLES)}
planned = [{"example_id": eid, "trial_number": 1} for eid in examples.values()]

class Reply:
    status_code = 200
    def __init__(self, body):
        self.body = body
    @property
    def content(self):
        return json.dumps(self.body).encode("utf-8")
    def json(self, **kwargs):
        return self.body
    def raise_for_status(self):
        pass

def answer(url):
    if url.endswith("/items/"):
        return {"result": {"run_id": url.split("/")[-3], "items": [
            {"example_id": examples["r1"], "trial_number": 1, "status": "failed"},
        ], "has_more": False, "total": 1}}
    if "/experiment-runs/" in url:
        return {"result": {"expected_items": planned, "plan_size": len(planned),
                           "dataset_version_id": "${VERSION_ID}"}}
    if "/versions/" in url:
        return {"result": {
            "version": {"id": "${VERSION_ID}",
                        "metadata": {"capture": "external-runner-v1", "column_order": []}},
            "items": [
                {"legacy_row": rid, "example_id": eid, "input": {}}
                for rid, eid in examples.items()
            ], "has_more": False,
        }}
    # views/develop_dataset.py:3824-3845; serializers/develop_dataset_contracts.py:364-367.
    return {"status": True, "result": {"table": [], "column_config": [],
                                        "metadata": {"total_pages": 0}}}

requests = types.ModuleType("requests")
def get(url, **kw):
    calls.append(["GET", url])
    return Reply(answer(url))
def post(url, **kw):
    body = kw["json"]
    calls.append(["POST", url, body])
    run_id = url.split("/")[-3]
    # views/experiment_run_api.py:274-291 and views/experiment_recording.py:121-131.
    result = ({"run": {"id": run_id}, "items": body["items"]} if url.endswith("/results/")
              else {"run_id": run_id, "recorded": True, "listed": True})
    return Reply({"status": True, "result": result})
requests.get, requests.post = get, post
sys.modules["requests"] = requests
${STUB_INSTRUMENTATION}
spec = importlib.util.spec_from_file_location("runner", path)
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)
runner.HEADERS = {"X-Api-Key": "k", "X-Secret-Key": "s"}

rows = [{"id": "r1"}, {"id": "r2"}, {"id": "r3"}]
results = [
    {"example_id": examples["r1"], "trial": 1, "output": "done", "error": None,
     "latency_ms": 12, "trace_id": "t1", "cost_usd": 0.1, "artifacts": []},
    {"example_id": examples["r2"], "trial": 1, "output": "", "error": "boom",
     "latency_ms": 7, "trace_id": "t2", "cost_usd": None, "artifacts": []},
]
`;

const ROUTE_DRIVER = `${DRIVER}
plan, examples_by_row, _ = runner.read_plan(runner.RUN_ID)
picked = {w: [row["id"] for row, _ in runner.pick_rows(
              rows, w, False, runner.RUN_ID, plan, examples_by_row)]
          for w in ("all", "failed", "new")}
before = len(calls)
runner.upload(results, runner.RUN_ID, dry_run=False)
print(json.dumps({"picked": picked, "calls": calls, "uploads": calls[before:]}))
`;

let dir;
let out;
beforeAll(() => {
  dir = mkdtempSync(join(tmpdir(), "harness-runner-"));
  const script = harnessScript({
    entry: catalogEntry("claude_code"),
    ids: IDS,
  }).replace(
    /os\.environ\.get\("FI_BASE_URL", "[^"]*"\)/,
    `os.environ.get("FI_BASE_URL", "${BASE}")`,
  );
  writeFileSync(join(dir, "runner.py"), script);
  writeFileSync(join(dir, "driver.py"), ROUTE_DRIVER);
  const printed = execFileSync(
    "python3",
    ["-I", join(dir, "driver.py"), join(dir, "runner.py")],
    { encoding: "utf8" },
  );
  out = JSON.parse(printed.trim().split("\n").pop());
});
afterAll(() => rmSync(dir, { recursive: true, force: true }));

const run = `${BASE}/model-hub/experiment-runs/${IDS.runId}/`;
const version = `${BASE}/model-hub/datasets/${IDS.datasetId}/versions/${VERSION_ID}/`;
const record = `${BASE}/model-hub/experiments/v2/${IDS.experimentId}/runs/${IDS.runId}/record/`;

describe("the Agent harness runner and the run's routes", () => {
  it("reads the planned rows from the run header, so unplanned rows never run", () => {
    expect(out.picked.all).toEqual(["r1", "r2"]);
    expect(out.calls).toContainEqual(["GET", run]);
  });

  it("reads failed and new rows from the items read of the run", () => {
    expect(out.picked.failed).toEqual(["r1"]);
    expect(out.picked.new).toEqual(["r2"]);
    expect(out.calls.map((c) => c[1])).toContain(`${run}items/`);
  });

  it("posts each try to the run's results route, then the record route", () => {
    const [results, recorded] = out.uploads;
    expect(results[0]).toBe("POST");
    expect(results[1]).toBe(`${run}results/`);
    expect(results[2].items).toEqual([
      expect.objectContaining({
        example_id: EXAMPLES.r1,
        trial_number: 1,
        status: "completed",
        output: "done",
        trace_id: "t1",
        latency_ms: 12,
        cost: 0.1,
      }),
      expect.objectContaining({
        example_id: EXAMPLES.r2,
        trial_number: 1,
        status: "failed",
        error: "boom",
      }),
    ]);
    results[2].items.forEach((item) =>
      expect(typeof item.receipt_key).toBe("string"),
    );
    expect(recorded.slice(0, 2)).toEqual(["POST", record]);
  });

  it("calls no route besides those", () => {
    const allowed = new Set([
      run,
      `${run}items/`,
      `${run}results/`,
      version,
      record,
      `${BASE}/model-hub/develops/${IDS.datasetId}/get-dataset-table/`,
    ]);
    out.calls.forEach((c) => expect(allowed.has(c[1]), c[1]).toBe(true));
    expect(out.calls).toContainEqual(["GET", version]);
  });
});

describe("the Agent harness runner acknowledges its upload", () => {
  const runId = "a0000000-0000-4000-8000-000000000004";

  function runHarness(mode, ...args) {
    const file = join(dir, mode);
    rmSync(file, { force: true });
    const driver = join(dir, "ack-driver.py");
    writeFileSync(
      driver,
      `${DRIVER}
import os
mode, run_id, ack_file = sys.argv[2:5]
os.environ["FI_UPLOADED_RUN_FILE"] = ack_file
provider = types.SimpleNamespace(
    get_tracer=lambda name: None, force_flush=lambda: None,
)
runner.register = lambda **kw: provider
runner.ProjectType = types.SimpleNamespace(EXPERIMENT="experiment")
if mode == "empty":
    planned.clear()
runner.fetch_rows = lambda live_inputs: [] if mode == "empty" else rows
runner.run_try = lambda tracer, row, *args: next(
    r for r in results if r["example_id"] == examples[row["id"]]
)
sys.argv = [path, "--run", run_id, *sys.argv[5:]]
try:
    runner.main()
finally:
    print(json.dumps(calls))
`,
    );
    const result = spawnSync(
      "python3",
      ["-I", driver, join(dir, "runner.py"), mode, runId, file, ...args],
      { encoding: "utf8" },
    );
    return {
      calls: JSON.parse(result.stdout.trim().split("\n").pop()),
      file,
      result,
    };
  }

  it("writes the id it uploaded rather than the runner's embedded id", () => {
    const { calls, file, result } = runHarness("success");
    expect(result.status, result.stderr).toBe(0);
    expect(calls).toContainEqual([
      "POST",
      record.replace(IDS.runId, runId),
      {},
    ]);
    expect(existsSync(file)).toBe(true);
    expect(readFileSync(file, "utf8")).toBe(`${runId}\n`);
  });

  it("does not record or acknowledge an empty run", () => {
    const { calls, file, result } = runHarness("empty");
    expect(result.status, result.stderr).toBe(0);
    expect(calls.filter(([method]) => method === "POST")).toEqual([]);
    expect(existsSync(file)).toBe(false);
  });

  it("fails a positive pass-rate threshold even when the run is empty", () => {
    const { calls, file, result } = runHarness("empty", "--fail-under", "0.85");
    expect(result.status, result.stderr).toBe(1);
    expect(result.stderr).toBe("pass rate 0.00 is below --fail-under 0.85\n");
    expect(calls.filter(([method]) => method === "POST")).toEqual([]);
    expect(existsSync(file)).toBe(false);
  });
});

const HTTP_PATHS = {
  "table read": `/model-hub/develops/${IDS.datasetId}/get-dataset-table/`,
  "run plan": new URL(run).pathname,
  "pinned version": new URL(version).pathname,
  "run items": new URL(`${run}items/`).pathname,
  results: new URL(`${run}results/`).pathname,
  record: new URL(record).pathname,
};
const HTTP_FLOW = [
  "table read",
  "run plan",
  "pinned version",
  "run items",
  "results",
  "record",
];

const HTTP_DRIVER = `
import importlib.util, json, os, sys, threading, types
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit
${STUB_INSTRUMENTATION}
path, ack_file, changed_route, status, with_location = sys.argv[1:]
status = int(status)
route_names = {v: k for k, v in ${JSON.stringify(HTTP_PATHS)}.items()}
row_id = "10000000-0000-4000-8000-000000000001"
example_id = "10000000-0000-4000-8000-000000000002"
run_id = "${IDS.runId}"
replies = {
    # views/develop_dataset.py:3824-3845; serializers/develop_dataset_contracts.py:355-367.
    "table read": {"table": [{"row_id": row_id, "order": 0}], "column_config": [],
                   "metadata": {"total_pages": 1}},
    "run plan": {"dataset_version_id": "${VERSION_ID}", "plan_size": 1,
                 "expected_items": [{"example_id": example_id, "trial_number": 1}]},
    "pinned version": {
        "version": {"id": "${VERSION_ID}", "metadata": {"snapshot_format": "dataset-rows-v1", "columns": []}},
        "items": [{"legacy_row": row_id, "example_id": example_id, "input": {"values": {}}}],
        "has_more": False,
    },
    "run items": {"run_id": run_id, "items": [], "has_more": False},
    # views/experiment_run_api.py:274-291 and views/experiment_recording.py:121-131.
    "results": {"run": {"id": run_id}, "items": [{"example_id": example_id, "trial_number": 1}]},
    "record": {"run_id": run_id, "recorded": True, "listed": True},
}
fi_headers = {"X-Api-Key": "fi-test-key", "X-Secret-Key": "fi-test-secret"}
calls, target_calls = [], []

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def handle_call(self):
        request = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        route_path = urlsplit(self.path).path
        route = route_names.get(route_path, route_path)
        at_target = self.server is target
        code = 200
        if at_target:
            target_calls.append(sum(name in self.headers for name in fi_headers))
        else:
            calls.append([self.command, route, all(self.headers.get(k) == v for k, v in fi_headers.items())])
            if route == changed_route:
                code = status
        body = json.dumps({"status": True, "result": replies.get(route, {})}).encode() if code == 200 else b""
        self.send_response(code)
        if not at_target and route == changed_route and with_location == "yes":
            self.send_header("Location", target_origin + route_path + "?test=ignored")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = handle_call

with (
    ThreadingHTTPServer(("127.0.0.1", 0), Handler) as source,
    ThreadingHTTPServer(("127.0.0.1", 0), Handler) as target,
):
    target_origin = f"http://127.0.0.1:{target.server_port}"
    for server in (source, target):
        threading.Thread(target=server.serve_forever, daemon=True).start()
    os.environ.update(FI_BASE_URL=f"http://127.0.0.1:{source.server_port}",
                      FI_UPLOADED_RUN_FILE=ack_file,
                      FI_API_KEY=fi_headers["X-Api-Key"], FI_SECRET_KEY=fi_headers["X-Secret-Key"],
                      NO_PROXY="127.0.0.1", no_proxy="127.0.0.1")
    spec = importlib.util.spec_from_file_location("runner", path)
    runner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runner)
    runner.register = lambda **kw: types.SimpleNamespace(
        get_tracer=lambda name: None, force_flush=lambda: None,
    )
    runner.ProjectType = types.SimpleNamespace(EXPERIMENT="experiment")
    runner.run_try = lambda tracer, row, trial, args, params, example_id: {
        "example_id": example_id, "trial": trial, "output": "done", "error": None,
        "latency_ms": 1, "trace_id": "t1", "cost_usd": None, "artifacts": [],
    }
    # An unseen try still writes to the original run and tests the same routes.
    sys.argv = [path, "--rows", "new"]
    try:
        runner.main()
    finally:
        print(json.dumps({"calls": calls, "targetRequests": len(target_calls),
                          "targetFiHeaders": sum(target_calls), "targetOrigin": target_origin}))
`;

describe("the Agent harness runner over HTTP", () => {
  function runHttp(changedRoute = "", status = 200, withLocation = false) {
    const file = join(dir, "http-receipt");
    rmSync(file, { force: true });
    const driver = join(dir, "http-driver.py");
    writeFileSync(driver, HTTP_DRIVER);
    const result = spawnSync(
      "python3",
      [
        "-I",
        driver,
        join(dir, "runner.py"),
        file,
        changedRoute,
        String(status),
        withLocation ? "yes" : "no",
      ],
      { encoding: "utf8", timeout: 4000 },
    );
    if (result.error) throw result.error;
    const { targetOrigin, ...observed } = JSON.parse(
      result.stdout.trim().split("\n").pop(),
    );
    return {
      targetOrigin,
      observed: {
        ...observed,
        exit: result.status,
        stderr: result.stderr,
        receipt: existsSync(file) ? readFileSync(file, "utf8") : null,
      },
    };
  }

  function callsThrough(route) {
    const end = route ? HTTP_FLOW.indexOf(route) + 1 : HTTP_FLOW.length;
    return HTTP_FLOW.slice(0, end).map((name) => [
      name === "results" || name === "record" ? "POST" : "GET",
      name,
      true,
    ]);
  }

  describe.each([302, 307])("HTTP %i", (code) => {
    it.each(Object.keys(HTTP_PATHS))("refuses a redirect at %s", (route) => {
      const { observed, targetOrigin } = runHttp(route, code, true);
      expect(observed, JSON.stringify(observed)).toEqual({
        calls: callsThrough(route),
        targetRequests: 0,
        targetFiHeaders: 0,
        exit: 1,
        stderr:
          route === "results"
            ? `run ${IDS.runId} did not acknowledge batch 1 of 1 (HTTP ${code}); nothing was recorded and no receipt was written\n`
            : route === "record"
              ? `run ${IDS.runId} was not confirmed as recorded (HTTP ${code}); no receipt was written\n`
              : `FI_BASE_URL answered ${code} with a redirect to ${targetOrigin}; set FI_BASE_URL to the address it points to\n`,
        receipt: null,
      });
    });
  });

  it("refuses a bare 307 on results before a record could acknowledge it", () => {
    const { observed } = runHttp("results", 307);
    expect(observed, JSON.stringify(observed)).toMatchObject({
      calls: callsThrough("results"),
      exit: 1,
      receipt: null,
    });
  });

  it.each(["results", "record"])(
    "does not acknowledge an informational response at %s",
    (route) => {
      const { observed } = runHttp(route, 103);
      expect(observed, JSON.stringify(observed)).toMatchObject({
        calls: callsThrough(route),
        exit: 1,
        receipt: null,
      });
    },
  );

  it("writes a receipt after results and record both succeed", () => {
    const { observed } = runHttp();
    expect(observed).toEqual({
      calls: callsThrough(),
      targetRequests: 0,
      targetFiHeaders: 0,
      exit: 0,
      stderr: "",
      receipt: `${IDS.runId}\n`,
    });
  });
});
