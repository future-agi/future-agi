// Every experiment keeps evaluators of its own, so Rank by can offer several of
// one name. The name of the experiment stands beside them: in the list, on the
// chosen chip, and on the board where a run was not scored by that one.
// Shapes: results_catalog.metric_definitions and project_run for the editor;
// leaderboards.read_board (`ran_in` on a column) for the board, both held by
// test_leaderboard_equal_eval_names.py.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "src/utils/test-utils";
import LeaderboardEditor from "../LeaderboardEditor";
import LeaderboardTable from "../LeaderboardTable";
import { tellApart } from "../leaderboardModel";

const h = vi.hoisted(() => ({ fetch: vi.fn() }));
vi.mock("src/api/develop/runs", async (importOriginal) => ({
  ...(await importOriginal()),
  fetchDatasetRuns: h.fetch,
}));
vi.mock("../useLeaderboards", async (importOriginal) => ({
  ...(await importOriginal()),
  useUpdateLeaderboard: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useCreateLeaderboard: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useBoardDatasets: () => ({
    data: [
      { id: "dataset", name: "Examples" },
      { id: "second", name: "Second set" },
    ],
  }),
}));
vi.mock("src/sections/common/Tags/useTags", () => ({
  useTags: () => ({ data: { tags: [] } }),
}));
vi.mock("notistack", () => ({
  enqueueSnackbar: vi.fn(),
  closeSnackbar: vi.fn(),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));

const TEMPLATE = "1bf66224-612a-4655-8b3d-087187ac1172";
const VERSION = "3b17ff1f-37c7-5ade-b882-d4767e7f5b07";
const each = (runs, value) => Object.fromEntries(runs.map((r) => [r, value]));
const def = (key, name, runs) => ({
  key,
  name,
  template_id: TEMPLATE,
  latest_version: null,
  latest_version_id: null,
  outdated_runs: [],
  version_labels: each(runs, "v1"),
  version_actions: each(runs, null),
  runs,
  versions: each(runs, VERSION),
  local_metric_ids: each(runs, key),
  uem_ids: {},
  feedback_column_ids: {},
  type: "pass_fail",
  output_type: "pass_fail",
  higher_is_better: true,
  choice_scores: null,
  pass_threshold: 0.5,
  direction: true,
  versions_differ: false,
});
const run = (ordinal, experiment, key, value) => ({
  run_id: `run-${ordinal}`,
  dataset_id: "dataset",
  experiment_id: experiment && `id of ${experiment}`,
  experiment_name: experiment,
  ordinal,
  label: `#${ordinal}`,
  name: `Bot ${ordinal}`,
  status: "completed",
  task_kind: "prompt",
  kind: "run",
  source: "native",
  progress: { status: "Completed", done: 4, total: 4, errors: 0 },
  metrics: { [key]: { value, n: 4, rule: "assessed_trial_mean" } },
});
const PROMPTS = "0147ee9f-b798-437c-956d-b0de93b3a3e2";
const ENDPOINTS = "bfe74e66-daca-4987-b032-f7ae08fd2f24";
const TONE = "d9a04388-fca6-4e33-a1fd-595c18fa9070";
const catalog = {
  count: 3,
  results: [
    run(3, "Two endpoints", ENDPOINTS, 0.25),
    run(2, "Prompt versions", PROMPTS, 0),
    run(1, "Prompt versions", PROMPTS, 0.75),
  ],
  metric_defs: [
    def(ENDPOINTS, "Short answer", ["run-3"]),
    def(PROMPTS, "Short answer", ["run-2", "run-1"]),
    def(TONE, "Tone", ["run-3", "run-2", "run-1"]),
  ],
};

// Another dataset: its experiment has the same name, its run the same number.
const SECOND = "6a1f2f0e-52a1-4a0e-8d5b-0c6f3a4f7b11";
const secondCatalog = {
  count: 1,
  results: [
    {
      ...run(3, "Two endpoints", SECOND, 0.5),
      run_id: "second-run-3",
      dataset_id: "second",
    },
  ],
  metric_defs: [def(SECOND, "Short answer", ["second-run-3"])],
};

beforeEach(() => {
  h.fetch.mockImplementation(async (id) => ({
    data: { status: true, result: id === "second" ? secondCatalog : catalog },
  }));
});
afterEach(cleanup);

describe("Rank by with evals of one name", () => {
  const show = (columns, datasetIds = ["dataset"]) =>
    render(
      <LeaderboardEditor
        open
        onClose={vi.fn()}
        initial={{
          name: "Release",
          dataset_ids: datasetIds,
          columns,
          run_filter: "",
          sort: null,
        }}
      />,
    );

  it("names the experiment in the list and on the chosen chip", async () => {
    show([]);
    const field = await screen.findByRole("combobox", { name: "Rank by" });
    await vi.waitFor(() => {
      fireEvent.mouseDown(field);
      expect(screen.getAllByRole("option").length).toBeGreaterThan(3);
    });
    const options = screen.getAllByRole("option").map((o) => o.textContent);
    expect(options.slice(0, 3)).toEqual([
      expect.stringMatching(/^Short answer \(Two endpoints\)↑ better/),
      expect.stringMatching(/^Short answer \(Prompt versions\)↑ better/),
      expect.stringMatching(/^Tone↑ better/),
    ]);
    fireEvent.click(screen.getAllByRole("option")[1]);
    expect(screen.getByTestId("leaderboard-rank-chip")).toHaveTextContent(
      "Short answer (Prompt versions) · higher is better",
    );
    expect(screen.getByTestId("leaderboard-sort-direction")).toHaveTextContent(
      "Ranked by Short answer (Prompt versions), highest first.",
    );
  });

  it("names it for a saved board that keeps only the key", async () => {
    show([{ key: ENDPOINTS, label: null }]);
    expect(
      await screen.findByText(
        "Short answer (Two endpoints) · higher is better",
      ),
    ).toBeInTheDocument();
  });

  it("names the dataset too where two have an experiment of that name", async () => {
    show([], ["dataset", "second"]);
    const field = await screen.findByRole("combobox", { name: "Rank by" });
    const equal = () =>
      screen
        .getAllByRole("option")
        .map((o) => o.textContent.split("↑")[0])
        .filter((name) => name.startsWith("Short answer"));
    await vi.waitFor(() => {
      fireEvent.mouseDown(field);
      expect(equal()).toHaveLength(3);
    });
    expect(equal()).toEqual([
      "Short answer (Two endpoints, Examples)",
      "Short answer (Prompt versions)",
      "Short answer (Two endpoints, Second set)",
    ]);
  });
});

describe("tellApart", () => {
  const ranIn = (defs, runs) =>
    tellApart(
      defs.map((d) => ({ ...d, kind: d.kind ?? "eval" })),
      runs,
    ).map((d) => d.ran_in ?? null);

  it("follows the server's rule (leaderboards.tell_apart)", () => {
    const runs = [
      [5, "A"],
      [4, "B"],
      [3, "A"],
      [2, "B"],
      [1, null],
    ].map(([n, name]) => run(n, name, "key", 1));
    expect(
      ranIn(
        [
          { key: "ops:cost", name: "Cost", kind: "system" },
          def("cost", "Cost", ["run-5"]),
          def("shared", "short_answer", ["run-5", "run-4", "run-3"]),
          def("replaced", "Short answer", ["run-4", "run-2"]),
          def("added", "Short answer", ["run-2"]),
          def("upload", "Short answer", ["run-1"]),
        ],
        runs,
      ),
    ).toEqual([null, null, "A and 1 more", "B, #4 and 1 more", "B, #2", null]);
  });

  it.each([
    ["Baseline", "Baseline, "],
    [null, ""],
  ])("names the dataset, then the run number: %s", (name, before) => {
    const runs = [
      { ...run(1, name, "a", 1), run_id: "a1", dataset: "Results contract" },
      { ...run(2, name, "b", 1), run_id: "b2", dataset: "Results contract" },
      { ...run(1, name, "c", 1), run_id: "c1", dataset: "Second set" },
    ];
    expect(
      ranIn(
        [
          def("a", "Correct", ["a1"]),
          def("b", "Correct", ["b2"]),
          def("c", "Correct", ["c1"]),
        ],
        runs,
      ),
    ).toEqual([
      `${before}Results contract, #1`,
      `${before}Results contract, #2`,
      `${before}Second set`,
    ]);
  });

  it("leaves evals without their runs as they are", () => {
    const bare = { key: "a", name: "Tone" };
    expect(ranIn([bare, { ...bare, key: "b" }], [])).toEqual([null, null]);
  });
});

describe("the board of one of them", () => {
  const row = (ordinal, experiment, rank, values) => ({
    rank,
    run_id: `run-${ordinal}`,
    label: `#${ordinal}`,
    name: `Bot ${ordinal}`,
    experiment_id: `id of ${experiment}`,
    experiment_name: experiment,
    dataset_id: "dataset",
    dataset: "Examples",
    tags: [],
    status: "completed",
    created_at: "2026-12-24T10:00:00Z",
    values,
    n: { [PROMPTS]: rank ? 4 : null },
  });
  const board = {
    definition: {
      id: "11111111-1111-4111-8111-111111111111",
      sort: { column: PROMPTS, dir: "desc" },
    },
    datasets: [{ id: "dataset", name: "Examples" }],
    columns: [
      {
        ...def(PROMPTS, "Short answer", ["run-2", "run-1"]),
        kind: "eval",
        label: "Short answer",
        ran_in: "Prompt versions",
      },
    ],
    rows: [row(1, "Prompt versions", 1, { [PROMPTS]: 0.75 })],
    unranked: [row(3, "Two endpoints", null, { [PROMPTS]: null })],
  };

  it("says whose scores a run lacks", async () => {
    render(<LeaderboardTable board={board} />);
    expect(screen.getByTestId("leaderboard-sort-header")).toHaveTextContent(
      "Short answer (Prompt versions)",
    );
    expect(
      screen.getByText(
        "Not ranked · no Short answer (Prompt versions) data (1)",
      ),
    ).toBeInTheDocument();
    const unranked = screen.getByTestId("leaderboard-row-unranked");
    const chip = within(unranked).getByTestId("leaderboard-no-data");
    expect(chip).toHaveTextContent(
      "Not scored by Short answer (Prompt versions)",
    );
    fireEvent.mouseOver(chip);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "This run has no Short answer (Prompt versions) scores, so it isn't ranked by Short answer (Prompt versions). Other evals of the same name count separately.",
    );
  });

  it("keeps the longer words inside a phone card", () => {
    const { matchMedia } = window;
    window.matchMedia = (query) => ({
      matches: /max-width/.test(query),
      media: query,
      addEventListener: () => {},
      removeEventListener: () => {},
      addListener: () => {},
      removeListener: () => {},
    });
    try {
      render(<LeaderboardTable board={board} />);
      expect(screen.getByTestId("leaderboard-cards")).toBeInTheDocument();
    } finally {
      window.matchMedia = matchMedia;
    }
    const chip = screen.getByTestId("leaderboard-no-data");
    const title = within(chip.closest("[data-col]")).getByText(
      "Short answer (Prompt versions)",
    );
    expect(getComputedStyle(title).overflowWrap).toBe("anywhere");
    // jsdom applies no width rules, so the chip's own rules are read.
    const own = [...chip.classList].find((c) => c.startsWith("css-"));
    const rules = [...document.querySelectorAll("style")]
      .flatMap((st) => [...(st.sheet?.cssRules ?? [])])
      .map((r) => r.cssText.replace(/\s/g, ""))
      .filter((t) => t.startsWith("@media") && t.includes(`.${own}{`));
    expect(rules).toEqual([
      expect.stringMatching(/min-width:0px.*max-width:130px/),
      expect.stringMatching(/min-width:600px.*max-width:240px/),
    ]);
  });
});
