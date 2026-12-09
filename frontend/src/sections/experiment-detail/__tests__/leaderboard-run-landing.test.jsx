/* eslint-disable react/prop-types */
// Open full results from a leaderboard, for a run without an experiment: the
// link opens `/:dataset/compare/data?runs=<id>&from=<board>`. With one run
// and a board to go back to, the page is that run's results, named as the
// board names it ("#2 claude-sonnet · detailed-v1"), not "Compare runs".
// Every other compare link keeps the compare page.
import React from "react";
import { cleanup, render, screen, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const h = vi.hoisted(() => ({ runs: [], resultsProps: [] }));
vi.mock("src/sections/common/CommandPalette/commandRegistry", () => ({
  useRegisterCommands: () => {},
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/api/develop/runs", () => ({
  useDatasetRuns: () => ({ data: { results: h.runs, pinned_run_id: null } }),
}));
vi.mock("src/api/develop/r2", () => ({
  useMatrix: () => ({ data: undefined }),
  useRunConfigs: () => ({ data: { results: h.runs } }),
}));
vi.mock("src/api/develop/develop-detail", () => ({
  useDevelopDatasetList: () => ({
    data: [{ datasetId: "d1", name: "Support tickets" }],
  }),
}));
vi.mock("src/api/develop/analysis", () => ({
  useCandidateRunId: () => null,
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("../ExperimentBar", () => ({ default: () => null }));
vi.mock("../results/RunResultsView", () => ({
  default: (props) => {
    h.resultsProps.push(props);
    return <div data-testid="results-grid" />;
  },
}));
vi.mock("../matrix/MatrixView", () => ({
  default: () => <div data-testid="matrix-grid" />,
}));
vi.mock("../paths/PathsView", () => ({ default: () => null }));
vi.mock("../ExperimentSummary/Analysis/ExperimentAnalysisView", () => ({
  default: () => null,
}));
vi.mock("../iterate/LineageRibbon", () => ({ default: () => null }));
vi.mock("../iterate/IterateButton", () => ({ default: () => null }));
vi.mock("../iterate/IterateDock", () => ({ default: () => null }));
vi.mock("../iterate/IterateResultBanner", () => ({ default: () => null }));
vi.mock("src/sections/develop-detail/Experiment/RunActionConfirmHost", () => ({
  default: () => null,
}));
vi.mock("src/sections/common/Runs/ConfigDiffStrip", () => ({
  default: () => null,
}));
vi.mock("src/sections/common/Runs/BaselinePicker", () => ({
  default: () => null,
}));
vi.mock("../results/CandidateSelect", () => ({ default: () => null }));
vi.mock("src/sections/experiment-detail-classic/dsxOnlyRoute", () => ({
  useDsxOnlyCompareRedirect: () => null,
}));

import DatasetCompare from "src/pages/dashboard/Develop/DatasetCompare";
import Main from "src/layouts/dashboard/main";
import { FAB_GUTTER_PB } from "src/sections/common/ux/useFabGutter";

const BOARD = "/dashboard/develop/leaderboards/b1?sort=acc";
const board = {
  definition: { id: "b1", name: "Support bot models" },
  columns: [],
  rows: [
    { run_id: "r1", rank: 1, name: "gpt-4o · concise-v2", label: "#1" },
    { run_id: "r3", rank: 2, name: "claude-sonnet · detailed-v1", label: "#3" },
  ],
  unranked: [{ run_id: "r9", rank: null, name: "mini · short", label: "#9" }],
};

const linkTo = (runs, from) =>
  `/dashboard/develop/d1/compare/data?runs=${runs}${
    from ? `&from=${encodeURIComponent(from)}` : ""
  }`;

function mount(entry) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, staleTime: Infinity } },
  });
  // The board's own read, as the board page leaves it in the cache.
  client.setQueryData(["w5", "leaderboards", "one", "b1"], {
    data: { status: true, result: board },
  });
  return render(
    <HelmetProvider>
      <QueryClientProvider client={client}>
        <MemoryRouter initialEntries={[entry]}>
          <Routes>
            <Route
              path="/dashboard/develop/:dataset/compare/*"
              element={
                <Main>
                  <DatasetCompare />
                </Main>
              }
            />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>
    </HelmetProvider>,
  );
}

