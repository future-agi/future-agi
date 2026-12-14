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
import process from "node:process";
import { describe, expect, it } from "vitest";
import { catalogEntry } from "../catalog";
import { harnessScript } from "../snippets/harness";
import { execute, IDS, ROWS, uploadedItems, uuid } from "./runnerUploadFixture";

const FAIL_UNDER = ["--fail-under", "1"];
const scoreAgent = (kind, firstValue) => `
from decimal import Decimal

SCORES = {"relevant": "${kind}"}

def target(row):
    return {"answer": row["question"]}

def score(row, output):
    value = ${firstValue} if row["id"] == "${ROWS[0]}" else 1
    return {"relevant": value}
`;

function expectGatedPythonUpload(done) {
  expect(done.writes.map(({ name }) => name)).toEqual([
    "create",
    "results",
    "record",
  ]);
  expect(done.receipt).toBe(`${IDS.runId}\n`);
  expect(done.stdout).toContain("pass rate 0.67\n");
  expect(done.code, done.stderr).toBe(1);
  expect(done.stderr).toBe("pass rate 0.67 is below --fail-under 1.0\n");
  const items = uploadedItems(done);
  expect(items.map(({ example_id }) => example_id)).toEqual(ROWS);
  expect(items.slice(1).map(({ status }) => status)).toEqual([
    "completed",
    "completed",
  ]);
  return items[0];
}

describe("L5-MJ-4: non-finite Python try values", () => {
  it.each([
    ["pass_fail", 'float("nan")'],
    ["pass_fail", '-float("inf")'],
    ["pass_fail", '[0, {"depth": [-float("inf")]}]'],
    ["pass_fail", '(0, {"depth": (float("inf"),)})'],
    ["pass_fail", '[0, {"depth": [Decimal("-Infinity")]}]'],
    ["numeric", 'Decimal("sNaN")'],
    ["numeric", '-float("inf")'],
    ["numeric", '"-inf"'],
  ])("fails a try with %s score %s before coercing it", async (kind, value) => {
    const done = await execute("Python", {
      args: FAIL_UNDER,
      agent: scoreAgent(kind, value),
    });
    const error = "score relevant is not a finite number";
    expect(expectGatedPythonUpload(done)).toMatchObject({
      status: "failed",
      error,
      output: { answer: "question 1" },
      score_refs: [
        expect.objectContaining({ status: "error", explanation: error }),
      ],
    });
  });

  it("counts an exception in a numeric-only scorer against the pass rate", async () => {
    const done = await execute("Python", {
      args: FAIL_UNDER,
      agent: `${scoreAgent("numeric", "1")}
def score(row, output):
    if row["id"] == "${ROWS[0]}":
        raise ValueError("score unavailable")
    return {"relevant": 1}
`,
    });
    expect(expectGatedPythonUpload(done)).toMatchObject({
      status: "completed",
      score_refs: [
        expect.objectContaining({
          status: "error",
          explanation: "ValueError: score unavailable",
        }),
      ],
    });
  });

  it.each([
    [
      "oversized nested",
      '{"numbers": [0, -float("inf")], "padding": "b" * 250000}',
    ],
    ["tuple", '(0, {"depth": [float("inf")]})'],
    ["spend-reporting", '{"cost_usd": -float("inf")}'],
    ["nested-spend", '{"cost_usd": [0, -float("inf")]}'],
    ["array", 'array("d", [0.0, -float("inf")])'],
    ["dict items", 'D(answer="finite backing value")'],
    [
      "malformed spend plus nested number",
      '{"numbers": [0, -float("inf")], "cost_usd": {"estimate": 1}}',
    ],
  ])(
    "fails a try with non-finite numbers in its %s output before packing it",
    async (_, value) => {
      const done = await execute("Python", {
        args: FAIL_UNDER,
        agent: `
from array import array

class D(dict):
    def items(self):
        return [*super().items(), ("derived", -float("inf"))]

def target(row):
    if row["id"] == "${ROWS[0]}":
        return ${value}
    return {"answer": row["question"]}
`,
      });
      expect(expectGatedPythonUpload(done)).toMatchObject({
        status: "failed",
        error: "output contains a non-finite number",
        output: null,
      });
    },
  );

  it("uploads finite dict subclasses without calling values()", async () => {
    const done = await execute("Python", {
      args: FAIL_UNDER,
      agent: `
class R(dict):
    def values(self):
        raise NotImplementedError("use items() to serialize this result")

def target(row):
    return R(answer=row["question"])
`,
    });
    expect(done.code, done.stderr).toBe(0);
    expect(done.stderr).toBe("");
    expect(done.stdout).toContain("pass rate 1.00\n");
    expect(done.writes.map(({ name }) => name)).toEqual([
      "create",
      "results",
      "record",
    ]);
    expect(done.receipt).toBe(`${IDS.runId}\n`);
    expect(uploadedItems(done)).toEqual(
      ROWS.map((example_id, i) =>
        expect.objectContaining({
          example_id,
          status: "completed",
          output: { answer: `question ${i + 1}` },
        }),
      ),
    );
  });

  it("uploads finite outputs and pass_fail scores with a full pass rate", async () => {
    const done = await execute("Python", {
      args: FAIL_UNDER,
      agent: scoreAgent("pass_fail", '[0, {"depth": (-1.5,)}]'),
    });
    expect(done.code, done.stderr).toBe(0);
    expect(done.stderr).toBe("");
    expect(done.stdout).toContain("pass rate 1.00\n");
    expect(done.receipt).toBe(`${IDS.runId}\n`);
    expect(uploadedItems(done)).toEqual(
      ROWS.map((example_id, i) =>
        expect.objectContaining({
          example_id,
          status: "completed",
          output: { answer: `question ${i + 1}` },
          score_refs: [
            expect.objectContaining({ status: "assessed", value: 1 }),
          ],
        }),
      ),
    );
  });

  it("uploads and records harness tries even when their output contains non-finite numbers", async () => {
    const done = await execute("Harness", {
      args: FAIL_UNDER,
      nonFinite: "array",
    });
    expect(done.writes.map(({ name }) => name)).toEqual(["results", "record"]);
    expect(done.receipt).toBe(`${IDS.runId}\n`);
    expect(done.stdout).toContain("pass rate 0.00\n");
    expect(done.code, done.stderr).toBe(1);
    expect(done.stderr).toBe("pass rate 0.00 is below --fail-under 1.0\n");
    expect(uploadedItems(done)).toEqual(
      ROWS.map((example_id) =>
        expect.objectContaining({
          example_id,
          status: "failed",
          output: null,
          error: "output contains a non-finite number",
        }),
      ),
    );
  });
});

