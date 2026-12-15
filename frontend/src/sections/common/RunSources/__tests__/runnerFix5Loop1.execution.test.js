// Exercise the generated programs with real HTTP clients on loopback.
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
import { promisify } from "node:util";
import { describe, expect, it } from "vitest";
import { catalogEntry } from "../catalog";
import { harnessScript } from "../snippets/harness";
import { traceUploadScript } from "../snippets/python";
import { traceUploadScriptTs } from "../snippets/typescript";

const execute = promisify(execFile);
const uuid = (n) => `10000000-0000-4000-8000-${String(n).padStart(12, "0")}`;
const ids = { datasetId: uuid(1), experimentId: uuid(2), runId: uuid(3) };
const [pinnedId, captureId, exampleA, exampleB] = [4, 5, 6, 7].map(uuid);
const rowId = (n) => uuid(1000 + n);
const table = `/model-hub/develops/${ids.datasetId}/get-dataset-table/`;
const versions = `/model-hub/datasets/${ids.datasetId}/versions/`;
const runs = "/model-hub/experiment-runs/";
const resultsRoute = (id) => `${runs}${id}/results/`;
const recordRoute = (id) =>
  `/model-hub/experiments/v2/${ids.experimentId}/runs/${id}/record/`;
const pair = (example_id, trial_number = 1) => ({ example_id, trial_number });
const versionItem = (n, example_id, input) => ({
  legacy_row: rowId(n),
  example_id,
  input,
});
const captureMetadata = (column_order) => ({
  capture: "external-runner-v1",
  column_order,
});
const value = (id, n) => `value ${id} for row ${n}`;
const pageSize = 100;

function livePage(page, total, columns) {
  return {
    column_config: columns,
    table: Array.from(
      { length: Math.min(pageSize, total - page * pageSize) },
      (_, i) => {
        const n = page * pageSize + i + 1;
        return {
          row_id: rowId(n),
          ...Object.fromEntries(
            columns.map(({ id }) => [id, { cell_value: value(id, n) }]),
          ),
        };
      },
    ),
    metadata: { total_pages: Math.ceil(total / pageSize) },
  };
}

function modelHub({ pages, total, pinned, plan, history = plan, fail = {} }) {
  const calls = [];
  let capture;
  let activeRun = ids.runId;
  const server = createServer(async (req, res) => {
    const { pathname: path, searchParams: params } = new URL(
      req.url,
      "http://127.0.0.1",
    );
    req.setEncoding("utf8");
    let text = "";
    for await (const chunk of req) text += chunk;
    const body = text ? JSON.parse(text) : null;
    calls.push({
      method: req.method,
      path,
      params: Object.fromEntries(params),
      body,
    });
    function reply(result, status = 200) {
      res.writeHead(status, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ result }));
    }
    if (fail[path]) return reply("unavailable", fail[path]);
    switch (`${req.method} ${path}`) {
      case `GET ${table}`: {
        const page = Number(params.get("current_page_index"));
        return reply(livePage(page, total, pages[page]));
      }
      case `GET ${runs}${ids.runId}/`:
        if (!pinned) break;
        return reply({
          id: ids.runId,
          dataset_id: ids.datasetId,
          dataset_version_id: pinnedId,
          plan_size: plan.length,
          expected_items: plan,
        });
      case `GET ${runs}${ids.runId}/items/`:
        return reply({
          run_id: ids.runId,
          items: history.map((p) => ({ ...p, status: "failed" })),
          has_more: false,
        });
      case `GET ${versions}resolve/`:
        if (pinned) return reply({ version: { id: pinnedId } });
        break;
      case `GET ${versions}${pinnedId}/`:
        if (pinned) {
          return reply({
            version: { id: pinnedId, metadata: pinned.metadata },
            items: pinned.items,
            has_more: false,
          });
        }
        break;
      case `POST ${versions}`:
        capture = {
          version: { id: captureId, metadata: body.metadata },
          items: body.items.map(({ legacy_row_id, input }, i) => ({
            legacy_row: legacy_row_id,
            input,
            example_id: uuid(2000 + i),
          })),
          has_more: false,
        };
        return reply(capture.version, 201);
      case `GET ${versions}${captureId}/`:
        if (capture) return reply(capture);
        break;
      case `POST ${runs}`:
        activeRun = body.run_id;
        return reply({
          id: activeRun,
          status: "draft",
          dataset_version_id: body.dataset_version_id,
          experiment_id: body.experiment_id,
          expected_items: body.expected_items,
        });
      case `POST ${resultsRoute(activeRun)}`:
        return reply({
          run: { id: activeRun },
          items: body.items.map(({ example_id, trial_number }) =>
            pair(example_id, trial_number),
          ),
        });
      case `POST ${recordRoute(activeRun)}`:
        return reply({ run_id: activeRun, recorded: true });
    }
    return reply("unexpected route", 404);
  });
  return { server, calls };
}

