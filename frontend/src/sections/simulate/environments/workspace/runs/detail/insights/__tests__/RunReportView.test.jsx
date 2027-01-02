/* eslint-disable react/prop-types */
import { useState } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";

vi.mock("src/components/iconify", () => ({ default: () => null }));
// The shared Insights helpers import the app's axios; nothing here calls it.
vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn() },
  readQuery: vi.fn(),
  endpoints: { project: {}, runResultsV3: {} },
}));

const mocks = vi.hoisted(() => ({
  config: { data: null, isLoading: false, isError: false },
  run: { data: null, isLoading: false, isError: false },
  units: { data: [] },
  unitsError: null,
  unitsGate: null,
  runIds: [],
  model: { tree: [], categories: [], order: [] },
}));

vi.mock("src/api/simulate-environments/runInsights", () => ({
  useRunInsightsConfig: () => mocks.config,
  useRunReport: (_executionId, runId) => {
    mocks.runIds.push(runId);
    return mocks.run;
  },
  useRunReportUnits: () => mocks.units,
  runReportUnitsQuery: (executionId, runId) => ({
    queryKey: ["units", executionId, runId],
    queryFn: async () => {
      if (mocks.unitsGate) await mocks.unitsGate;
      if (mocks.unitsError) throw mocks.unitsError;
      return mocks.units.data;
    },
  }),
  runReportUnitsUrl: (executionId, runId) => `/units/${executionId}/${runId}`,
}));

// The colour model is Observe's; here only how many categories a report has matters.
vi.mock("src/sections/projects/Insights/reportContext", () => ({
  ReportProvider: ({ children }) => children,
  useReportModel: () => mocks.model,
}));

// Findings hands each finding to renderActions, as Observe's does.
vi.mock("src/sections/projects/Insights/Findings", () => ({
  default: ({ renderActions }) => (
    <div>
      {renderActions({
        id: "f1",
        categoryIds: ["cat-a"],
        title: "Slow refunds",
      })}
    </div>
  ),
}));
vi.mock("src/sections/projects/Insights/Highlights", () => ({
  default: () => null,
}));
vi.mock("src/sections/projects/Insights/parts", () => ({
  ErrorState: ({ message, onRetry }) => (
    <div>
      {message}
      <button type="button" onClick={onRetry}>
        Retry
      </button>
    </div>
  ),
  // A segment's click opens that category, as the real bar and legend do.
  StackedBar: () => null,
  Legend: ({ onClick }) => (
    <button type="button" onClick={() => onClick("cat-a")}>
      open category a
    </button>
  ),
}));
vi.mock("../RunCategoryTable", () => ({ default: () => null }));
vi.mock("../RunReadingProgress", () => ({
  default: ({ title }) => <div>reading: {title}</div>,
}));

// The ask panel keeps the run it first mounted for, as the real one keeps its thread: if the
// view lets it stay mounted when the report's run changes, it still names the old run.
vi.mock("../RunAskPanel", () => ({
  default: function MockRunAskPanel({ run }) {
    const [mountedFor] = useState(run.id);
    return <div>{`ask panel mounted for ${mountedFor}`}</div>;
  },
}));

const { default: RunReportView } = await import("../RunReportView");

const CONFIG = {
  id: "cfg1",
  name: "Where is the agent failing?",
  lens: "failures",
  question: "Where is the agent failing?",
  latest_run: { id: "run1" },
};
const completedRun = (id, extra = {}) => ({
  id,
  status: "completed",
  result: { summary: {}, totals: { count: 4 } },
  analysed_count: 4,
  sample_size: 4,
  created_at: "2026-12-17T08:00:00Z",
  ...extra,
});
const CATEGORIES = [{ id: "cat-a" }, { id: "cat-b" }];
const CALLS = {
  byId: new Map([
    ["c1", { id: "c1", sourceScenarioKey: "refund-late" }],
    ["c2", { id: "c2", sourceScenarioKey: "refund-late" }],
    ["c3", { id: "c3", sourceScenarioKey: "lookup" }],
  ]),
};
const UNITS = [
  { unit_id: "c1", category_id: "cat-a" },
  { unit_id: "c2", category_id: "cat-a" },
  { unit_id: "c3", category_id: "cat-b" },
];

