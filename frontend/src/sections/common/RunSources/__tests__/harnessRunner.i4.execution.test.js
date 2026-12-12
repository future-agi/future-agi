import { execFile } from "node:child_process";
import {
  existsSync,
  mkdtempSync,
  readFileSync,
  rmSync,
  writeFileSync,
} from "node:fs";
import { createServer } from "node:http";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { env } from "node:process";
import { promisify } from "node:util";
import { describe, expect, it } from "vitest";
import { catalogEntry } from "../catalog";
import { harnessScript } from "../snippets/harness";

const exec = promisify(execFile);
const uuid = (n) => `10000000-0000-4000-8000-${String(n).padStart(12, "0")}`;
const ids = { datasetId: uuid(1), experimentId: uuid(2), runId: uuid(3) };
const versionId = uuid(4);
const exampleId = uuid(5);
const columnId = uuid(6);
const plannedRow = uuid(1100);
const runs = "/model-hub/experiment-runs/";
const resultsRoute = (runId) => `${runs}${runId}/results/`;
const recordRoute = (runId) =>
  `/model-hub/experiments/v2/${ids.experimentId}/runs/${runId}/record/`;
const route = {
  table: `/model-hub/develops/${ids.datasetId}/get-dataset-table/`,
  run: `${runs}${ids.runId}/`,
  version: `/model-hub/datasets/${ids.datasetId}/versions/${versionId}/`,
  record: recordRoute(ids.runId),
};
route.results = resultsRoute(ids.runId);
route.items = `${route.run}items/`;

// GetDatasetTableView, futureagi/model_hub/views/develop_dataset.py:3735-3742,
// 3824-3851,3859-3874; serializers/develop_dataset_contracts.py:298-380.
// services/dataset_table_format.py:39-67,81,120-131 formats columns and the
// dynamic column-ID keys on each row (cells are not nested under a `cells` key).
const column = {
  id: columnId,
  name: "input",
  data_type: "text",
  is_visible: true,
  is_frozen: null,
  source_type: "text",
  origin_type: "OTHERS",
  source_id: null,
  order_index: 0,
  status: "Completed",
  average_score: null,
  reason_column: false,
  is_numeric_eval: false,
  is_numeric_eval_percentage: false,
  eval_tag: [],
  metadata: { run_prompt: false, run_prompt_id: [] },
  choices_map: {},
  role: null,
};
const task = "Summarize this sample.";
function tableResult(page, { columns = [column], total = 101 } = {}) {
  const pageSize = 100;
  const hasMore = (page + 1) * pageSize < total;
  return {
    metadata: {
      dataset_name: "Sample dataset",
      total_rows: total,
      total_pages: Math.ceil(total / pageSize),
      page_size: pageSize,
      current_page_index: page,
      has_more: hasMore,
      next_page_index: hasMore ? page + 1 : null,
      next_cursor: null,
      is_exact: false,
      snapshot_bound: false,
      error_messages: [],
      status: { dataset_status: "Completed" },
    },
    column_config: columns,
    table: Array.from(
      { length: Math.max(0, Math.min(pageSize, total - page * pageSize)) },
      (_, i) => {
        const order = page * pageSize + i;
        return {
          row_id: uuid(1000 + order),
          order,
          [columnId]: {
            cell_id: uuid(2000 + order),
            cell_value: task,
            metadata: {
              response_time_ms: null,
              token_count: null,
              annotation: null,
            },
            status: "pass",
            value_infos: [],
            feedback_info: {},
          },
        };
      },
    ),
    dataset_config: {},
    synthetic_dataset: false,
    synthetic_dataset_percentage: null,
    synthetic_regenerate: false,
    is_processing_data: false,
  };
}

const driver = `
import contextlib, runpy, sys, types

def mock_module(name, **attrs):
    mod = types.ModuleType(name)
    vars(mod).update(attrs)
    sys.modules[name] = mod

def baggage_set(*args, **kwargs):
    return None

span = types.SimpleNamespace(get_span_context=lambda: types.SimpleNamespace(trace_id=1, span_id=2))
span.set_attribute = lambda *args: None
tracer = types.SimpleNamespace(start_as_current_span=lambda *a, **kw: contextlib.nullcontext(span))
provider = types.SimpleNamespace(get_tracer=lambda *a: tracer, force_flush=lambda: None)
mock_module("fi_instrumentation", register=lambda **kw: provider)
mock_module("fi_instrumentation.fi_types", ProjectType=types.SimpleNamespace(EXPERIMENT="experiment"))
mock_module("opentelemetry", baggage=types.SimpleNamespace(set_baggage=baggage_set),
            context=types.SimpleNamespace(attach=lambda *a: None, detach=lambda *a: None))
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name="__main__")
`;

