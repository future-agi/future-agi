/* eslint-disable react/prop-types */
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import useResultsUrlState, { readResultsState } from "../useResultsUrlState";
import { resolveRequestedMetric } from "../resultsSimple";
import { shareLinkOf } from "../shareLink";

const h = vi.hoisted(() => ({
  query: null,
  buildColumns: vi.fn(() => []),
  verdictProps: [],
  columnsHookProps: [],
  gridProps: [],
  noop: () => {},
}));

vi.mock("src/sections/common/Leaderboards/useIsPhone", () => ({
  PHONE_QUERY: "(max-width:639.95px)",
  default: () => false,
}));
vi.mock("src/api/develop/run-results", async () => {
  const actual = await vi.importActual("src/api/develop/run-results");
  return {
    ...actual,
    useRunResults: () => h.query,
    useRerunResultCells: () => ({ mutate: h.noop }),
  };
});
vi.mock("src/api/develop/r2", async () => ({
  ...(await vi.importActual("src/api/develop/r2")),
  useRunConfigs: () => ({ data: { results: [] } }),
  useMatrix: () => ({ data: null }),
}));
vi.mock("src/api/develop/r4", async () => ({
  ...(await vi.importActual("src/api/develop/r4")),
  useVoiceSummary: () => ({ data: null }),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "owner" }),
}));
vi.mock("src/sections/common/ux/oneview/useViewportDensity", () => ({
  default: () => "desktop",
}));
vi.mock("src/sections/common/ux/oneview/layoutPrefs", () => ({
  useLayoutPrefs: () => [{}, h.noop],
}));
vi.mock("src/sections/common/Runs/runColors", () => ({
  useRunColors: () => ({}),
}));
vi.mock("src/sections/common/ValueViewer/useValueViewMode", () => ({
  default: () => ["pretty", h.noop],
}));
vi.mock("src/sections/common/ux/useShortcuts", () => ({ default: () => {} }));
vi.mock("src/sections/common/CommandPalette/commandRegistry", () => ({
  useRegisterCommands: () => {},
}));
vi.mock("src/sections/common/Datasets/datasetKind", async () => ({
  ...(await vi.importActual("src/sections/common/Datasets/datasetKind")),
  useDatasetKind: () => ({ kind: "rows", dataset: { kind: "rows" } }),
}));
vi.mock("src/sections/develop/useDatasetColumnsLite", () => ({
  default: () => ({ data: [] }),
}));
vi.mock("src/sections/common/Leaderboards/useLeaderboards", () => ({
  useLeaderboard: () => ({ data: null }),
}));
vi.mock("../useResultsPrefs", () => ({
  default: () => ({ showReasons: false, setShowReasons: h.noop }),
}));
vi.mock("../useResultsColumns", () => ({
  default: (args) => {
    h.columnsHookProps.push(args);
    return {
      columns: [],
      visibleIds: [],
      catalog: [],
      setHidden: h.noop,
      toggleColumn: h.noop,
      reset: h.noop,
    };
  },
}));
vi.mock("../resultsColumns", async () => {
  const actual = await vi.importActual("../resultsColumns");
  return {
    ...actual,
    buildResultColumns: (args) => {
      h.buildColumns(args);
      return [];
    },
  };
});
vi.mock("src/sections/common/Runs/useRescore", () => ({
  useRescore: () => ({ request: h.noop, dialog: null }),
}));
vi.mock("../headers/useEvalVersionDoor", () => ({
  useEvalVersionDoor: () => ({ seeChanges: h.noop, dialog: null }),
}));
vi.mock("../../compareSummary", () => ({
  useCompareSummary: () => null,
}));
vi.mock("../ResultsVerdict", () => ({
  default: (props) => {
    h.verdictProps.push(props);
    return (
      <div data-testid="mock-results-verdict">{props.primaryName ?? ""}</div>
    );
  },
}));
vi.mock("../ResultsGrid", async () => {
  const ReactMod = await import("react");
  return {
    default: ReactMod.forwardRef((props, _ref) => {
      h.gridProps.push(props);
      return ReactMod.createElement("div", { "data-testid": "mock-results-grid" });
    }),
  };
});
vi.mock("../ResultDrawer", () => ({ default: ({ grid }) => <>{grid}</> }));
vi.mock("../EvalBaselineChips", () => ({ default: () => null }));
vi.mock("../ResultsToolbar", () => ({
  default: () => null,
  showLabel: (s) => s,
}));
vi.mock("../LiveStatus", () => ({ default: () => null }));
vi.mock("../RunBar", () => ({ default: () => null }));
vi.mock("../RetestStrip", () => ({ default: () => null }));
vi.mock(
  "../../ExperimentBarRightSection/ExperimentBarDataRightSection",
  () => ({ default: () => null }),
);
vi.mock("../SelectionBar", () => ({ default: () => null }));
vi.mock("../../ExperimentData/ExperimentStatusBar", () => ({
  ResultsStatusLine: () => null,
}));
vi.mock("../FilterPills", () => ({ default: () => null }));
vi.mock("src/sections/common/filters/ResultsExpressionDialog", () => ({
  default: () => null,
}));
vi.mock("../SeeWhyButton", () => ({ default: () => null }));
vi.mock("../EvalDetailsDialog", () => ({ default: () => null }));
vi.mock("../ResultsFilterBar", () => ({
  default: () => null,
}));
vi.mock("src/sections/experiment-detail/iterate/useIterateDock", () => ({
  default: () => ({ open: false }),
}));

import RunResultsView from "../RunResultsView";

