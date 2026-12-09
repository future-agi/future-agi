// The Your code runner (run_and_upload.py) is executed against a fake model-hub:
// a stand-in `requests` module answers every call from a small in-memory server
// and records it, so the requests below are the requests the file sends. The
// main scenario is also written to a fixture the backend replays against a real
// dataset (futureagi/model_hub/tests/fixtures/your_code_runner_requests.json).
// UPDATE_RUNNER_FIXTURE=1 rewrites that fixture instead of comparing with it.
import { execFileSync, spawnSync } from "node:child_process";
import {
  existsSync,
  mkdtempSync,
  readFileSync,
  rmSync,
  writeFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import { env } from "node:process";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { afterAll, beforeAll, describe, expect, it, vi } from "vitest";
import { API_SURFACE_CONTRACT } from "src/api/contracts/api-surface.generated";
import { catalogEntry } from "../catalog";
import { traceUploadScript } from "../snippets/python";

const FIXTURE = resolve(
  dirname(fileURLToPath(import.meta.url)),
  "../../../../../../futureagi/model_hub/tests/fixtures/your_code_runner_requests.json",
);
// the snapshot POST of a run whose row is missing from the latest version: the
// backend replays it to check the snapshot never becomes that latest version
const SNAPSHOT_FIXTURE = resolve(
  dirname(fileURLToPath(import.meta.url)),
  "../../../../../../futureagi/model_hub/tests/fixtures/your_code_runner_snapshot_request.json",
);
// what the version resolvers skip: a snapshot made for a run, not saved by a person
const SNAPSHOT_METADATA = {
  capture: "external-runner-v1",
  column_order: ["question"],
};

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
};
// the version a snapshot POST answers with (not part of the fixture)
const SNAPSHOT_VERSION = "f0000000-0000-4000-8000-000000000105";
// an earlier run that --rows failed / new reads
const EARLIER_RUN = "a0000000-0000-4000-8000-000000000199";
// its header (GET experiment-runs/<id>/): the dataset and version it ran on
const EARLIER_ON_VERSION = {
  id: EARLIER_RUN,
  dataset_id: FAKE.dataset_id,
  dataset_version_id: FAKE.version_id,
  status: "partial",
};
const QUESTIONS = ["What is 2+2?", "Capital of France?"];
const BASE = "http://fi.test";
const COLLECTOR = "http://collector.test:4318";

const IDS = {
  datasetId: FAKE.dataset_id,
  datasetName: "Runner execution",
  experimentId: FAKE.experiment_id,
  runId: FAKE.run_id,
  runLabel: "#1",
  inputColumn: "question",
  tries: 1,
  agentName: "my_agent",
};

const AGENT = `
SCORES = {"exact_match": "pass_fail"}


def target(row):
    return {"answer": "4" if row["question"] == "What is 2+2?" else "Paris"}


def score(row, output):
    return {"exact_match": row["question"] == "What is 2+2?"}
`;
const AGENT_NO_SCORES = `
def target(row):
    return {"answer": "4"}
`;
const AGENT_BAD_SCORE = `
SCORES = {"exact_match": "pass_fail"}


def target(row):
    return {"answer": "4"}


def score(row, output):
    if row["question"] != "What is 2+2?":
        raise KeyError("expected")
    return {"exact_match": True}
`;
// writes each call to called.txt, so a test can see that no row ran
const AGENT_COUNTING = `
def target(row):
    with open("called.txt", "a", encoding="utf-8") as f:
        f.write(row["question"] + "\\n")
    return {"answer": "4"}
`;
// the first try answers over the route's 256 KiB field cap, the rest just under
const AGENT_LARGE = `
CALLS = []


def target(row):
    CALLS.append(row["id"])
    return {"answer": "x" * (300_000 if len(CALLS) == 1 else 240_000)}
`;
const EXIT_REPLAYED = `run ${FAKE.run_id} already has results (completed); omit --run for a new run, or pass --rows failed --run ${FAKE.run_id} to retry its failed rows`;

// Loads the runner with stand-ins for requests, fi_instrumentation and
// opentelemetry, runs main(argv) and writes what it sent to a JSON file.
const DRIVER = `
import importlib.util, io, json, os, sys, types, contextlib
from urllib.parse import urlsplit, urlunsplit

runner_path, scenario_path, out_path = sys.argv[1:4]
scenario = json.load(open(scenario_path))
F = scenario["fake"]
os.environ["FI_BASE_URL"] = scenario["base"]
if scenario["traces_url"]:
    os.environ["FI_TRACES_URL"] = scenario["traces_url"]
else:
    os.environ.pop("FI_TRACES_URL", None)
calls, sizes, spans, trace_exports = [], [], [], []
accepted_tries = 0
versions, metadata = {}, scenario["version_metadata"]
if scenario["version"] != "none":
    known = len(F["rows"]) if scenario["version"] == "all" else 1
    versions[F["version_id"]] = [
        {"legacy_row": rid, "example_id": example_id, "input": {"values": values}}
        for rid, example_id, question in zip(
            F["rows"][:known], F["example_ids"], scenario["saved_questions"]
        )
        for values in [{"c1": question, **(
            {"c2": f"column-{rid}"} if scenario["id_column"] else {}
        )}]
    ]
versions.update(scenario["extra_versions"])
saved_columns = [{"id": "c1", "name": "question"}]
if scenario["id_column"]:  # a dataset column that is itself named "id"
    saved_columns.append({"id": "c2", "name": "id"})
saved_metadata = {"snapshot_format": "dataset-rows-v1", "columns": saved_columns}

class Reply:
    def __init__(self, body, status_code=200):
        self.body, self.status_code = body, status_code
    @property
    def content(self):
        return json.dumps(self.body).encode("utf-8")
    def json(self, **kwargs):
        return self.body
    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

class RawReply(Reply):
    @property
    def content(self):
        return self.body.encode("utf-8")
    def json(self, **kwargs):
        return json.loads(self.body, **kwargs)

def ok(result, code=200):
    return Reply({"status": True, "result": result}, code)

def route(method, path, params, body):
    global accepted_tries
    hub = "/model-hub/"
    ds = f"{hub}datasets/{F['dataset_id']}/"
    if method == "GET" and path == f"{hub}develops/{F['dataset_id']}/get-dataset-table/":
        columns = scenario["live_columns"] or saved_columns
        pages = scenario["live_pages"] or [[
            {"row_id": rid, "c1": {"cell_value": q},
             "c2": {"cell_value": f"column-{rid}"}}
            for rid, q in zip(F["rows"], scenario["questions"])
        ]]
        return ok({
            "column_config": columns,
            "table": pages[params["current_page_index"]],
            "metadata": {"total_pages": len(pages)},
        })
    if method == "GET" and path == f"{ds}versions/resolve/":
        latest = scenario["latest"] or F["version_id"]
        if latest not in versions:
            return Reply({"status": False, "result": "not found"}, 404)
        return ok({"version": {"id": latest}})
    if method == "POST" and path == f"{ds}versions/":
        items = []
        for item in body["items"]:
            i = F["rows"].index(item["legacy_row_id"])
            items.append({"legacy_row": item["legacy_row_id"],
                          "example_id": scenario["snapshot_example_ids"][i],
                          "input": item["input"]})
        versions[scenario["snapshot_version"]] = items
        metadata[scenario["snapshot_version"]] = body["metadata"]
        return ok({"id": scenario["snapshot_version"]}, 201)
    for vid, items in versions.items():
        if method == "GET" and path == f"{ds}versions/{vid}/":
            start = params["offset"]
            page = items[start:start + params["limit"]]
            version_metadata = metadata.get(vid, saved_metadata)
            return ok({"version": {"id": vid, "metadata": version_metadata}, "items": page,
                       "has_more": start + len(page) < len(items)})
    if method == "POST" and path == f"{ds}external-metrics/":
        return ok({"metric_id": F["metric_id"],
                   "evaluator_version_id": F["evaluator_version_id"]})
    if method == "POST" and path == f"{hub}experiment-runs/":
        if scenario["create_code"] != 200:
            return Reply({"status": False, "message": "not found"},
                         scenario["create_code"])
        return ok({"id": body["run_id"], "label": "#1", "app_url": None,
                   "status": scenario["create_status"]})
    run = scenario["earlier_run"]
    if method == "GET" and run and path == f"{hub}experiment-runs/{run['id']}/":
        if "raw_body" in run:
            return RawReply(run["raw_body"], run.get("code", 200))
        if run.get("code"):
            return Reply({"status": False, "message": "refused"}, run["code"])
        return ok(run.get("result", run))
    if method == "GET" and path.endswith("/items/"):
        return ok({"run_id": path.split("/")[-3],
                   "items": scenario["earlier_items"], "has_more": False})
    if method == "POST" and path.endswith("/results/"):
        if scenario["results_code"] != 200:
            message = "terminal run item cannot be overwritten"
            return Reply({"status": False, "message": message},
                         scenario["results_code"])
        if scenario["enforce_result_limits"]:
            for item in body["items"]:
                canonical = json.dumps(item, ensure_ascii=True, sort_keys=True,
                                       separators=(",", ":")).encode("ascii")
                if len(canonical) > 1_048_576 or any(
                    len(ref.get("explanation", "")) > 16_384
                    for ref in item["score_refs"]
                ):
                    return Reply({"status": False, "message": "item over limit"}, 400)
        accepted_tries += len(body["items"])
        # experiment_run_api.py:274–291: run header and the accepted tries.
        return ok({"run": {"id": path.split("/")[-3]}, "items": [
            {key: item[key] for key in ("example_id", "trial_number")}
            for item in body["items"]
        ]})
    if method == "POST" and path.endswith("/record/"):
        # experiment_recording.py:126–135: run id and recorded flag.
        return ok({"run_id": path.split("/")[-3], "recorded": True, "listed": True})
    return Reply({"status": False}, 404)

def send(method, url, **kw):
    path, params, body = url[len(scenario["base"]):], kw.get("params"), kw.get("json")
    calls.append({"method": method, "path": path,
                  "params": dict(params) if params is not None else None,
                  "json": json.loads(json.dumps(body))})
    sizes.append(len(json.dumps(body)) if body is not None else 0)  # wire bytes
    return route(method, path, params, body)

requests = types.ModuleType("requests")
requests.get = lambda url, **kw: send("GET", url, **kw)
requests.post = lambda url, **kw: send("POST", url, **kw)
sys.modules["requests"] = requests

class Tracer:
    @contextlib.contextmanager
    def start_as_current_span(self, name, attributes=None):
        spans.append(attributes)
        yield types.SimpleNamespace(get_span_context=lambda: types.SimpleNamespace(trace_id=0xABC))
class NoOpTracer:
    @contextlib.contextmanager
    def start_as_current_span(self, name, attributes=None):
        yield types.SimpleNamespace(get_span_context=lambda: types.SimpleNamespace(trace_id=0))
class Provider:
    def __init__(self, endpoint):
        self.endpoint = endpoint
    def get_tracer(self, name):
        return Tracer()
    def force_flush(self):
        trace_exports.append(self.endpoint)
        if self.endpoint.startswith(scenario["base"] + "/"):
            print("Span export failed: 404", file=sys.stderr)

def register(**kwargs):
    # The Python SDK picks its own origin from env and always uses this path.
    traces_url = None if scenario["legacy_sdk"] else os.environ.get("FI_TRACES_URL")
    parts = urlsplit(traces_url or os.environ["FI_BASE_URL"])
    return Provider(urlunsplit(parts._replace(path="/tracer/v1/traces")))

def module(name, **attrs):
    mod = types.ModuleType(name)
    for k, v in attrs.items():
        setattr(mod, k, v)
    sys.modules[name] = mod
    return mod

module("fi_instrumentation", register=register)
module("fi_instrumentation.fi_types",
       ProjectType=types.SimpleNamespace(EXPERIMENT="experiment"))
module(
    "opentelemetry",
    trace=types.SimpleNamespace(NoOpTracer=NoOpTracer),
    baggage=types.SimpleNamespace(
        set_baggage=lambda k, v, context=None: {**(context or {}), k: v}),
    context=types.SimpleNamespace(attach=lambda ctx: 1,
                                  detach=lambda token: None),
)

spec = importlib.util.spec_from_file_location("runner", runner_path)
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)
runner.FI_BASE_URL = scenario["base"]
runner.HEADERS = scenario["headers"]
if scenario["enforce_result_limits"]:
    runner.time = types.SimpleNamespace(time=lambda: 0)  # stable item size
printed, code = io.StringIO(), None
try:
    with contextlib.redirect_stdout(printed):
        runner.main(scenario["argv"])
except SystemExit as exc:
    code = exc.code
    if scenario["observe_process"]:
        raise
finally:
    with open(out_path, "w") as out:
        json.dump({"calls": calls, "sizes": sizes, "spans": spans,
                   "trace_exports": trace_exports, "shell_api_base": os.environ.get("FI_BASE_URL"),
                   "accepted_tries": accepted_tries, "printed": printed.getvalue(),
                   "exit": code if code is None or isinstance(code, int) else str(code),
                   "run_id": runner.RUN_ID}, out)
`;