const handlers = () => ({
  onRunAgain: vi.fn(),
  onOpenCall: vi.fn(),
  onShowCalls: vi.fn(),
  onImproveAgent: vi.fn(),
});

const view = (props = {}) => (
  <QueryClientProvider
    client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
  >
    <RunReportView
      configId="cfg1"
      executionId="ex1"
      runLabel="Run 2"
      calls={CALLS}
      {...handlers()}
      {...props}
    />
  </QueryClientProvider>
);

beforeEach(() => {
  mocks.config = { data: CONFIG, isLoading: false, isError: false };
  mocks.run = { data: completedRun("run1"), isLoading: false, isError: false };
  mocks.units = { data: UNITS };
  mocks.unitsError = null;
  mocks.unitsGate = null;
  mocks.runIds = [];
  mocks.model = { tree: CATEGORIES, categories: [], order: [] };
});

describe("RunReportView", () => {
  it("shows a report that has not run yet with a way to run it", async () => {
    const user = userEvent.setup();
    const onRunAgain = vi.fn();
    mocks.config = {
      data: { ...CONFIG, latest_run: null },
      isLoading: false,
      isError: false,
    };
    render(view({ onRunAgain }));

    expect(
      screen.getByText("This report has not run yet."),
    ).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Run it" }));
    expect(onRunAgain).toHaveBeenCalledWith(
      expect.objectContaining({ id: "cfg1" }),
    );
  });

  it("shows the reading progress while the report is still running", () => {
    mocks.run = {
      data: { id: "run1", status: "running" },
      isLoading: false,
      isError: false,
    };
    render(view());

    expect(
      screen.getByText("reading: Where is the agent failing?"),
    ).toBeInTheDocument();
    expect(screen.queryByText(/ask panel/)).toBeNull();
  });

  it("says why a report failed and retries it on request", async () => {
    const user = userEvent.setup();
    const onRunAgain = vi.fn();
    mocks.run = {
      data: { id: "run1", status: "failed", error_code: "timeout" },
      isLoading: false,
      isError: false,
    };
    render(view({ onRunAgain }));

    expect(screen.getByText("This report failed")).toBeInTheDocument();
    expect(screen.queryByText(/ask panel/)).toBeNull();
    await user.click(screen.getByRole("button", { name: "Retry" }));
    expect(onRunAgain).toHaveBeenCalledWith(
      expect.objectContaining({ id: "cfg1" }),
    );
  });

  it("opens a category's trials in the run's calls table", async () => {
    const user = userEvent.setup();
    const onShowCalls = vi.fn();
    render(view({ onShowCalls }));

    await user.click(screen.getByRole("button", { name: "open category a" }));

    await waitFor(() => expect(onShowCalls).toHaveBeenCalledWith(["c1", "c2"]));
  });

  it("hands a finding's trials and scenarios to Improve agent", async () => {
    const user = userEvent.setup();
    const onImproveAgent = vi.fn();
    render(view({ onImproveAgent }));

    await user.click(screen.getByRole("button", { name: "Improve agent" }));

    expect(onImproveAgent).toHaveBeenCalledWith(
      expect.objectContaining({
        callIds: ["c1", "c2"],
        scenarioKeys: ["refund-late"],
      }),
    );
  });

  it("offers no finding actions while the report can't be acted on", () => {
    render(view({ disabledReason: "Wait for this run to finish." }));

    expect(screen.queryByRole("button", { name: "Improve agent" })).toBeNull();
  });

  // The panel keeps its thread in state keyed on the run it mounted for. A report whose
  // latest run changes under the same view must start a panel for the new run, or the old
  // run's turns are written under the new run's key and an answer still on its way settles
  // on the wrong run.
  it("starts a new ask panel when the report's run changes", () => {
    const { rerender } = render(view());
    expect(screen.getByText("ask panel mounted for run1")).toBeInTheDocument();

    mocks.config = {
      data: { ...CONFIG, latest_run: { id: "run2" } },
      isLoading: false,
      isError: false,
    };
    mocks.run = {
      data: completedRun("run2"),
      isLoading: false,
      isError: false,
    };
    rerender(view());

    expect(screen.getByText("ask panel mounted for run2")).toBeInTheDocument();
  });

  // A report with no category has nothing to ask about: the server refuses every question
  // ("The report is not ready yet"), so the panel is not offered.
  it("offers no questions on a report with no category", () => {
    mocks.model = { tree: [], categories: [], order: [] };
    render(view());

    expect(screen.getByText(/Nothing to group/)).toBeInTheDocument();
    expect(screen.queryByText(/ask panel/)).toBeNull();
  });

  it("offers questions on a report with categories", () => {
    render(view());

    expect(screen.getByText("ask panel mounted for run1")).toBeInTheDocument();
  });

  it("opens on the run just started, not the last one the report names", () => {
    render(view({ startedRunId: "run-new" }));

    expect(mocks.runIds.at(-1)).toBe("run-new");
  });

  it("says so when a category's trials could not be loaded", async () => {
    const user = userEvent.setup();
    const onShowCalls = vi.fn();
    mocks.unitsError = new Error("network down");
    render(view({ onShowCalls }));

    await user.click(screen.getByRole("button", { name: "open category a" }));

    expect(
      await screen.findByText("Those trials could not be loaded. Try again."),
    ).toBeInTheDocument();
    expect(onShowCalls).not.toHaveBeenCalled();
  });

  it("does not open a category's trials after the report was closed", async () => {
    const user = userEvent.setup();
    const onShowCalls = vi.fn();
    let release;
    mocks.unitsGate = new Promise((resolve) => {
      release = resolve;
    });
    const { unmount } = render(view({ onShowCalls }));

    await user.click(screen.getByRole("button", { name: "open category a" }));
    unmount();
    release();
    await new Promise((resolve) => setTimeout(resolve, 20));

    expect(onShowCalls).not.toHaveBeenCalled();
  });

  // `totals.count` counts the trials the report kept, not the ones it read. A report that read
  // every trial and kept none must not say nothing was read.
  it("says none of the trials fit when a report read some and kept none", () => {
    mocks.model = { tree: [], categories: [], order: [] };
    mocks.run = {
      data: {
        ...completedRun("run1"),
        result: { totals: { count: 0 }, sample_size: 4 },
        analysed_count: 0,
        sample_size: 4,
      },
      isLoading: false,
      isError: false,
    };
    render(view());

    expect(
      screen.getByText(/none of the 4 trials fit this question/),
    ).toBeInTheDocument();
    expect(screen.queryByText(/no trials were read/)).toBeNull();
  });

  it("still says nothing was read when the report read no trial", () => {
    mocks.model = { tree: [], categories: [], order: [] };
    mocks.run = {
      data: {
        ...completedRun("run1"),
        result: { totals: { count: 0 }, sample_size: 0 },
        analysed_count: 0,
        sample_size: 0,
      },
      isLoading: false,
      isError: false,
    };
    render(view());

    expect(screen.getByText(/no trials were read/)).toBeInTheDocument();
  });

  it("counts the trials a report kept as analysed, not read", () => {
    render(view());

    expect(
      screen.getByText(/4 trials analysed · 2 categories/),
    ).toBeInTheDocument();
  });

  // A report started again is read on its new run until the report itself names it; then the
  // view lets go, so a newer run is not held back by an old start.
  it("tells its tab once the report names the started run as its latest", () => {
    const onStartedSeen = vi.fn();
    mocks.config = {
      data: { ...CONFIG, latest_run: { id: "run-new" } },
      isLoading: false,
      isError: false,
    };
    render(view({ startedRunId: "run-new", onStartedSeen }));

    expect(onStartedSeen).toHaveBeenCalledTimes(1);
  });

  it("keeps the started run while the report still names an older one", () => {
    const onStartedSeen = vi.fn();
    render(view({ startedRunId: "run-new", onStartedSeen }));

    expect(onStartedSeen).not.toHaveBeenCalled();
  });
});
