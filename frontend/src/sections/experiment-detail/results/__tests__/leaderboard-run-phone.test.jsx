/* eslint-disable react/prop-types */
// One leaderboard run's results (Open full results) on a phone (390 px): the
// rows read as stacked cards, one per row, numbered from 1, each opening its
// row; no wide grid to scroll sideways. A wider screen keeps the grid, and so
// does every other results view on a phone.
import React from "react";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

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
  phone: false,
  drawerProps: [],
  runBarProps: [],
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
  buildResultColumns: () => [],
  scorePinFor: () => null,
}));
vi.mock("../ResultsGrid", () => ({
  default: React.forwardRef(function Grid({ rows }, _ref) {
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
const page = (overrides = {}) => (
  <QueryClientProvider client={client}>
    <MemoryRouter initialEntries={["/dashboard/develop/d1/compare/data"]}>
      <RunResultsView {...props} {...overrides} />
    </MemoryRouter>
  </QueryClientProvider>
);

beforeEach(() => {
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  h.phone = false;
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

describe("one leaderboard run's results on a phone", () => {
  it("stacks one card per row, numbered from 1, in place of the grid", () => {
    h.phone = true;
    render(page({ boardRun: true }));
    const list = screen.getByRole("list", { name: "Rows of this run" });
    const cards = within(list).getAllByRole("listitem");
    expect(cards).toHaveLength(2);
    expect(within(cards[0]).getByText("Row 1")).toBeInTheDocument();
    expect(
      within(cards[0]).getByText("Where is my order?"),
    ).toBeInTheDocument();
    expect(within(cards[0]).getByText("It ships today.")).toBeInTheDocument();
    expect(within(cards[1]).getByText("Row 2")).toBeInTheDocument();
    expect(within(cards[1]).getByText("Yes, in Settings.")).toBeInTheDocument();
    expect(
      screen.getByText("Tap a card to see the full row"),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("rows")).toBeNull();
  });

  it("leaves filtering to the toolbar's Filter on the phone cards (no second bar)", () => {
    h.phone = true;
    render(page({ boardRun: true }));
    expect(screen.queryByTestId("results-filter-bar")).toBeNull();
  });

  it("brings the filter bar back while an expression is applied", () => {
    h.phone = true;
    h.url = { ...h.url, filter: 'eq(status, "error")' };
    render(page({ boardRun: true }));
    expect(screen.getByTestId("results-filter-bar")).toBeInTheDocument();
  });

  it("keeps one filter control on a wider screen too (the toolbar's Filter)", () => {
    render(page({ boardRun: true }));
    expect(screen.queryByTestId("results-filter-bar")).toBeNull();
  });

  it("keeps the filter bar on Compare runs and experiments", () => {
    render(page({ boardRun: false }));
    expect(screen.getByTestId("results-filter-bar")).toBeInTheDocument();
  });

  it("opens a row from its card", () => {
    h.phone = true;
    render(page({ boardRun: true }));
    fireEvent.click(screen.getByRole("button", { name: /Row 2/ }));
    expect(h.url.patch.mock.calls.at(-1)?.[0]).toMatchObject({
      row: "row-1",
    });
  });

  it("keeps the grid on a wider screen", () => {
    render(page({ boardRun: true }));
    expect(screen.getByTestId("rows")).toBeInTheDocument();
    expect(screen.queryByRole("list", { name: "Rows of this run" })).toBeNull();
  });

  it("keeps the grid for every other results view on a phone", () => {
    h.phone = true;
    render(page());
    expect(screen.getByTestId("rows")).toBeInTheDocument();
    expect(screen.queryByRole("list", { name: "Rows of this run" })).toBeNull();
  });

  it("names the open row from 1 in its drawer", () => {
    render(page({ boardRun: true }));
    expect(h.drawerProps.at(-1)).toMatchObject({ rowsFromOne: true });
  });

  it("keeps the drawer row names of every other results view", () => {
    render(page());
    expect(h.drawerProps.at(-1).rowsFromOne).toBeFalsy();
  });

  it("hands the leaderboard landing to its run bar", () => {
    render(page({ boardRun: true }));
    expect(h.runBarProps.at(-1)).toMatchObject({ boardRun: true });
  });

  it("keeps the run bar of every other results view", () => {
    render(page());
    expect(h.runBarProps.at(-1).boardRun).toBeFalsy();
  });
});

describe("one leaderboard run's cards show each row's scores", () => {
  const scored = () => {
    const data = population();
    data.summary.metrics = [
      {
        key: "eval:tone",
        name: "Tone",
        kind: "eval",
        output_type: "score",
        pass_threshold: 0.7,
        higher_is_better: true,
      },
      {
        key: "eval:toxicity",
        name: "Toxicity",
        kind: "eval",
        output_type: "score",
        pass_threshold: 0.3,
        higher_is_better: false,
      },
      {
        key: "eval:resolved",
        name: "Resolved",
        kind: "eval",
        output_type: "pass_fail",
      },
    ];
    data.rows[0].results[RUN].scores = {
      "eval:tone": { value: 0.82 },
      "eval:toxicity": { value: 0.1 },
      "eval:resolved": { value: 1 },
    };
    data.rows[1].results[RUN].scores = {
      "eval:tone": { value: 0.4 },
      "eval:toxicity": { value: 0.6 },
      "eval:resolved": { value: 0 },
    };
    return data;
  };
  const cardOf = (label) =>
    within(screen.getByRole("list", { name: "Rows of this run" }))
      .getAllByRole("listitem")
      .find((c) => within(c).queryByText(label));
  const scoreLines = (card) =>
    within(
      within(card).getByRole("list", { name: "Scores on this row" }),
    ).getAllByRole("listitem");

  it("lists the primary pass/fail eval first, then each score with its verdict", () => {
    h.phone = true;
    h.query.data = scored();
    render(page({ boardRun: true }));
    const first = cardOf("Row 1");
    expect(within(first).getByText("Scores on this row")).toBeInTheDocument();
    expect(scoreLines(first).map((li) => li.textContent)).toEqual([
      "ResolvedPass",
      "Tone0.82Pass",
      "Toxicity0.10Pass",
    ]);
    expect(scoreLines(cardOf("Row 2")).map((li) => li.textContent)).toEqual([
      "ResolvedFail",
      "Tone0.40Fail",
      "Toxicity0.60Fail",
    ]);
  });

  // The results read sends such an evaluator with its threshold and a null
  // direction (test_experiment_results_page_values.py); it has no pass rule.
  it("gives no verdict for an evaluator without a declared direction", () => {
    h.phone = true;
    const data = scored();
    data.summary.metrics[0].higher_is_better = null;
    h.query.data = data;
    render(page({ boardRun: true }));
    expect(scoreLines(cardOf("Row 1")).map((li) => li.textContent)).toEqual([
      "ResolvedPass",
      "Tone0.82",
      "Toxicity0.10Pass",
    ]);
    expect(scoreLines(cardOf("Row 2")).map((li) => li.textContent)).toEqual([
      "ResolvedFail",
      "Tone0.40",
      "Toxicity0.60Fail",
    ]);
  });

  it("says a score is missing instead of guessing a verdict", () => {
    h.phone = true;
    const data = scored();
    data.rows[0].results[RUN].scores = {};
    h.query.data = data;
    render(page({ boardRun: true }));
    expect(scoreLines(cardOf("Row 1")).map((li) => li.textContent)).toEqual([
      "ResolvedNot scored",
      "ToneNot scored",
      "ToxicityNot scored",
    ]);
  });

  it("shows no more-runs cue at phone width", () => {
    h.phone = true;
    h.query.data = scored();
    render(page({ boardRun: true }));
    expect(screen.getByRole("list", { name: "Rows of this run" })).toBeTruthy();
    expect(screen.queryByText(/more run/)).toBeNull();
  });
});

it("lets results actions wrap below the search and sort toolbar on a phone", () => {
  h.phone = true;
  render(page());
  const toolbar = screen.getByTestId("results-toolbar");
  // jsdom does not apply media rules. Read the toolbar's emitted CSS at
  // the phone width; its layout wraps below the Results sm breakpoint.
  const selectors = new Set([...toolbar.classList].map((name) => `.${name}`));
  const flexWrapAt = (width) => {
    let flexWrap;
    const visit = (rules) => {
      for (const rule of rules) {
        if (rule.media) {
          const applies = [
            ...rule.media.mediaText.matchAll(
              /\((min|max)-width:\s*([\d.]+)px\)/g,
            ),
          ].every(([, bound, value]) =>
            bound === "min" ? width >= +value : width <= +value,
          );
          if (applies) visit(rule.cssRules);
        } else if (selectors.has(rule.selectorText)) {
          flexWrap = rule.style.getPropertyValue("flex-wrap") || flexWrap;
        }
      }
    };
    for (const sheet of document.styleSheets) visit(sheet.cssRules);
    return flexWrap;
  };
  expect(flexWrapAt(390)).toBe("wrap");
  expect(flexWrapAt(600)).toBe("nowrap");
});