function UrlProbe() {
  const { metric, show, patch } = useResultsUrlState();
  const location = useLocation();
  return (
    <div>
      <span data-testid="probe-metric">{metric ?? ""}</span>
      <span data-testid="probe-show">{show}</span>
      <span data-testid="probe-search">{location.search}</span>
      <button
        type="button"
        data-testid="probe-set-show"
        onClick={() => patch({ show: "changed" })}
      >
        Changed
      </button>
      <button
        type="button"
        data-testid="probe-clear-metric"
        onClick={() => patch({ metric: null })}
      >
        Clear
      </button>
    </div>
  );
}

describe("Results URL metric parameter consumption and preservation", () => {
  let client;

  beforeEach(() => {
    vi.clearAllMocks();
    h.verdictProps = [];
    h.columnsHookProps = [];
    h.gridProps = [];
    client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    h.query = {
      data: {
        rows: [
          {
            example_id: "ex-1",
            row_order: 1,
            input: { prompt: "Hello" },
            results: {
              r1: { output: "Hi", scores: {} },
              r2: { output: "Hey", scores: {} },
            },
          },
        ],
        total: 1,
        summary: {
          runs: [
            { run_id: "r1", label: "#1", name: "gpt-4o" },
            { run_id: "r2", label: "#2", name: "claude" },
          ],
          metrics: [
            {
              key: "eval:task_success",
              name: "Task success",
              kind: "eval",
              output_type: "pass_fail",
            },
            {
              key: "eval:groundedness",
              name: "Groundedness",
              kind: "eval",
              output_type: "score",
            },
          ],
          system_metrics: [
            {
              key: "latency",
              name: "Latency",
              unit: "ms",
            },
          ],
          show_counts: {},
        },
      },
      isLoading: false,
      isError: false,
      isFetching: false,
      refetch: vi.fn(),
    };
  });

  afterEach(() => {
    cleanup();
    client.clear();
  });

  it("reads, preserves across patches, resolves, and shares the metric query parameter", () => {
    const parsed = readResultsState(
      new URLSearchParams("runs=r1,r2&metric=eval%3Agroundedness"),
    );
    expect(parsed.metric).toBe("eval:groundedness");
    expect(readResultsState(new URLSearchParams("runs=r1,r2")).metric).toBeNull();

    const summary = h.query.data.summary;
    expect(resolveRequestedMetric("eval:groundedness", summary)?.name).toBe(
      "Groundedness",
    );
    expect(resolveRequestedMetric("ops:latency", summary)?.key).toBe("latency");
    expect(resolveRequestedMetric("eval:unknown", summary)).toBeNull();

    expect(
      shareLinkOf(
        "http://x.test/dashboard/develop/d1/compare/data?runs=r1,r2&metric=eval%3Agroundedness&from=%2Fdashboard%2Fdevelop%2Fleaderboards%2Flb1",
      ),
    ).toBe(
      "http://x.test/dashboard/develop/d1/compare/data?runs=r1%2Cr2&metric=eval%3Agroundedness",
    );

    render(
      <MemoryRouter
        initialEntries={[
          "/dashboard/develop/d1/compare/data?runs=r1,r2&metric=eval%3Agroundedness",
        ]}
      >
        <Routes>
          <Route
            path="/dashboard/develop/:dataset/compare/:tab"
            element={<UrlProbe />}
          />
        </Routes>
      </MemoryRouter>,
    );

    expect(screen.getByTestId("probe-metric")).toHaveTextContent(
      "eval:groundedness",
    );
    // Unrelated URL patches preserve `metric`.
    fireEvent.click(screen.getByTestId("probe-set-show"));
    expect(screen.getByTestId("probe-metric")).toHaveTextContent(
      "eval:groundedness",
    );
    expect(screen.getByTestId("probe-search").textContent).toContain(
      "metric=eval%3Agroundedness",
    );

    // Clearing `metric` removes it cleanly.
    fireEvent.click(screen.getByTestId("probe-clear-metric"));
    expect(screen.getByTestId("probe-metric")).toHaveTextContent("");
    expect(screen.getByTestId("probe-search").textContent).not.toContain(
      "metric=",
    );
  });

  it("applies ?metric=... in RunResultsView as the selected/displayed metric and clears back to default", () => {
    render(
      <QueryClientProvider client={client}>
        <MemoryRouter
          initialEntries={[
            "/dashboard/develop/d1/compare/data?runs=r1,r2&metric=eval%3Agroundedness",
          ]}
        >
          <Routes>
            <Route
              path="/dashboard/develop/:dataset/compare/:tab"
              element={
                <RunResultsView
                  datasetId="d1"
                  runIds={["r1", "r2"]}
                  baselineId="r1"
                  mode="compare"
                  onBaselineChange={h.noop}
                />
              }
            />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>,
    );

    // Originating non-default metric is displayed and selected instead of default Task success.
    const chip = screen.getByTestId("results-focused-metric-chip");
    expect(chip).toHaveTextContent("Metric: Groundedness");
    expect(screen.getByTestId("mock-results-verdict")).toHaveTextContent(
      "Groundedness",
    );
    expect(h.columnsHookProps.at(-1)?.primaryKey).toBe("eval:groundedness");
    expect(h.gridProps.at(-1)?.context?.primaryMetricKey).toBe(
      "eval:groundedness",
    );

    // Dismissing the metric chip clears `?metric=` and restores the default metric.
    const deleteIcon = chip.querySelector(".MuiChip-deleteIcon");
    expect(deleteIcon).toBeTruthy();
    fireEvent.click(deleteIcon);

    expect(
      screen.queryByTestId("results-focused-metric-chip"),
    ).not.toBeInTheDocument();
    expect(screen.getByTestId("mock-results-verdict")).toHaveTextContent(
      "Task success",
    );
    expect(h.columnsHookProps.at(-1)?.primaryKey).toBe("eval:task_success");
  });
});