let dir;
let n = 0;

/** Run the generated runner; observeProcess also returns its status and stderr. */
function runScenario({
  argv = [],
  agent = AGENT,
  version = "all",
  earlierItems = [],
  headers = { "X-Api-Key": "k", "X-Secret-Key": "s" },
  sampleRows = null,
  runner = "runner.py",
  idColumn = false,
  createStatus = "draft",
  createCode = 200,
  resultsCode = 200,
  enforceResultLimits = false,
  observeProcess = false,
  observeReceipt = false,
  fake = FAKE,
  questions = QUESTIONS,
  savedQuestions = questions,
  liveColumns = null,
  livePages = null,
  latest = null,
  extraVersions = {},
  versionMetadata = {},
  snapshotExampleIds = fake.example_ids,
  earlierRun = EARLIER_ON_VERSION,
  tracesUrl = COLLECTOR,
  legacySdk = false,
} = {}) {
  n += 1;
  const here = join(dir, `s${n}`);
  execFileSync("mkdir", ["-p", here]);
  writeFileSync(join(here, "agent.py"), agent);
  if (sampleRows)
    writeFileSync(
      join(here, "sample_rows.jsonl"),
      sampleRows.map((r) => JSON.stringify(r)).join("\n"),
    );
  const scenario = {
    fake,
    base: BASE,
    traces_url: tracesUrl,
    legacy_sdk: legacySdk,
    headers,
    version,
    latest,
    extra_versions: extraVersions,
    version_metadata: versionMetadata,
    earlier_run: earlierRun,
    questions,
    saved_questions: savedQuestions,
    live_columns: liveColumns,
    live_pages: livePages,
    snapshot_version: SNAPSHOT_VERSION,
    snapshot_example_ids: snapshotExampleIds,
    earlier_items: earlierItems,
    id_column: idColumn,
    create_status: createStatus,
    create_code: createCode,
    results_code: resultsCode,
    enforce_result_limits: enforceResultLimits,
    observe_process: observeProcess,
    argv: ["--agent", `${join(here, "agent.py")}:target`, ...argv],
  };
  writeFileSync(join(here, "scenario.json"), JSON.stringify(scenario));
  const args = [
    "-I",
    join(dir, "driver.py"),
    join(dir, runner),
    join(here, "scenario.json"),
    join(here, "out.json"),
  ];
  const receiptPath = join(here, "receipt");
  const options = {
    cwd: here,
    encoding: "utf8",
    ...(observeReceipt
      ? { env: { ...env, FI_UPLOADED_RUN_FILE: receiptPath } }
      : {}),
  };
  let processResult;
  if (observeProcess) {
    processResult = spawnSync("python3", args, options);
    if (processResult.error) throw processResult.error;
  } else {
    execFileSync("python3", args, options);
  }
  return {
    ...JSON.parse(readFileSync(join(here, "out.json"), "utf8")),
    here,
    receiptPath,
    status: processResult?.status,
    stderr: processResult?.stderr,
  };
}

/** Latency, trace ids and the clock vary per run: pin them. */
function normalised(calls) {
  return calls.map((c) => {
    const call = JSON.parse(JSON.stringify(c));
    if (call.params?.as_of) call.params.as_of = "2026-01-01T00:00:00+00:00";
    (call.json?.items ?? []).forEach((item) => {
      if ("latency_ms" in item) item.latency_ms = 0;
      if ("trace_id" in item) item.trace_id = "0".repeat(32);
    });
    return call;
  });
}

const registeredRoutes = Object.values(API_SURFACE_CONTRACT.groups).flatMap(
  (group) =>
    Object.entries(group).map(([path, methods]) => ({
      re: new RegExp(`^${path.replace(/\{[^}]+\}/g, "[^/]+")}$`),
      methods: methods.map((m) => m.toUpperCase()),
    })),
);
const isRegistered = (method, path) =>
  registeredRoutes.some((r) => r.re.test(path) && r.methods.includes(method));

const post = (calls, tail) =>
  calls.filter((c) => c.method === "POST" && c.path.endsWith(tail));

