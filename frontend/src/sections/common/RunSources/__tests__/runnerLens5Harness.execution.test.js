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
import { join } from "node:path";
import process from "node:process";
import { promisify } from "node:util";
import { describe, expect, it } from "vitest";
import { catalogEntry } from "../catalog";
import { harnessScript } from "../snippets/harness";
import { uuid } from "./runnerUploadFixture";

const exec = promisify(execFile);
const ids = {
  datasetId: uuid("01"),
  experimentId: uuid("02"),
  runId: uuid("03"),
  inputColumn: "question",
};
const versionId = uuid("04");
const rows = [uuid("11"), uuid("12")];
const examples = [uuid("21"), uuid("22")];
const columns = [
  { id: uuid("31"), name: "question" },
  { id: uuid("32"), name: "label" },
];
const prompts = ["Question 1", "Question 2"];
const labels = ["First", "Second"];
const values = prompts.map((prompt, i) => ({
  [columns[0].id]: prompt,
  [columns[1].id]: labels[i],
}));
// Same snake-case table and version-items shapes as the Django serializers.
const table = rows.map((row_id, i) => ({
  row_id,
  order: i,
  ...Object.fromEntries(
    Object.entries(values[i]).map(([id, cell_value]) => [id, { cell_value }]),
  ),
}));
const items = examples.map((example_id, i) => ({
  example_id,
  legacy_row: rows[i],
  input: { values: values[i] },
}));
const pair = (example_id, trial_number = 1) => ({ example_id, trial_number });
const plan = examples.map((id) => pair(id));
const datasetRows = { snapshot_format: "dataset-rows-v1", columns };
const capture = {
  capture: "external-runner-v1",
  column_order: columns.map(({ name }) => name),
};
const captureItems = items.map((item, i) => ({
  ...item,
  input: { label: labels[i], question: prompts[i] }, // JSON keys need not be ordered
}));
const runs = "/model-hub/experiment-runs/";
const resultsRoute = (runId) => `${runs}${runId}/results/`;
const recordRoute = (runId) =>
  `/model-hub/experiments/v2/${ids.experimentId}/runs/${runId}/record/`;
const run = `${runs}${ids.runId}/`;
const route = {
  table: `/model-hub/develops/${ids.datasetId}/get-dataset-table/`,
  run,
  version: `/model-hub/datasets/${ids.datasetId}/versions/${versionId}/`,
  history: `${run}items/`,
  results: resultsRoute(ids.runId),
  record: recordRoute(ids.runId),
};

const driver = `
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
    baggage=types.SimpleNamespace(set_baggage=lambda *a, **kw: None),
    context=types.SimpleNamespace(attach=lambda *a: None, detach=lambda *a: None))
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name="__main__")
`;

