/* eslint-disable react/prop-types */
// Open full results from a leaderboard: one run's results. Nothing looks
// picked when the page lands (no focus ring on row 1 before the user acts),
// and a phone shows one tap hint (the cards'
// own), not a second one in the footer. Every other results view keeps its
// focus on load and its footer hint.
import React from "react";
import { act, cleanup, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { leaderboardKey } from "src/sections/common/Leaderboards/useLeaderboards";

const h = vi.hoisted(() => ({
  query: null,
  url: null,
  configs: { results: [] },
  noop: () => {},
  marks: {},
  setQueue: vi.fn(),
  phase: "success",
  headerRenders: [],
  selectionRenders: [],
  // Each read the page builds, the sort its toolbar shows, and its columns.
  views: [],
  toolbarSorts: [],
  columns: { columns: [], visibleIds: [] },
  buildColumns: vi.fn(() => []),
  phone: false,
  drawerProps: [],
  runBarProps: [],
  focused: null,
}));
vi.mock("src/sections/common/Leaderboards/useIsPhone", () => ({
  PHONE_QUERY: "(max-width:639.95px)",
  default: () => h.phone,
}));
vi.mock("src/api/develop/run-results", async () => {
  const actual = await vi.importActual("src/api/develop/run-results");
  return {
    ...actual,
    useRunResults: (datasetId, view) => {
      h.views.push(view);
      return h.query;
    },
    useRerunResultCells: () => ({ mutate: h.noop }),
  };
});
vi.mock("src/api/develop/r2", async () => ({
  ...(await vi.importActual("src/api/develop/r2")),
  useRunConfigs: () => ({ data: h.configs }),
  useMatrix: () => ({ data: null }),
}));
vi.mock("src/api/develop/r4", async () => ({
  ...(await vi.importActual("src/api/develop/r4")),
  useVoiceSummary: () => ({ data: null }),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "viewer" }),
}));
vi.mock("src/utils/rolePermissionMapping", () => ({
  PERMISSIONS: { UPDATE: "update" },
  RolePermission: { DATASETS: { update: { viewer: false } } },
}));
vi.mock("notistack", () => ({
  enqueueSnackbar: h.noop,
  closeSnackbar: h.noop,
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/sections/common/ux/ErrorState", () => ({
  default: ({ onRetry }) => (
    <div role="alert">
      Results unavailable<button onClick={onRetry}>Retry</button>
    </div>
  ),
}));
vi.mock("src/sections/common/ux/toast", async () => ({
  ...(await vi.importActual("src/sections/common/ux/toast")),
  default: h.noop,
  notify: h.noop,
}));
vi.mock("src/sections/common/ux/useShortcuts", async () => ({
  ...(await vi.importActual("src/sections/common/ux/useShortcuts")),
  default: h.noop,
}));
vi.mock("src/sections/common/CommandPalette/commandRegistry", () => ({
  useRegisterCommands: () => {},
}));
vi.mock("src/sections/common/ux/oneview/ViewMenu", () => ({
  default: () => null,
}));
vi.mock("src/sections/common/ux/oneview/Section", () => ({
  useSections: () => ({}),
}));
vi.mock("src/sections/common/ux/oneview/useViewportDensity", () => ({
  default: () => "regular",
}));
vi.mock("src/sections/common/ux/oneview/layoutPrefs", () => ({
  useLayoutPrefs: () => [{}, h.noop],
}));
vi.mock("src/sections/common/ValueViewer/useValueViewMode", () => ({
  default: () => ["formatted", h.noop],
}));
vi.mock("src/sections/common/ValueViewer/TextDiff", () => ({
  TextDiffLegend: () => null,
}));
vi.mock("src/sections/common/Runs/runColors", () => ({
  useRunColors: () => ({}),
}));
vi.mock("src/sections/common/Runs/useRescore", () => ({
  useRescore: () => ({ request: h.noop, dialog: null }),
}));
vi.mock("src/sections/common/Datasets/datasetKind", async () => ({
  // runNumbers.rowLabelOf calls the real rowLabel on populated verdict leads.
  ...(await vi.importActual("src/sections/common/Datasets/datasetKind")),
  useDatasetKind: () => ({ kind: "rows", dataset: { kind: "rows" } }),
}));
vi.mock("src/sections/common/filters/ResultsExpressionDialog", () => ({
  default: () => null,
}));
vi.mock("../useResultsUrlState", async () => {
  const actual = await vi.importActual("../useResultsUrlState");
  return { ...actual, default: () => h.url };
});
vi.mock("../useResultsPrefs", () => ({
  default: () => ({ showReasons: false, setShowReasons: h.noop }),
}));
vi.mock("../useResultsColumns", () => ({ default: () => h.columns }));
vi.mock("../headers/useEvalVersionDoor", () => ({
  useEvalVersionDoor: () => ({ dialog: null }),
}));
vi.mock("../../paths/usePagePair", () => ({
  default: () => ({ candidateId: "candidate" }),
}));
vi.mock("../../iterate/iterateStore", () => ({
  useIterateStore: (select) => select({ finished: {}, dismissed: [] }),
  fixCounterText: () => "",
}));
vi.mock("../reviewMarks", () => ({
  useReviewMarks: Object.assign((select) => select({ marks: h.marks }), {
    getState: () => ({ setQueue: h.setQueue }),
  }),
  pairOf: (a, b) => `${a}:${b}`,
  reviewedText: () => null,
}));
vi.mock("../resultsColumns", () => ({
  RESULTS_COLUMN_GROUPS: [],
  buildResultColumns: h.buildColumns,
  scorePinFor: () => null,
}));
// The grid's API as the page reads it on load: the rows shown, the first
// column, and the cell the page focuses (h.focused).
vi.mock("../ResultsGrid", () => ({
  default: React.forwardRef(function Grid({ rows }, ref) {
    React.useImperativeHandle(ref, () => ({
      api: {
        isDestroyed: () => false,
        getDisplayedRowCount: () => rows.length,
        getAllDisplayedColumns: () => ["row"],
        getDisplayedRowAtIndex: (i) =>
          rows[i] ? { id: rows[i].example_id } : undefined,
        getRowNode: () => null,
        ensureIndexVisible: () => {},
        getFocusedCell: () => h.focused,
        setFocusedCell: (rowIndex, column) => {
          h.focused = { rowIndex, column };
        },
      },
    }));
    return (
      <div data-testid="rows">
        {rows.map((r) => (
          <div key={r.example_id}>{r.example_id}</div>
        ))}
      </div>
    );
  }),
}));
vi.mock("../ResultDrawer", () => ({
  default: (drawerProps) => {
    h.drawerProps.push(drawerProps);
    return drawerProps.grid;
  },
}));
vi.mock("../ResultsVerdict", () => ({ default: () => null }));
vi.mock("../ResultsToolbar", () => ({
  default: ({ sort }) => {
    h.toolbarSorts.push(sort);
    return null;
  },
  anyWorseTip: () => "",
  showLabel: (v) => v,
}));
vi.mock("../RunBar", () => ({
  default: ({ runs, ...rest }) => (
    h.runBarProps.push(rest),
    (
      <div data-testid="run-progress">
        {JSON.stringify(runs.map((r) => r.progress))}
      </div>
    )
  ),
}));
vi.mock("../RunsChip", () => ({ default: ({ children }) => children }));
vi.mock("../LiveStatus", () => ({
  default: ({ live, paused, newCount, onPause, onUpdate, onResume }) =>
    live ? (
      <div data-testid="live-progress">
        {live.scored}/{live.total} scored
        <span data-testid="new-count">{newCount}</span>
        {paused ? (
          <>
            <button onClick={onUpdate}>Update</button>
            <button onClick={onResume}>Resume</button>
          </>
        ) : (
          <button onClick={onPause}>Pause updates</button>
        )}
      </div>
    ) : null,
}));
// SelectionBar and useSelectAllMatching remain REAL. Observe every render at
// the real tagging consumer boundary, including the original row payloads/IDs.
vi.mock("../AddResultsToDatasetDialog", () => ({
  default: ({ datasetId, rows, exampleIds }) => {
    h.selectionRenders.push({ phase: h.phase, datasetId, rows, exampleIds });
    return null;
  },
}));
vi.mock("src/sections/develop-detail/Review/StartReviewDialog", () => ({
  default: () => null,
}));
vi.mock("src/sections/common/Collab/AssignDialog", () => ({
  default: () => null,
}));
vi.mock("src/sections/common/ux/oneview/ActionBar", () => ({
  default: () => null,
}));
vi.mock("../FilterPills", () => ({ default: () => null }));
vi.mock("../EvalDetailsDialog", () => ({ default: () => null }));
vi.mock("../SeeWhyButton", () => ({ default: () => null }));
vi.mock(
  "../../ExperimentBarRightSection/ExperimentBarDataRightSection",
  () => ({ default: () => null }),
);
vi.mock("../../ExperimentData/ExperimentStatusBar", () => ({
  ResultsStatusLine: ({ total }) => (
    <div data-testid="results-total">{total}</div>
  ),
}));

