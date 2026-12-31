// The editor's live line reads the plain run list (results_catalog.project_run
// with `metrics,config`): an eval's figure is `metrics[key] = {value, n, rule}`,
// cost is the run's sum, and kind, model, creator, tags, version number and
// baseline are not sent. The line never says what only the saved board knows.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen } from "src/utils/test-utils";
import LeaderboardEditor from "../LeaderboardEditor";
import { previewBoard } from "../boardPreview";
import { FILTER_FIELDS } from "../runFilterRows";
import { SYSTEM_DEFS } from "../useLeaderboards";
import { runsCatalogFor } from "src/sections/common/filters/runsScope";

const h = vi.hoisted(() => ({ options: {} }));
vi.mock("../useLeaderboards", async (importOriginal) => ({
  ...(await importOriginal()),
  useUpdateLeaderboard: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useCreateLeaderboard: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useBoardDatasets: () => ({ data: [{ id: "dataset", name: "Examples" }] }),
  useBoardOptions: () => h.options,
}));
vi.mock("src/sections/common/Tags/useTags", () => ({
  useTags: () => ({ data: { tags: [] } }),
}));
vi.mock("notistack", () => ({
  enqueueSnackbar: vi.fn(),
  closeSnackbar: vi.fn(),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));

const KEY = "3f0a91c2-7d54-5c1e-9f3b-2a6f0f1f9f10";
const QUALITY = {
  key: KEY,
  name: "Quality",
  kind: "eval",
  output_type: "score",
  higher_is_better: true,
};
const COLUMNS = [QUALITY, ...SYSTEM_DEFS];
const run = (ordinal, name, value, costUsd) => ({
  run_id: `run-${ordinal}`,
  dataset_id: "dataset",
  ordinal,
  label: `#${ordinal}`,
  name,
  experiment_name: "Prompts",
  status: "completed",
  task_kind: "prompt",
  source: "native",
  kind: "execution",
  dataset_version: { id: "version-1", content_hash: "a1" },
  progress: { status: "Completed", done: 2, total: 2, errors: 0 },
  config: { model: { name: "gpt-4o" } },
  metrics: {
    [KEY]: { value, n: 2, rule: "assessed_trial_mean" },
    cost_usd: costUsd,
    latency_p50_s: 1.2,
  },
});
const RUNS = [run(1, "short", 0.8, 0.5), run(2, "long", 0.9, 0.1)];
const preview = (filter, rankDef = QUALITY) =>
  previewBoard({ runs: RUNS, filter, rankDef, columns: COLUMNS });

describe("the live line on the run list the server sends", () => {
  it("names the leader by the run's own eval figure", () => {
    expect(preview("")).toMatchObject({
      matched: 2,
      leader: { name: "long" },
    });
    expect(preview("quality < 0.85 and quality.n = 2")).toMatchObject({
      matched: 1,
      leader: { name: "short" },
    });
  });

  it("names the board's first row when runs tie", () => {
    // The list sends the highest run number first; the board orders a tie by
    // dataset name, then by run number from the lowest (leaderboards.read_board).
    const tied = [10, 2, 1].map((n) => run(n, `run ${n}`, n === 1 ? 0.5 : 1));
    const leader = (runs, rankDef = QUALITY) =>
      previewBoard({
        runs,
        filter: "",
        rankDef,
        columns: COLUMNS,
        datasetNames: { dataset: "Examples", other: "Answers" },
      }).leader.name;
    expect(leader(tied)).toBe("run 2");
    expect(
      leader(tied.slice(0, 2), { ...QUALITY, higher_is_better: false }),
    ).toBe("run 2");
    const other = { ...run(12, "run 12", 1), dataset_id: "other" };
    expect(leader([...tied, other])).toBe("run 12");
  });

  it.each([
    'kind = "prompt"',
    'model = "gpt-4o"',
    'created_by = "Ann"',
    'tags contains "baseline"',
    "dataset_version = 1",
    "is_baseline = true",
    "cost_usd < 0.2",
    "latency_p50 < 800",
    'name contains "long" and cost < 1',
  ])("says nothing for a condition the list cannot answer: %s", (filter) => {
    expect(preview(filter)).toBeNull();
  });

  it("names no leader by cost: the board ranks the mean per row", () => {
    SYSTEM_DEFS.forEach((def) =>
      expect(preview("", def)).toEqual({ matched: 2, leader: null }),
    );
  });
});

describe("the editor", () => {
  beforeEach(() => {
    h.options = {
      columns: COLUMNS,
      catalog: runsCatalogFor(RUNS, { metricDefs: COLUMNS }),
      runs: RUNS,
      loading: false,
    };
  });
  afterEach(cleanup);
  const show = (runFilter) =>
    render(
      <LeaderboardEditor
        open
        onClose={vi.fn()}
        initial={{
          name: "Release",
          dataset_ids: ["dataset"],
          columns: [{ key: KEY, label: null }],
          run_filter: runFilter,
          sort: null,
        }}
      />,
    );

  it("shows the line for a condition on the name", () => {
    show('name contains "long"');
    expect(screen.getByTestId("leaderboard-live-line")).toHaveTextContent(
      "1 run match",
    );
  });

  it("shows no line for a condition on the kind", () => {
    show('kind = "prompt"');
    expect(document.body).not.toHaveTextContent(/runs? match/);
  });

  it("offers only the kinds a run is stored with", () => {
    expect(FILTER_FIELDS.find((f) => f.name === "kind").values).toEqual([
      "prompt",
      "agent",
      "external",
      "http",
    ]);
  });
});
