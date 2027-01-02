/* eslint-disable react/prop-types */
// The Results Data tab names rows from 1 (matching the row drawer and Row
// column): row_order is 0-based on the wire, so the first row is Row 1 (or T1
// in a task suite) in Worse tooltips, Why lookups, and copied share links.
import React from "react";
import { act, cleanup, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const h = vi.hoisted(() => ({
  query: null,
  url: null,
  lead: null,
  datasetKind: "rows",
  configs: { results: [] },
  noop: () => {},
  marks: {},
  setQueue: vi.fn(),
  enqueueSnackbar: vi.fn(),
  shortcuts: null,
  seeWhyNameOf: null,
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
  useRunConfigs: () => ({ data: h.configs, held: false }),
  useMatrix: () => ({ data: null }),
}));
vi.mock("src/api/develop/r4", async () => ({
  ...(await vi.importActual("src/api/develop/r4")),
  useVoiceSummary: () => ({ data: null }),
}));
vi.mock("src/sections/develop/useDatasetColumnsLite", () => ({
  default: () => ({ data: [] }),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "viewer" }),
}));
vi.mock("src/utils/rolePermissionMapping", () => ({
  PERMISSIONS: { UPDATE: "update" },
  RolePermission: { DATASETS: { update: { viewer: false } } },
}));
vi.mock("notistack", async () => ({
  ...(await vi.importActual("notistack")),
  enqueueSnackbar: (...args) => h.enqueueSnackbar(...args),
  closeSnackbar: h.noop,
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/sections/common/ux/ErrorState", () => ({
  default: () => null,
}));
vi.mock("src/sections/common/ux/CopyButton", async () => ({
  ...(await vi.importActual("src/sections/common/ux/CopyButton")),
  copyText: vi.fn().mockResolvedValue(true),
}));
vi.mock("src/sections/common/ux/toast", async () => ({
  ...(await vi.importActual("src/sections/common/ux/toast")),
  default: h.noop,
  notify: h.noop,
}));
vi.mock("src/sections/common/ux/useShortcuts", async () => ({
  ...(await vi.importActual("src/sections/common/ux/useShortcuts")),
  default: (surface, handlers) => {
    if (surface === "results") h.shortcuts = handlers;
  },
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
  ...(await vi.importActual("src/sections/common/Datasets/datasetKind")),
  useDatasetKind: () => ({
    kind: h.datasetKind,
    dataset: { kind: h.datasetKind },
  }),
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
vi.mock("../useResultsColumns", () => ({
  default: () => ({ columns: [], visibleIds: [] }),
}));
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
vi.mock("../ResultDrawer", () => ({ default: ({ grid }) => grid }));
vi.mock("../ResultsVerdict", () => ({
  default: function MockVerdict({ onLead, after }) {
    React.useEffect(() => {
      onLead(h.lead);
    }, [onLead, h.lead]);
    return <div data-testid="verdict-host">{after}</div>;
  },
}));
vi.mock("../ResultsToolbar", async () => {
  const actual = await vi.importActual("../ResultsToolbar");
  return {
    ...actual,
    default: ({ taskWorse }) =>
      taskWorse ? (
        <div data-testid="worse-tab">
          <span data-testid="worse-tip">{taskWorse.tooltip}</span>
          <span data-testid="worse-any-tip">{taskWorse.anyTip}</span>
        </div>
      ) : null,
  };
});
vi.mock("../RunBar", () => ({ default: () => null }));
vi.mock("../RunsChip", () => ({ default: ({ children }) => children }));
vi.mock("../LiveStatus", () => ({ default: () => null }));
vi.mock("../AddResultsToDatasetDialog", () => ({ default: () => null }));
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
vi.mock("../SeeWhyButton", () => ({
  default: ({ nameOf }) => {
    h.seeWhyNameOf = nameOf;
    return null;
  },
}));
vi.mock(
  "../../ExperimentBarRightSection/ExperimentBarDataRightSection",
  () => ({ default: () => null }),
);
vi.mock("../../ExperimentData/ExperimentStatusBar", () => ({
  ResultsStatusLine: () => null,
}));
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
  StatusChip: () => null,
}));
vi.mock("../../DevelopExperimentSelect", async () => ({
  ...(await vi.importActual("../../DevelopExperimentSelect")),
  default: () => null,
}));

import RunResultsView from "../RunResultsView";
import { useLiveCounts } from "../liveCountShare";

