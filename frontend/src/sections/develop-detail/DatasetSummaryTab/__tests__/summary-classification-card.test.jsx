import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";

const h = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { ...actual.default, get: h.get } };
});
vi.mock("src/api/develop/develop-detail", () => ({
  useGetDatasetDetail: () => ({ data: { column_config: [] } }),
}));
vi.mock("src/api/develop/runs", () => ({
  useDatasetRuns: () => ({
    data: { results: [{ run_id: "run-1", label: "#1A" }] },
  }),
}));
vi.mock("../ClassicDatasetSummary", () => ({ default: () => null }));
vi.mock("../DatasetVerdictCard", () => ({ default: () => null }));
vi.mock("../EvalsCard/EvalsCard", () => ({ default: () => null }));
vi.mock("../SplitSelect", () => ({ default: () => null }));
vi.mock("../FilterSummary", () => ({ default: () => null }));
vi.mock("../summaryApi", () => ({
  flattenEvalStats: () => [],
  useAnnotationSummary: () => ({ data: undefined }),
  useEvalStats: () => ({ data: [], isError: false }),
  useSummarySplits: () => ({ splits: [], isLoaded: true }),
}));

import DatasetSummaryTab from "../DatasetSummaryTab";

const PATH = "/model-hub/datasets/d1/classification/";
let client;
beforeEach(() => {
  h.get.mockReset();
  setLaunchOverrideForTest({ launch: false });
  client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 } },
  });
});
afterEach(() => {
  cleanup();
  client.clear();
  setLaunchOverrideForTest(null);
});

const mount = () =>
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={["/datasets/d1"]}>
        <Routes>
          <Route
            path="/datasets/:dataset"
            element={<DatasetSummaryTab datasetId="d1" />}
          />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );

it("mounts the classification card on the Summary for a classification eval", async () => {
  h.get.mockImplementation(async (url) => {
    if (url === PATH)
      return {
        data: {
          status: true,
          result: {
            setup: { truth_column: "c1", predicted: "output", positive: "yes" },
            columns: [{ id: "c1", name: "Expected", data_type: "text" }],
            runs: {
              "run-1": {
                n: 4,
                unparsed: 0,
                accuracy: { value: 0.75, ci: { low: 0.3, high: 0.95 } },
                macro_f1: 0.7,
                matrix: { cells: [] },
              },
            },
          },
        },
      };
    throw new Error(`Unexpected read: ${url}`);
  });
  mount();
  const card = await screen.findByTestId("classification-card");
  expect(card).toBeTruthy();
  expect(h.get).toHaveBeenCalledWith(PATH, { params: { runs: "run-1" } });
  await waitFor(() =>
    expect(screen.getByTestId("classification-card-run").dataset.macroF1).toBe(
      "0.7",
    ),
  );
});

it("shows no classification card when the dataset has no classification setup", async () => {
  h.get.mockResolvedValue({
    data: { status: true, result: { setup: null, columns: [], runs: {} } },
  });
  mount();
  await waitFor(() => expect(h.get).toHaveBeenCalledWith(PATH, expect.anything()));
  expect(screen.queryByTestId("classification-card")).toBeNull();
});
