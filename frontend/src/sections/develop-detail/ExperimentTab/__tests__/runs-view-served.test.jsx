// The runs view as people get it: its score trend reads a route this build
// has, and without an AG Grid licence key (a self-hosted install) every run
// still has its name, Open and menu.
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  cleanup,
  render,
  renderHook,
  screen,
  waitFor,
} from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";
import { AG_GRID_MODE_OVERRIDE } from "src/utils/ag-grid-license";

const http = vi.hoisted(() => ({ get: vi.fn() }));
const chart = vi.hoisted(() => vi.fn());
const gridProps = vi.hoisted(() => vi.fn());

vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: http,
}));
vi.mock("react-apexcharts", () => ({
  default: (props) => {
    chart(props);
    return null;
  },
}));
vi.mock("src/components/ag-grid/AgGridReact", async () => {
  const { forwardRef } = await import("react");
  return {
    AgGridReact: forwardRef(function GridStub(props, _ref) {
      gridProps(props);
      return null;
    }),
  };
});
vi.mock("src/api/develop/r2", async (original) => ({
  ...(await original()),
  useRunConfigs: () => ({ data: { results: [] } }),
}));

import ExperimentScoreTrend from "../ExperimentScoreTrend";
import LeaderboardGrid from "../LeaderboardGrid";
import { NAME_COLUMN, columnCatalog } from "../leaderboardColumns";
import { useLeaderboardView } from "../useLeaderboard";

const DATASET = "5815e471-93af-4083-95b3-ba9e8255dbea";

// GET datasets/<id>/experiment-trend/ as the server answered it for two runs
// of one experiment (services/experiment_trend.py).
const RUNS = [
  ["e7010d3d-28f6-58ec-95b5-dad30c662ef2", "#13", "Describe v1-gpt-4o"],
  ["841ae4ce-ee85-5dbb-8ea1-e3351087654e", "#14", "Describe v2-gpt-4o"],
].map(([run_id, label, name]) => ({
  run_id,
  label,
  name,
  experiment_id: "7b26d4b1-bc2d-4f49-b0fa-d49d4ae768c5",
  experiment_name: "Prompt versions",
  completed_at: "2026-12-24T16:52:21.870325Z",
  is_baseline: false,
}));
const TREND = {
  dataset_id: DATASET,
  baseline_run_id: null,
  truncated: false,
  runs: RUNS,
  evaluators: [
    {
      key: "0147ee9f-b798-437c-956d-b0de93b3a3e2",
      name: "Short answer",
      kind: "pass_rate",
      output_type: "pass_fail",
      higher_is_better: true,
      points: [
        { run_id: RUNS[0].run_id, value: 0.75, n: 4 },
        { run_id: RUNS[1].run_id, value: 0, n: 4 },
      ],
    },
  ],
};

let client;
// eslint-disable-next-line react/prop-types
const Page = ({ children }) => (
  <ThemeProvider theme={createTheme({ palette: palette("light") })}>
    <QueryClientProvider client={client}>
      <MemoryRouter
        initialEntries={[`/dashboard/develop/${DATASET}?tab=experiments`]}
      >
        <Routes>
          <Route path="/dashboard/develop/:dataset" element={children} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>
  </ThemeProvider>
);

const enterprise = globalThis[AG_GRID_MODE_OVERRIDE];
beforeEach(() => {
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  http.get.mockReset();
  http.get.mockResolvedValue({ data: { status: true, result: TREND } });
  chart.mockReset();
  gridProps.mockReset();
});
afterEach(() => {
  cleanup();
  client.clear();
  globalThis[AG_GRID_MODE_OVERRIDE] = enterprise;
});

describe("Score trend", () => {
  it("reads the dataset's trend and draws one point per finished run", async () => {
    render(<ExperimentScoreTrend datasetId={DATASET} />, { wrapper: Page });
    expect(await screen.findByTestId("experiment-score-trend")).toBeVisible();
    expect(http.get.mock.calls[0][0]).toBe(
      `/model-hub/datasets/${DATASET}/experiment-trend/`,
    );
    const { options, series } = chart.mock.lastCall[0];
    expect(options.xaxis.categories).toEqual(["#13", "#14"]);
    expect(series).toEqual([
      { name: "Short answer", data: [0.75, 0], kind: "pass_rate" },
    ]);
  });
});

describe("The table of runs", () => {
  const group = () =>
    renderHook(() => useLeaderboardView(), { wrapper: Page }).result.current
      .group;
  const columnIds = async (by) => {
    render(
      <LeaderboardGrid
        runs={[]}
        catalog={columnCatalog([], [])}
        layout={{ columns: [], hiddenIds: [] }}
        group={by}
        context={{ group: by, datasetId: DATASET, allRuns: [] }}
        onSelectionChange={vi.fn()}
        onOpenRow={vi.fn()}
      />,
      { wrapper: Page },
    );
    await waitFor(() => expect(gridProps).toHaveBeenCalled());
    return gridProps.mock.lastCall[0].columnDefs.map((def) => def.colId);
  };

  it("lists runs flat, with the Experiment column, where the grid has no row groups", async () => {
    globalThis[AG_GRID_MODE_OVERRIDE] = "community";
    expect(group()).toBe("none");
    expect(await columnIds(group())).toContain(NAME_COLUMN);
  });

  it("groups by experiment with AG Grid Enterprise, whose group column holds the names", () => {
    globalThis[AG_GRID_MODE_OVERRIDE] = "enterprise";
    expect(group()).toBe("experiment");
  });
});