async function execute({
  live = table,
  pinned = items,
  metadata = datasetRows,
  version = { id: versionId, metadata },
  versionPage = {},
  planned = plan,
  runHeader = {},
  history = [[]],
  historyRunIds = [],
  createdPlanOverride,
  args = [],
} = {}) {
  const dir = mkdtempSync(join(tmpdir(), "harness-lens5-"));
  const receiptPath = join(dir, "receipt");
  const marker = join(dir, "cli-ran");
  const posts = [];
  let created;
  const server = createServer(async (req, res) => {
    const { pathname, searchParams } = new URL(req.url, "http://127.0.0.1");
    const page = Number(searchParams.get("offset")) / 500;
    let raw = "";
    for await (const chunk of req) raw += chunk;
    const body = raw ? JSON.parse(raw) : null;
    if (req.method === "POST") posts.push({ path: pathname, body });
    const reply = (result, status = result ? 200 : 404) => {
      res.writeHead(status, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ status: status === 200, result }));
    };
    if (pathname === runs && req.method === "POST") {
      created = body;
      return reply({
        id: body.run_id,
        status: "draft",
        dataset_version_id: body.dataset_version_id,
        experiment_id: body.experiment_id,
        expected_items: createdPlanOverride ?? body.expected_items,
      });
    }
    if (
      req.method === "POST" &&
      pathname === route.results &&
      body.items.some((sent) =>
        history
          .flat()
          .some(
            (item) =>
              item.example_id === sent.example_id &&
              item.trial_number === sent.trial_number &&
              ["completed", "failed", "skipped"].includes(item.status),
          ),
      )
    ) {
      // Django only replays an identical terminal result receipt AND payload;
      // the echo CLI produces a new payload, which cannot overwrite history.
      res.writeHead(409, { "Content-Type": "application/json" });
      return res.end(
        JSON.stringify({ message: "terminal run item cannot be overwritten" }),
      );
    }
    const target = created?.run_id ?? ids.runId;
    const result = {
      [route.table]: {
        table: live,
        column_config: columns,
        metadata: { total_pages: 1 },
      },
      [route.run]: {
        dataset_version_id: versionId,
        plan_size: planned.length,
        expected_items: planned,
        ...runHeader,
      },
      [route.version]: {
        version,
        items: pinned,
        has_more: false,
        ...versionPage,
      },
      [route.history]: {
        run_id: historyRunIds[page] ?? ids.runId,
        items: history[page] ?? [],
        has_more: page + 1 < history.length,
      },
      [resultsRoute(target)]: {
        run: { id: target },
        items: body?.items?.map(({ example_id, trial_number }) =>
          pair(example_id, trial_number),
        ),
      },
      [recordRoute(target)]: { run_id: target, recorded: true },
    }[pathname];
    reply(result);
  });
  try {
    writeFileSync(
      join(dir, "runner.py"),
      harnessScript({ entry: catalogEntry("claude_code"), ids }),
    );
    writeFileSync(join(dir, "driver.py"), driver);
    writeFileSync(
      join(dir, "claude"),
      `#!/usr/bin/env python3
import json, sys
from pathlib import Path

with Path(${JSON.stringify(marker)}).open("a") as calls:
    calls.write("x")
prompt = sys.argv[sys.argv.index("-p") + 1]
print(json.dumps({"type": "result", "result": prompt, "is_error": False}))
`,
      { mode: 0o755 },
    );
    const workdir = join(dir, "input");
    mkdirSync(workdir);
    await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
    const child = await exec(
      "python3",
      ["-I", "driver.py", "runner.py", "--workdir", workdir, ...args],
      {
        cwd: dir,
        timeout: 4000,
        env: {
          PATH: `${dir}:${process.env.PATH}`,
          FI_BASE_URL: `http://127.0.0.1:${server.address().port}`,
          FI_API_KEY: "k",
          FI_SECRET_KEY: "s",
          FI_UPLOADED_RUN_FILE: receiptPath,
        },
      },
    ).then(
      (out) => ({ ...out, code: 0 }),
      (err) => {
        if (typeof err.code !== "number") throw err;
        return err;
      },
    );
    return {
      code: child.code,
      stderr: child.stderr,
      posts,
      cliCalls: existsSync(marker) ? readFileSync(marker, "utf8").length : 0,
      receipt: existsSync(receiptPath)
        ? readFileSync(receiptPath, "utf8")
        : null,
    };
  } finally {
    await new Promise((resolve) => server.close(resolve));
    rmSync(dir, { recursive: true, force: true });
  }
}

function expectRefusal(out, message) {
  expect(out).toEqual({
    code: 1,
    stderr: `${message}\n`,
    posts: [],
    cliCalls: 0,
    receipt: null,
  });
}