beforeEach(() => {
  h.resultsProps = [];
  h.runs = ["r1", "r3", "r9"].map((id) => ({
    run_id: id,
    dataset_id: "d1",
    label: `#${id.slice(1)}`,
    name: "Upload",
    status: "Completed",
    config: { kind: "upload" },
  }));
});
afterEach(cleanup);

describe("a leaderboard run opens its own results", () => {
  it("names the run by its board rank and name, under the board crumbs", async () => {
    mount(linkTo("r3", BOARD));
    expect(
      await screen.findByRole("heading", {
        name: "#2 claude-sonnet · detailed-v1",
      }),
    ).toBeInTheDocument();
    expect(screen.getByText("Run", { exact: true })).toBeInTheDocument();
    expect(screen.queryByText("Compare runs")).toBeNull();
    const crumbs = within(
      screen.getByRole("navigation", { name: "Breadcrumb" }),
    );
    expect(
      crumbs.getByRole("link", { name: "Support bot models" }),
    ).toHaveAttribute("href", BOARD);
  });

  it("titles the page with the run and the board", async () => {
    mount(linkTo("r3", BOARD));
    await vi.waitFor(() =>
      expect(document.title).toBe(
        "#2 claude-sonnet · detailed-v1 · Support bot models",
      ),
    );
  });

  it("names an unranked run without a rank", async () => {
    mount(linkTo("r9", BOARD));
    expect(
      await screen.findByRole("heading", { name: "mini · short" }),
    ).toBeInTheDocument();
  });

  it("names a run the board does not list by its name, without its index", async () => {
    h.runs.push({ ...h.runs[0], run_id: "r4", label: "#4" });
    mount(linkTo("r4", BOARD));
    expect(
      await screen.findByRole("heading", { name: "Upload" }),
    ).toBeInTheDocument();
    expect(screen.queryByText("Upload (#4)")).toBeNull();
  });

  it("keeps the compare page for several runs from a board", async () => {
    mount(linkTo("r1,r3", BOARD));
    expect(screen.getByText("Compare runs")).toBeInTheDocument();
    expect(screen.queryByText("Run", { exact: true })).toBeNull();
    await vi.waitFor(() => expect(document.title).toBe("Compare runs"));
  });

  it("keeps the compare page for one run opened from elsewhere", async () => {
    mount(linkTo("r3", "/dashboard/develop/d1?tab=experiments"));
    expect(screen.getByText("Compare runs")).toBeInTheDocument();
    expect(screen.queryByText("Run", { exact: true })).toBeNull();
    await vi.waitFor(() => expect(document.title).toBe("Compare runs"));
  });

  it("keeps the compare page for one run with no way back", () => {
    mount(linkTo("r3"));
    expect(screen.getByText("Compare runs")).toBeInTheDocument();
  });

  it("numbers the run's rows from 1", async () => {
    mount(linkTo("r3", BOARD));
    await screen.findByTestId("results-grid");
    expect(h.resultsProps.at(-1)).toMatchObject({
      runIds: ["r3"],
      boardRun: true,
    });
  });

  it("keeps the compare page's row numbers for several runs", async () => {
    // `cand=` in the link: the page writes none of its own into the URL.
    mount(`${linkTo("r1,r3", BOARD)}&cand=r3`);
    await screen.findByTestId("results-grid");
    expect(h.resultsProps.at(-1).boardRun).toBeFalsy();
  });
});

it.each(["data", "matrix"])(
  "keeps the %s grid in a scrollport above Ask AI",
  (tab) => {
    mount(
      `/dashboard/develop/d1/compare/${tab}?runs=r1,r3&baseline=r1&cand=r3`,
    );
    const grid = screen.getByTestId(
      tab === "matrix" ? "matrix-grid" : "results-grid",
    );
    const main = grid.closest("main");
    const scrollport = main.firstElementChild;
    expect(getComputedStyle(main).paddingBottom).toBe(FAB_GUTTER_PB);
    expect(scrollport).toContainElement(grid);
    expect(getComputedStyle(scrollport).overflow).toBe("auto");
    expect(getComputedStyle(scrollport).minHeight).toMatch(/^(0|0px)$/);
  },
);
