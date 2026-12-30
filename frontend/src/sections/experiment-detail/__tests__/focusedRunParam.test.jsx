/* eslint-disable react/prop-types */
// Regression tests ensuring ResultDrawer's `?run=` parameter never mutates
// experiment baseline selection or run order, while Leaderboard deep links
// (`experimentHref`) focus the target run cleanly via `?baseline=<runId>`.
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  cleanup,
  fireEvent,
  render,
  renderHook,
  screen,
} from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { experimentHref } from "src/sections/common/Leaderboards/runHref";
import useResultsUrlState, {
  experimentDefaultBaseline,
} from "../results/useResultsUrlState";
import { useExperimentComparison } from "../ExperimentRunHistory";

const h = vi.hoisted(() => ({
  experiment: null,
  pinnedRunId: null,
  grids: [],
  matrixReads: [],
  candidateReads: [],
  useResultsUrlState: null,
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
vi.mock("src/api/develop/analysis", async (importOriginal) => ({
  ...(await importOriginal()),
  useCandidateRunId: (_datasetId, opts) => {
    h.candidateReads.push(opts);
    return (opts?.runIds ?? []).find((id) => id !== opts?.baselineId) ?? null;
  },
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
  default: function MockRunResultsView({
    runIds,
    baselineId,
    onBaselineChange,
  }) {
    const url = h.useResultsUrlState();
    const candidates = runIds.filter((id) => id !== baselineId);
    const focusedRunId =
      (url.run && runIds.includes(url.run) && url.run) ||
      candidates[0] ||
      baselineId;
    h.grids.push({
      runIds,
      baselineId,
      row: url.row,
      run: url.run,
      candidates,
      focusedRunId,
    });
    return (
      <div data-testid="results-view">
        <button
          type="button"
          onClick={() =>
            url.patch(
              {
                row: "row-1",
                run: candidates[0] ?? runIds[0],
                dtab: null,
                trial: null,
              },
              { push: true },
            )
          }
        >
          Open row
        </button>
        <button
          type="button"
          onClick={() =>
            url.patch({
              run: candidates[1] ?? candidates[0] ?? null,
              trial: null,
            })
          }
        >
          Step candidate
        </button>
        <button
          type="button"
          onClick={() =>
            url.patch({
              row: null,
              run: null,
              dtab: null,
              trial: null,
              atab: null,
            })
          }
        >
          Close drawer
        </button>
        {onBaselineChange && (
          <button type="button" onClick={() => onBaselineChange(runIds[0])}>
            Make first baseline
          </button>
        )}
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
import usePagePair from "../paths/usePagePair";

h.useResultsUrlState = useResultsUrlState;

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
  runs: [makeRun("r7", "#7"), makeRun("r4", "#4"), makeRun("r2", "#2")],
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
  h.candidateReads = [];
});
afterEach(cleanup);

describe("experimentDefaultBaseline and experimentHref contract", () => {
  it("resolves baseline from explicit baseline=, then pinnedId, then runIds[0]", () => {
    expect(experimentDefaultBaseline(["r7", "r4", "r2"], "r4", "r2")).toBe(
      "r4",
    );
    expect(experimentDefaultBaseline(["r7", "r4", "r2"], null, "r2")).toBe(
      "r2",
    );
    expect(experimentDefaultBaseline(["r7", "r4", "r2"], null, null)).toBe(
      "r7",
    );
    expect(experimentBaseline(["r7", "r4", "r2"], "missing", "r2")).toBe("r2");
  });

  it("experimentHref uses baseline= (not run=) for experiment-backed leaderboard rows", () => {
    expect(
      experimentHref(
        { experiment_id: "exp-b", run_id: "r4", dataset_id: "ds" },
        { from: "/dashboard/develop/leaderboards/b1" },
      ),
    ).toBe(
      "/dashboard/develop/experiment/exp-b/data?baseline=r4&from=%2Fdashboard%2Fdevelop%2Fleaderboards%2Fb1",
    );
    expect(
      experimentHref({ experiment_id: null, run_id: "r4", dataset_id: "ds" }),
    ).toBe("/dashboard/develop/ds/compare/data?runs=r4");
  });
});

describe("useExperimentComparison with drawer ?run= and deep-linked ?baseline=", () => {
  const compareAt = (catalog, search) => {
    const wrapper = ({ children }) => (
      <MemoryRouter initialEntries={[`/experiment/exp/data${search}`]}>
        {children}
      </MemoryRouter>
    );
    return renderHook(() => useExperimentComparison(catalog), { wrapper })
      .result.current;
  };

  it("never reorders runs when ResultDrawer sets ?row= and ?run=", () => {
    const res = compareAt(expB.runs, "?row=row-1&run=r4");
    expect(res.runs.map((r) => r.run_id)).toEqual(["r7", "r4", "r2"]);
    expect(res.linked).toBeNull();
  });

  it("selects the target run's history group for ?baseline= while preserving group order", () => {
    const res = compareAt(
      expA.runs,
      "?baseline=r1&from=%2Fdashboard%2Fdevelop%2Fleaderboards%2Fb1",
    );
    expect(res.runs.map((r) => r.run_id)).toEqual(["r3", "r1"]);
  });

  it("keeps ?history= precedence over ?baseline= and ?runs= order untouched", () => {
    const byHistory = compareAt(expA.runs, "?history=r5&baseline=r1");
    expect(byHistory.runs.map((r) => r.run_id)).toEqual(["r5"]);
    const linked = compareAt(expB.runs, "?runs=r2,r7&run=r4");
    expect(linked.runs.map((r) => r.run_id)).toEqual(["r2", "r7"]);
  });
});

describe("Row drawer ?run= never flips baseline, pinned baseline, or run order", () => {
  it("preserves default baseline and candidate list across open, step, and close", () => {
    h.experiment = expB;
    renderRoute(
      "/dashboard/develop/experiment/exp-b/data",
      <>
        <ExperimentRow />
        <ExperimentDataView />
      </>,
    );

    expect(h.grids.at(-1)).toMatchObject({
      runIds: ["r7", "r4", "r2"],
      baselineId: "r7",
      candidates: ["r4", "r2"],
      row: null,
      run: null,
    });

    fireEvent.click(screen.getByRole("button", { name: "Open row" }));
    expect(h.grids.at(-1)).toMatchObject({
      runIds: ["r7", "r4", "r2"],
      baselineId: "r7",
      candidates: ["r4", "r2"],
      row: "row-1",
      run: "r4",
      focusedRunId: "r4",
    });
    expect(h.matrixReads.at(-1)).toMatchObject({
      runIds: ["r7", "r4", "r2"],
      baselineId: "r7",
    });

    fireEvent.click(screen.getByRole("button", { name: "Step candidate" }));
    expect(h.grids.at(-1)).toMatchObject({
      runIds: ["r7", "r4", "r2"],
      baselineId: "r7",
      candidates: ["r4", "r2"],
      row: "row-1",
      run: "r2",
      focusedRunId: "r2",
    });

    fireEvent.click(screen.getByRole("button", { name: "Close drawer" }));
    expect(h.grids.at(-1)).toMatchObject({
      runIds: ["r7", "r4", "r2"],
      baselineId: "r7",
      candidates: ["r4", "r2"],
      row: null,
      run: null,
    });
  });

  it("preserves a pinned baseline across opening, stepping, and closing a row drawer", () => {
    h.experiment = expB;
    h.pinnedRunId = "r2";
    renderRoute(
      "/dashboard/develop/experiment/exp-b/data",
      <>
        <ExperimentRow />
        <ExperimentDataView />
      </>,
    );

    expect(h.grids.at(-1)).toMatchObject({
      runIds: ["r7", "r4", "r2"],
      baselineId: "r2",
      candidates: ["r7", "r4"],
    });

    fireEvent.click(screen.getByRole("button", { name: "Open row" }));
    expect(h.grids.at(-1)).toMatchObject({
      runIds: ["r7", "r4", "r2"],
      baselineId: "r2",
      candidates: ["r7", "r4"],
      run: "r7",
      focusedRunId: "r7",
    });
    expect(h.matrixReads.at(-1)).toMatchObject({
      runIds: ["r7", "r4", "r2"],
      baselineId: "r2",
    });

    fireEvent.click(screen.getByRole("button", { name: "Step candidate" }));
    expect(h.grids.at(-1)).toMatchObject({
      baselineId: "r2",
      run: "r4",
      focusedRunId: "r4",
    });

    fireEvent.click(screen.getByRole("button", { name: "Close drawer" }));
    expect(h.grids.at(-1)).toMatchObject({
      runIds: ["r7", "r4", "r2"],
      baselineId: "r2",
      row: null,
      run: null,
    });
  });

  it("ignores ?run= for baseline in Summary and usePagePair", () => {
    h.experiment = expB;
    renderRoute(
      "/dashboard/develop/experiment/exp-b/summary?row=row-1&run=r4",
      <ExperimentSummaryView />,
    );
    expect(
      JSON.parse(screen.getByTestId("summary-analysis").textContent),
    ).toEqual({
      runIds: ["r7", "r4", "r2"],
    });

    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const wrapper = ({ children }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );
    const { result } = renderHook(
      () =>
        usePagePair({
          datasetId: "ds",
          experimentId: "exp-b",
          runIds: ["r7", "r4", "r2"],
          search: "?row=row-1&run=r4",
        }),
      { wrapper },
    );
    expect(result.current.baselineId).toBe("r7");
    expect(h.candidateReads.at(-1)?.analysisBaselineId).toBeUndefined();
  });
});

describe("Leaderboard experimentHref focuses clicked run via ?baseline= and survives drawer lifecycle", () => {
  it("focuses #4 in Data, Header, Summary, and usePagePair, even over a pinned baseline, and survives row drawer open/step/close", () => {
    h.experiment = expB;
    h.pinnedRunId = "r2";
    const href = experimentHref(
      { experiment_id: "exp-b", run_id: "r4", dataset_id: "ds" },
      { from: "/dashboard/develop/leaderboards/b1" },
    );
    renderRoute(
      href,
      <>
        <ExperimentRow />
        <ExperimentDataView />
      </>,
    );

    expect(h.grids.at(-1)).toMatchObject({
      runIds: ["r7", "r4", "r2"],
      baselineId: "r4",
      candidates: ["r7", "r2"],
    });
    expect(h.matrixReads).toContainEqual(
      expect.objectContaining({
        runIds: ["r7", "r4", "r2"],
        baselineId: "r4",
      }),
    );

    fireEvent.click(screen.getByRole("button", { name: "Open row" }));
    expect(h.grids.at(-1)).toMatchObject({
      runIds: ["r7", "r4", "r2"],
      baselineId: "r4",
      candidates: ["r7", "r2"],
      row: "row-1",
      run: "r7",
      focusedRunId: "r7",
    });

    fireEvent.click(screen.getByRole("button", { name: "Step candidate" }));
    expect(h.grids.at(-1)).toMatchObject({
      baselineId: "r4",
      candidates: ["r7", "r2"],
      run: "r2",
      focusedRunId: "r2",
    });

    fireEvent.click(screen.getByRole("button", { name: "Close drawer" }));
    expect(h.grids.at(-1)).toMatchObject({
      runIds: ["r7", "r4", "r2"],
      baselineId: "r4",
      candidates: ["r7", "r2"],
      row: null,
      run: null,
    });

    cleanup();
    renderRoute(
      "/dashboard/develop/experiment/exp-b/summary?baseline=r4",
      <ExperimentSummaryView />,
    );
    expect(
      JSON.parse(screen.getByTestId("summary-analysis").textContent),
    ).toEqual({
      runIds: ["r7", "r4", "r2"],
      baselineId: "r4",
    });

    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const wrapper = ({ children }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );
    const { result } = renderHook(
      () =>
        usePagePair({
          datasetId: "ds",
          experimentId: "exp-b",
          runIds: ["r7", "r4", "r2"],
          search: "?baseline=r4&row=row-1&run=r7",
        }),
      { wrapper },
    );
    expect(result.current.baselineId).toBe("r4");
    expect(h.candidateReads.at(-1)?.analysisBaselineId).toBe("r4");
  });

  it("focuses #1 in its history group on multi-group expA, survives drawer open/close, and stays in group when switching baseline", () => {
    h.experiment = expA;
    const href = experimentHref(
      { experiment_id: "exp-a", run_id: "r1", dataset_id: "ds" },
      { from: "/dashboard/develop/leaderboards/b1" },
    );
    renderRoute(href, <ExperimentDataView />);

    expect(h.grids.at(-1)).toMatchObject({
      runIds: ["r3", "r1"],
      baselineId: "r1",
      candidates: ["r3"],
    });

    fireEvent.click(screen.getByRole("button", { name: "Open row" }));
    expect(h.grids.at(-1)).toMatchObject({
      runIds: ["r3", "r1"],
      baselineId: "r1",
      row: "row-1",
      run: "r3",
    });

    fireEvent.click(screen.getByRole("button", { name: "Close drawer" }));
    expect(h.grids.at(-1)).toMatchObject({
      runIds: ["r3", "r1"],
      baselineId: "r1",
      row: null,
      run: null,
    });

    // Switching baseline to the group's default (#3) pins history= so the view
    // remains in #1/#3's comparison group rather than snapping to #5.
    fireEvent.click(
      screen.getByRole("button", { name: "Make first baseline" }),
    );
    expect(h.grids.at(-1)).toMatchObject({
      runIds: ["r3", "r1"],
      baselineId: "r3",
    });
  });
});