let main;
beforeAll(() => {
  dir = mkdtempSync(join(tmpdir(), "your-code-runner-"));
  writeFileSync(
    join(dir, "runner.py"),
    traceUploadScript({ entry: catalogEntry("custom_python"), ids: IDS }),
  );
  // the same file with no run id in it: the runner makes its own
  writeFileSync(
    join(dir, "runner_no_run.py"),
    traceUploadScript({
      entry: catalogEntry("custom_python"),
      ids: { ...IDS, runId: "" },
    }),
  );
  // the install published its trace collector address: baked in as the default
  writeFileSync(
    join(dir, "runner_collector.py"),
    traceUploadScript({
      entry: catalogEntry("custom_python"),
      ids: { ...IDS, collectorUrl: COLLECTOR },
    }),
  );
  writeFileSync(
    join(dir, "runner_other_collector.py"),
    traceUploadScript({
      entry: catalogEntry("custom_python"),
      ids: { ...IDS, collectorUrl: "http://other.test:4318" },
    }),
  );
  writeFileSync(join(dir, "driver.py"), DRIVER);
  main = runScenario();
});
afterAll(() => rmSync(dir, { recursive: true, force: true }));

describe("run_and_upload.py against a fake model-hub", () => {
  it("uploads a passing run without trying to export spans to the upload API", () => {
    const out = runScenario({
      argv: ["--limit", "1", "--trials", "2"],
      tracesUrl: "",
      observeProcess: true,
    });
    expect(out.trace_exports).toEqual([]);
    expect(out.stderr).not.toContain("404");
    expect(out.status).toBe(0);
    expect(out.printed.match(/Skipping span export:[^\n]*/g)).toEqual([
      "Skipping span export: to export spans, set FI_TRACES_URL to your trace collector's URL (http://localhost:4318 on a local install).",
    ]);
    expect(out.printed).toContain("pass rate 1.00");
    const [results] = post(out.calls, "/results/");
    expect(results.json.items.map(({ trace_id }) => trace_id)).toEqual([
      null,
      null,
    ]);
  });

  it.each([false, true])(
    "routes spans to the configured collector, keeping the upload API (legacy SDK: %s)",
    (legacySdk) => {
      const out = runScenario({ legacySdk, observeProcess: true });
      expect(out.trace_exports).toEqual([`${COLLECTOR}/tracer/v1/traces`]);
      expect(out.stderr).not.toContain("404");
      expect(out.shell_api_base).toBe(BASE);
      expect(out.status).toBe(0);
      expect(post(out.calls, "/results/")).toHaveLength(1);
    },
  );

  it.each([false, true])(
    "sends spans to the install's collector when FI_TRACES_URL is unset (legacy SDK: %s)",
    (legacySdk) => {
      const out = runScenario({
        runner: "runner_collector.py",
        tracesUrl: "",
        legacySdk,
        observeProcess: true,
      });
      expect(out.trace_exports).toEqual([`${COLLECTOR}/tracer/v1/traces`]);
      expect(out.printed).not.toContain("Skipping span export");
      expect(out.stderr).not.toContain("404");
      expect(out.shell_api_base).toBe(BASE);
      expect(out.status).toBe(0);
    },
  );

  it("lets FI_TRACES_URL override the install's collector URL", () => {
    const out = runScenario({
      runner: "runner_other_collector.py",
      observeProcess: true,
    });
    expect(out.trace_exports).toEqual([`${COLLECTOR}/tracer/v1/traces`]);
    expect(out.status).toBe(0);
  });

  it("never exports spans to the upload API's /tracer/v1/traces", () => {
    ["runner.py", "runner_collector.py"].forEach((runner) => {
      const out = runScenario({ runner, tracesUrl: "", legacySdk: true });
      expect(out.trace_exports).not.toContain(`${BASE}/tracer/v1/traces`);
    });
  });

  it("sends the registered external-run sequence, in order", () => {
    expect(main.exit).toBe(null);
    const hub = "/model-hub";
    const ds = `${hub}/datasets/${FAKE.dataset_id}`;
    expect(main.calls.map((c) => `${c.method} ${c.path}`)).toEqual([
      `GET ${hub}/develops/${FAKE.dataset_id}/get-dataset-table/`,
      `GET ${ds}/versions/resolve/`,
      `GET ${ds}/versions/${FAKE.version_id}/`,
      `POST ${ds}/external-metrics/`,
      `POST ${hub}/experiment-runs/`,
      `POST ${hub}/experiment-runs/${FAKE.run_id}/results/`,
      `POST ${hub}/experiments/v2/${FAKE.experiment_id}/runs/${FAKE.run_id}/record/`,
    ]);
    main.calls.forEach((c) =>
      expect(isRegistered(c.method, c.path), `${c.method} ${c.path}`).toBe(
        true,
      ),
    );
    expect(main.calls[1].params.as_of).toMatch(
      /^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?\+00:00$/,
    );
    expect(main.calls[2].params).toEqual({ limit: 500, offset: 0 });
    expect(main.calls[6].json).toEqual({});
  });

  it("creates the run with exactly the create fields and the pinned metric", () => {
    const [create] = post(main.calls, "/experiment-runs/");
    expect(Object.keys(create.json).sort()).toEqual(
      [
        "dataset_version_id",
        "evaluator_metric_ids",
        "expected_items",
        "experiment_id",
        "metadata",
        "model_config",
        "run_id",
      ].sort(),
    );
    expect(create.json).toEqual({
      run_id: FAKE.run_id,
      dataset_version_id: FAKE.version_id,
      expected_items: FAKE.example_ids.map((e) => ({
        example_id: e,
        trial_number: 1,
      })),
      experiment_id: FAKE.experiment_id,
      evaluator_metric_ids: [FAKE.metric_id],
      model_config: {},
      metadata: { runner: "run_and_upload.py", label: "#1" },
    });
    const [metric] = post(main.calls, "/external-metrics/");
    expect(metric.json).toEqual({
      name: "exact_match",
      output_type: "pass_fail",
      higher_is_better: true,
      source_hash: expect.stringMatching(/^[0-9a-f]{64}$/),
    });
  });

  it("uploads each try under its example id with a receipt and score_refs", () => {
    const [results] = post(main.calls, "/results/");
    expect(Object.keys(results.json)).toEqual(["items"]);
    const pair = {
      metric_id: FAKE.metric_id,
      evaluator_version_id: FAKE.evaluator_version_id,
      status: "assessed",
    };
    expect(results.json.items).toEqual([
      {
        example_id: FAKE.example_ids[0],
        trial_number: 1,
        receipt_key: `${FAKE.example_ids[0]}:1`,
        status: "completed",
        output: { answer: "4" },
        error: null,
        trace_id: expect.stringMatching(/^[0-9a-f]{32}$/),
        latency_ms: expect.any(Number),
        cost: null,
        score_refs: [{ ...pair, value: 1.0 }],
      },
      {
        example_id: FAKE.example_ids[1],
        trial_number: 1,
        receipt_key: `${FAKE.example_ids[1]}:1`,
        status: "completed",
        output: { answer: "Paris" },
        error: null,
        trace_id: expect.stringMatching(/^[0-9a-f]{32}$/),
        latency_ms: expect.any(Number),
        cost: null,
        score_refs: [{ ...pair, value: 0.0 }],
      },
    ]);
    const sent = JSON.stringify(main.calls);
    expect(sent).not.toMatch(/"results"|"complete"/);
    FAKE.rows.forEach((rowId) => expect(sent).not.toContain(rowId));
    expect(main.printed).toContain(`run ${FAKE.run_id} · #1`);
    expect(main.printed).toContain("pass rate 0.50");
  });

  it("matches the shared fixture the backend replays", () => {
    const requests = normalised(main.calls);
    if (env.UPDATE_RUNNER_FIXTURE === "1") {
      const fixture = {
        note: "What the generated run_and_upload.py sends, in order, for the ids below (2 rows, trials 1, SCORES exact_match). Written by frontend/src/sections/common/RunSources/__tests__/runnerUpload.execution.test.js with UPDATE_RUNNER_FIXTURE=1; latency_ms, trace_id and as_of are normalised.",
        ids: FAKE,
        columns: ["question"],
        requests,
      };
      writeFileSync(FIXTURE, `${JSON.stringify(fixture, null, 2)}\n`);
    }
    expect(existsSync(FIXTURE), FIXTURE).toBe(true);
    const fixture = JSON.parse(readFileSync(FIXTURE, "utf8"));
    expect(fixture.ids).toEqual(FAKE);
    expect(fixture.columns).toEqual(["question"]);
    expect(requests).toEqual(fixture.requests);
  });

  it("--rows failed reads the earlier run's items and plans a new run of those rows", () => {
    const out = runScenario({
      argv: ["--rows", "failed", "--run", EARLIER_RUN],
      earlierItems: [
        {
          example_id: FAKE.example_ids[0],
          trial_number: 1,
          status: "completed",
        },
        { example_id: FAKE.example_ids[1], trial_number: 1, status: "failed" },
      ],
    });
    expect(out.exit).toBe(null);
    const items = out.calls.find((c) => c.path.endsWith("/items/"));
    expect(items.method).toBe("GET");
    expect(items.path).toBe(`/model-hub/experiment-runs/${EARLIER_RUN}/items/`);
    expect(items.params).toEqual({ limit: 500, offset: 0, max_value_bytes: 0 });
    const [create] = post(out.calls, "/experiment-runs/");
    expect(out.run_id).not.toBe(EARLIER_RUN);
    expect(out.run_id).toMatch(
      /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/,
    );
    expect(create.json.run_id).toBe(out.run_id);
    expect(create.json.expected_items).toEqual([
      { example_id: FAKE.example_ids[1], trial_number: 1 },
    ]);
    const [results] = post(out.calls, "/results/");
    expect(results.path).toBe(
      `/model-hub/experiment-runs/${out.run_id}/results/`,
    );
    expect(results.json.items.map((i) => i.example_id)).toEqual([
      FAKE.example_ids[1],
    ]);
    expect(out.printed).toContain(
      `retrying 1 rows of run ${EARLIER_RUN} as run ${out.run_id}`,
    );
  });

  it("--rows failed with no run id stops with a plain message", () => {
    const out = runScenario({
      argv: ["--rows", "failed"],
      runner: "runner_no_run.py",
    });
    expect(out.exit).toBe("--rows failed needs --run <earlier run id>");
    expect(out.calls.filter((c) => c.method === "POST")).toEqual([]);
  });

  it("a file with no run id creates its run under a fresh uuid4", () => {
    const out = runScenario({ runner: "runner_no_run.py" });
    expect(out.exit).toBe(null);
    expect(out.run_id).toMatch(
      /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/,
    );
    const [create] = post(out.calls, "/experiment-runs/");
    expect(create.json.run_id).toBe(out.run_id);
    expect(post(out.calls, "/results/")[0].path).toBe(
      `/model-hub/experiment-runs/${out.run_id}/results/`,
    );
  });

  it("rows missing from the version are saved as a snapshot version first", () => {
    const out = runScenario({ version: "one" });
    const ds = `/model-hub/datasets/${FAKE.dataset_id}`;
    const [snapshot] = post(out.calls, `${ds}/versions/`);
    expect(snapshot.json).toEqual({
      items: FAKE.rows.map((rowId, i) => ({
        input: { question: QUESTIONS[i] },
        legacy_row_id: rowId,
      })),
      parent_version_id: FAKE.version_id,
      description: "run_and_upload.py snapshot",
      metadata: SNAPSHOT_METADATA,
    });
    expect(out.calls.map((c) => `${c.method} ${c.path}`)).toContain(
      `GET ${ds}/versions/${SNAPSHOT_VERSION}/`,
    );
    const [create] = post(out.calls, "/experiment-runs/");
    expect(create.json.dataset_version_id).toBe(SNAPSHOT_VERSION);
    expect(out.printed).toMatch(/snapshot version/);
  });

  it("a one-row snapshot is tagged as a run capture and matches the fixture the backend replays", () => {
    // the version holds row 1 only; the run picks row 2, so row 2 is saved alone
    const out = runScenario({ version: "one", argv: ["--rows", FAKE.rows[1]] });
    expect(out.exit).toBe(null);
    const ds = `/model-hub/datasets/${FAKE.dataset_id}`;
    const snapshots = post(out.calls, `${ds}/versions/`);
    expect(snapshots).toHaveLength(1);
    const [request] = normalised(snapshots);
    if (env.UPDATE_RUNNER_FIXTURE === "1") {
      const fixture = {
        note: "The snapshot version run_and_upload.py saves when its row is missing from the dataset's latest version (that version holds row 1; the run picks row 2 with --rows). Written by frontend/src/sections/common/RunSources/__tests__/runnerUpload.execution.test.js with UPDATE_RUNNER_FIXTURE=1.",
        ids: {
          dataset_id: FAKE.dataset_id,
          version_id: FAKE.version_id,
          rows: FAKE.rows,
        },
        request,
      };
      writeFileSync(SNAPSHOT_FIXTURE, `${JSON.stringify(fixture, null, 2)}\n`);
    }
    expect(request.json.items).toEqual([
      { input: { question: QUESTIONS[1] }, legacy_row_id: FAKE.rows[1] },
    ]);
    expect(request.json.metadata).toEqual(SNAPSHOT_METADATA);
    expect(existsSync(SNAPSHOT_FIXTURE), SNAPSHOT_FIXTURE).toBe(true);
    const fixture = JSON.parse(readFileSync(SNAPSHOT_FIXTURE, "utf8"));
    expect(fixture.ids.rows).toEqual(FAKE.rows);
    expect(request).toEqual(fixture.request);
  });

  it("a dataset with no version yet gets a snapshot with no parent", () => {
    const out = runScenario({ version: "none" });
    const [snapshot] = post(
      out.calls,
      `/datasets/${FAKE.dataset_id}/versions/`,
    );
    expect(snapshot.json).not.toHaveProperty("parent_version_id");
    expect(snapshot.json.items).toHaveLength(2);
    const [create] = post(out.calls, "/experiment-runs/");
    expect(create.json.dataset_version_id).toBe(SNAPSHOT_VERSION);
  });

  it("without SCORES there is no metrics call and no metric on the run", () => {
    const out = runScenario({ agent: AGENT_NO_SCORES });
    expect(out.calls.some((c) => c.path.includes("external-metrics"))).toBe(
      false,
    );
    const [create] = post(out.calls, "/experiment-runs/");
    expect(create.json.evaluator_metric_ids).toEqual([]);
    const [results] = post(out.calls, "/results/");
    results.json.items.forEach((item) => expect(item.score_refs).toEqual([]));
  });

  it("a score() that raises becomes an error score_ref on that row only", () => {
    const out = runScenario({ agent: AGENT_BAD_SCORE });
    const [results] = post(out.calls, "/results/");
    const [first, second] = results.json.items;
    expect(first.score_refs).toEqual([
      expect.objectContaining({ status: "assessed", value: 1.0 }),
    ]);
    expect(second.status).toBe("completed");
    expect(second.score_refs).toEqual([
      {
        metric_id: FAKE.metric_id,
        evaluator_version_id: FAKE.evaluator_version_id,
        status: "error",
        explanation: "KeyError: 'expected'",
      },
    ]);
  });

  it("--dry-run sends nothing and prints the requests it would send", () => {
    const out = runScenario({
      argv: ["--dry-run"],
      headers: { "X-Api-Key": "", "X-Secret-Key": "" },
      sampleRows: [
        { id: "sample-1", question: QUESTIONS[0] },
        { id: "sample-2", question: QUESTIONS[1] },
      ],
    });
    expect(out.exit).toBe(null);
    expect(out.calls).toEqual([]);
    const runs = `${BASE}/model-hub/experiment-runs/`;
    expect(out.printed).toContain(`[dry-run] POST ${runs}\n`);
    expect(out.printed).toContain(
      `[dry-run] POST ${runs}${FAKE.run_id}/results/`,
    );
    expect(out.printed).toContain(
      `[dry-run] POST ${BASE}/model-hub/experiments/v2/${FAKE.experiment_id}/runs/${FAKE.run_id}/record/`,
    );
    expect(out.printed).toContain('"dataset_version_id": "dry-run"');
    expect(out.printed).toContain('"example_id": "sample-1"');
  });

  it("a replayed run that already has results stops before any row runs", () => {
    const out = runScenario({
      agent: AGENT_COUNTING,
      createStatus: "completed",
    });
    expect(out.exit).toBe(EXIT_REPLAYED);
    expect(existsSync(join(out.here, "called.txt"))).toBe(false);
    expect(post(out.calls, "/results/")).toEqual([]);
    expect(post(out.calls, "/record/")).toEqual([]);
  });

  it("a run still in draft on replay runs its rows as usual", () => {
    const out = runScenario({ agent: AGENT_COUNTING, createStatus: "draft" });
    expect(out.exit).toBe(null);
    expect(readFileSync(join(out.here, "called.txt"), "utf8")).toBe(
      `${QUESTIONS.join("\n")}\n`,
    );
  });

  it("a 409 from the results route stops with a plain message naming the run", () => {
    const out = runScenario({ resultsCode: 409 });
    expect(out.exit).toBe(
      `run ${FAKE.run_id} did not take batch 1 of 1: terminal run item cannot be overwritten; omit --run for a new run, or pass --rows failed --run ${FAKE.run_id} to retry its failed rows`,
    );
    expect(post(out.calls, "/record/")).toEqual([]);
  });

  it("a 404 on create stops with a plain message about the keys", () => {
    const out = runScenario({ agent: AGENT_COUNTING, createCode: 404 });
    expect(out.exit).toBe(
      "the dataset version or experiment was not found for these keys (check FI_BASE_URL and the keys' workspace)",
    );
    expect(existsSync(join(out.here, "called.txt"))).toBe(false);
    expect(post(out.calls, "/results/")).toEqual([]);
  });

  it('a dataset column named "id" is refused before anything is sent', () => {
    const out = runScenario({
      idColumn: true,
      observeProcess: true,
      observeReceipt: true,
    });
    expect(out.status).toBe(1);
    expect(out.stderr).toBe(
      'This dataset has a column named "id", which the runner uses for the row id; rename the column and run again.\n',
    );
    expect(out.calls.map((c) => c.method)).toEqual(["GET"]);
    expect(existsSync(out.receiptPath)).toBe(false);
  });

  it("large outputs go in several batches under the body cap; one over the field cap is cut", () => {
    const out = runScenario({
      agent: AGENT_LARGE,
      argv: ["--trials", "20"],
    });
    expect(out.exit).toBe(null);
    const sent = out.calls
      .map((c, i) => ({ ...c, bytes: out.sizes[i] }))
      .filter((c) => c.method === "POST" && c.path.endsWith("/results/"));
    expect(sent.length).toBeGreaterThan(1);
    sent.forEach((c) => {
      expect(c.bytes).toBeLessThan(1_900_000);
      expect(c.json.items.length).toBeLessThanOrEqual(100);
    });
    const items = sent.flatMap((c) => c.json.items);
    expect(items).toHaveLength(40);
    expect(new Set(items.map((i) => i.receipt_key)).size).toBe(40);
    const [first, ...rest] = items;
    expect(typeof first.output).toBe("string");
    expect(first.output.startsWith('{"answer": "xxx')).toBe(true);
    expect(first.output.endsWith(" … (truncated)")).toBe(true);
    expect(first.output).toHaveLength(200_000 + " … (truncated)".length);
    rest.forEach((item) => expect(item.output.answer).toHaveLength(240_000));
    const cut = out.printed
      .split("\n")
      .filter((l) => /over 250000 bytes/.test(l));
    expect(cut).toEqual([
      `${FAKE.rows[0]} try 1: over 250000 bytes of JSON, uploaded cut short`,
    ]);
    expect(out.printed).toContain(
      `uploaded batch ${sent.length} of ${sent.length}`,
    );
  });

  it("more than 100 tries go in batches of at most 100", () => {
    const out = runScenario({ argv: ["--trials", "60"] });
    expect(out.exit).toBe(null);
    const sent = post(out.calls, "/results/");
    expect(sent.map((c) => c.json.items.length)).toEqual([100, 20]);
  });

  it("the snapshot holds only the rows that run (--limit 1, no version yet)", () => {
    const out = runScenario({ version: "none", argv: ["--limit", "1"] });
    expect(out.exit).toBe(null);
    const [snapshot] = post(
      out.calls,
      `/datasets/${FAKE.dataset_id}/versions/`,
    );
    expect(snapshot.json.items).toEqual([
      { input: { question: QUESTIONS[0] }, legacy_row_id: FAKE.rows[0] },
    ]);
    expect(snapshot.json.metadata).toEqual(SNAPSHOT_METADATA);
    expect(out.printed).toContain("saved the 1 rows as a snapshot version");
    const [create] = post(out.calls, "/experiment-runs/");
    expect(create.json.expected_items).toEqual([
      { example_id: FAKE.example_ids[0], trial_number: 1 },
    ]);
  });

  it("a plan over 10000 tries stops before anything is created", () => {
    const out = runScenario({
      agent: AGENT_COUNTING,
      argv: ["--trials", "5001"],
    });
    expect(out.exit).toBe(
      "2 rows × 5001 tries is over 10000 tries for one run: pass --limit 1 (or fewer --trials)",
    );
    expect(out.calls.filter((c) => c.method === "POST")).toEqual([]);
    expect(existsSync(join(out.here, "called.txt"))).toBe(false);
  });
});

