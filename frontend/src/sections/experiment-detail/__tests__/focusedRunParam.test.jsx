/* eslint-disable react/prop-types */
// B3: Navigating to a multi-run experiment with `?run=<runId>` (such as
// Leaderboard "Open full results") focuses that exact run as the leading run
// and baseline while keeping explicit `?baseline=` / `?runs=` precedence intact.
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, renderHook, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { experimentDefaultBaseline } from "../results/useResultsUrlState";
import { useExperimentComparison } from "../ExperimentRunHistory";

const h = vi.hoisted(() => ({
  experiment: null,
  pinnedRunId: null,
  grids: [],
  matrixReads: [],
}));

vi.mock("src/api/develop/runs", async (importOriginal) => ({
  ...(await importOriginal()),
  useExperimentDetail: () => ({
    data: h.experiment,
    isLoading: false,
    isError: false,
  }),
  useDatasetRuns: () => ({
    data: { results: [], pinned_run_id: h.pinnedRunId },
  }),
}));
vi.mock("src/api/develop/develop-detail", async (importOriginal) => ({
  ...(await importOriginal()),
  useDevelopDatasetList: () => ({
    data: [{ datasetId: "ds", name: "Dataset" }],
  }),
}));
vi.mock("src/api/develop/r2", async (importOriginal) => ({
  ...(await importOriginal()),
  useMatrix: (params) => {
    h.matrixReads.push(params);
    return { data: { rows: [] } };
  },
  useRunConfigs: () => ({ data: { results: [] } }),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/sections/common/Access/useDatasetAccess", () => ({
  default: () => ({ can: { run: true } }),
}));
vi.mock("src/sections/common/Datasets/datasetKind", async (importOriginal) => ({
  ...(await importOriginal()),
  useDatasetKind: () => ({ kind: "rows" }),
}));
vi.mock("../iterate/IterateButton", () => ({
  default: () => null,
  iterateDoorHref: () => "/x",
}));
vi.mock("src/sections/common/Runs/RunPickerPopover", () => ({
  default: () => null,
}));
vi.mock("src/sections/common/Runs/RunStatusChip", async (importOriginal) => ({
  ...(await importOriginal()),
  StatusChip: ({ label, status }) => <span>{label ?? status}</span>,
}));
vi.mock("../DevelopExperimentSelect", async (importOriginal) => ({
  ...(await importOriginal()),
  default: () => <span>w10q2-expB</span>,
}));
vi.mock("src/components/PdfDocumentPreview", () => ({
  default: () => null,
}));
vi.mock("src/sections/common/EvaluationDrawer/EvaluationDrawer", () => ({
  default: () => null,
}));
vi.mock("../experiment-context", () => ({
  useExperimentDetailContext: () => ({
    evaluateOpen: false,
    setEvaluateOpen: () => {},
  }),
}));
vi.mock("../results/RunResultsView", () => ({
  default: ({ runIds, baselineId }) => {
    h.grids.push({ runIds, baselineId });
    return (
      <div data-testid="results-view">
        {JSON.stringify({ runIds, baselineId })}
      </div>
    );
  },
}));
vi.mock("../ExperimentSummary/SummaryEvaluators", () => ({
  default: () => null,
}));
vi.mock("../ExperimentSummary/Analysis/ExperimentAnalysisView", () => ({
  default: ({ runIds, baselineId }) => (
    <div data-testid="summary-analysis">
      {JSON.stringify({ runIds, baselineId })}
    </div>
  ),
}));

import ExperimentRow from "../ExperimentRow";
import ExperimentDataView, {
  experimentBaseline,
} from "../ExperimentData/ExperimentDataView";
import ExperimentSummaryView from "../ExperimentSummary/ExperimentSummaryView";

const makeRun = (id, label, group = "plan-1") => ({
  run_id: id,
  label,
  name: `Prompt ${label}`,
  status: "Completed",
  comparison_group: group,
  progress: { total: 5, done: 5, errors: 0 },
});

const expB = {
  id: "exp-b",
  experiment_id: "exp-b",
  name: "w10q2-expB",
  dataset_id: "ds",
  runs: [
    makeRun("r7", "#7"),
    makeRun("r4", "#4"),
    makeRun("r2", "#2"),
  ],
};

const expA = {
  id: "exp-a",
  experiment_id: "exp-a",
  name: "w10q2-expA",
  dataset_id: "ds",
  runs: [
    makeRun("r5", "#5", "sdk-upload"),
    makeRun("r3", "#3", "scored-plan"),
    makeRun("r1", "#1", "scored-plan"),
  ],
};