const PY_DRIVER = `
import contextlib, runpy, sys, types

span = types.SimpleNamespace(
    get_span_context=lambda: types.SimpleNamespace(trace_id=1, span_id=2),
    set_attribute=lambda *a: None,
)
tracer = types.SimpleNamespace(start_as_current_span=lambda *a, **kw: contextlib.nullcontext(span))
provider = types.SimpleNamespace(get_tracer=lambda *a: tracer, force_flush=lambda: None)
sys.modules["fi_instrumentation"] = types.SimpleNamespace(register=lambda **kw: provider)
sys.modules["fi_instrumentation.fi_types"] = types.SimpleNamespace(
    ProjectType=types.SimpleNamespace(EXPERIMENT="experiment"))
sys.modules["opentelemetry"] = types.SimpleNamespace(
    trace=None, baggage=types.SimpleNamespace(set_baggage=lambda *a, **kw: None),
    context=types.SimpleNamespace(attach=lambda c: None, detach=lambda t: None))
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name="__main__")
`;
const TS_STUBS = {
  "@traceai/fi-core": `
export const ProjectType = { EXPERIMENT: "EXPERIMENT" };
export const register = () => ({
  getTracer: () => ({ startActiveSpan: (_n, _a, fn) => fn({
    spanContext: () => ({ traceId: "1".repeat(32) }), end() {},
  }) }),
  forceFlush: async () => {},
});
`,
  "@opentelemetry/api": `
export const context = { active: () => ({}), with: (_ctx, fn) => fn() };
export const propagation = { createBaggage: (b) => b, setBaggage: (ctx) => ctx };
`,
};

function setup(dir, language) {
  function write(path, text, options) {
    const file = join(dir, path);
    mkdirSync(dirname(file), { recursive: true });
    writeFileSync(file, text, options);
  }
  if (language === "TypeScript") {
    write("package.json", '{"type":"module"}');
    for (const [name, stub] of Object.entries(TS_STUBS)) {
      write(
        `node_modules/${name}/package.json`,
        '{"type":"module","main":"index.js"}',
      );
      write(`node_modules/${name}/index.js`, stub);
    }
    write(
      "runner.ts",
      traceUploadScriptTs({ entry: catalogEntry("custom_typescript"), ids }),
    );
    write("agent.ts", 'export const target = (row) => row.question ?? "ok";');
    return [
      process.execPath,
      "--no-warnings",
      "runner.ts",
      "--agent",
      "agent.ts:target",
    ];
  }
  write("driver.py", PY_DRIVER);
  if (language === "Agent Harness") {
    write(
      "runner.py",
      harnessScript({ entry: catalogEntry("claude_code"), ids }),
    );
    // The local CLI stub answers only when it sees the live input cell.
    write(
      "claude",
      `#!/usr/bin/env python3
import json, sys
saw_live_input = any(arg.startswith("value A for row ") for arg in sys.argv[1:])
print(json.dumps({"type": "result", "result": "saw live input" if saw_live_input else "input missing"}))
`,
      { mode: 0o755 },
    );
    const workdir = mkdtempSync(join(dir, "input-"));
    return ["python3", "-I", "driver.py", "runner.py", "--workdir", workdir];
  }
  write(
    "runner.py",
    traceUploadScript({ entry: catalogEntry("custom_python"), ids }),
  );
  write("agent.py", 'def target(row):\n    return row.get("question", "ok")\n');
  return [
    "python3",
    "-I",
    "driver.py",
    "runner.py",
    "--agent",
    "agent.py:target",
  ];
}

