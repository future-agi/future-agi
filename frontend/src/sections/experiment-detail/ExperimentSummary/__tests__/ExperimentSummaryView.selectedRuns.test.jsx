// Runs picked in a link (`runs=`) are the runs the Summary compares, as the
// Data tab does; picked runs that cannot be lined up are named, not dropped.
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import ExperimentSummaryView from "../ExperimentSummaryView";

const http = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("src/utils/axios", () => ({
  default: http,
  endpoints: {
    develop: {
      experiment: {
        getExperimentDetails: (id) => `/experiments/v2/${id}/`,
      },
    },
  },
}));
vi.mock("../SummaryEvaluators", () => ({ default: () => null }));
/* eslint-disable react/prop-types */
vi.mock("../Analysis/ExperimentAnalysisView", () => ({
  default: ({ runIds, experimentRunCount }) => (
    <div data-testid="analysis">
      {JSON.stringify({ runIds, experimentRunCount })}
    </div>
  ),
}));
/* eslint-enable react/prop-types */

const clients = [];
// Newest first: one run in the newest group, three in an older one.
const detail = {
  experiment_id: "experiment-a",
  dataset_id: "dataset-a",
  runs: [
    { run_id: "run-d", label: "#4", comparison_group: "plan-2" },
    { run_id: "run-c", label: "#3", comparison_group: "plan-1" },
    { run_id: "run-b", label: "#2", comparison_group: "plan-1" },
    { run_id: "run-a", label: "#1", comparison_group: "plan-1" },
  ],
  runs_total: 4,
  runs_has_more: false,
};

function renderSummary(search = "") {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: Infinity } },
  });
  clients.push(client);
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter
        initialEntries={[`/experiment/experiment-a/summary${search}`]}
      >
        <Routes>
          <Route
            path="/experiment/:experimentId/summary"
            element={<ExperimentSummaryView />}
          />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

afterEach(() => {
  cleanup();
  clients.forEach((client) => client.clear());
  clients.length = 0;
});

describe("the runs the Summary compares", () => {
  it("compares all three runs a link selects", async () => {
    http.get.mockResolvedValue({ data: { status: true, result: detail } });
    renderSummary("?runs=run-a,run-b,run-c");
    const props = JSON.parse(
      (await screen.findByTestId("analysis")).textContent,
    );
    expect(props.runIds).toEqual(["run-a", "run-b", "run-c"]);
  });

  it("says so when selected runs cannot be compared together", async () => {
    http.get.mockResolvedValue({ data: { status: true, result: detail } });
    renderSummary("?runs=run-b,run-c,run-d");
    await screen.findByTestId("analysis");
    expect(
      await screen.findByText(/can't be compared side by side/i),
    ).toBeTruthy();
  });
});