const population = () => ({
  total: 2,
  summary: {
    examples_total: 2,
    show_counts: { regressed: 2 },
    runs: [
      {
        run_id: "baseline",
        label: "#3",
        status: "Completed",
        dataset_version: { number: 1 },
      },
      {
        run_id: "candidate",
        label: "#4",
        status: "Completed",
        dataset_version: { number: 1 },
      },
    ],
    metrics: [
      {
        key: "eval:answer_correctness",
        name: "answer_correctness",
        kind: "eval",
        output_type: "pass_fail",
      },
    ],
  },
  rows: [0, 1].map((order) => ({
    example_id: `row-${order}`,
    row_order: order,
    inputs: { question: `Question ${order + 1}` },
    results: {
      baseline: { scores: { "eval:answer_correctness": { value: 1 } } },
      candidate: { scores: { "eval:answer_correctness": { value: 0 } } },
    },
  })),
});

const props = {
  datasetId: "dataset-a",
  runIds: ["baseline", "candidate"],
  baselineId: "baseline",
  mode: "experiment",
  experimentId: "experiment-a",
  onBaselineChange: h.noop,
};

let client;
const mount = () =>
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter
        initialEntries={["/dashboard/develop/experiment/experiment-a/data"]}
      >
        <RunResultsView {...props} initialRuns={population().summary.runs} />
      </MemoryRouter>
    </QueryClientProvider>,
  );

beforeEach(() => {
  client = new QueryClient({
    defaultOptions: {
      queries: { retry: false, staleTime: Infinity, gcTime: Infinity },
    },
  });
  h.datasetKind = "rows";
  h.shortcuts = null;
  h.seeWhyNameOf = null;
  h.enqueueSnackbar.mockReset();
  h.query = {
    data: population(),
    isError: false,
    isLoading: false,
    isFetching: false,
    refetch: vi.fn(),
  };
  h.url = {
    pills: [],
    show: "all",
    agg: "run",
    diff: "off",
    row: null,
    patch: h.noop,
  };
  h.lead = {
    runId: "candidate",
    label: "#4",
    worse: 2,
    better: 0,
    worseRows: ["row-0", "row-1"],
    worseOn: "Answer correctness",
  };
  useLiveCounts.setState({ byExperiment: {}, stateByExperiment: {} });
});

afterEach(() => {
  cleanup();
  client.clear();
  useLiveCounts.setState({ byExperiment: {}, stateByExperiment: {} });
});

describe("Data tab row names start at 1", () => {
  it("names row_order 0 as Row 1 in the Worse tooltip and Why lookup", async () => {
    mount();
    const tip = await screen.findByTestId("worse-tip");
    expect(tip.textContent).toContain("Row 1, Row 2");
    expect(tip.textContent).not.toContain("Row 0");
    expect(screen.getByTestId("worse-any-tip").textContent).toContain(
      "Row 1, Row 2",
    );
    expect(screen.getByTestId("worse-any-tip").textContent).not.toContain(
      "Row 0",
    );
    expect(h.seeWhyNameOf?.("row-0")).toBe("Row 1");
    expect(h.seeWhyNameOf?.("row-1")).toBe("Row 2");
  });

  it("names the open first row Row 1 when copying a share link", async () => {
    h.url = { ...h.url, row: "row-0" };
    mount();
    await screen.findByTestId("worse-tab");
    await act(async () => {
      await h.shortcuts.copyLink();
    });
    expect(h.enqueueSnackbar).toHaveBeenCalledWith(
      expect.stringContaining("Row 1 open"),
      expect.objectContaining({ key: "results-copy-link", variant: "success" }),
    );
    expect(h.enqueueSnackbar.mock.calls[0][0]).not.toContain("Row 0");
  });

  it("names row_order 0 as T1 on a task suite in tooltips and share links", async () => {
    h.datasetKind = "task_suite";
    h.url = { ...h.url, row: "row-0" };
    mount();
    const tip = await screen.findByTestId("worse-tip");
    expect(tip.textContent).toContain("T1, T2");
    expect(tip.textContent).not.toContain("T0");
    await act(async () => {
      await h.shortcuts.copyLink();
    });
    expect(h.enqueueSnackbar).toHaveBeenCalledWith(
      expect.stringContaining("row T1 open"),
      expect.objectContaining({ key: "results-copy-link", variant: "success" }),
    );
    expect(h.enqueueSnackbar.mock.calls[0][0]).not.toContain("T0");
  });
});
