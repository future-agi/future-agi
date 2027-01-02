// A dataset's Experiments tab listed experiments only (experiments/v2/list/),
// so a run uploaded by the SDK or the CLI was nowhere in the app.
import React from "react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { render, screen, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import axios, { endpoints } from "src/utils/axios";
import ExperimentTab from "../ExperimentTab";

vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get: vi.fn() },
}));
vi.mock("../classicExperimentColumns", () => ({
  PAGE_SIZE: 25,
  REFRESH_STATUSES: new Set(),
  classicExperimentPath: () => "",
  useClassicExperimentColumns: () => [],
}));
vi.mock("../../ExperimentTab/ExperimentTabEmptyState", () => ({
  default: () => <div data-testid="first-experiment" />,
}));
vi.mock("src/components/data-table", () => ({
  DataTable: ({ data }) => <div data-testid="table">{data.length}</div>, // eslint-disable-line react/prop-types
  DataTablePagination: () => null,
}));

const DATASET = "11111111-1111-4111-8111-111111111111";
const RUN = "22222222-2222-4222-8222-222222222222";
const run = (extra) => ({
  id: RUN,
  label: "#1",
  name: "nightly",
  status: "partial",
  task_kind: "external",
  plan_size: 6,
  item_counts: { completed: 5, failed: 1 },
  created_at: "2026-12-29T22:17:41Z",
  ...extra,
});
const show = (runs, experiments = [], props = {}) => {
  axios.get.mockImplementation((url) =>
    Promise.resolve({
      data:
        url === endpoints.develop.experimentRuns.list(DATASET)
          ? {
              status: true,
              result: { runs, limit: 100, offset: 0, has_more: false },
            }
          : { count: experiments.length, results: experiments },
    }),
  );
  return render(
    <ThemeProvider theme={createTheme()}>
      <QueryClientProvider client={new QueryClient()}>
        <MemoryRouter
          initialEntries={[`/dashboard/develop/${DATASET}?tab=experiments`]}
        >
          <Routes>
            <Route
              path="/dashboard/develop/:dataset"
              element={
                <ExperimentTab
                  experimentSearch=""
                  setRowSelected={vi.fn()}
                  {...props}
                />
              }
            />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>
    </ThemeProvider>,
  );
};

describe("uploaded runs on the Experiments tab", () => {
  beforeEach(() => vi.clearAllMocks());

  it("lists them, each a link to its own results", async () => {
    show([run(), run({ id: "app-run", name: "app", task_kind: "prompt" })]);
    const item = await screen.findByTestId("uploaded-run");
    expect(
      within(item).getByRole("link", { name: "#1 nightly" }),
    ).toHaveAttribute(
      "href",
      `/dashboard/develop/${DATASET}?tab=experiments&run=${RUN}`,
    );
    expect(item).toHaveTextContent("Partial");
    expect(item).toHaveTextContent("6 of 6 rows · 1 failed");
    // With a run there, the tab is not "your first experiment".
    expect(screen.queryByTestId("first-experiment")).toBeNull();
  });

  it("shows them above the app's experiments", async () => {
    show([run()], [{ id: "e1", status: "Completed" }]);
    expect(await screen.findByTestId("uploaded-run")).toBeVisible();
    expect(screen.getByTestId("table")).toHaveTextContent("1");
  });

  it("keeps the first-experiment page on a dataset with neither", async () => {
    show([]);
    expect(await screen.findByTestId("first-experiment")).toBeVisible();
    expect(screen.queryByTestId("uploaded-runs")).toBeNull();
  });
});
