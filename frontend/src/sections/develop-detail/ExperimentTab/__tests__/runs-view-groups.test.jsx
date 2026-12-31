// The runs view on the hosted pages (AG Grid Enterprise): the grid itself, with
// the modules the app registers. The runs of one experiment stand under the
// experiment's own row, whose menu renames and deletes the experiment.
import React, { useMemo } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";
import { useColumnLayout } from "src/sections/common/ux/oneview";

const http = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: http,
}));

import { TargetCell } from "../LeaderboardCells";
import LeaderboardGrid from "../LeaderboardGrid";
import { columnCatalog } from "../leaderboardColumns";
import { useLeaderboardView } from "../useLeaderboard";

const DATASET = "5815e471-93af-4083-95b3-ba9e8255dbea";
const PROMPTS = "7b26d4b1-bc2d-4f49-b0fa-d49d4ae768c5";
const ENDPOINTS = "154d08ce-79ec-4e09-8b16-a7c65d80dffa";

// GET datasets/<id>/runs/?include=metrics,config as the server answered it
// (results_catalog.project_run), without the fields this table does not read.
const run = (ordinal, name, experiment, extra) => ({
  success_rate: null,
  latency_p50_ms: null,
  run_id: `e7010d3d-28f6-58ec-95b5-dad30c662e${ordinal}`,
  dataset_id: DATASET,
  experiment_id: experiment,
  experiment_name: experiment === PROMPTS ? "Prompt versions" : "Two bots",
  experiment_description: "",
  dataset_version: {
    id: "01284c75-5d1e-4c6c-b5fd-dc3d3f57847f",
    content_hash: "44615a320fcf4c3e6993de009dfefc4351c77301712cd03de3408b01bb6",
  },
  ordinal,
  label: `#${ordinal}`,
  name,
  status: "completed",
  kind: "execution",
  final: true,
  listed: true,
  trials: 1,
  counts: { pending: 0, running: 0, completed: 4, failed: 0, skipped: 0 },
  progress: { status: "Completed", unit: "examples", total: 4, done: 4 },
  metrics: { latency_p50_s: 3.2, latency_p99_s: 3.7 },
  eval_versions: [],
  started_at: `2026-12-24T16:${ordinal}:16.582435Z`,
  completed_at: `2026-12-24T16:${ordinal}:21.870325Z`,
  created_at: `2026-12-24T16:${ordinal}:14.987360Z`,
  recorded: true,
  ...extra,
});
const prompt = {
  task_kind: "prompt",
  source: "native",
  config: { model: { name: "gpt-4o", params: {} }, tools: [] },
};
const endpoint = { task_kind: "external", source: "http", config: {} };
const RUNS = [
  run(14, "Describe v2-gpt-4o", PROMPTS, prompt),
  run(13, "Describe v1-gpt-4o", PROMPTS, prompt),
  run(12, "Plain bot", ENDPOINTS, endpoint),
  run(11, "Polite bot", ENDPOINTS, endpoint),
];
const CATALOG = {
  baseline: { baseline_run_id: null, run_id: null, source: "none" },
  pinned_run_id: null,
  baseline_run_id: null,
  baseline_run: null,
  metric_defs: [],
  limit: 500,
  offset: 0,
  has_more: false,
  next: null,
};

const requestDelete = vi.fn();
const COLUMNS = columnCatalog([], []);

// The table as ExperimentTab.jsx mounts it.
function Table() {
  const view = useLeaderboardView();
  const layout = useColumnLayout({
    surface: "test-runs",
    scopeId: DATASET,
    columns: COLUMNS,
    commands: false,
  });
  const context = useMemo(
    () => ({
      datasetId: DATASET,
      q: "",
      group: view.group,
      agg: view.agg,
      allRuns: view.allRuns,
      runsPerExperiment: { [PROMPTS]: 2, [ENDPOINTS]: 2 },
      visibleByExperiment: {
        [PROMPTS]: view.runs.filter((r) => r.experiment_id === PROMPTS),
        [ENDPOINTS]: view.runs.filter((r) => r.experiment_id === ENDPOINTS),
      },
      canEdit: true,
      canRun: false,
      canDelete: true,
      requestDelete,
    }),
    [view.group, view.agg, view.allRuns, view.runs],
  );
  if (!view.runs.length) return null;
  return (
    <LeaderboardGrid
      runs={view.runs}
      catalog={COLUMNS}
      layout={layout}
      group={view.group}
      onGroup={view.setGroup}
      context={context}
      onSelectionChange={() => {}}
      onOpenRow={() => {}}
    />
  );
}

// The first grid of a file takes a while to draw.
const WAIT = { timeout: 10000 };
let client;
let errors;
let results;
const open = (query = "") => {
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <ThemeProvider theme={createTheme({ palette: palette("light") })}>
      <QueryClientProvider client={client}>
        <MemoryRouter
          initialEntries={[
            `/dashboard/develop/${DATASET}?tab=experiments${query}`,
          ]}
        >
          <Routes>
            <Route path="/dashboard/develop/:dataset" element={<Table />} />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>
    </ThemeProvider>,
  ).container;
};
// The frozen Experiment column holds the names; the other columns are drawn
// only as far as the window reaches, which has no width here.
const rows = (container, kind) =>
  [...container.querySelectorAll(".ag-pinned-left-cols-container .ag-row")]
    .filter(
      (row) => row.classList.contains("ag-row-group") === (kind === "group"),
    )
    .sort((a, b) => a.getAttribute("row-index") - b.getAttribute("row-index"));

