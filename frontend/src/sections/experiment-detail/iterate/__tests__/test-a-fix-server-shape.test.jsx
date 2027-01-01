// Test a fix on the answers a server sent (GET datasets/<id>/runs/ and
// .../results/?shape=matrix, through the real axios instance): a run is
// called `#4`, its model stands in `config.model.name`, a try's result is
// true / false. The server starts one trial on the chosen rows and refuses to
// keep the others' results (serializers/experiment_iterate.py), and compares
// runs only on the same rows (services/results_selection.py).
import React from "react";
import { AxiosError } from "axios";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  cleanup,
  configure,
  fireEvent,
  render,
  screen,
  waitFor,
} from "src/utils/test-utils";
import axios from "src/utils/axios";
import { runModelOf } from "src/sections/common/RunSources/rerunWhere";
import { enqueueSnackbar } from "src/components/snackbar";
import { bannerPairOf } from "../bannerPair";
import { triesText } from "../fixVerdict";
import {
  collectChanges,
  landsAs,
  scopeSets,
  unsupportedIterationReason,
} from "../iterateModel";
import { summarizeIteration } from "../iterateSummary";
import { resetIterateStore, useIterateStore } from "../iterateStore";
import { initialDraft } from "../useIterateDock";
import IterateDock from "../IterateDock";

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/snackbar", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));
// The first answer waits for the API contract, a large module.
configure({ asyncUtilTimeout: 10_000 });

const DATASET = "2d9f674c-fd9a-4f6f-a9c0-e42a6956ca26";
const EXPERIMENT = "9a73dcbd-670d-4f03-922e-8c7a252a10d2";
const PARENT = "95e0ddf3-8d05-5ac0-93bf-4005ea8ea9ce";
const CHILD = "21ad507f-9455-5c2c-893c-6f9bce4bced9";

const row = (run_id, ordinal, name, total, config) => ({
  run_id,
  dataset_id: DATASET,
  experiment_id: EXPERIMENT,
  experiment_name: "Prompts",
  ordinal,
  label: `#${ordinal}`,
  name,
  kind: "execution",
  source: "native",
  task_kind: "prompt",
  listed: true,
  trials: 1,
  status: "completed",
  progress: {
    status: "Completed",
    unit: "examples",
    total,
    done: total,
    scored: total,
    errors: 0,
    recorded: total,
    recorded_unit: "trials",
    trial_total: total,
    availability: null,
  },
  config,
  parent_run_id: null,
  iteration: null,
});
const parent = row(PARENT, 4, "Describe v2-gpt-4o", 3, {
  model: { name: "gpt-4o", params: { temperature: 0.2, max_tokens: 400 } },
  tools: [],
});
const child = row(CHILD, 8, "Iteration", 2, {
  model: { name: "gpt-4o", params: {} },
  tools: [],
});

const ROWS = [
  "716373ae-5a60-5a03-9ffa-f7d706109259",
  "9645bd5e-6445-536e-b12c-d03792240845",
  "02dd97e2-5dc6-57b6-a0be-251deb8e2702",
];
const cell = (passed) => ({
  trials: [passed],
  trial_numbers: [1],
  cost_usd: [0.000087],
  wall_ms: [894.5],
  trace_ids: ["e3d7f3fe-d2fc-4272-87c5-3f9cc3843122"],
  trace_summary: [{ status: "completed", trial_number: 1, carried: false }],
  carried: [false],
});
const matrixOf = (runs) => ({
  total: ROWS.length,
  scope: { complete: true },
  columns: Object.fromEntries(
    Object.keys(runs).map((id) => [
      id,
      { trials: 1, status: "completed", pass_fail_evals: 2 },
    ]),
  ),
  rows: ROWS.map((row_id, i) => ({
    row_id,
    label: String(i + 1),
    n: i + 1,
    cells: Object.fromEntries(
      Object.entries(runs).map(([id, results]) => [id, cell(results[i])]),
    ),
  })),
  pagination: {
    page: 0,
    page_size: 500,
    total: ROWS.length,
    has_more: false,
    next: null,
  },
});
// Rows 1 and 2 fail on #4, row 3 passes.
const matrix = matrixOf({ [PARENT]: [false, false, true] });