// Keep the real header, status aggregation and shared-count consumer. Only
// peripheral controls and fetches are replaced; both query caches are real.
vi.mock("src/api/develop/runs", async () => {
  const actual = await vi.importActual("src/api/develop/runs");
  return {
    ...actual,
    useExperimentDetail: (id) =>
      actual.useExperimentDetail(id, { enabled: false }),
    useDatasetRuns: () => ({ data: { results: [], pinned_run_id: null } }),
  };
});
vi.mock("src/api/develop/develop-detail", async () => ({
  ...(await vi.importActual("src/api/develop/develop-detail")),
  useDevelopDatasetList: () => ({ data: [] }),
}));
vi.mock("src/sections/common/Access/useDatasetAccess", () => ({
  default: () => ({ can: { run: false } }),
}));
vi.mock("src/sections/common/Audit/AuditDrawer", () => ({
  default: () => null,
}));
vi.mock("src/sections/common/Runs/RunPickerPopover", () => ({
  default: () => null,
}));
vi.mock("src/sections/common/Datasets/VersionChip", () => ({
  default: () => null,
}));
vi.mock("src/sections/common/Datasets/SplitChips", () => ({
  default: () => null,
}));
vi.mock("src/sections/common/Runs/RunStatusChip", async () => ({
  ...(await vi.importActual("src/sections/common/Runs/RunStatusChip")),
  StatusChip: ({ status, label }) => {
    h.headerRenders.push({ phase: h.phase, label: label ?? status });
    return <div data-testid="experiment-status">{label ?? status}</div>;
  },
}));
vi.mock("../../DevelopExperimentSelect", async () => ({
  ...(await vi.importActual("../../DevelopExperimentSelect")),
  default: () => null,
}));