function expectUpload(out, pairs = plan, retry = false) {
  expect(out.code, out.stderr).toBe(0);
  expect(out.stderr).toBe("");
  expect(out.cliCalls).toBe(pairs.length);
  const runId = retry ? out.posts[0].body.run_id : ids.runId;
  if (retry) {
    expect(runId).toMatch(/^[0-9a-f-]{36}$/);
    expect(runId).not.toBe(ids.runId);
    expect(out.posts[0].body).toMatchObject({
      experiment_id: ids.experimentId,
      dataset_version_id: versionId,
      expected_items: pairs,
      metadata: { retry_of_run_id: ids.runId },
    });
  }
  expect(out.posts.map(({ path }) => path)).toEqual([
    ...(retry ? [runs] : []),
    resultsRoute(runId),
    recordRoute(runId),
  ]);
  expect(out.posts[retry ? 1 : 0].body.items).toEqual(
    pairs.map((p) =>
      expect.objectContaining({
        ...p,
        output: prompts[examples.indexOf(p.example_id)],
        status: "completed",
      }),
    ),
  );
  expect(out.receipt).toBe(`${runId}\n`);
}

const edited = [
  table[0],
  { ...table[1], [columns[0].id]: { cell_value: "Edited question 2" } },
];
const changed = (label) =>
  `row ${label} changed since run ${ids.runId} was planned; start a new run`;

const sparseLive = [
  table[0],
  { row_id: rows[1], order: 1, [columns[0].id]: table[1][columns[0].id] },
];
const sparsePinned = [
  items[0],
  { ...items[1], input: { values: { [columns[0].id]: prompts[1] } } },
];
const versionReadError = (expected) =>
  `GET ${route.version}: invalid response (expected ${expected})`;

describe("L5-MJ-1: Agent Harness pinned input identity", () => {
  it("refuses edited input returned for a different version on the pinned URL", async () => {
    const pinned = [
      items[0],
      {
        ...items[1],
        input: {
          values: { ...values[1], [columns[0].id]: "Edited question 2" },
        },
      },
    ];
    expectRefusal(
      await execute({
        live: edited,
        pinned,
        version: { id: uuid("44"), metadata: datasetRows },
      }),
      versionReadError("result.version.id matching the requested version"),
    );
  });

  it("refuses a string version header without a traceback", async () => {
    expectRefusal(
      await execute({ version: versionId }),
      versionReadError("result.version.id matching the requested version"),
    );
  });

  it("accepts the pinned version ID in uppercase", async () => {
    expectUpload(
      await execute({
        version: { id: versionId.toUpperCase(), metadata: datasetRows },
      }),
    );
  });

  it("runs an unchanged native row with no label cell in either read", async () => {
    expectUpload(await execute({ live: sparseLive, pinned: sparsePinned }));
  });

  it("distinguishes an absent native cell from a saved explicit null", async () => {
    const pinned = [
      items[0],
      {
        ...items[1],
        input: { values: { ...values[1], [columns[1].id]: null } },
      },
    ];
    expectRefusal(
      await execute({ live: sparseLive, pinned }),
      changed(rows[1]),
    );
  });

  it("refuses an edit to the second live question before invoking the CLI", async () => {
    expectRefusal(await execute({ live: edited }), changed("Second"));
  });

  it.each([
    [
      "reordered dataset columns",
      { ...datasetRows, columns: [...columns].reverse() },
      items,
    ],
    [
      "reordered capture columns",
      { ...capture, column_order: ["label", "question"] },
      captureItems,
    ],
    ["missing capture order", { capture: "external-runner-v1" }, captureItems],
    [
      "unknown snapshot format",
      { snapshot_format: "old-format", columns },
      items,
    ],
  ])(
    "refuses %s even when the saved values match",
    async (_, metadata, pinned) => {
      expectRefusal(await execute({ metadata, pinned }), changed("First"));
    },
  );

  it("refuses an external capture whose stored value does not exactly match", async () => {
    const pinned = [
      captureItems[0],
      {
        ...captureItems[1],
        input: { ...captureItems[1].input, question: "Question 2 " },
      },
    ];
    expectRefusal(
      await execute({ metadata: capture, pinned }),
      changed("Second"),
    );
  });

  it("checks every selected pinned example even if two point to the same live row", async () => {
    const pinned = [items[0], { ...items[1], legacy_row: rows[0] }];
    expectRefusal(await execute({ pinned }), changed("First"));
  });

  it.each([
    ["dataset snapshot", datasetRows, items],
    ["external capture", capture, captureItems],
  ])("runs an unchanged %s", async (_, metadata, pinned) => {
    expectUpload(await execute({ metadata, pinned }));
  });

  it("does not check a row that is not selected", async () => {
    expectUpload(await execute({ live: edited, args: ["--rows", "first"] }), [
      plan[0],
    ]);
  });
});