describe("the rules on the server's shapes", () => {
  it("promises no number for the new run, and no comparison it cannot give", () => {
    const at = (more) =>
      landsAs({ parent, datasetRuns: [parent], parentLabel: "#4", ...more });
    expect(at({ rowCount: 3 })).toMatchObject({
      sentence: 'Lands as a new run in "Prompts", compared with #4.',
      comparable: true,
      newExperiment: false,
    });
    expect(at({ rowCount: 2, leftOut: 1 })).toMatchObject({
      sentence:
        'Lands as a new run in "Prompts" with only these 2 rows. To compare it with #4 in full, rerun all rows.',
      comparable: false,
    });
    expect(
      at({ parent: { ...parent, trials: 3 }, rowCount: 3, trials: 1 }).sentence,
    ).toBe('Lands as a new run in "Prompts" with 1 trial per row; #4 ran 3.');
    // The server has no limit of 12 runs: it stays in the same experiment.
    const many = Array.from({ length: 14 }, (_, i) => ({
      ...parent,
      run_id: `r${i}`,
      label: `#${i + 1}`,
    }));
    expect(at({ datasetRuns: many, rowCount: 3 })).toMatchObject({
      sentence: 'Lands as a new run in "Prompts", compared with #4.',
      newExperiment: false,
    });
    expect(at({ parent: { ...parent, experiment_name: null } }).sentence).toBe(
      "Lands as a new run, compared with #4.",
    );
  });

  it("reads the model and settings; an emptied field changes nothing", () => {
    expect(runModelOf(parent.config)).toBe("gpt-4o");
    expect(runModelOf({ model: { id: "gpt-4.1" } })).toBe("gpt-4.1");
    // An endpoint run has no config to read.
    expect(runModelOf({})).toBeNull();
    const changes = (model) => collectChanges(parent.config, { model });
    expect(changes({ id: "gpt-4o", temperature: 0.2, maxTokens: 400 })).toEqual(
      [],
    );
    expect(changes({ temperature: null, maxTokens: null })).toEqual([]);
    expect(changes({ id: "gpt-4o-mini", temperature: 0 })).toEqual([
      { axis: "model", field: "id", value: "gpt-4o-mini" },
      { axis: "params", field: "temperature", value: 0 },
    ]);
    // Settings an older form saved.
    expect(
      collectChanges(
        { model: { name: "gpt-4o", params: { maxTokens: 400 } } },
        { model: { maxTokens: 400 } },
      ),
    ).toEqual([]);
  });

  it("counts failed rows and what a full run fixed", () => {
    const sets = scopeSets(matrix, PARENT, {});
    expect(sets.failed).toEqual(ROWS.slice(0, 2));
    expect(sets.failedEvery).toEqual(ROWS.slice(0, 2));
    const both = matrixOf({
      [PARENT]: [false, false, true],
      [CHILD]: [true, false, true],
    });
    const s = summarizeIteration(both, PARENT, CHILD);
    expect([s.fixed, s.stillFailing, s.newFailures]).toEqual([
      [ROWS[0]],
      [ROWS[1]],
      [],
    ]);
    expect(triesText(both.rows[0].cells[CHILD])).toBe("1/1");
  });

  it.each(["all", "failed", "rows", "row"])(
    "opens on scope %s in a state the server starts",
    (scope) => {
      const d = initialDraft(
        { ...parent, trials: 3 },
        { runId: PARENT, scope, rows: [ROWS[0]] },
      );
      expect(
        unsupportedIterationReason({ kind: "prompt", ...d, carriedCount: 2 }),
      ).toBeNull();
    },
  );

  it("names the way out in the panel's words", () => {
    const on = { kind: "prompt", trials: 1 };
    expect(
      unsupportedIterationReason({ ...on, carriedCount: 2, carryOver: true }),
    ).toMatch(/"Leave them out"/);
    expect(unsupportedIterationReason({ ...on, then: {} })).toMatch(
      /"Also verify the other rows"/,
    );
  });

  it("shows no result banner for a run that has no comparison", () => {
    const last = { datasetId: DATASET, baseId: PARENT, runId: CHILD };
    const page = {
      pathname: "/x/paths",
      datasetId: DATASET,
      runIds: [PARENT, CHILD],
      baselineId: PARENT,
    };
    expect(
      bannerPairOf({ ...page, last: { ...last, compareUrl: null } }),
    ).toBeNull();
    expect(
      bannerPairOf({ ...page, last: { ...last, compareUrl: "/c" } }),
    ).toMatchObject({ baseId: PARENT, candId: CHILD });
  });
});