async function run(language, fixture, args = []) {
  const dir = mkdtempSync(join(tmpdir(), "runner-fix5-loop1-"));
  const receiptPath = join(dir, "receipt");
  const { server, calls } = modelHub(fixture);
  try {
    const [command, ...runnerArgs] = setup(dir, language);
    await new Promise((resolve, reject) => {
      server.once("error", reject);
      server.listen(0, "127.0.0.1", resolve);
    });
    const child = await execute(command, [...runnerArgs, ...args], {
      cwd: dir,
      env: {
        PATH: `${dir}:${process.env.PATH}`,
        FI_BASE_URL: `http://127.0.0.1:${server.address().port}`,
        FI_API_KEY: "k",
        FI_SECRET_KEY: "s",
        FI_UPLOADED_RUN_FILE: receiptPath,
      },
      timeout: 4000,
    }).then(
      (result) => ({ ...result, code: 0 }),
      (error) => {
        if (typeof error.code !== "number") throw error;
        return error;
      },
    );
    return {
      code: child.code,
      stderr: child.stderr,
      calls,
      posts: calls.filter(({ method }) => method === "POST"),
      receipt: existsSync(receiptPath)
        ? readFileSync(receiptPath, "utf8")
        : null,
    };
  } finally {
    await new Promise((resolve) => server.close(resolve));
    rmSync(dir, { recursive: true, force: true });
  }
}

const question = { id: "A", name: "question" };
const evidence = { id: "B", name: "evidence" };
const expected = { id: "B", name: "expected" };
const retry = ["--rows", "failed", "--run", ids.runId];
const pairedPlan = [pair(exampleA), pair(exampleB)];

function pinnedPages(pages) {
  return {
    pages,
    total: 101,
    pinned: {
      metadata: captureMetadata(["expected", "question"]),
      items: [1, 101].map((n, i) =>
        versionItem(n, pairedPlan[i].example_id, {
          expected: value("B", n),
          question: value("A", n),
        }),
      ),
    },
    plan: pairedPlan,
  };
}

function expectTwoPages(out) {
  expect(out.calls.filter(({ path }) => path === table)).toMatchObject(
    ["0", "1"].map((page) => ({
      method: "GET",
      params: { page_size: "100", current_page_index: page },
    })),
  );
}

function expectPageRefusal(out) {
  expectTwoPages(out);
  expect(out.code).toBe(1);
  expect(out.stderr).toBe(
    "Dataset columns changed while reading pages; try again.\n",
  );
  expect(out.posts).toEqual([]);
  expect(out.receipt).toBeNull();
}

describe.each(["Python", "TypeScript", "Agent Harness"])(
  "%s table pagination",
  (language) => {
    it("refuses a column rename on the second page even when the entry repeats", async () => {
      const renamed = { ...question, name: "renamed" };
      const pages = [
        [question, evidence, question],
        [renamed, evidence, renamed],
      ];
      const fixture =
        language === "Agent Harness"
          ? pinnedPages(pages)
          : { pages, total: 101 };
      expectPageRefusal(await run(language, fixture));
    });

    it("refuses a second-page reorder during a pinned failed-row retry", async () => {
      const fixture = pinnedPages([
        [expected, question],
        [question, expected],
      ]);
      expectPageRefusal(await run(language, fixture, retry));
    });

    it("accepts matching page columns after removing repeated entries", async () => {
      const fixture = pinnedPages([
        [expected, question, expected],
        [expected, question],
      ]);
      const out = await run(language, fixture, retry);
      expectTwoPages(out);
      expect(out.code, out.stderr).toBe(0);
      expect(out.stderr).toBe("");
      expect(out.posts.some(({ path }) => path === versions)).toBe(false);
      const runId =
        out.posts.find(({ path }) => path === runs)?.body.run_id ?? ids.runId;
      const items = out.posts.find(({ path }) => path === resultsRoute(runId))
        .body.items;
      expect(items).toEqual(pairedPlan.map((p) => expect.objectContaining(p)));
      expect(out.receipt).toBe(`${runId}\n`);
    });
  },
);