async function runHarness({
  columns,
  unmapped = false,
  camelOnly = false,
  rows,
} = {}) {
  const dir = mkdtempSync(join(tmpdir(), "harness-i4-"));
  const runner = join(dir, "run_harness_and_upload.py");
  const receiptPath = join(dir, "receipt");
  const calls = [];
  let destination = ids.runId;
  const trials = [1, 3];
  const server = createServer(async (req, res) => {
    const url = new URL(req.url, "http://127.0.0.1");
    let body = "";
    for await (const chunk of req) body += chunk;
    const json = body ? JSON.parse(body) : null;
    const params = Object.fromEntries(url.searchParams);
    const path = url.pathname;
    calls.push({ method: req.method, path, params, json });
    let result;
    switch (path) {
      case route.table:
        result = camelOnly
          ? {
              columnConfig: [column],
              table: [{ rowId: exampleId, [columnId]: { cellValue: task } }],
              metadata: { totalPages: 1 },
            }
          : tableResult(Number(params.current_page_index), { columns });
        break;
      case route.run:
        result = {
          id: ids.runId,
          dataset_id: ids.datasetId,
          dataset_version_id: versionId,
          plan_size: trials.length,
          expected_items: trials.map((trial_number) => ({
            example_id: exampleId,
            trial_number,
          })),
        };
        break;
      case route.version:
        result = {
          version: {
            id: versionId,
            metadata: { snapshot_format: "dataset-rows-v1", columns: [column] },
          },
          limit: Number(params.limit),
          offset: Number(params.offset),
          items: [
            {
              example_id: exampleId,
              legacy_row: unmapped ? uuid(999) : plannedRow,
              input: { values: { [columnId]: task } },
            },
          ],
          has_more: false,
        };
        break;
      case route.items:
        result = {
          run_id: ids.runId,
          items: [{ example_id: exampleId, trial_number: 1, status: "failed" }],
          has_more: false,
          total: 1,
        };
        break;
      case runs:
        destination = json.run_id;
        result = {
          id: destination,
          status: "draft",
          dataset_version_id: json.dataset_version_id,
          experiment_id: json.experiment_id,
          expected_items: json.expected_items,
        };
        break;
      case resultsRoute(destination):
        result = {
          run: { id: destination },
          items: json.items.map(({ example_id, trial_number }) => ({
            example_id,
            trial_number,
          })),
        };
        break;
      case recordRoute(destination):
        result = { run_id: destination, recorded: true };
        break;
      default:
        res.writeHead(404).end();
        return;
    }
    res.writeHead(200, { "Content-Type": "application/json" });
    res.end(JSON.stringify({ status: true, result }));
  });
  try {
    writeFileSync(
      runner,
      harnessScript({ entry: catalogEntry("claude_code"), ids }),
    );
    writeFileSync(join(dir, "driver.py"), driver);
    // The runner invokes the local CLI with the task as one argv element.
    // Echo whether the exact text reached that subprocess as its final answer.
    writeFileSync(
      join(dir, "claude"),
      `#!/usr/bin/env python3
import json, sys
text = "saw the task" if ${JSON.stringify(task)} in sys.argv[1:] else "task missing"
print(json.dumps({"type": "result", "result": text, "is_error": False}))
`,
      { mode: 0o755 },
    );
    const workdir = mkdtempSync(join(dir, "input-"));
    await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
    const child = await exec(
      "python3",
      [
        "-I",
        join(dir, "driver.py"),
        runner,
        "--workdir",
        workdir,
        "--trials",
        "3",
        ...(rows ? ["--rows", rows] : []),
      ],
      {
        timeout: 4000,
        cwd: dir,
        env: {
          ...env,
          PATH: `${dir}:${env.PATH}`,
          FI_BASE_URL: `http://127.0.0.1:${server.address().port}`,
          FI_API_KEY: "k",
          FI_SECRET_KEY: "s",
          FI_UPLOADED_RUN_FILE: receiptPath,
          NO_PROXY: "127.0.0.1",
          no_proxy: "127.0.0.1",
        },
      },
    ).then(
      (result) => ({ ...result, code: 0 }),
      (error) => {
        if (typeof error.code !== "number") throw error;
        return error;
      },
    );
    const receiptExists = existsSync(receiptPath);
    const receipt = receiptExists ? readFileSync(receiptPath, "utf8") : null;
    return {
      code: child.code,
      stderr: child.stderr,
      calls,
      receipt,
      receiptExists,
    };
  } finally {
    await new Promise((resolve) => server.close(resolve));
    rmSync(dir, { recursive: true, force: true });
  }
}