describe("the panel, from the rows to the new run", () => {
  let adapter;
  let sent;
  let runs;
  beforeEach(() => {
    // As the built app: it sends a change's number, which the generated
    // contract calls an object, and the server takes it.
    vi.stubEnv("VITE_API_CONTRACTS", "off");
    window.history.pushState(
      {},
      "",
      `/dashboard/develop/experiment/${EXPERIMENT}/paths`,
    );
    enqueueSnackbar.mockClear();
    sent = [];
    runs = [parent];
    adapter = axios.defaults.adapter;
    axios.defaults.adapter = async (config) => {
      const path = String(config.url);
      const reply = (result) => ({
        status: 200,
        data: { status: true, result },
        headers: {},
        config,
      });
      if (config.method === "post") {
        sent.push({ path, body: JSON.parse(config.data) });
        runs = [child, parent];
        return reply({ experiment_id: EXPERIMENT, run_id: CHILD });
      }
      if (path.includes(`/datasets/${DATASET}/runs/`))
        return reply({
          count: runs.length,
          results: runs,
          pinned_run_id: null,
          metric_defs: [],
          limit: 500,
          offset: 0,
          has_more: false,
          next: null,
          scope: { population: runs.length, complete: true },
        });
      if (path.includes(`/datasets/${DATASET}/results/`)) return reply(matrix);
      const response = { status: 404, data: {}, headers: {}, config };
      throw new AxiosError("refused", "ERR", config, null, response);
    };
  });
  afterEach(() => {
    cleanup();
    resetIterateStore();
    vi.unstubAllEnvs();
    axios.defaults.adapter = adapter;
  });
  const open = (entry) => {
    render(
      <IterateDock datasetId={DATASET} runIds={[PARENT]} baselineId={PARENT} />,
    );
    act(() =>
      useIterateStore
        .getState()
        .open({ runId: PARENT, entry: { runId: PARENT, ...entry } }),
    );
  };

  it("Fix this path: shows the model, starts at once, names the new run", async () => {
    open({ scope: "rows", rows: ROWS.slice(0, 2), reason: "Fixing: gpt-4o" });
    expect(await screen.findByTestId("scope-sentence")).toHaveTextContent(
      "2 rows rerun · the other 1 is left out of the new run",
    );
    expect(screen.getByRole("combobox", { name: "Model" })).toHaveTextContent(
      /^gpt-4o$/,
    );
    expect(screen.getByLabelText("Temperature")).toHaveValue(0.2);
    expect(screen.getByLabelText("Max tokens")).toHaveValue(400);
    expect(screen.getByTestId("iterate-dock")).not.toHaveTextContent(
      /was —|null|carry-over|Also verify/,
    );
    expect(screen.queryByTestId("scope-carry-toggle")).toBeNull();
    expect(screen.queryByText("More")).toBeNull();
    // Nothing changed yet: the run can start as it is.
    expect(screen.getByTestId("iterate-rerun-as-is")).toBeEnabled();

    fireEvent.change(screen.getByLabelText("Temperature"), {
      target: { value: "0.7" },
    });
    const start = await screen.findByRole("button", {
      name: "Run the fix on 2 rows",
    });
    expect(start).toBeEnabled();
    fireEvent.click(start);
    await waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0].body).toEqual({
      parent_run_id: PARENT,
      kind: "iteration",
      scope: { type: "rows", row_ids: ROWS.slice(0, 2) },
      trials: 1,
      carry_over: false,
      changes: [{ axis: "params", field: "temperature", value: 0.7 }],
    });
    // Some rows only: no banner can compare it, so the toast says it is done.
    await waitFor(() => expect(enqueueSnackbar).toHaveBeenCalled());
    expect(enqueueSnackbar.mock.calls[0][0]).toBe("#8 finished");
    expect(enqueueSnackbar.mock.calls[0][1].action).toBeUndefined();
    act(() => useIterateStore.setState({ expanded: true }));
    expect(await screen.findByTestId("iterate-last-ran")).toHaveTextContent(
      /^Last run: #8 · this draft is what it ran$/,
    );
  });

  it.each([
    ["the run itself", [{ ...parent, trials: 3 }], ", compared with #4."],
    // A run that only scored stored answers has one trial of its own.
    [
      "a scoring run",
      [
        { ...parent, kind: "evaluation" },
        { ...child, ordinal: 3, label: "#3", trials: 3 },
      ],
      " with 3 trials per row; #4 ran 1.",
    ],
  ])(
    "shows and prices the 3 trials per row the server runs, from %s",
    async (_, listed, lands) => {
      runs = listed;
      open({ scope: "all" });
      expect(await screen.findByTestId("scope-sentence")).toHaveTextContent(
        "All 3 rows rerun",
      );
      expect(screen.getByTestId("iterate-preview")).toHaveTextContent(
        "3 rows × 3 trials = 9 attempts",
      );
      const trials = screen.getByRole("combobox", { name: "Trials" });
      expect(trials).toHaveTextContent(/^3$/);
      expect(trials).toHaveAttribute("aria-disabled", "true");
      expect(screen.getByTestId("iterate-lands")).toHaveTextContent(
        `Lands as a new run in "Prompts"${lands}`,
      );
      fireEvent.click(screen.getByTestId("iterate-rerun-as-is"));
      await waitFor(() => expect(sent).toHaveLength(1));
      // The only number the server takes (serializers/experiment_iterate.py).
      expect(sent[0].body.trials).toBe(1);
    },
  );

  it("a fix on every row leads to its comparison with the parent", async () => {
    open({ scope: "all" });
    expect(await screen.findByTestId("scope-sentence")).toHaveTextContent(
      "All 3 rows rerun",
    );
    expect(screen.getByTestId("iterate-lands")).toHaveTextContent(
      'Lands as a new run in "Prompts", compared with #4.',
    );
    fireEvent.click(screen.getByTestId("iterate-rerun-as-is"));
    await waitFor(() =>
      expect(useIterateStore.getState().lastFinished).toMatchObject({
        runId: CHILD,
        baseId: PARENT,
        label: "#8",
        compareUrl: `/dashboard/develop/${DATASET}/compare/data?runs=${PARENT},${CHILD}&baseline=${PARENT}&from=iterate`,
      }),
    );
    expect(sent[0].body).toMatchObject({ scope: { type: "all" }, changes: [] });
  });
});