const one = { id: "B", name: "1" };
const nine = { id: "C", name: "9" };
const original = [one, nine, question];
const reordered = [question, nine, one];
const numericInput = {
  1: value("B", 1),
  9: value("C", 1),
  question: value("A", 1),
};

function expectNumericCapture(out) {
  expect(out.code, out.stderr).toBe(0);
  expect(out.stderr).toBe("");
  const createdRun = out.posts.find(({ path }) => path === runs).body;
  expect(out.posts.map(({ path }) => path)).toEqual([
    versions,
    runs,
    resultsRoute(createdRun.run_id),
    recordRoute(createdRun.run_id),
  ]);
  expect(out.posts[0].body).toMatchObject({
    parent_version_id: pinnedId,
    items: [{ legacy_row_id: rowId(1), input: numericInput }],
  });
  expect(out.posts[0].body.metadata).toEqual(
    captureMetadata(["question", "9", "1"]),
  );
  const fresh = pair(uuid(2000));
  expect(createdRun).toMatchObject({
    dataset_version_id: captureId,
    expected_items: [fresh],
  });
  expect(out.posts[2].body.items).toEqual([
    expect.objectContaining({
      ...fresh,
      status: "completed",
      output: numericInput.question,
    }),
  ]);
  expect(out.receipt).toBe(`${createdRun.run_id}\n`);
}

describe.each(["TypeScript", "Python"])(
  "%s numeric column order",
  (language) => {
    it("stores table order in the first capture after a reorder", async () => {
      const out = await run(language, {
        pages: [[...reordered, nine]],
        total: 1,
        pinned: {
          metadata: { snapshot_format: "dataset-rows-v1", columns: original },
          items: [
            versionItem(1, exampleA, {
              values: Object.fromEntries(
                original.map(({ id }) => [id, value(id, 1)]),
              ),
            }),
          ],
        },
      });
      expectNumericCapture(out);
    });

    it("makes a fresh capture for a pinned retry after a pure reorder", async () => {
      const out = await run(
        language,
        {
          pages: [reordered],
          total: 1,
          pinned: {
            metadata: captureMetadata(["1", "9", "question"]),
            items: [versionItem(1, exampleA, numericInput)],
          },
          plan: [pair(exampleA)],
        },
        retry,
      );
      expectNumericCapture(out);
    });
  },
);

const sparsePlan = [pair(exampleA, 1), pair(exampleA, 3)];
const sharedPlan = [...sparsePlan, pair(exampleB, 1)];

function sharedRow(plan, history) {
  return {
    pages: [[{ id: "A", name: "input" }]],
    total: 1,
    pinned: {
      metadata: captureMetadata(["input"]),
      items: [exampleA, exampleB].map((id) =>
        versionItem(1, id, { input: value("A", 1) }),
      ),
    },
    plan,
    history,
  };
}

function expectHarnessFiling(out, plan, retry = false) {
  expect(out.code, out.stderr).toBe(0);
  expect(out.stderr).toBe("");
  expect(out.calls.map(({ path }) => path)).toContain(
    `${versions}${pinnedId}/`,
  );
  const runId = retry ? out.posts[0].body.run_id : ids.runId;
  if (retry) expect(runId).not.toBe(ids.runId);
  expect(out.posts.map(({ path }) => path)).toEqual([
    ...(retry ? [runs] : []),
    resultsRoute(runId),
    recordRoute(runId),
  ]);
  expect(out.posts[retry ? 1 : 0].body.items).toEqual(
    plan.map((p) =>
      expect.objectContaining({
        ...p,
        status: "completed",
        output: "saw live input",
      }),
    ),
  );
  expect(out.receipt).toBe(`${runId}\n`);
}