const noLiveRow = (count) =>
  `run ${ids.runId} has ${count} planned ${count === 1 ? "try" : "tries"} with no live row`;
const withStatus = (p, status) => ({ ...p, status });

const planReadError = `run ${ids.runId} did not return a complete, valid plan`;

describe("L5-MJ-2: Agent Harness plan completeness", () => {
  it.each([
    ["truncated", [plan[0]]],
    ["omitted", undefined],
    ["repeated", [plan[0], plan[0], plan[1]]],
    ["fractional", [plan[0], plan[1], pair(examples[0], 2.5)]],
  ])(
    "refuses a %s plan advertised as three tries",
    async (_, expected_items) => {
      const rowId = uuid("13");
      const exampleId = uuid("23");
      const out = await execute({
        live: [...table, { ...table[1], row_id: rowId, order: 2 }],
        pinned: [
          ...items,
          { ...items[1], legacy_row: rowId, example_id: exampleId },
        ],
        runHeader: { plan_size: 3, expected_items },
      });
      expectRefusal(out, planReadError);
    },
  );

  it("refuses a truncated version page for a label shared by two planned rows", async () => {
    const live = [
      table[0],
      { ...table[1], [columns[1].id]: { cell_value: "First" } },
    ];
    const out = await execute({
      live,
      pinned: [items[0]],
      versionPage: { has_more: undefined },
      args: ["--rows", "First"],
    });
    expectRefusal(
      out,
      versionReadError("result.items array and result.has_more boolean"),
    );
  });

  it("runs both planned rows for a shared label on a complete version page", async () => {
    const live = [
      table[0],
      { ...table[1], [columns[1].id]: { cell_value: "First" } },
    ];
    const pinned = [
      items[0],
      {
        ...items[1],
        input: { values: { ...values[1], [columns[1].id]: "First" } },
      },
    ];
    expectUpload(await execute({ live, pinned, args: ["--rows", "First"] }));
  });

  it("refuses a plan when a deleted live row leaves two tries unmapped", async () => {
    const out = await execute({
      live: [table[0]],
      planned: [...plan, pair(examples[1], 3)],
    });
    expectRefusal(out, noLiveRow(2));
  });

  it("refuses a plan when a pinned example has a null legacy_row", async () => {
    const pinned = [items[0], { ...items[1], legacy_row: null }];
    expectRefusal(await execute({ pinned }), noLiveRow(1));
  });

  it("refuses a plan when a planned example is absent from the version page", async () => {
    expectRefusal(await execute({ pinned: [items[0]] }), noLiveRow(1));
  });

  it.each([
    ["failed", [plan.map((p) => withStatus(p, "failed"))]],
    ["new", [[]]],
  ])(
    "refuses missing tries in the --rows %s selection",
    async (mode, history) => {
      const out = await execute({
        live: [table[0]],
        history,
        args: ["--rows", mode],
      });
      expectRefusal(out, noLiveRow(1));
    },
  );

  it("names explicit entries that have no planned live row", async () => {
    const out = await execute({
      planned: [plan[0]],
      args: ["--rows", "first, Second, unknown"],
    });
    expectRefusal(
      out,
      '--rows did not match planned live rows: "Second", "unknown"',
    );
  });

  it("runs planned trial 2 even when the harness defaults to one trial", async () => {
    const planned = [plan[0], pair(examples[0], 2)];
    expectUpload(await execute({ planned }), planned);
  });

  it("runs planned tries for a confirmed explicit subset without requiring other rows", async () => {
    const out = await execute({
      live: [table[0]],
      args: ["--rows", "FIRST,T1"],
    });
    expectUpload(out, [plan[0]]);
  });

  it("does not count rows intentionally excluded by --limit as missing", async () => {
    expectUpload(await execute({ args: ["--limit", "1"] }), [plan[0]]);
  });

  it.each([
    [
      "failed",
      [withStatus(plan[0], "failed"), withStatus(plan[1], "completed")],
    ],
    ["new", [withStatus(plan[1], "completed")]],
  ])(
    "ignores absent rows outside the --rows %s selection",
    async (mode, seen) => {
      const out = await execute({
        live: [table[0]],
        history: [seen],
        args: ["--rows", mode],
      });
      expectUpload(out, [plan[0]], mode === "failed");
    },
  );
});