// --rows failed | new after a partial snapshot became the dataset's latest
// version: run R1 ran rows 1 and 2 on version V_R1 (row 2 failed); row 3 came
// later, and a snapshot holding only row 3 is what versions/resolve answers
// now (or no version resolves at all: R1 ran on a runner snapshot).
const V_R1 = "f0000000-0000-4000-8000-000000000106";
const PARTIAL = "f0000000-0000-4000-8000-000000000107";
const THREE = {
  ...FAKE,
  rows: [...FAKE.rows, "10000000-0000-4000-8000-000000000003"],
  example_ids: [...FAKE.example_ids, "20000000-0000-4000-8000-000000000003"],
};
const QUESTIONS3 = [...QUESTIONS, "Largest planet?"];
const itemsOf = (...at) =>
  at.map((i) => ({
    legacy_row: THREE.rows[i],
    example_id: THREE.example_ids[i],
    input: { values: { c1: QUESTIONS3[i] } },
  }));
const AFTER_SNAPSHOT = {
  fake: THREE,
  questions: QUESTIONS3,
  version: "none",
  extraVersions: { [V_R1]: itemsOf(0, 1), [PARTIAL]: itemsOf(2) },
  earlierRun: { ...EARLIER_ON_VERSION, dataset_version_id: V_R1 },
  earlierItems: [
    { example_id: THREE.example_ids[0], trial_number: 1, status: "completed" },
    { example_id: THREE.example_ids[1], trial_number: 1, status: "failed" },
  ],
};
const LATEST = [
  ["a partial snapshot", PARTIAL],
  ["no version", null],
];
/** The row ids the agent ran, from the runner's `<row id> try N:` lines. */
const ranRows = (out) =>
  out.printed
    .split("\n")
    .filter((line) => / try \d+: /.test(line))
    .map((line) => line.split(" ")[0]);

