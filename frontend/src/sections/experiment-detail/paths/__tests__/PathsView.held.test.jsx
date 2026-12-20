import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen } from "@testing-library/react";
import { HelmetProvider } from "react-helmet-async";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import axios, { endpoints } from "src/utils/axios";
import ExperimentPaths from "src/pages/dashboard/Develop/ExperimentPaths";
import PathsView from "../PathsView";

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));

vi.mock("src/components/iconify", () => ({
  default: () => null,
}));

vi.mock("src/api/develop/r2", () => ({
  useRunConfigs: () => ({
    data: {
      results: [
        { run_id: "run-1", name: "Baseline" },
        { run_id: "run-2", name: "Candidate" },
      ],
    },
    held: false,
  }),
}));

vi.mock("src/api/develop/runs", () => ({
  useDatasetRuns: () => ({
    data: {
      results: [
        { run_id: "run-1", status: "completed" },
        { run_id: "run-2", status: "completed" },
      ],
      pinned_run_id: null,
    },
  }),
  useExperimentDetail: () => ({
    data: {
      dataset_id: "ds-42",
      runs: [{ run_id: "run-1" }, { run_id: "run-2" }],
    },
  }),
}));

function renderApp(initialEntry, routePath, element) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <HelmetProvider>
        <MemoryRouter initialEntries={[initialEntry]}>
          <Routes>
            <Route path={routePath} element={element} />
          </Routes>
        </MemoryRouter>
      </HelmetProvider>
    </QueryClientProvider>,
  );
}

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe("PathsView when endpoints.develop.r4.runPaths is absent", () => {
  // The paths route is served, so its entry exists; remove it here to cover a
  // backend build that does not serve it.
  let savedRunPaths;
  beforeEach(() => {
    savedRunPaths = endpoints.develop.r4.runPaths;
    delete endpoints.develop.r4.runPaths;
  });
  afterEach(() => {
    endpoints.develop.r4.runPaths = savedRunPaths;
  });

  it("renders the not-in-release notice without throwing or requesting paths", () => {
    const getSpy = vi.spyOn(axios, "get");

    renderApp(
      "/dashboard/develop/ds-42/compare/paths?runs=run-1,run-2",
      "/dashboard/develop/:dataset/compare/paths",
      <PathsView
        datasetId="ds-42"
        runIds={["run-1", "run-2"]}
        baselineId="run-1"
      />,
    );

    expect(screen.getByTestId("paths-not-in-release").textContent).toBe(
      "Not available in this release",
    );
    const matrixLink = screen.getByRole("link", { name: "Open Matrix" });
    expect(matrixLink.getAttribute("href")).toBe(
      "/dashboard/develop/ds-42/compare/matrix?runs=run-1,run-2",
    );
    expect(getSpy).not.toHaveBeenCalled();
  });

  it("renders ExperimentPaths with the real PathsView when an experiment has runs", () => {
    const getSpy = vi.spyOn(axios, "get");

    renderApp(
      "/dashboard/develop/experiment/exp-9/paths?baseline=run-2",
      "/dashboard/develop/experiment/:experimentId/paths",
      <ExperimentPaths />,
    );

    expect(screen.getByTestId("paths-not-in-release").textContent).toBe(
      "Not available in this release",
    );
    const matrixLink = screen.getByRole("link", { name: "Open Matrix" });
    expect(matrixLink.getAttribute("href")).toBe(
      "/dashboard/develop/experiment/exp-9/matrix?baseline=run-2",
    );
    expect(getSpy).not.toHaveBeenCalled();
  });

  it("renders the not-in-release notice when an experiment has no runs yet", () => {
    const getSpy = vi.spyOn(axios, "get");

    renderApp(
      "/dashboard/develop/experiment/exp-9/paths",
      "/dashboard/develop/experiment/:experimentId/paths",
      <PathsView datasetId="ds-42" experimentId="exp-9" runIds={[]} />,
    );

    expect(screen.getByTestId("paths-not-in-release").textContent).toBe(
      "Not available in this release",
    );
    expect(getSpy).not.toHaveBeenCalled();
  });
});
