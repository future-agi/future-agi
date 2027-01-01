// Paths against an older server, which does not know the address: one notice
// that opens Matrix, through the real axios instance.
import React from "react";
import { AxiosError } from "axios";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, configure, render, screen } from "@testing-library/react";
import { HelmetProvider } from "react-helmet-async";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import axios, { endpoints } from "src/utils/axios";
import ExperimentPaths from "src/pages/dashboard/Develop/ExperimentPaths";
import PathsView from "../PathsView";
import { UNKNOWN_ADDRESS } from "./runPathsAnswers";

// The first answer waits for the API contract, a large module.
configure({ asyncUtilTimeout: 10_000 });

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

const experiment = vi.hoisted(() => ({ value: null }));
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
  useExperimentDetail: () => experiment.value,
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

let adapter;
let asked;
beforeEach(() => {
  experiment.value = {
    data: {
      dataset_id: "ds-42",
      runs: [{ run_id: "run-1" }, { run_id: "run-2" }],
    },
  };
  asked = [];
  adapter = axios.defaults.adapter;
  axios.defaults.adapter = async (config) => {
    asked.push(config.url);
    const response = {
      status: 404,
      data: UNKNOWN_ADDRESS,
      headers: {},
      config,
    };
    throw new AxiosError("Not Found", "ERR", config, null, response);
  };
});
afterEach(() => {
  cleanup();
  axios.defaults.adapter = adapter;
});

const pathsAsked = () => asked.filter((url) => /\/paths\/$/.test(url));

describe("PathsView when endpoints.develop.r4.runPaths is absent", () => {
  let savedRunPaths;
  beforeEach(() => {
    savedRunPaths = endpoints.develop.r4.runPaths;
    delete endpoints.develop.r4.runPaths;
  });
  afterEach(() => {
    endpoints.develop.r4.runPaths = savedRunPaths;
  });

  it.each([
    [
      "the compare page",
      "/dashboard/develop/ds-42/compare/paths?runs=run-1,run-2",
      "/dashboard/develop/:dataset/compare/paths",
      <PathsView
        key="compare"
        datasetId="ds-42"
        runIds={["run-1", "run-2"]}
        baselineId="run-1"
      />,
      "/dashboard/develop/ds-42/compare/matrix?runs=run-1,run-2",
    ],
    [
      "an experiment with runs",
      "/dashboard/develop/experiment/exp-9/paths?baseline=run-2",
      "/dashboard/develop/experiment/:experimentId/paths",
      <ExperimentPaths key="experiment" />,
      "/dashboard/develop/experiment/exp-9/matrix?baseline=run-2",
    ],
    [
      "an experiment that has no runs yet",
      "/dashboard/develop/experiment/exp-9/paths",
      "/dashboard/develop/experiment/:experimentId/paths",
      <PathsView
        key="no-runs"
        datasetId="ds-42"
        experimentId="exp-9"
        runIds={[]}
      />,
      "/dashboard/develop/experiment/exp-9/matrix",
    ],
  ])(
    "renders the not-in-release notice for %s without throwing or requesting paths",
    (_page, entry, route, element, matrixHref) => {
      renderApp(entry, route, element);

      expect(screen.getByTestId("paths-not-in-release").textContent).toBe(
        "Not available in this release",
      );
      const matrixLink = screen.getByRole("link", { name: "Open Matrix" });
      expect(matrixLink.getAttribute("href")).toBe(matrixHref);
      expect(pathsAsked()).toEqual([]);
    },
  );
});

describe("PathsView on a server without the paths route", () => {
  it("renders the not-in-release notice on the compare page", async () => {
    renderApp(
      "/dashboard/develop/ds-42/compare/paths?runs=run-1,run-2",
      "/dashboard/develop/:dataset/compare/paths",
      <PathsView
        datasetId="ds-42"
        runIds={["run-1", "run-2"]}
        baselineId="run-1"
      />,
    );

    const notice = await screen.findByTestId("paths-not-in-release");
    expect(notice.textContent).toBe("Not available in this release");
    expect(screen.getByTestId("paths-view")).not.toHaveTextContent(
      "Paths will",
    );
    const matrixLink = screen.getByRole("link", { name: "Open Matrix" });
    expect(matrixLink.getAttribute("href")).toBe(
      "/dashboard/develop/ds-42/compare/matrix?runs=run-1,run-2",
    );
    // Asked once per run, never again for a route that is not there.
    expect(pathsAsked()).toHaveLength(2);
  });

  it("renders ExperimentPaths with the real PathsView when an experiment has runs", async () => {
    renderApp(
      "/dashboard/develop/experiment/exp-9/paths?baseline=run-2",
      "/dashboard/develop/experiment/:experimentId/paths",
      <ExperimentPaths />,
    );

    const notice = await screen.findByTestId("paths-not-in-release");
    expect(notice.textContent).toBe("Not available in this release");
    const matrixLink = screen.getByRole("link", { name: "Open Matrix" });
    expect(matrixLink.getAttribute("href")).toBe(
      "/dashboard/develop/experiment/exp-9/matrix?baseline=run-2",
    );
  });

  // Made before runs were recorded, or its newest results are in the original
  // view only (the read then leaves its recorded runs out).
  it.each([
    ["without recorded runs", []],
    ["whose runs hold only a part of its results", [{ run_id: "run-1" }]],
  ])("says where the results are of an experiment %s", async (_, runs) => {
    const { newestResultsOf } = await vi.importActual("src/api/develop/runs");
    experiment.value = {
      data: newestResultsOf({
        dataset_id: "ds-42",
        snapshot_dataset_id: "snap-1",
        opens_in_full_results: false,
        runs,
        runs_total: runs.length,
        runs_has_more: false,
        runs_next: null,
      }),
    };
    renderApp(
      "/dashboard/develop/experiment/exp-9/paths",
      "/dashboard/develop/experiment/:experimentId/paths",
      <ExperimentPaths />,
    );

    expect(screen.getByText("No runs to show paths for")).toBeVisible();
    expect(
      screen.getByText(
        "Paths need runs that record each try, and this experiment has none to show. Its results are on Data.",
      ),
    ).toBeVisible();
    expect(pathsAsked()).toEqual([]);
  });

  it("asks for a first run on the compare page without runs", () => {
    renderApp(
      "/dashboard/develop/ds-42/compare/paths",
      "/dashboard/develop/:dataset/compare/paths",
      <PathsView datasetId="ds-42" runIds={[]} />,
    );

    expect(
      screen.getByText(
        "Run an experiment on this dataset; each run's paths show here.",
      ),
    ).toBeVisible();
    expect(pathsAsked()).toEqual([]);
  });

  it.each([
    ["waits", { isLoading: true }, "paths-loading"],
    ["says so", { error: new Error("Server error") }, "error-state"],
  ])("%s when the experiment itself is not read", (_, state, shown) => {
    experiment.value = { data: undefined, ...state };
    renderApp(
      "/dashboard/develop/experiment/exp-9/paths",
      "/dashboard/develop/experiment/:experimentId/paths",
      <ExperimentPaths />,
    );
    expect(screen.getByTestId(shown)).toBeInTheDocument();
    expect(screen.queryByText("No runs to show paths for")).toBeNull();
  });
});