import RunResultsView from "../RunResultsView";

const RUN = "r3";
const population = () => ({
  total: 2,
  summary: {
    examples_total: 2,
    runs: [
      {
        run_id: RUN,
        label: "#3",
        status: "Completed",
        dataset_version: { number: 1 },
      },
    ],
    metrics: [],
  },
  rows: [
    {
      example_id: "row-0",
      row_order: 0,
      inputs: { question: "Where is my order?" },
      results: {
        [RUN]: { status: "completed", output: "It ships today.", scores: {} },
      },
    },
    {
      example_id: "row-1",
      row_order: 1,
      inputs: { question: "Can I change my address?" },
      results: {
        [RUN]: {
          status: "completed",
          output: { response: "Yes, in Settings." },
          scores: {},
        },
      },
    },
  ],
});
const props = {
  datasetId: "d1",
  runIds: [RUN],
  baselineId: RUN,
  mode: "compare",
  onBaselineChange: h.noop,
};
let client;
const page = (overrides = {}, route = "/dashboard/develop/d1/compare/data") => (
  <QueryClientProvider client={client}>
    <MemoryRouter initialEntries={[route]}>
      <RunResultsView {...props} {...overrides} />
    </MemoryRouter>
  </QueryClientProvider>
);

beforeEach(() => {
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  h.buildColumns.mockClear();
  h.phone = false;
  h.focused = null;
  h.drawerProps = [];
  h.runBarProps = [];
  h.columns = { columns: [], visibleIds: [] };
  h.query = {
    data: population(),
    isError: false,
    isLoading: false,
    isFetching: false,
    refetch: vi.fn(),
  };
  h.url = { pills: [], show: "all", agg: "run", diff: "off", patch: vi.fn() };
});
afterEach(() => {
  cleanup();
  client.clear();
});

const settle = () => act(() => vi.advanceTimersByTime(200));

it("uses the originating leaderboard read for full results summaries", () => {
  const key = leaderboardKey("board1");
  client.setQueryDefaults(key, { staleTime: Infinity });
  const board = { rows: [{ run_id: RUN, values: { latency: 1193 } }] };
  client.setQueryData(key, { data: { result: board } });
  const params = new URLSearchParams({
    runs: RUN,
    from: "/dashboard/develop/leaderboards/board1",
  });
  render(
    page({ boardRun: true }, `/dashboard/develop/d1/compare/data?${params}`),
  );
  expect(h.buildColumns).toHaveBeenCalledWith(
    expect.objectContaining({ boardRun: true, board }),
  );
});

describe("one leaderboard run's results when the page lands", () => {
  beforeEach(() => vi.useFakeTimers());
  afterEach(() => vi.useRealTimers());

  it("focuses no row before the user acts", () => {
    render(page({ boardRun: true }));
    settle();
    expect(h.focused).toBeNull();
  });

  it("keeps the focus on load of every other results view", () => {
    render(page());
    settle();
    expect(h.focused).toMatchObject({ rowIndex: 0 });
  });
});

describe("one leaderboard run's results on a phone", () => {
  it("shows one tap hint: the cards' own, none in the footer", () => {
    h.phone = true;
    render(page({ boardRun: true }));
    expect(
      screen.getByText("Tap a card to see the full row"),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("results-key-hints")).toBeNull();
  });

  it("keeps the footer key hint on a wider screen", () => {
    render(page({ boardRun: true }));
    expect(screen.getByTestId("results-key-hints")).toBeInTheDocument();
  });
});