function renderRoute(path, element) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[path]}>
        <Routes>
          <Route
            path="/dashboard/develop/experiment/:experimentId/data"
            element={element}
          />
          <Route
            path="/dashboard/develop/experiment/:experimentId/summary"
            element={element}
          />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  h.experiment = expB;
  h.pinnedRunId = null;
  h.grids = [];
  h.matrixReads = [];
});
afterEach(cleanup);

describe("experimentDefaultBaseline with focused ?run= param (B3)", () => {
  it("focuses the requested ?run= when explicit baseline= is absent", () => {
    expect(experimentDefaultBaseline(["r7", "r4", "r2"], null, null, "r4")).toBe(
      "r4",
    );
    expect(experimentBaseline(["r7", "r4", "r2"], null, "r7", "r4")).toBe("r4");
  });

  it("lets explicit baseline= win over ?run=, and ignores unknown ?run=", () => {
    expect(experimentDefaultBaseline(["r7", "r4", "r2"], "r2", "r7", "r4")).toBe(
      "r2",
    );
    expect(
      experimentDefaultBaseline(["r7", "r4", "r2"], null, "r2", "missing"),
    ).toBe("r2");
    expect(
      experimentDefaultBaseline(["r7", "r4", "r2"], null, null, "missing"),
    ).toBe("r7");
  });
});

describe("useExperimentComparison with ?run= param (B3)", () => {
  const compareAt = (catalog, search) => {
    const wrapper = ({ children }) => (
      <MemoryRouter initialEntries={[`/experiment/exp/data${search}`]}>
        {children}
      </MemoryRouter>
    );
    return renderHook(() => useExperimentComparison(catalog), { wrapper })
      .result.current;
  };

  it("places the focused ?run= first in a multi-run group", () => {
    const res = compareAt(
      expB.runs,
      "?run=r4&from=%2Fdashboard%2Fdevelop%2Fleaderboards%2Fb1",
    );
    expect(res.runs.map((r) => r.run_id)).toEqual(["r4", "r7", "r2"]);
    expect(res.linked).toBeNull();
  });

  it("selects the focused run's history group and places it first", () => {
    const res = compareAt(expA.runs, "?run=r1");
    expect(res.runs.map((r) => r.run_id)).toEqual(["r1", "r3"]);
  });

  it("keeps explicit ?runs= and ?baseline= order untouched", () => {
    const linked = compareAt(expB.runs, "?runs=r2,r7&run=r4");
    expect(linked.runs.map((r) => r.run_id)).toEqual(["r2", "r7"]);
    const withBase = compareAt(expB.runs, "?run=r4&baseline=r7");
    expect(withBase.runs.map((r) => r.run_id)).toEqual(["r7", "r4", "r2"]);
  });
});

describe("Experiment Data, Header, and Summary focus ?run= (B3)", () => {
  it("focuses #4 in Data and Header when opening expB with ?run=r4", () => {
    h.experiment = expB;
    renderRoute(
      "/dashboard/develop/experiment/exp-b/data?run=r4&from=%2Fdashboard%2Fdevelop%2Fleaderboards%2Fb1",
      <>
        <ExperimentRow />
        <ExperimentDataView />
      </>,
    );
    expect(h.grids.at(-1)).toEqual({
      runIds: ["r4", "r7", "r2"],
      baselineId: "r4",
    });
    expect(h.matrixReads).toContainEqual(
      expect.objectContaining({
        runIds: ["r4", "r7", "r2"],
        baselineId: "r4",
      }),
    );
  });

  it("focuses #1 in its history group when opening expA with ?run=r1", () => {
    h.experiment = expA;
    renderRoute(
      "/dashboard/develop/experiment/exp-a/data?run=r1&from=%2Fdashboard%2Fdevelop%2Fleaderboards%2Fb1",
      <ExperimentDataView />,
    );
    expect(h.grids.at(-1)).toEqual({
      runIds: ["r1", "r3"],
      baselineId: "r1",
    });
  });

  it("respects explicit ?baseline= over ?run= on Data", () => {
    h.experiment = expB;
    renderRoute(
      "/dashboard/develop/experiment/exp-b/data?run=r4&baseline=r7",
      <ExperimentDataView />,
    );
    expect(h.grids.at(-1)).toEqual({
      runIds: ["r7", "r4", "r2"],
      baselineId: "r7",
    });
  });

  it("focuses #4 on Summary when opening with ?run=r4", () => {
    h.experiment = expB;
    renderRoute(
      "/dashboard/develop/experiment/exp-b/summary?run=r4",
      <ExperimentSummaryView />,
    );
    expect(
      JSON.parse(screen.getByTestId("summary-analysis").textContent),
    ).toEqual({
      runIds: ["r4", "r7", "r2"],
      baselineId: "r4",
    });
  });
});
