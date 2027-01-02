/* eslint-disable react/prop-types */
import React from "react";
import { render, screen } from "@testing-library/react";
import { HelmetProvider } from "react-helmet-async";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

const state = vi.hoisted(() => ({
  dsxRedirect: null,
  experiment: null,
  datasetRuns: { data: undefined, isError: false },
}));

vi.mock("src/sections/experiment-detail-classic/dsxOnlyRoute", () => ({
  useDsxOnlyCompareRedirect: () => state.dsxRedirect,
}));
vi.mock("src/sections/experiment-detail/CompareWrapperView", () => ({
  default: ({ tab }) => <div data-testid="compare-wrapper">{tab}</div>,
}));
vi.mock("src/sections/experiment-detail/LeaderboardRunHeading", () => ({
  leaderboardLanding: () => null,
  LeaderboardRunPageTitle: () => null,
}));
vi.mock("src/sections/develop-detail/Experiment/RunActionConfirmHost", () => ({
  default: () => <div data-testid="run-action-confirm-host" />,
}));
vi.mock(
  "src/sections/annotations/queues/annotate/annotate-workspace-view",
  () => ({
    default: ({ exitTo, exitLabel }) => (
      <div data-testid="annotate-workspace">
        {exitTo}|{exitLabel}
      </div>
    ),
  }),
);
vi.mock("src/api/develop/runs", () => ({
  useExperimentDetail: () => ({ data: state.experiment }),
  useDatasetRuns: () => state.datasetRuns,
}));
vi.mock("src/sections/experiment-detail/matrix/MatrixView", () => ({
  default: (props) => (
    <div data-testid="matrix-view">{JSON.stringify(props)}</div>
  ),
}));
vi.mock("src/sections/experiment-detail/ExperimentRunHistory", () => ({
  default: () => <div data-testid="experiment-run-history" />,
  useExperimentRunHistory: (runs) => ({ runs }),
  matrixHistoryRuns: (history) => history.runs,
}));
vi.mock("src/sections/experiment-detail/paths/PathsView", () => ({
  default: (props) => (
    <div data-testid="paths-view">{JSON.stringify(props)}</div>
  ),
}));

import DatasetCompare from "../DatasetCompare";
import DatasetReview from "../DatasetReview";
import ExperimentMatrix from "../ExperimentMatrix";
import ExperimentPaths from "../ExperimentPaths";
import NativeCompareIndexRedirect from "src/routes/sections/NativeCompareIndexRedirect";

function LocationEcho() {
  const loc = useLocation();
  return (
    <div data-testid="location-echo">
      {loc.pathname}
      {loc.search}
    </div>
  );
}

function renderWithRouter(initialEntry, element, routePath) {
  return render(
    <HelmetProvider>
      <MemoryRouter initialEntries={[initialEntry]}>
        <Routes>
          <Route path={routePath} element={element} />
          <Route path="*" element={<LocationEcho />} />
        </Routes>
      </MemoryRouter>
    </HelmetProvider>,
  );
}

beforeEach(() => {
  state.dsxRedirect = null;
  state.experiment = {
    dataset_id: "ds-42",
    runs: [{ run_id: "run-1" }, { run_id: "run-2" }],
  };
  state.datasetRuns = {
    data: {
      results: [
        { run_id: "run-1", status: "completed" },
        { run_id: "run-2", status: "completed" },
      ],
    },
    isError: false,
  };
});

describe("Develop V2 page wrappers", () => {
  it("DatasetCompare renders CompareWrapperView and RunActionConfirmHost for valid tabs", () => {
    renderWithRouter(
      "/dashboard/develop/ds-42/compare/matrix?runs=run-1,run-2",
      <DatasetCompare />,
      "/dashboard/develop/:dataset/compare/*",
    );
    expect(screen.getByTestId("compare-wrapper").textContent).toBe("matrix");
    expect(screen.getByTestId("run-action-confirm-host")).toBeTruthy();
  });

  it("DatasetCompare returns null on /compare/tasks", () => {
    const { container } = renderWithRouter(
      "/dashboard/develop/ds-42/compare/tasks",
      <DatasetCompare />,
      "/dashboard/develop/:dataset/compare/*",
    );
    expect(container.innerHTML).toBe("");
  });

  it("DatasetReview preserves safe in-app `from` and falls back for external URLs", () => {
    const { unmount } = renderWithRouter(
      "/dashboard/develop/ds-42/review/q-1?from=%2Fdashboard%2Fdevelop%2Fds-42%2Fcompare%2Fdata",
      <DatasetReview />,
      "/dashboard/develop/:dataset/review/:queueId",
    );
    expect(screen.getByTestId("annotate-workspace").textContent).toContain(
      "/dashboard/develop/ds-42/compare/data|",
    );
    unmount();

    renderWithRouter(
      "/dashboard/develop/ds-42/review/q-1?from=https%3A%2F%2Fevil.example%2Fphish",
      <DatasetReview />,
      "/dashboard/develop/:dataset/review/:queueId",
    );
    expect(screen.getByTestId("annotate-workspace").textContent).toContain(
      "/dashboard/develop/ds-42?tab=experiments|",
    );
  });

  it("ExperimentMatrix resolves valid ?baseline= and falls back to the first run", () => {
    const { unmount } = renderWithRouter(
      "/dashboard/develop/experiment/exp-9/matrix?baseline=run-2",
      <ExperimentMatrix />,
      "/dashboard/develop/experiment/:experimentId/matrix",
    );
    expect(JSON.parse(screen.getByTestId("matrix-view").textContent)).toEqual({
      mode: "experiment",
      datasetId: "ds-42",
      experimentId: "exp-9",
      runIds: ["run-1", "run-2"],
      baselineId: "run-2",
      missingPlan: false,
    });
    unmount();

    renderWithRouter(
      "/dashboard/develop/experiment/exp-9/matrix?baseline=unknown",
      <ExperimentMatrix />,
      "/dashboard/develop/experiment/:experimentId/matrix",
    );
    expect(
      JSON.parse(screen.getByTestId("matrix-view").textContent).baselineId,
    ).toBe("run-1");
  });

  it("ExperimentPaths resolves valid ?baseline= and falls back to the first run", () => {
    renderWithRouter(
      "/dashboard/develop/experiment/exp-9/paths?baseline=run-2",
      <ExperimentPaths />,
      "/dashboard/develop/experiment/:experimentId/paths",
    );
    expect(JSON.parse(screen.getByTestId("paths-view").textContent)).toEqual({
      datasetId: "ds-42",
      experimentId: "exp-9",
      runIds: ["run-1", "run-2"],
      baselineId: "run-2",
    });
  });

  it("NativeCompareIndexRedirect redirects filters links to data while preserving search", () => {
    render(
      <MemoryRouter
        initialEntries={[
          "/dashboard/develop/ds-42/compare?runs=run-1&filters=failed",
        ]}
      >
        <Routes>
          <Route path="/dashboard/develop/:dataset/compare">
            <Route index element={<NativeCompareIndexRedirect />} />
            <Route path="data" element={<LocationEcho />} />
          </Route>
        </Routes>
      </MemoryRouter>,
    );
    expect(screen.getByTestId("location-echo").textContent).toBe(
      "/dashboard/develop/ds-42/compare/data?runs=run-1&filters=failed",
    );
  });
});