// Run the generated harness all the way through its CLI, parser, and upload.
// The stub emits raw JSON so 1e999 reaches Python as a non-finite number.
const HARNESS_DRIVER = `
import contextlib, runpy, sys, types

span = types.SimpleNamespace(
    get_span_context=lambda: types.SimpleNamespace(trace_id=1, span_id=2),
    set_attribute=lambda *args: None,
)
tracer = types.SimpleNamespace(start_as_current_span=lambda *a, **kw: contextlib.nullcontext(span))
provider = types.SimpleNamespace(get_tracer=lambda *a: tracer, force_flush=lambda: None)

def stub(name, **attrs):
    mod = sys.modules[name] = types.ModuleType(name)
    vars(mod).update(attrs)

stub("fi_instrumentation", register=lambda **kw: provider)
stub("fi_instrumentation.fi_types", ProjectType=types.SimpleNamespace(EXPERIMENT="experiment"))
stub("opentelemetry", baggage=types.SimpleNamespace(set_baggage=lambda *a, **kw: None),
     context=types.SimpleNamespace(attach=lambda *a: None, detach=lambda *a: None))
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name="__main__")
`;

async function executeHarness(firstEvent, { dryRun = false } = {}) {
  const dir = mkdtempSync(join(tmpdir(), "runner-non-finite-"));
  const receipt = join(dir, "receipt");
  const version = uuid("04");
  const rows = [
    { id: ROWS[0], question: "first task" },
    { id: ROWS[1], question: "second task" },
  ];
  const calls = [];
  const server = createServer(async (req, res) => {
    const path = new URL(req.url, "http://127.0.0.1").pathname;
    let raw = "";
    for await (const chunk of req) raw += chunk;
    const body = raw ? JSON.parse(raw) : null;
    const route = path.split("/").at(-2);
    calls.push({ method: req.method, route, body });
    const pairs = ({ example_id, trial_number }) => ({
      example_id,
      trial_number,
    });
    const result = {
      "get-dataset-table": () => ({
        column_config: [{ id: "q", name: "question" }],
        table: rows.map(({ id, question }) => ({
          row_id: id,
          q: { cell_value: question },
        })),
        metadata: { total_pages: 1 },
      }),
      [IDS.runId]: () => ({
        id: IDS.runId,
        dataset_id: IDS.datasetId,
        dataset_version_id: version,
        plan_size: rows.length,
        expected_items: rows.map(({ id }) => ({
          example_id: id,
          trial_number: 1,
        })),
      }),
      [version]: () => ({
        version: {
          id: version,
          metadata: {
            snapshot_format: "dataset-rows-v1",
            columns: [{ id: "q", name: "question" }],
          },
        },
        items: rows.map(({ id, question }) => ({
          example_id: id,
          legacy_row: id,
          input: { values: { q: question } },
        })),
        has_more: false,
      }),
      results: () => ({ run: { id: IDS.runId }, items: body.items.map(pairs) }),
      record: () => ({ run_id: IDS.runId, recorded: true }),
    }[route];
    if (!result) return res.writeHead(404).end();
    res.writeHead(200, { "Content-Type": "application/json" });
    res.end(JSON.stringify({ result: result() }));
  });
  try {
    writeFileSync(
      join(dir, "runner.py"),
      harnessScript({
        entry: catalogEntry("claude_code"),
        ids: { ...IDS, inputColumn: "question" },
      }),
    );
    writeFileSync(join(dir, "driver.py"), HARNESS_DRIVER);
    writeFileSync(
      join(dir, "sample_rows.jsonl"),
      rows.map((row) => JSON.stringify(row)).join("\n"),
    );
    writeFileSync(
      join(dir, "claude"),
      `#!/usr/bin/env python3
import sys
if "first task" in sys.argv[1:]:
    print(${JSON.stringify(firstEvent)})
else:
    print('{"type":"result","result":"ordinary answer","is_error":false}')
`,
      { mode: 0o755 },
    );
    await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
    const argv = ["-I", "driver.py", "runner.py", ...FAIL_UNDER];
    argv.push(...(dryRun ? ["--dry-run", "--trials", "3"] : ["--trials", "1"]));
    const { code, stdout, stderr } = await new Promise((resolve) => {
      execFile(
        "python3",
        argv,
        {
          cwd: dir,
          env: {
            PATH: `${dir}:${process.env.PATH}`,
            FI_BASE_URL: `http://127.0.0.1:${server.address().port}`,
            FI_API_KEY: "k",
            FI_SECRET_KEY: "s",
            FI_UPLOADED_RUN_FILE: receipt,
          },
          timeout: 5000,
        },
        (error, stdout, stderr) =>
          resolve({ code: error?.code ?? 0, stdout, stderr }),
      );
    });
    return {
      code,
      stdout,
      stderr,
      calls,
      receipt: existsSync(receipt) ? readFileSync(receipt, "utf8") : null,
    };
  } finally {
    await new Promise((resolve) => server.close(resolve));
    rmSync(dir, { recursive: true, force: true });
  }
}