describe("run_and_upload.py --rows failed|new maps rows through the --run run's version", () => {
  it.each(LATEST)(
    "--rows failed runs exactly the failed row when latest is %s",
    (_name, latest) => {
      const out = runScenario({
        ...AFTER_SNAPSHOT,
        latest,
        argv: ["--rows", "failed", "--run", EARLIER_RUN],
      });
      expect(out.printed).not.toContain("No rows to run");
      expect(out.exit).toBe(null);
      expect(ranRows(out)).toEqual([THREE.rows[1]]);
      expect(out.calls.map((c) => `${c.method} ${c.path}`)).toContain(
        `GET /model-hub/experiment-runs/${EARLIER_RUN}/`,
      );
      const [create] = post(out.calls, "/experiment-runs/");
      expect(create.json.dataset_version_id).toBe(V_R1);
      expect(create.json.expected_items).toEqual([
        { example_id: THREE.example_ids[1], trial_number: 1 },
      ]);
      expect(post(out.calls, `/datasets/${FAKE.dataset_id}/versions/`)).toEqual(
        [],
      );
      const [results] = post(out.calls, "/results/");
      expect(results.json.items.map((i) => i.example_id)).toEqual([
        THREE.example_ids[1],
      ]);
    },
  );

  it.each(LATEST)(
    "--rows new runs exactly the rows the earlier run does not hold when latest is %s",
    (_name, latest) => {
      const out = runScenario({
        ...AFTER_SNAPSHOT,
        latest,
        argv: ["--rows", "new", "--run", EARLIER_RUN],
      });
      expect(out.exit).toBe(null);
      expect(ranRows(out)).toEqual([THREE.rows[2]]);
      const [snapshot] = post(
        out.calls,
        `/datasets/${FAKE.dataset_id}/versions/`,
      );
      expect(snapshot.json.items).toEqual([
        {
          input: { question: "Largest planet?" },
          legacy_row_id: THREE.rows[2],
        },
      ]);
      expect(snapshot.json.parent_version_id).toBe(V_R1);
      const [create] = post(out.calls, "/experiment-runs/");
      expect(create.json.dataset_version_id).toBe(SNAPSHOT_VERSION);
      expect(create.json.expected_items).toEqual([
        { example_id: THREE.example_ids[2], trial_number: 1 },
      ]);
    },
  );

  it.each([
    [
      "its version is gone between the run read and the version read",
      { extraVersions: { [PARTIAL]: itemsOf(2) } },
      `the dataset version run ${EARLIER_RUN} ran on (${V_R1}) is gone, so its rows cannot be matched; pass --rows all for a new run`,
    ],
    [
      "the run is not found (a deleted version 404s its runs too)",
      { earlierRun: null },
      `run ${EARLIER_RUN} was not found for these keys, or the dataset version it ran on was deleted: check --run, or pass --rows all for a new run`,
    ],
    [
      "the run route answers 405 (--run names no run)",
      { earlierRun: { ...AFTER_SNAPSHOT.earlierRun, code: 405 } },
      `run ${EARLIER_RUN} was not found for these keys, or the dataset version it ran on was deleted: check --run, or pass --rows all for a new run`,
    ],
    [
      "the run is of another dataset",
      {
        earlierRun: {
          ...AFTER_SNAPSHOT.earlierRun,
          dataset_id: "d0000000-0000-4000-8000-000000000999",
        },
      },
      `run ${EARLIER_RUN} is a run of another dataset, not ${FAKE.dataset_id}: check --run`,
    ],
  ])(
    "--rows failed stops with a plain message when %s, and sends nothing",
    (_name, bend, message) => {
      const out = runScenario({
        ...AFTER_SNAPSHOT,
        ...bend,
        latest: PARTIAL,
        agent: AGENT_COUNTING,
        argv: ["--rows", "failed", "--run", EARLIER_RUN],
      });
      expect(out.exit).toBe(message);
      expect(out.calls.filter((c) => c.method === "POST")).toEqual([]);
      expect(existsSync(join(out.here, "called.txt"))).toBe(false);
      expect(out.printed).not.toContain("Traceback");
    },
  );

  it("--dry-run --rows failed --run sends nothing and plans every row", () => {
    const out = runScenario({
      argv: ["--dry-run", "--rows", "failed", "--run", EARLIER_RUN],
      headers: { "X-Api-Key": "", "X-Secret-Key": "" },
      sampleRows: [
        { id: "sample-1", question: QUESTIONS[0] },
        { id: "sample-2", question: QUESTIONS[1] },
      ],
    });
    expect(out.exit).toBe(null);
    expect(out.calls).toEqual([]);
    expect(ranRows(out)).toEqual(["sample-1", "sample-2"]);
  });
});