beforeEach(() => {
  requestDelete.mockReset();
  results = RUNS;
  http.get.mockReset();
  http.get.mockImplementation(async (url) => ({
    data: {
      status: true,
      result:
        url === `/model-hub/datasets/${DATASET}/runs/`
          ? { ...CATALOG, count: results.length, results }
          : { results: [] },
    },
  }));
  // The licence notice of a grid without a key.
  errors = vi.spyOn(console, "error").mockImplementation(() => {});
});
afterEach(() => {
  cleanup();
  client.clear();
  errors.mockRestore();
});

describe("The grouped table of runs", () => {
  it("puts the runs of an experiment under its row, whose menu deletes the experiment", async () => {
    const container = open();
    await waitFor(() => expect(rows(container, "group")).toHaveLength(2), WAIT);
    const [first, second] = rows(container, "group");
    expect(first).toHaveTextContent("Prompt versions");
    expect(first).toHaveTextContent("2 runs");
    expect(second).toHaveTextContent("Two bots");
    expect(rows(container, "run")).toHaveLength(4);

    fireEvent.click(within(first).getByLabelText("Experiment actions"));
    const menu = await screen.findByRole("menu");
    expect(within(menu).getByText("Edit…")).toBeVisible();
    fireEvent.click(within(menu).getByText("Delete"));
    expect(requestDelete).toHaveBeenCalledWith({
      ids: [PROMPTS],
      runCount: 2,
      name: "Prompt versions",
    });
  });

  it("lists the runs flat when a person chose no groups", async () => {
    const container = open("&group=none");
    await waitFor(() => expect(rows(container, "run")).toHaveLength(4), WAIT);
    expect(rows(container, "group")).toHaveLength(0);
  });

  // A link from before: the server's list of runs does not name the model.
  it("groups by experiment when a link asks for the model", async () => {
    const container = open("&group=model");
    await waitFor(() => expect(rows(container, "group")).toHaveLength(2), WAIT);
    expect(rows(container, "group")[0]).toHaveTextContent("Prompt versions");
  });

  it("groups by status, which the server sends for every run", async () => {
    const failed = {
      ...prompt,
      status: "failed",
      counts: { pending: 0, running: 0, completed: 0, failed: 4, skipped: 0 },
      progress: { status: "Failed", unit: "examples", total: 4, done: 4 },
    };
    // A single run stands without a group row, so two of them failed.
    results = [
      run(18, "Later", PROMPTS, failed),
      run(17, "Late", PROMPTS, failed),
      ...RUNS,
    ];
    const container = open("&group=status");
    await waitFor(() => expect(rows(container, "group")).toHaveLength(2), WAIT);
    const [first, second] = rows(container, "group");
    expect(first).toHaveTextContent(/Failed.*2 runs/);
    expect(second).toHaveTextContent(/Completed.*4 runs/);
  });

  it("leaves Target blank for runs the server lists without a type", () => {
    const allLeafChildren = RUNS.map((data) => ({ data }));
    const cells = (data) => (
      <ThemeProvider theme={createTheme({ palette: palette("light") })}>
        <TargetCell node={{ group: true, allLeafChildren }} context={{}} />
        <TargetCell node={{}} data={data} context={{}} />
      </ThemeProvider>
    );
    const { container, rerender } = render(cells(RUNS[0]));
    expect(container).toHaveTextContent(/^$/);
    expect(container.querySelector(".component-iconify")).toBeNull();
    rerender(cells({ ...RUNS[0], target_type: "prompt" }));
    expect(container).toHaveTextContent("Prompt");
    expect(container.querySelector(".component-iconify")).not.toBeNull();
  });

  // Results uploaded without an experiment: the server sends null for its id,
  // name and description.
  it("offers nothing to edit or delete on the row of runs without an experiment", async () => {
    const none = {
      ...endpoint,
      experiment_id: null,
      experiment_name: null,
      experiment_description: null,
    };
    results = [run(16, "Mine", null, none), run(15, "Mine", null, none)];
    const container = open();
    await waitFor(() => expect(rows(container, "group")).toHaveLength(1), WAIT);
    expect(rows(container, "run")).toHaveLength(2);
    const [group] = rows(container, "group");
    expect(group).toHaveTextContent("No experiment");
    fireEvent.click(within(group).getByLabelText("Experiment actions"));
    const menu = await screen.findByRole("menu");
    expect(within(menu).getByText("Download CSV")).toBeVisible();
    for (const name of ["Edit…", "Delete", "Duplicate & edit"])
      expect(within(menu).queryByText(name)).toBeNull();
  });
});