const resultEvent = (fields) => `{"type":"result","is_error":false,${fields}}`;

function expectMixedHarnessTries(items, trials) {
  expect(items).toEqual([
    ...trials.map((trial_number) =>
      expect.objectContaining({
        example_id: ROWS[0],
        trial_number,
        status: "failed",
        output: null,
        cost: null,
        error: "output contains a non-finite number",
      }),
    ),
    ...trials.map((trial_number) =>
      expect.objectContaining({
        example_id: ROWS[1],
        trial_number,
        status: "completed",
        output: "ordinary answer",
      }),
    ),
  ]);
}

function expectMixedHarnessGate(done) {
  expect(done.stdout).toContain("pass rate 0.50\n");
  expect(done.code, done.stderr).toBe(1);
  expect(done.stderr).toBe("pass rate 0.50 is below --fail-under 1.0\n");
}

function previewedItems(stdout) {
  const preview = stdout.match(/^\{\n {2}"items":[\s\S]+?^\}$/m);
  expect(preview).not.toBeNull();
  return JSON.parse(preview[0]).items;
}

describe("L5-MJ-4: non-finite values reported by the Harness CLI", () => {
  it("previews all six dry-run tries when a JSON answer contains nested -Infinity", async () => {
    const done = await executeHarness(
      resultEvent('"result":{"numbers":[0,-1e999]}'),
      { dryRun: true },
    );
    expect(done.calls).toEqual([]);
    expect(done.receipt).toBeNull();
    expectMixedHarnessGate(done);
    expectMixedHarnessTries(previewedItems(done.stdout), [1, 2, 3]);
  });

  it("uploads both live tries when one CLI result reports a quoted -Infinity spend", async () => {
    const done = await executeHarness(
      resultEvent('"result":"first answer","total_cost_usd":"-inf"'),
    );
    const writes = done.calls.filter(({ method }) => method === "POST");
    expect(writes.map(({ route }) => route)).toEqual(["results", "record"]);
    expect(done.receipt).toBe(`${IDS.runId}\n`);
    expectMixedHarnessGate(done);
    expectMixedHarnessTries(writes[0].body.items, [1]);
  });

  it("previews a finite JSON answer without changing its type", async () => {
    const done = await executeHarness(
      resultEvent('"result":{"numbers":[0,2]}'),
      { dryRun: true },
    );
    // Stringify only the terminal preview, not the value in the upload preview.
    expect(done.code, done.stderr).toBe(0);
    expect(done.calls).toEqual([]);
    expect(done.receipt).toBeNull();
    expect(done.stdout).toContain("pass rate 1.00\n");
    expect(previewedItems(done.stdout)[0]).toMatchObject({
      status: "completed",
      output: { numbers: [0, 2] },
    });
  });
});