const twoTrials = [plan[0], pair(examples[0], 2)];
const historyArgs = (mode) => [
  "--rows",
  mode,
  "--run",
  ids.runId,
  "--trials",
  "2",
];
const seenFailed = withStatus(twoTrials[0], "failed");
const seenCompleted = withStatus(twoTrials[1], "completed");

describe("L5-MJ-3: Agent Harness trial history", () => {
  it("refuses a later history page from another run before any write", async () => {
    const out = await execute({
      planned: twoTrials,
      history: [
        [seenFailed],
        [withStatus(twoTrials[0], "completed"), seenCompleted],
      ],
      historyRunIds: [ids.runId, uuid("44")],
      args: historyArgs("failed"),
    });
    expectRefusal(
      out,
      `GET ${route.history}: invalid response (expected result.run_id matching the requested run)`,
    );
  });

  it("does not create a retry if no planned trial failed", async () => {
    const out = await execute({
      planned: twoTrials,
      history: [[withStatus(twoTrials[0], "completed"), seenCompleted]],
      args: historyArgs("failed"),
    });
    expect(out).toEqual({
      code: 0,
      stderr: "",
      posts: [],
      cliCalls: 0,
      receipt: null,
    });
  });

  it("does not invoke the CLI if the new retry admits a different plan", async () => {
    const out = await execute({
      planned: twoTrials,
      history: [[seenFailed, seenCompleted]],
      createdPlanOverride: [twoTrials[1]],
      args: historyArgs("failed"),
    });
    expect(out.code).toBe(1);
    expect(out.stderr).toBe(
      `could not create a retry for run ${ids.runId} (invalid response)\n`,
    );
    expect(out.posts.map(({ path }) => path)).toEqual([runs]);
    expect(out.cliCalls).toBe(0);
    expect(out.receipt).toBeNull();
  });

  it.each([
    ["on the same page", [[seenFailed, seenCompleted]]],
    ["across pages", [[seenFailed], [seenCompleted]]],
  ])("retries trial 1 when trial 2 completed %s", async (_, history) => {
    const out = await execute({
      planned: twoTrials,
      history,
      args: historyArgs("failed"),
    });
    expectUpload(out, [twoTrials[0]], true);
  });

  it("does not retry an earlier completed trial when the later trial failed", async () => {
    const out = await execute({
      planned: twoTrials,
      history: [
        [
          withStatus(twoTrials[0], "completed"),
          withStatus(twoTrials[1], "failed"),
        ],
      ],
      args: historyArgs("failed"),
    });
    expectUpload(out, [twoTrials[1]], true);
  });

  it.each(["completed", "failed"])(
    "runs the new trial even though another trial of that example was %s",
    async (status) => {
      const out = await execute({
        planned: twoTrials,
        history: [[withStatus(twoTrials[0], status)]],
        args: historyArgs("new"),
      });
      expectUpload(out, [twoTrials[1]]);
    },
  );

  it("retries a planned failed pair and ignores failed history outside the plan", async () => {
    const out = await execute({
      planned: [twoTrials[0]],
      history: [[seenFailed], [withStatus(twoTrials[1], "failed")]],
      args: historyArgs("failed"),
    });
    expectUpload(out, [twoTrials[0]], true);
  });
});
