// The Summary ranks the newest Run history group, while the page header
// counts every run of the experiment. The Summary passes the experiment's
// run count down, so Choose winner can say which of the two has one run.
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
    { run_id: "run-d", comparison_group: "plan-2" },
    { run_id: "run-c", comparison_group: "plan-1" },
    { run_id: "run-b", comparison_group: "plan-1" },
    { run_id: "run-a", comparison_group: "plan-1" },
  ],
  runs_total: 4,
  runs_has_more: false,
};

function renderSummary() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: Infinity } },
  });
  clients.push(client);
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={["/experiment/experiment-a/summary"]}>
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

describe("the Summary's run count for Choose winner", () => {
  it("ranks the newest group and passes the experiment's four runs", async () => {
    http.get.mockResolvedValue({ data: { status: true, result: detail } });
    renderSummary();
    const props = JSON.parse(
      (await screen.findByTestId("analysis")).textContent,
    );
    expect(props).toEqual({ runIds: ["run-d"], experimentRunCount: 4 });
  });
});