describe("Agent Harness shared live row", () => {
  it("runs planned tries when a later unplanned example points to the same row", async () => {
    const out = await run("Agent Harness", sharedRow(sparsePlan), [
      "--trials",
      "3",
    ]);
    expectHarnessFiling(out, sparsePlan);
  });

  it("runs both planned examples at the same trial on one live row", async () => {
    const out = await run("Agent Harness", sharedRow(sharedPlan), [
      "--trials",
      "3",
      "--limit",
      "1",
    ]);
    expectHarnessFiling(out, sharedPlan);
  });

  it.each([
    ["failed", [pair(exampleA, 1)]],
    ["new", [pair(exampleA, 3), pair(exampleB, 1)]],
  ])(
    "selects only %s pairs on a shared live row",
    async (mode, selectedPlan) => {
      const out = await run(
        "Agent Harness",
        sharedRow(sharedPlan, [pair(exampleA, 1)]),
        ["--trials", "3", "--rows", mode],
      );
      expectHarnessFiling(out, selectedPlan, mode === "failed");
    },
  );
});

// CONTRACT (c): a row's number (12) and T-number (T12) are its position in the
// live table, so the run's plan must not shift them.
const [exampleR1, exampleR2, exampleR3] = [8, 9, 10].map(uuid);
const threeRows = {
  pages: [[{ id: "A", name: "input" }]],
  total: 3,
  pinned: {
    metadata: captureMetadata(["input"]),
    items: [exampleR1, exampleR2, exampleR3].map((id, i) =>
      versionItem(i + 1, id, { input: value("A", i + 1) }),
    ),
  },
  plan: [pair(exampleR2), pair(exampleR3)],
};

describe("Agent Harness row numbers under a partial plan", () => {
  it.each([["2"], ["T2"]])(
    "--rows %s selects the second live row when the plan leaves out the first",
    async (selector) => {
      const out = await run("Agent Harness", threeRows, ["--rows", selector]);
      expectHarnessFiling(out, [pair(exampleR2)]);
    },
  );

  it("--rows with the second row's id selects that row under the same plan", async () => {
    const out = await run("Agent Harness", threeRows, ["--rows", rowId(2)]);
    expectHarnessFiling(out, [pair(exampleR2)]);
  });
});

// CONTRACT (b): a column that appears only on a later page is a change between
// pages, whatever its name; the page check comes before the name checks.
describe.each(["Python", "TypeScript", "Agent Harness"])(
  "%s later-page columns",
  (language) => {
    it.each([
      ["a column named id", { id: "C", name: "id" }],
      ["a second column named question", { id: "C", name: "question" }],
    ])(
      "refuses %s that appears only on page two as a change between pages",
      async (_, extra) => {
        const fixture = pinnedPages([
          [expected, question],
          [expected, question, extra],
        ]);
        expectPageRefusal(await run(language, fixture, retry));
      },
    );
  },
);

// The runner never prints FI_BASE_URL: a failed read of the run or of its
// pinned version is one plain line, not a traceback that carries the URL.
describe("Agent Harness plan reads that fail", () => {
  it.each([
    ["the run's plan", `${runs}${ids.runId}/`],
    ["the run's dataset version", `${versions}${pinnedId}/`],
  ])(
    "a 503 on %s is one plain line without the base URL",
    async (what, path) => {
      const out = await run("Agent Harness", {
        ...threeRows,
        fail: { [path]: 503 },
      });
      expect(out.code).toBe(1);
      expect(out.stderr).toBe(`could not read ${what} (HTTP 503); try again\n`);
      expect(out.stderr).not.toContain("127.0.0.1");
      expect(out.posts).toEqual([]);
      expect(out.receipt).toBeNull();
    },
  );
});
