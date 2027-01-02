import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen, within } from "src/utils/test-utils";
import { bestValueText } from "src/sections/common/Runs/runNumbers";
import ResultMetricHeader from "../results/headers/ResultMetricHeader";
import CompareWrapperView from "../CompareWrapperView";
import { Route, Routes } from "react-router-dom";

const h = vi.hoisted(() => ({ runs: [] }));
vi.mock("src/sections/common/CommandPalette/commandRegistry", () => ({
  useRegisterCommands: () => {},
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/api/develop/runs", async (original) => ({
  ...(await original()),
  useDatasetRuns: () => ({ data: { results: h.runs } }),
}));
vi.mock("src/api/develop/r2", async (original) => ({
  ...(await original()),
  useMatrix: () => ({}),
  useRunConfigs: () => ({ data: { results: h.runs } }),
}));
vi.mock("src/api/develop/develop-detail", () => ({
  useDevelopDatasetList: () => ({ data: [] }),
}));
vi.mock("src/api/develop/analysis", () => ({
  useCandidateRunId: () => "C",
  useRunAnalysis: () => ({}),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("../results/RunResultsView", () => ({
  default: () => <AggregateHeaders />,
}));
vi.mock("../matrix/MatrixView", () => ({ default: () => null }));
vi.mock("../paths/PathsView", () => ({ default: () => null }));
vi.mock("../ExperimentBar", () => ({ default: () => null }));
vi.mock("../iterate/LineageRibbon", () => ({ default: () => null }));
vi.mock("../iterate/IterateButton", () => ({ default: () => null }));
vi.mock("../iterate/IterateDock", () => ({ default: () => null }));
vi.mock("../iterate/IterateResultBanner", () => ({ default: () => null }));
vi.mock("../ExperimentSummary/Analysis/ExperimentAnalysisView", () => ({
  default: () => null,
}));
vi.mock("src/sections/develop-detail/Experiment/RunActionConfirmHost", () => ({
  default: () => null,
}));
vi.mock("src/sections/common/Runs/ConfigDiffStrip", () => ({
  default: () => null,
}));

const PRICE = 0.00133333333333;
function AggregateHeaders() {
  return (
    <div data-testid="aggregates">
      <ResultMetricHeader
        def={{ output_type: "usd" }}
        aggregate={{ value: PRICE, ci95: [0.00092444444, 0.0021444444] }}
      />
      <ResultMetricHeader
        def={{ output_type: "ms", time_format: "latency" }}
        aggregate={1193.4}
      />
      <ResultMetricHeader def={{ output_type: "ms" }} aggregate={913.7} />
    </div>
  );
}
function mountCompare() {
  h.runs = ["B", "C"].map((run_id) => ({
    run_id,
    status: "Completed",
    comparison_group: "group",
  }));
  window.history.replaceState(
    {},
    "",
    "/dashboard/develop/d1/compare/data?runs=B,C&baseline=B&cand=C",
  );
  return render(
    <QueryClientProvider client={new QueryClient()}>
      <Routes>
        <Route
          path="/dashboard/develop/:dataset/compare/:tab"
          element={<CompareWrapperView tab="data" />}
        />
      </Routes>
    </QueryClientProvider>,
  );
}

afterEach(cleanup);

describe("Compare display precision", () => {
  it("applies the page's formatter to the expanded Best value finding", () => {
    const value = { id: "C", label: "#4", rate: 1, usd: PRICE };
    expect(bestValueText(value, { formatPrice: () => "$0.0013" })).toBe(
      "#4 · 100% at $0.0013 per solved task",
    );
    expect(bestValueText(value)).toContain("$0.00133333333333");
  });

  it("rounds amounts and intervals in aggregate headers without rounding other views", () => {
    mountCompare();
    const headers = within(screen.getByTestId("aggregates"));
    expect(headers.getByText("$0.0013")).toHaveAttribute(
      "aria-label",
      "95% interval ($0.00092–$0.0021)",
    );
    expect(headers.getByTestId("metric-header-ci")).toHaveTextContent(
      "($0.00092–$0.0021)",
    );
    expect(headers.queryByText("$0.00133333333333")).not.toBeInTheDocument();
    cleanup();
    render(<AggregateHeaders />);
    expect(screen.getByText("$0.00133333333333")).toBeInTheDocument();
  });

  it("uses the same time units as Matrix headers and Data cells", () => {
    mountCompare();
    const headers = within(screen.getByTestId("aggregates"));
    expect(headers.getByText("1.2 s")).toBeInTheDocument();
    expect(headers.getByText("914 ms")).toBeInTheDocument();
  });
});