const V2 = "f0000000-0000-4000-8000-000000000108";
const EDITED = "Capital of Spain?";
const CAPTURE_EXAMPLE = "20000000-0000-4000-8000-000000000004";

it.each(["failed", "new"])(
  "--rows %s snapshots an edit saved after the earlier run",
  (which) => {
    const out = runScenario({
      ...AFTER_SNAPSHOT,
      fake: FAKE,
      // Both rows are in V; for --rows new the earlier run never planned row 2.
      questions: [QUESTIONS3[0], EDITED],
      latest: V2,
      extraVersions: {
        [V_R1]: itemsOf(0, 1),
        [V2]: [
          itemsOf(0)[0],
          { ...itemsOf(1)[0], input: { values: { c1: EDITED } } },
        ],
      },
      earlierItems: AFTER_SNAPSHOT.earlierItems.slice(
        0,
        which === "new" ? 1 : 2,
      ),
      snapshotExampleIds: [THREE.example_ids[0], CAPTURE_EXAMPLE],
      argv: ["--rows", which, "--run", EARLIER_RUN],
    });
    expect(out.exit).toBe(null);
    expect(ranRows(out)).toEqual([THREE.rows[1]]);
    expect(out.calls.map((c) => c.path)).not.toContain(
      `/model-hub/datasets/${FAKE.dataset_id}/versions/resolve/`,
    );
    const snapshots = post(out.calls, `/datasets/${FAKE.dataset_id}/versions/`);
    expect(snapshots.map((c) => c.json)).toEqual([
      {
        description: "run_and_upload.py snapshot",
        items: [{ input: { question: EDITED }, legacy_row_id: THREE.rows[1] }],
        metadata: SNAPSHOT_METADATA,
        parent_version_id: V_R1,
      },
    ]);
    const [create] = post(out.calls, "/experiment-runs/");
    expect(create.json.dataset_version_id).toBe(SNAPSHOT_VERSION);
    expect(create.json.expected_items).toEqual([
      { example_id: CAPTURE_EXAMPLE, trial_number: 1 },
    ]);
    const [results] = post(out.calls, "/results/");
    expect(results.json.items.map((i) => i.example_id)).toEqual([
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
  ["failed", ["--rows", "failed", "--run", EARLIER_RUN]],
  [THREE.rows[1], ["--rows", THREE.rows[1]]],
];

it.each(checkedRows)("--rows %s snapshots swapped column names", (_, argv) => {
  const reference = "Reference text";
  const [item] = itemsOf(1);
  item.input.values.c2 = reference;
  const out = runScenario({
    ...AFTER_SNAPSHOT,
    latest: V_R1,
    extraVersions: { [V_R1]: [item] },
    versionMetadata: {
      [V_R1]: { snapshot_format: "dataset-rows-v1", columns: savedColumns },
    },
    liveColumns: swappedColumns,
    livePages: [[liveRow(THREE.rows[1], QUESTIONS3[1], reference)]],
    argv,
  });
  expect(out.exit).toBe(null);
  expect(ranRows(out)).toEqual([THREE.rows[1]]);
  const snapshots = post(out.calls, `/datasets/${FAKE.dataset_id}/versions/`);
  expect(snapshots.map((c) => c.json)).toEqual([
    {
      description: "run_and_upload.py snapshot",
      items: [
        {
          input: { reference: QUESTIONS3[1], question: reference },
          legacy_row_id: THREE.rows[1],
        },
      ],
      metadata: {
        ...SNAPSHOT_METADATA,
        column_order: ["reference", "question"],
      },
      parent_version_id: V_R1,
    },
  ]);
  const [create] = post(out.calls, "/experiment-runs/");
  expect(create.json.dataset_version_id).toBe(SNAPSHOT_VERSION);
});

it.each(checkedRows)(
  "--rows %s refuses a row repeated across live pages",
  (_, argv) => {
    const out = runScenario({
      ...AFTER_SNAPSHOT,
      latest: V_R1,
      livePages: [
        [liveRow(THREE.rows[0], QUESTIONS3[0]), liveRow(THREE.rows[1], EDITED)],
        [liveRow(THREE.rows[1], QUESTIONS3[1])],
      ],
      argv: [...argv, "--limit", "1"],
    });
    expect(out.exit).toBe(
      `Dataset rows changed while reading pages (repeated row ${THREE.rows[1]}); try again.`,
    );
    expect(out.calls.filter((c) => c.method === "POST")).toEqual([]);
    expect(ranRows(out)).toEqual([]);
  },
);

it("--rows failed reuses an unchanged runner capture", () => {
  const out = runScenario({
    ...AFTER_SNAPSHOT,
    extraVersions: {
      [V_R1]: itemsOf(0, 1).map((item, i) => ({
        ...item,
        input: { question: QUESTIONS3[i] },
      })),
    },
    versionMetadata: { [V_R1]: SNAPSHOT_METADATA },
    argv: ["--rows", "failed", "--run", EARLIER_RUN],
  });
  expect(out.exit).toBe(null);
  expect(ranRows(out)).toEqual([THREE.rows[1]]);
  expect(post(out.calls, `/datasets/${FAKE.dataset_id}/versions/`)).toEqual([]);
  const [create] = post(out.calls, "/experiment-runs/");
  expect(create.json.dataset_version_id).toBe(V_R1);
});

it.each(["all", FAKE.rows[1]])(
  "--rows %s snapshots a live edit not in the latest saved version",
  (which) => {
    const out = runScenario({
      questions: [QUESTIONS[0], EDITED],
      savedQuestions: QUESTIONS,
      snapshotExampleIds: [FAKE.example_ids[0], CAPTURE_EXAMPLE],
      argv: ["--rows", which],
    });
    const picked = which === "all" ? FAKE.rows : [FAKE.rows[1]];
    expect(out.exit).toBe(null);
    expect(ranRows(out)).toEqual(picked);
    const snapshots = post(out.calls, `/datasets/${FAKE.dataset_id}/versions/`);
    expect(snapshots.map((c) => c.json)).toEqual([
      {
        description: "run_and_upload.py snapshot",
        items: picked.map((legacy_row_id) => ({
          input: {
            question: legacy_row_id === FAKE.rows[1] ? EDITED : QUESTIONS[0],
          },
          legacy_row_id,
        })),
        metadata: SNAPSHOT_METADATA,
        parent_version_id: FAKE.version_id,
      },
    ]);
    const [create] = post(out.calls, "/experiment-runs/");
    expect(create.json.dataset_version_id).toBe(SNAPSHOT_VERSION);
    expect(create.json.expected_items).toEqual(
      picked.map((id) => ({
        example_id: id === FAKE.rows[1] ? CAPTURE_EXAMPLE : FAKE.example_ids[0],
        trial_number: 1,
      })),
    );
  },
);

it("an ordinary run reuses the latest version when its saved inputs match", () => {
  const text = '{"name": "José"}';
  const out = runScenario({ questions: [QUESTIONS[0], text] });
  expect(out.exit).toBe(null);
  expect(post(out.calls, `/datasets/${FAKE.dataset_id}/versions/`)).toEqual([]);
  const [create] = post(out.calls, "/experiment-runs/");
  expect(create.json.dataset_version_id).toBe(FAKE.version_id);
});

const AGENT_LONG_EXPLANATION = `
CALLS = 0
SCORES = {"check": "numeric"}


def target(row):
    return {"answer": "4"}


def score(row, output):
    global CALLS
    CALLS += 1
    if CALLS == 101:
        raise ValueError("é😀" * 10_000)
    return {"check": 1}
`;

const AGENT_LARGE_ITEM = `
CALLS = 0
SCORES = {f"check_{i}": "numeric" for i in range(5)}


def target(row):
    global CALLS
    CALLS += 1
    return {"answer": "x" * (200_000 if 101 <= CALLS <= 103 else 1)}


def score(row, output):
    if 101 <= CALLS <= 103:
        raise ValueError("😀" * (15_000 if CALLS == 101 else 13_000))
    return {name: 1 for name in SCORES}
`;

// A JSON decoder combines these explicit surrogate pairs into single points.
const AGENT_PAIRED_EXPLANATION = AGENT_LONG_EXPLANATION.replace(
  '"é😀" * 10_000',
  '"x" + (chr(0xd83d) + chr(0xde00)) * 9_000',
);

describe("run_and_upload.py result item limits", () => {
  const argv = ["--limit", "1", "--trials", "201", "--concurrency", "1"];
  const marker = " … (truncated)";
  // The server uses compact JSON with Python's ensure_ascii escaping.
  const jsonBytes = (value) =>
    JSON.stringify(value).replace(/[\u007f-\uffff]/g, "\\u0000").length;

  it("cuts a Unicode score explanation and uploads all 201 tries", () => {
    const out = runScenario({ agent: AGENT_LONG_EXPLANATION, argv });
    expect(out.exit).toBe(null);
    const sent = post(out.calls, "/results/");
    expect(sent.map((c) => c.json.items.length)).toEqual([100, 100, 1]);
    const [ref] = sent[1].json.items[0].score_refs;
    expect(ref.status).toBe("error");
    expect(Array.from(ref.explanation)).toHaveLength(16_384);
    expect(ref.explanation.endsWith(marker)).toBe(true);
  });

  it("keeps a score explanation that fits after decoding paired surrogates", () => {
    const out = runScenario({ agent: AGENT_PAIRED_EXPLANATION, argv });
    expect(out.exit).toBe(null);
    const sent = post(out.calls, "/results/");
    expect(sent.map((c) => c.json.items.length)).toEqual([100, 100, 1]);
    const [ref] = sent[1].json.items[0].score_refs;
    expect(ref.status).toBe("error");
    expect(ref.explanation.isWellFormed()).toBe(true);
    expect(ref.explanation).toBe(`ValueError: x${"😀".repeat(9_000)}`);
  });

  it("cuts an item over 1 MiB of escaped JSON and uploads all 201 tries", () => {
    const out = runScenario({ agent: AGENT_LARGE_ITEM, argv });
    expect(out.exit).toBe(null);
    const sent = post(out.calls, "/results/");
    const items = sent.flatMap((c) => c.json.items);
    expect(Math.max(...items.map(jsonBytes))).toBeLessThanOrEqual(1_048_576);
    expect(sent.map((c) => c.json.items.length)).toEqual([100, 1, 1, 99]);
    expect(items.map((item) => item.trial_number)).toEqual(
      Array.from({ length: 201 }, (_, i) => i + 1),
    );
    const item = items[100];
    expect(item.output).toEqual({ answer: "x".repeat(200_000) });
    expect(item.score_refs).toHaveLength(5);
    item.score_refs.forEach((ref) => {
      expect(ref.status).toBe("error");
      expect(ref.explanation.endsWith(marker)).toBe(true);
    });
    expect(
      out.printed
        .split("\n")
        .filter((line) => line.includes("uploaded cut short")),
    ).toEqual([
      `${FAKE.rows[0]} try 101: over 1048576 bytes of JSON, uploaded cut short`,
    ]);
  });
});

describe("run_and_upload.py acknowledges its upload", () => {
  function withAcknowledgement(scenario) {
    const file = join(dir, `uploaded-${n + 1}`);
    vi.stubEnv("FI_UPLOADED_RUN_FILE", file);
    try {
      return { ...runScenario(scenario), file };
    } finally {
      vi.unstubAllEnvs();
    }
  }

  it("writes the uploaded run id after recording results", () => {
    const out = withAcknowledgement();
    expect(out.exit).toBe(null);
    expect(post(out.calls, `/runs/${FAKE.run_id}/record/`)).toHaveLength(1);
    expect(existsSync(out.file)).toBe(true);
    expect(readFileSync(out.file, "utf8")).toBe(`${FAKE.run_id}\n`);
  });

  it("does not acknowledge a run with no eligible rows", () => {
    const out = withAcknowledgement({ argv: ["--rows", "no-matching-row"] });
    expect(out.exit).toBe(null);
    expect(out.printed).toContain("No rows to run");
    expect(existsSync(out.file)).toBe(false);
  });

  it("acknowledges the new run id for a failed-row retry", () => {
    const out = withAcknowledgement({
      ...AFTER_SNAPSHOT,
      argv: ["--rows", "failed", "--run", EARLIER_RUN],
    });
    expect(out.exit).toBe(null);
    expect(out.run_id).not.toBe(EARLIER_RUN);
    expect(post(out.calls, `/${out.run_id}/results/`)).toHaveLength(1);
    expect(existsSync(out.file)).toBe(true);
    expect(readFileSync(out.file, "utf8")).toBe(`${out.run_id}\n`);
  });

  it("writes the acknowledgement before a failing pass-rate check", () => {
    const out = withAcknowledgement({ argv: ["--fail-under", "1"] });
    expect(out.exit).toContain("is below --fail-under");
    expect(existsSync(out.file)).toBe(true);
    expect(readFileSync(out.file, "utf8")).toBe(`${FAKE.run_id}\n`);
  });

  it("does not acknowledge a dry run", () => {
    const out = withAcknowledgement({
      argv: ["--dry-run"],
      sampleRows: [{ id: "sample-1", question: QUESTIONS[0] }],
    });
    expect(out.exit).toBe(null);
    expect(out.calls).toEqual([]);
    expect(existsSync(out.file)).toBe(false);
  });
});

describe("run_and_upload.py refuses unusable run details", () => {
  const retryHint = "check --run, or pass --rows all for a new run";
  const invalidVersion = `run ${EARLIER_RUN} did not return a valid dataset version id: ${retryHint}`;
  const invalidRun = `run ${EARLIER_RUN} did not return valid run details: ${retryHint}`;

  it.each([
    [
      "HTTP 503",
      { ...EARLIER_ON_VERSION, code: 503 },
      `could not read run ${EARLIER_RUN} (HTTP 503): try again, or pass --rows all for a new run`,
    ],
    [
      "a missing dataset version id",
      { ...EARLIER_ON_VERSION, dataset_version_id: undefined },
      invalidVersion,
    ],
    [
      "a null dataset version id",
      { ...EARLIER_ON_VERSION, dataset_version_id: null },
      invalidVersion,
    ],
    [
      "a non-UUID dataset version id",
      { ...EARLIER_ON_VERSION, dataset_version_id: "not-a-uuid" },
      invalidVersion,
    ],
    ["a null result", { ...EARLIER_ON_VERSION, result: null }, invalidRun],
    ["an array result", { ...EARLIER_ON_VERSION, result: [] }, invalidRun],
    [
      "HTTP 200 with an HTML body",
      { ...EARLIER_ON_VERSION, raw_body: "<html>bad response</html>" },
      invalidRun,
    ],
    [
      "HTTP 200 with an oversized JSON integer",
      {
        ...EARLIER_ON_VERSION,
        raw_body: `{"result":{"dataset_id":"${FAKE.dataset_id}","dataset_version_id":${"9".repeat(4301)}}}`,
      },
      invalidRun,
    ],
    [
      "HTTP 503 when --run contains a newline",
      { ...EARLIER_ON_VERSION, id: `${EARLIER_RUN}\n`, code: 503 },
      "could not read the requested run (HTTP 503): try again, or pass --rows all for a new run",
      `${EARLIER_RUN}\n`,
    ],
  ])(
    "stops on %s without reading a version or posting",
    (_name, earlierRun, message, runId = EARLIER_RUN) => {
      let out;
      try {
        out = runScenario({
          ...AFTER_SNAPSHOT,
          earlierRun,
          argv: ["--rows", "failed", "--run", runId],
        });
      } catch (err) {
        expect(String(err.stderr)).not.toContain("Traceback");
        throw err;
      }
      // A string SystemExit value is one stderr line and exit code 1 in Python.
      expect(out.exit).toBe(message);
      expect(out.printed).toBe("");
      expect(out.calls.filter((c) => c.method === "POST")).toEqual([]);
      expect(out.calls.some((c) => c.path.includes("/versions/"))).toBe(false);
    },
  );
});

describe("run_and_upload.py preserves inputs and result limits", () => {
  it("uploads every batch when a full explanation also needs a byte trim", () => {
    const trials = 201;
    const trial = 101;
    const itemLimit = 1_048_576;
    const explanationLimit = 16_384;
    const prefix = "ValueError: ";
    const message = "\u{10400}".repeat(explanationLimit - prefix.length);
    const explanation = prefix + message;
    const jsonBytes = (value) =>
      JSON.stringify(value).replace(/[\u007f-\uffff]/g, "\\u0000").length;
    const [exampleId] = FAKE.example_ids;
    const untrimmed = {
      example_id: exampleId,
      trial_number: trial,
      receipt_key: `${exampleId}:${trial}`,
      status: "completed",
      output: { answer: "" },
      error: null,
      trace_id: "abc".padStart(32, "0"),
      latency_ms: 0,
      cost: null,
      score_refs: Array.from({ length: 5 }, () => ({
        metric_id: FAKE.metric_id,
        evaluator_version_id: FAKE.evaluator_version_id,
        status: "error",
        explanation,
      })),
    };
    untrimmed.output.answer = "x".repeat(itemLimit + 1 - jsonBytes(untrimmed));
    expect(jsonBytes(untrimmed)).toBe(itemLimit + 1);
    expect(Array.from(explanation)).toHaveLength(explanationLimit);
    const out = runScenario({
      observeProcess: true,
      enforceResultLimits: true,
      argv: ["--limit", "1", "--trials", String(trials), "--concurrency", "1"],
      agent: `
CALLS = 0
SCORES = {f"check_{i}": "numeric" for i in range(5)}


def target(row):
    global CALLS
    CALLS += 1
    return {"answer": "x" * (${untrimmed.output.answer.length} if CALLS == ${trial} else 1)}


def score(row, output):
    if CALLS == ${trial}:
        raise ValueError(${JSON.stringify(message)})
    return {name: 1 for name in SCORES}
`,
    });
    expect(out.accepted_tries).toBe(trials);
    const batches = post(out.calls, "/results/");
    expect(batches.map((c) => c.json.items.length)).toEqual([100, 100, 1]);
    const items = batches.flatMap((c) => c.json.items);
    expect(items.map((item) => item.trial_number)).toEqual(
      Array.from({ length: trials }, (_, i) => i + 1),
    );
    expect(Math.max(...items.map(jsonBytes))).toBeLessThanOrEqual(itemLimit);
    const trimmed = items[trial - 1];
    expect({
      ...trimmed,
      score_refs: trimmed.score_refs.map((ref) => ({ ...ref, explanation })),
    }).toEqual(untrimmed);
    trimmed.score_refs.forEach((ref) => {
      expect(Array.from(ref.explanation).length).toBeLessThanOrEqual(
        explanationLimit,
      );
      expect(ref.explanation.endsWith(" … (truncated)")).toBe(true);
    });
    expect(post(out.calls, `/runs/${FAKE.run_id}/record/`)).toHaveLength(1);
    expect(out.status).toBe(0);
  });

  it.each([1, 2])(
    "each agent and scorer sees the stored nested input at concurrency %i",
    (concurrency) => {
      const out = runScenario({
        argv: ["--trials", "2", "--concurrency", String(concurrency)],
        questions: QUESTIONS.map((question) => ({ parts: [question] })),
        agent: `
import threading

LOCK = threading.Lock()
PAIR = threading.Barrier(2) if ${concurrency} == 2 else None
SCORES = {"pristine": "pass_fail"}


def target(row):
    with LOCK:
        seen = row["question"]["parts"][0]
        row["question"]["parts"][0] += "!"
    if PAIR:
        PAIR.wait(timeout=3)
    return {"seen": seen}


def score(row, output):
    with LOCK:
        seen = row["question"]["parts"][0]
        row["question"]["parts"][0] += "?"
    return {"pristine": seen in ${JSON.stringify(QUESTIONS)}}
`,
      });
      expect(out.exit).toBe(null);
      const [results] = post(out.calls, "/results/");
      expect(results.json.items.map((item) => item.output?.seen)).toEqual(
        QUESTIONS.flatMap((question) => [question, question]),
      );
      expect(
        results.json.items.map((item) => item.score_refs[0].value),
      ).toEqual([1, 1, 1, 1]);
      expect(post(out.calls, "/versions/")).toEqual([]);
    },
  );

  it("files each result under its own example when the agent rewrites the row id", () => {
    const out = runScenario({
      agent: `
ROW_IDS = ${JSON.stringify(FAKE.rows)}


def target(row):
    seen = row["question"]
    row["id"] = ROW_IDS[1 - ROW_IDS.index(row["id"])]
    return {"seen": seen}
`,
    });
    expect(out.exit).toBe(null);
    const [results] = post(out.calls, "/results/");
    expect(
      results.json.items.map((item) => [item.example_id, item.output.seen]),
    ).toEqual(FAKE.example_ids.map((id, i) => [id, QUESTIONS[i]]));
    expect(ranRows(out)).toEqual(FAKE.rows);
    expect(
      out.spans.map((span) => [
        span["fi.row_id"],
        span["fi.experiment.example_id"],
      ]),
    ).toEqual(FAKE.rows.map((id, i) => [id, FAKE.example_ids[i]]));
  });

  it("refuses repeated column names in a reordered live table before anything is sent", () => {
    const columns = savedColumns.map((column) => ({ ...column, name: "same" }));
    const [item] = itemsOf(0);
    item.input.values.c2 = "Reference text";
    const out = runScenario({
      observeProcess: true,
      observeReceipt: true,
      extraVersions: { [FAKE.version_id]: [item] },
      versionMetadata: {
        [FAKE.version_id]: { snapshot_format: "dataset-rows-v1", columns },
      },
      liveColumns: columns.slice().reverse(),
      livePages: [[liveRow(FAKE.rows[0], QUESTIONS[0], "Reference text")]],
      agent: AGENT_NO_SCORES,
    });
    expect(out.status).toBe(1);
    expect(out.stderr).toBe(
      'This dataset has two columns named "same"; rename one and run again.\n',
    );
    expect(out.calls.map((c) => c.method)).toEqual(["GET"]);
    expect(existsSync(out.receiptPath)).toBe(false);
  });

  it("captures a pure column reorder before running the agent", () => {
    const [item] = itemsOf(0);
    item.input.values.c2 = "Reference text";
    const out = runScenario({
      extraVersions: { [FAKE.version_id]: [item] },
      versionMetadata: {
        [FAKE.version_id]: {
          snapshot_format: "dataset-rows-v1",
          columns: savedColumns,
        },
      },
      liveColumns: savedColumns.slice().reverse(),
      livePages: [[liveRow(FAKE.rows[0], QUESTIONS[0], "Reference text")]],
      snapshotExampleIds: [CAPTURE_EXAMPLE],
      agent: `
def target(row):
    return list(row)
`,
    });
    expect(out.exit).toBe(null);
    const snapshots = post(out.calls, "/versions/");
    expect(snapshots).toHaveLength(1);
    const [snapshot] = snapshots;
    expect(snapshot.json.parent_version_id).toBe(FAKE.version_id);
    expect(Object.entries(snapshot.json.items[0].input)).toEqual([
      ["reference", "Reference text"],
      ["question", QUESTIONS[0]],
    ]);
    const [create] = post(out.calls, "/experiment-runs/");
    expect(create.json.dataset_version_id).toBe(SNAPSHOT_VERSION);
    const [results] = post(out.calls, "/results/");
    expect(results.json.items[0]).toMatchObject({
      example_id: CAPTURE_EXAMPLE,
      output: ["reference", "question", "id"],
    });
  });
});