function expectRefusal(out, diagnostic) {
  expect(out.code).toBe(1);
  expect(out.stderr).toBe(`${diagnostic}\n`);
  expect(out.calls.filter(({ method }) => method === "POST")).toEqual([]);
  expect(out.receiptExists).toBe(false);
}

function expectUpload(out, trials = [1, 3]) {
  expect(out.code, out.stderr).toBe(0);
  expect(out.stderr).toBe("");
  const posts = out.calls.filter(({ method }) => method === "POST");
  const created = posts.find(({ path }) => path === runs);
  const destination = created?.json.run_id ?? ids.runId;
  const [results, recorded] = created ? posts.slice(1) : posts;
  expect(posts.map(({ path }) => path)).toEqual([
    ...(created ? [runs] : []),
    resultsRoute(destination),
    recordRoute(destination),
  ]);
  expect(results).toMatchObject({
    path: resultsRoute(destination),
    json: {
      items: trials.map((trial_number) =>
        expect.objectContaining({
          example_id: exampleId,
          trial_number,
          status: "completed",
          output: "saw the task",
        }),
      ),
    },
  });
  expect(recorded).toMatchObject({ path: recordRoute(destination), json: {} });
  expect(out.receipt).toBe(`${destination}\n`);
}

describe("the Agent Harness runner reads the dataset table contract", () => {
  it("reads snake case pages and records the planned tries under the pinned example", async () => {
    const out = await runHarness();
    expectUpload(out);
    expect(out.calls.map(({ path, params }) => [path, params])).toEqual([
      [route.table, { page_size: "100", current_page_index: "0" }],
      [route.table, { page_size: "100", current_page_index: "1" }],
      [route.run, {}],
      [route.version, { limit: "500", offset: "0" }],
      [route.results, {}],
      [route.record, {}],
    ]);
  });

  it("matches the failed try by pinned example and trial rather than live row id", async () => {
    const out = await runHarness({ rows: "failed" });
    expectUpload(out, [1]);
    const created = out.calls.find(({ path }) => path === runs);
    expect(created.json.run_id).not.toBe(ids.runId);
    expect(created.json.expected_items).toEqual([
      { example_id: exampleId, trial_number: 1 },
    ]);
    expect(out.calls.map(({ path }) => path)).toContain(route.items);
  });

  it("refuses a camel case only table before reading the plan", async () => {
    const out = await runHarness({ camelOnly: true });
    expectRefusal(out, "The dataset table did not return column_config.");
    expect(out.calls.map(({ path }) => path)).toEqual([route.table]);
  });

  it("refuses a nonempty plan without any matching live rows", async () => {
    const out = await runHarness({ unmapped: true });
    expectRefusal(out, `run ${ids.runId} has 2 planned tries with no live row`);
    expect(out.calls.map(({ path }) => path)).toContain(route.version);
  });

  it("skips a repeat of the same column id and name", async () => {
    const out = await runHarness({
      columns: [column, { ...column, order_index: 1 }],
    });
    expectUpload(out);
  });

  it("refuses a column named id before reading the plan", async () => {
    const out = await runHarness({ columns: [{ ...column, name: "id" }] });
    expectRefusal(
      out,
      'This dataset has a column named "id", which the runner uses for the row id; rename the column and run again.',
    );
    expect(out.calls.map(({ path }) => path)).toEqual([route.table]);
  });

  it.each([
    [
      { ...column, id: uuid(8) },
      'This dataset has two columns named "input"; rename one and run again.',
    ],
    [
      { ...column, name: "question" },
      "This dataset has one column id with two different names; fix the column and run again.",
    ],
  ])("refuses conflicting column identity %#", async (conflict, diagnostic) => {
    const out = await runHarness({ columns: [column, conflict] });
    expectRefusal(out, diagnostic);
    expect(out.calls.map(({ path }) => path)).toEqual([route.table]);
  });
});
