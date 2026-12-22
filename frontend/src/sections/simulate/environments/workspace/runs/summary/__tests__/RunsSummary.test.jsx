import { describe, it, expect, beforeEach, vi } from "vitest";
import {
  render,
  screen,
  fireEvent,
  within,
  waitFor,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";

// jsdom can't lay the chart out; capture what it's handed instead.
const chartProps = vi.fn();
vi.mock("react-apexcharts", () => ({
  default: (props) => {
    chartProps(props);
    return null;
  },
}));
const lastChart = () => chartProps.mock.calls.at(-1)[0];

// Feed the summary a fixed run list with inline scores (a mock run), so
// useRunsSummary reads scores directly and makes no kpis fetch.
vi.mock("src/hooks/useCapabilities", async (importOriginal) => ({
  ...(await importOriginal()),
  useFeatureAllowed: () => ({
    allowed: false,
    isLoading: false,
    isError: false,
  }),
}));

vi.mock("src/api/simulate-environments/runs", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useEnvironmentRuns: vi.fn(),
    useRunFilterIndex: vi.fn(),
  };
});

const navigate = vi.fn();
vi.mock("react-router-dom", async (importOriginal) => ({
  ...(await importOriginal()),
  useNavigate: () => navigate,
}));

const { useEnvironmentRuns, useRunFilterIndex } = await import(
  "src/api/simulate-environments/runs"
);
const { default: RunsSummary } = await import("../RunsSummary");
const { STATUS_META } = await import("../../runs.constants");

const RUNS = [
  {
    id: "ex2",
    executionId: "ex2",
    ordinal: 2,
    label: "Run 2",
    status: "passed",
    startedAt: "2026-01-13T16:40:00.000Z",
    finishedAt: "2026-01-13T16:42:10.000Z",
    total: 20,
    passed: 15,
    failed: 5,
    passRate: 75,
    agentVersion: "v2",
    durationS: 11.9,
    scores: { task_success: 58, policy_adherence: 39 },
  },
  {
    id: "ex1",
    executionId: "ex1",
    ordinal: 1,
    label: "Run 1",
    status: "failed",
    startedAt: "2026-01-12T11:05:00.000Z",
    finishedAt: "2026-01-12T11:07:30.000Z",
    total: 20,
    passed: 10,
    failed: 10,
    passRate: 50,
    agentVersion: "v1",
    durationS: 13.2,
    scores: { task_success: 49, policy_adherence: 28 },
  },
];

const env = { id: "env-1", name: "Refund Support", version: "v3" };
const envState = {
  scenarios: Array.from({ length: 20 }, (_, i) => ({ id: `s${i}` })),
};

function renderSummary(
  props = {},
  runs = RUNS,
  isLoading = false,
  totals = {},
  filterIndex = null,
) {
  useEnvironmentRuns.mockReturnValue({
    runs,
    count: runs.length,
    isLoading,
    ...totals,
  });
  useRunFilterIndex.mockReturnValue(
    filterIndex ?? {
      runs,
      count: totals.count ?? runs.length,
      isLoading: false,
    },
  );
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const ui = () => (
    <MemoryRouter>
      <QueryClientProvider client={client}>
        <RunsSummary
          env={env}
          envState={envState}
          onStart={vi.fn()}
          onOpenRun={vi.fn()}
          onGo={vi.fn()}
          {...props}
        />
      </QueryClientProvider>
    </MemoryRouter>
  );
  const view = render(ui());
  return { rerender: () => view.rerender(ui()) };
}

// The nearest element holding both nodes — where a control actually sits.
function closestCommon(a, b) {
  let node = a.parentElement;
  while (node && !node.contains(b)) node = node.parentElement;
  return node;
}

describe("RunsSummary", () => {
  beforeEach(() => {
    useEnvironmentRuns.mockReset();
    useRunFilterIndex.mockReset();
    useRunFilterIndex.mockReturnValue({ runs: [], count: 0, isLoading: false });
  });

  it("shows a loading skeleton, not an empty summary, while the runs load", () => {
    renderSummary({}, [], true);
    expect(screen.getByRole("status", { name: "Loading" })).toBeInTheDocument();
    expect(screen.queryByText(/^Runs \(/)).toBeNull();
  });

  it("keeps adaptation in the existing table and restores result controls on execution handoff", () => {
    const pending = {
      id: "adapt-1",
      adaptationJobId: "adapt-1",
      executionId: null,
      label: "Selected scenarios",
      runState: "booting",
      statusLabel: "Adapting",
      canCancel: true,
      scores: {},
    };
    chartProps.mockClear();
    const view = renderSummary({}, [pending]);
    expect(screen.getByRole("table")).toBeInTheDocument();
    expect(screen.getByText("Selected scenarios")).toBeInTheDocument();
    expect(screen.getByText("Adapting")).toBeInTheDocument();
    expect(
      screen.getByRole("link", { name: "View adaptation" }),
    ).toHaveAttribute(
      "href",
      "/dashboard/simulate/environments/adapt-1?view=adaptation",
    );
    expect(
      screen.getByText(/Your run starts automatically/),
    ).toBeInTheDocument();
    expect(chartProps).not.toHaveBeenCalled();
    expect(screen.queryByText(/across 0 scenarios/)).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Compare" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Add evals" }),
    ).not.toBeInTheDocument();
    expect(screen.queryByRole("checkbox")).not.toBeInTheDocument();

    useEnvironmentRuns.mockReturnValue({
      runs: RUNS,
      count: RUNS.length,
      isLoading: false,
    });
    useRunFilterIndex.mockReturnValue({
      runs: RUNS,
      count: RUNS.length,
      isLoading: false,
    });
    view.rerender();
    expect(chartProps).toHaveBeenCalled();
    expect(screen.getByRole("button", { name: "Compare" })).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Add evals" }),
    ).toBeInTheDocument();
    expect(screen.queryByText("Selected scenarios")).not.toBeInTheDocument();
  });

  it("titles the runs table with the run and scenario counts, with no heading repeating the tab", () => {
    renderSummary();
    expect(screen.queryByText("Simulations summary")).toBeNull();
    expect(screen.getByText("Runs (2)")).toBeInTheDocument();
    expect(screen.getByText("across 20 scenarios")).toBeInTheDocument();
  });

  it("titles the runs table with the server's run-test totals, not the page's rows", () => {
    // A 2-row page of a 12-run history that covered 7 scenarios in all.
    renderSummary({}, RUNS, false, { count: 12, coveredScenarioCount: 7 });
    expect(screen.getByText("Runs (12)")).toBeInTheDocument();
    expect(screen.getByText("across 7 scenarios")).toBeInTheDocument();
  });

  it("puts the run actions on the runs table, leaving the graph row to its legend", () => {
    renderSummary();
    const graphControls = screen.getByLabelText("Runs in graph");
    const tableTitle = screen.getByText("Runs (2)");
    for (const name of ["Add evals", /Choose winner/]) {
      const area = closestCommon(
        tableTitle,
        screen.getByRole("button", { name }),
      );
      expect(area.contains(graphControls)).toBe(false);
    }
    const runsBar = closestCommon(
      tableTitle,
      screen.getByRole("button", { name: "Add evals" }),
    );
    expect(
      within(runsBar).getByRole("button", { name: "Add evals" }),
    ).toBeEnabled();
  });

  it("says scenario, not scenarios, for one", () => {
    renderSummary({}, RUNS, false, { count: 12, coveredScenarioCount: 1 });
    expect(screen.getByText("across 1 scenario")).toBeInTheDocument();
  });

  it("shows the server's graded pass rate per run", () => {
    renderSummary();
    expect(screen.getByText("75%")).toBeInTheDocument();
    expect(screen.getByText("50%")).toBeInTheDocument();
  });

  it("shows a dash, not 0%, for a run with no measured call", () => {
    renderSummary({}, [{ ...RUNS[0], passRate: null }]);
    expect(screen.queryByText("0%")).toBeNull();
    expect(screen.queryByText("75%")).toBeNull();
    const pass = screen
      .getAllByRole("columnheader")
      .findIndex((th) => th.textContent === "Pass");
    const row = screen
      .getAllByRole("row")
      .find((tr) => within(tr).queryByText(/^Run 2/));
    expect(within(row).getAllByRole("cell")[pass]).toHaveTextContent(/^-$/);
  });

  it("renders the derived eval columns from the runs' score keys", () => {
    renderSummary();
    // The eval name appears both in the graph legend and the table header.
    expect(screen.getAllByText("Task success").length).toBeGreaterThan(0);
    expect(screen.getAllByText("Policy adherence").length).toBeGreaterThan(0);
    expect(screen.getByText("58%")).toBeInTheDocument(); // Run 2 task_success
    expect(screen.getByText("28%")).toBeInTheDocument(); // Run 1 policy_adherence
  });

  it("shows a plain dash for the un-backed columns rather than inventing values", () => {
    renderSummary();
    // Tokens / Cost / Said not done / Mean return have no backend field, so they
    // render a dashed cell with no "Dummy" tag.
    expect(screen.queryByText("Dummy")).toBeNull();
  });

  it("offers compare without versioning", () => {
    renderSummary();
    expect(
      screen.getAllByRole("checkbox", { name: /^Select Run/ }),
    ).toHaveLength(2);
    expect(
      screen.getByText("Select 2 to 8 finished runs to compare"),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Compare" })).toBeDisabled();
  });

  it("defers Choose winner behind a disabled 'coming soon' control", () => {
    renderSummary();
    expect(
      screen.getByRole("button", { name: /Choose winner/ }),
    ).toBeDisabled();
  });

  it("renders a run with no ordinal without crashing the identity chip", () => {
    // A run whose ordinal never got stamped must not blow up the chip colour
    // (runColor(undefined) → alpha(undefined) would throw during style
    // serialization). Regression guard for the mock-runs render crash.
    useEnvironmentRuns.mockReturnValue({
      runs: [{ ...RUNS[0], ordinal: undefined }],
      isLoading: false,
    });
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    expect(() =>
      render(
        <QueryClientProvider client={client}>
          <RunsSummary
            env={env}
            envState={envState}
            onStart={vi.fn()}
            onOpenRun={vi.fn()}
            onGo={vi.fn()}
          />
        </QueryClientProvider>,
      ),
    ).not.toThrow();
  });

  it("labels the duration column as the run total, not an average", () => {
    renderSummary();
    // The column shows the run's total wall-clock (executionToRun.durationS), so
    // it must not claim to be an average.
    expect(screen.getByText("Duration")).toBeInTheDocument();
    expect(screen.queryByText("Avg duration")).toBeNull();
  });

  it("shows each run's own agent version, not the current environment version", () => {
    renderSummary();
    // Every run previously carried "× env <current>" — the same fixture version
    // for all of them, which misrepresents what each run actually ran against.
    expect(screen.getByText(/Run 2 · agent v2/)).toBeInTheDocument();
    expect(screen.queryByText(/× env/)).toBeNull();
  });

  it("tags a run whose agent differs from its environment version's", () => {
    renderSummary({}, [
      {
        ...RUNS[0],
        pinnedAgentVersion: { id: "a4", label: "v4" },
        environmentVersion: { id: "e2", label: "v2" },
        agentDiffers: true,
      },
      RUNS[1],
    ]);
    expect(screen.getAllByText("A4 differs from E2")).toHaveLength(1);
  });

  it("opens a run when its row is clicked", () => {
    const onOpenRun = vi.fn();
    renderSummary({ onOpenRun });
    fireEvent.click(screen.getByText(/Run 2 · agent v2/));
    expect(onOpenRun).toHaveBeenCalledTimes(1);
    expect(onOpenRun.mock.calls[0][0]).toMatchObject({ executionId: "ex2" });
  });

  it("adds a Status column that reads each run's lifecycle", () => {
    useEnvironmentRuns.mockReturnValue({
      runs: [
        {
          ...RUNS[0],
          id: "ex3",
          executionId: "ex3",
          ordinal: 3,
          label: "Run 3",
          runState: "queued",
          stoppable: true,
        },
        { ...RUNS[0], runState: "finished", stoppable: false },
        { ...RUNS[1], runState: "running", stoppable: true },
      ],
      isLoading: false,
    });
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <QueryClientProvider client={client}>
        <RunsSummary
          env={env}
          envState={envState}
          onStart={vi.fn()}
          onOpenRun={vi.fn()}
          onGo={vi.fn()}
        />
      </QueryClientProvider>,
    );

    expect(
      screen.getByRole("columnheader", { name: "Status" }),
    ).toBeInTheDocument();
    expect(screen.getByText("Queued")).toBeInTheDocument();
    expect(screen.getByText("Completed")).toBeInTheDocument();
    expect(screen.getByText("Running")).toBeInTheDocument();
    // Stop sits in the Status cell, only on the runs that can still be stopped.
    const stops = screen.getAllByRole("button", { name: "Stop simulation" });
    expect(stops).toHaveLength(2);
    expect(stops[0].closest("td")).toContainElement(screen.getByText("Queued"));
    expect(stops[1].closest("td")).toContainElement(
      screen.getByText("Running"),
    );
    expect(
      screen.getByText("Completed").closest("td").querySelector("button"),
    ).toBeNull();
    // A finished run reads Completed in the table, in the shared status map's role.
    expect(STATUS_META.finished).toEqual({
      role: "neutral",
      label: "Completed",
    });
  });

  it("shows a stopped run as Cancelling, without a second Stop", () => {
    useEnvironmentRuns.mockReturnValue({
      runs: [{ ...RUNS[0], runState: "cancelling", stoppable: false }],
      isLoading: false,
    });
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <QueryClientProvider client={client}>
        <RunsSummary
          env={env}
          envState={envState}
          onStart={vi.fn()}
          onOpenRun={vi.fn()}
          onGo={vi.fn()}
        />
      </QueryClientProvider>,
    );

    expect(screen.getByText("Cancelling")).toBeInTheDocument();
    expect(screen.queryByText("Running")).toBeNull();
    expect(
      screen.queryByRole("button", { name: "Stop simulation" }),
    ).toBeNull();
  });

  it("marks the newest run on the graph's axis", async () => {
    renderSummary();
    fireEvent.mouseDown(screen.getByText("Latest 1 run"));
    fireEvent.click(
      await screen.findByRole("option", { name: "Latest 2 runs" }),
    );
    expect(lastChart().options.xaxis.categories).toEqual([
      "Run 1",
      "Run 2 · latest",
    ]);
  });

  it("draws a one-run environment as a column per eval, not a single stacked point", () => {
    renderSummary({}, [RUNS[1]]);
    expect(lastChart().type).toBe("bar");
    expect(lastChart().options.xaxis.categories).toEqual(["Run 1 · latest"]);
    expect(lastChart().series).toEqual([
      { name: "Task success", data: [49] },
      { name: "Policy adherence", data: [28] },
    ]);
  });

  describe("graph eval selection", () => {
    const SEVEN = ["e1", "e2", "e3", "e4", "e5", "e6", "e7"];
    const manyEvals = [
      {
        ...RUNS[1],
        scores: Object.fromEntries(SEVEN.map((k, i) => [k, 10 * (i + 1)])),
      },
    ];

    it("draws only the first five evals by default", () => {
      renderSummary({}, manyEvals);
      expect(lastChart().series.map((x) => x.name)).toEqual([
        "E1",
        "E2",
        "E3",
        "E4",
        "E5",
      ]);
      expect(screen.getByText("5 of 7 evals")).toBeInTheDocument();
    });

    it("draws every eval when there are five or fewer", () => {
      renderSummary();
      expect(lastChart().series).toHaveLength(2);
      expect(screen.getByText("All 2 evals")).toBeInTheDocument();
    });

    it("keeps the user's pick once they change it", () => {
      renderSummary({}, manyEvals);
      fireEvent.mouseDown(screen.getByText("5 of 7 evals"));
      fireEvent.click(screen.getByRole("option", { name: /E7/ }));
      expect(lastChart().series.map((x) => x.name)).toEqual([
        "E1",
        "E2",
        "E3",
        "E4",
        "E5",
        "E7",
      ]);
    });
  });

  it("shows the pager only once there is more than one page of runs", () => {
    renderSummary({}, RUNS, false, { count: 10 });
    expect(screen.queryByText(/Rows per page/)).toBeNull();
  });

  it("pages the runs table once the run-test holds more than ten runs", () => {
    renderSummary({}, RUNS, false, { count: 11 });
    expect(screen.getByText(/Rows per page/)).toBeInTheDocument();
  });

  it("draws the graph from the head of the table's first page, not a query of its own", () => {
    renderSummary();
    const pagings = useEnvironmentRuns.mock.calls.map((call) => call[2]);
    expect(pagings).toContainEqual({ page: 0, pageSize: 10 });
    expect(pagings.every((p) => p.pageSize === 10)).toBe(true);
    // Default "Latest 1 run": only the newest run reaches the graph.
    expect(lastChart().options.xaxis.categories).toHaveLength(1);
  });

  it("pins the runs table's header, since the table scrolls under a fixed graph", () => {
    renderSummary();
    const heads = document.querySelectorAll("thead th");
    expect(heads.length).toBeGreaterThan(0);
    heads.forEach((th) => expect(th).toHaveClass("MuiTableCell-stickyHeader"));
  });
});

describe("RunsSummary compare", () => {
  const run = (ordinal, fields = {}) => ({
    ...RUNS[0],
    id: `ex${ordinal}`,
    executionId: `ex${ordinal}`,
    ordinal,
    label: `Run ${ordinal}`,
    runState: "finished",
    ...fields,
  });
  // Run 2 finished with failures: still a finished run, so still comparable.
  const COMPARE_RUNS = [
    run(4),
    run(3, { runState: "running" }),
    run(2, { status: "failed" }),
    run(1),
  ];
  const box = (label) =>
    screen.getByRole("checkbox", { name: `Select ${label}` });
  const compare = () => screen.getByRole("button", { name: "Compare" });

  beforeEach(() => {
    useEnvironmentRuns.mockReset();
    useRunFilterIndex.mockReset();
    useRunFilterIndex.mockReturnValue({ runs: [], count: 0, isLoading: false });
    navigate.mockReset();
  });

  it("lets only finished runs be ticked", () => {
    renderSummary({}, COMPARE_RUNS);
    expect(box("Run 3")).toBeDisabled();
    expect(box("Run 4")).toBeEnabled();
    expect(box("Run 2")).toBeEnabled();
    expect(compare()).toBeDisabled();
  });

  it.each(["failed", "cancelled", "cancelling", "queued"])(
    "does not let a %s run be ticked",
    (runState) => {
      renderSummary({}, [run(1, { runState })]);
      expect(box("Run 1")).toBeDisabled();
    },
  );

  it("enables Compare from two runs and takes up to eight", () => {
    const many = Array.from({ length: 9 }, (_, i) => run(9 - i));
    renderSummary({}, many);
    fireEvent.click(box("Run 9"));
    expect(screen.getByText("1 of 8 selected")).toBeInTheDocument();
    expect(compare()).toBeDisabled();

    fireEvent.click(box("Run 8"));
    expect(compare()).toBeEnabled();

    ["Run 7", "Run 6", "Run 5", "Run 4", "Run 3", "Run 2"].forEach((label) =>
      fireEvent.click(box(label)),
    );
    expect(
      screen.getByText("8 of 8 selected. Clear one to pick another"),
    ).toBeInTheDocument();
    expect(box("Run 1")).toBeDisabled();
    expect(compare()).toBeEnabled();

    fireEvent.click(box("Run 9"));
    expect(box("Run 1")).toBeEnabled();

    fireEvent.click(screen.getByRole("button", { name: "Clear" }));
    expect(box("Run 8")).not.toBeChecked();
    expect(compare()).toBeDisabled();
  });

  it("says why a box is disabled", async () => {
    renderSummary({}, COMPARE_RUNS);
    fireEvent.mouseOver(box("Run 3").closest("td").firstChild);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Only finished runs can be compared",
    );
  });

  it("will not compare a ticked run that is no longer finished", () => {
    const { rerender } = renderSummary({}, COMPARE_RUNS);
    fireEvent.click(box("Run 4"));
    fireEvent.click(box("Run 1"));
    expect(compare()).toBeEnabled();

    // Re-graded: the run is evaluating again.
    useEnvironmentRuns.mockReturnValue({
      runs: [run(4), run(1, { runState: "running" })],
      count: 2,
      isLoading: false,
    });
    rerender();
    expect(compare()).toBeDisabled();
  });

  it("keeps the selection across pages", () => {
    const firstPage = [run(12), run(11)];
    renderSummary({}, firstPage, false, { count: 12 });
    fireEvent.click(box("Run 12"));
    useEnvironmentRuns.mockImplementation((e, s, { page }) => ({
      runs: page ? [run(1)] : firstPage,
      count: 12,
      isLoading: false,
    }));
    const pager = screen.getByText("1–10 of 12").parentElement;
    fireEvent.click(within(pager).getAllByRole("button").at(-1));

    fireEvent.click(box("Run 1"));
    expect(screen.getByText("2 of 8 selected")).toBeInTheDocument();
    expect(compare()).toBeEnabled();
  });

  it("does not open a run when it is ticked", () => {
    const onOpenRun = vi.fn();
    renderSummary({ onOpenRun }, COMPARE_RUNS);
    fireEvent.click(box("Run 4"));
    fireEvent.click(box("Run 4").closest("td"));
    expect(onOpenRun).not.toHaveBeenCalled();
    expect(box("Run 4")).toBeChecked();
  });

  it("opens the compare page with the first run ticked as the baseline", () => {
    renderSummary({}, COMPARE_RUNS);
    fireEvent.click(box("Run 4"));
    fireEvent.click(box("Run 1"));
    fireEvent.click(box("Run 2"));
    expect(navigate).not.toHaveBeenCalled();

    fireEvent.click(compare());

    expect(navigate).toHaveBeenCalledWith(
      "/dashboard/simulate/environments/env-1/compare?runs=ex4,ex1,ex2",
    );
  });

  it("lets a single selected run be set as baseline and cleared back to the default", () => {
    const defaultBaseline = {
      id: "ex1",
      executionId: "ex1",
      ordinal: 1,
      label: "Run 1",
      passRate: 50,
      scenarioPassRate: null,
      scenarioCounts: { flaky: 0 },
    };
    const versioned = [
      run(3, {
        passRate: 80,
        environmentVersion: { id: "e1", label: "v1" },
        suiteVersion: { id: "s1", label: "v1" },
        defaultBaseline,
      }),
      run(2, {
        passRate: 70,
        environmentVersion: { id: "e1", label: "v1" },
        suiteVersion: { id: "s1", label: "v1" },
        defaultBaseline,
      }),
      run(1, {
        passRate: 50,
        environmentVersion: { id: "e1", label: "v1" },
        suiteVersion: { id: "s1", label: "v1" },
        defaultBaseline,
      }),
    ];
    renderSummary({}, versioned);

    expect(
      screen.getByText("changes vs the first run on each version"),
    ).toBeInTheDocument();
    expect(screen.getByLabelText("+30 pts vs Run 1")).toBeInTheDocument();

    fireEvent.click(box("Run 2"));
    fireEvent.click(screen.getByRole("button", { name: "Set as baseline" }));

    expect(screen.getByText("changes vs Run 2 (baseline)")).toBeInTheDocument();
    expect(screen.getByLabelText("+10 pts vs Run 2")).toBeInTheDocument();
    expect(screen.getByLabelText("−20 pts vs Run 2")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Remove baseline" }));
    expect(
      screen.getByText("changes vs the first run on each version"),
    ).toBeInTheDocument();
  });

  it("compare puts the picked baseline first", () => {
    const versioned = [
      run(3, {
        passRate: 80,
        environmentVersion: { id: "e1", label: "v1" },
        suiteVersion: { id: "s1", label: "v1" },
      }),
      run(2, {
        passRate: 70,
        environmentVersion: { id: "e1", label: "v1" },
        suiteVersion: { id: "s1", label: "v1" },
      }),
      run(1, {
        passRate: 50,
        environmentVersion: { id: "e1", label: "v1" },
        suiteVersion: { id: "s1", label: "v1" },
      }),
    ];
    renderSummary({}, versioned);

    fireEvent.click(box("Run 2"));
    fireEvent.click(screen.getByRole("button", { name: "Set as baseline" }));

    fireEvent.click(box("Run 3"));
    fireEvent.click(box("Run 2"));
    fireEvent.click(compare());

    expect(navigate).toHaveBeenCalledWith(
      "/dashboard/simulate/environments/env-1/compare?runs=ex2,ex3",
    );
  });

  it("re-graded picked baseline falls back", () => {
    const defaultBaseline = {
      id: "ex1",
      executionId: "ex1",
      ordinal: 1,
      label: "Run 1",
      passRate: 50,
      scenarioPassRate: null,
      scenarioCounts: { flaky: 0 },
    };
    const versioned = [
      run(3, {
        passRate: 80,
        environmentVersion: { id: "e1", label: "v1" },
        suiteVersion: { id: "s1", label: "v1" },
        defaultBaseline,
      }),
      run(2, {
        passRate: 70,
        environmentVersion: { id: "e1", label: "v1" },
        suiteVersion: { id: "s1", label: "v1" },
        defaultBaseline,
      }),
      run(1, {
        passRate: 50,
        environmentVersion: { id: "e1", label: "v1" },
        suiteVersion: { id: "s1", label: "v1" },
        defaultBaseline,
      }),
    ];
    const { rerender } = renderSummary({}, versioned);

    fireEvent.click(box("Run 2"));
    fireEvent.click(screen.getByRole("button", { name: "Set as baseline" }));
    expect(screen.getByText("changes vs Run 2 (baseline)")).toBeInTheDocument();

    const regraded = [
      versioned[0],
      { ...versioned[1], runState: "grading" },
      versioned[2],
    ];
    useEnvironmentRuns.mockReturnValue({
      runs: regraded,
      count: 3,
      isLoading: false,
    });
    rerender();

    expect(
      screen.getByText("changes vs the first run on each version"),
    ).toBeInTheDocument();
    const run2Row = screen.getByText(/^Run 2/).closest("tr");
    expect(within(run2Row).queryByText("Baseline")).toBeNull();
  });

  const closeFilterPanel = () => {
    const addBtn = screen.queryByRole("button", { name: /add filter/i });
    if (addBtn) {
      fireEvent.keyDown(addBtn, { key: "Escape" });
    }
  };

  const pickFilterChoice = async (propertyLabel, valueLabel) => {
    const propButtons = await screen.findAllByRole("button", {
      name: /^property/i,
    });
    fireEvent.click(propButtons.at(-1));
    const propMatches = await screen.findAllByText(propertyLabel);
    fireEvent.click(propMatches.at(-1));
    const valuePickers = await screen.findAllByText("Select values...");
    fireEvent.click(valuePickers.at(-1));
    const checkboxes = await screen.findAllByRole("checkbox");
    const match = checkboxes.find(
      (cb) => cb.getAttribute("data-filter-value-option") === valueLabel,
    );
    const target = match ?? (await screen.findAllByText(valueLabel)).at(-1);
    fireEvent.click(target);
    fireEvent.keyDown(target, { key: "Escape" });
  };

  it("opens the Filter panel without Ask AI", async () => {
    renderSummary();
    fireEvent.click(screen.getByRole("button", { name: "Filter" }));
    await screen.findByRole("button", { name: /^property/i });
    expect(screen.queryByPlaceholderText(/Ask AI/)).toBeNull();
  });

  it("applies a filter across all runs", async () => {
    const allTwelve = Array.from({ length: 12 }, (_, idx) => {
      const ordinal = 12 - idx;
      return run(ordinal, {
        agentVersion: ordinal % 3 === 0 ? "v2" : "v1",
      });
    });
    const v2Ids = allTwelve
      .filter((r) => r.agentVersion === "v2")
      .map((r) => r.id);
    expect(v2Ids).toHaveLength(4);

    useRunFilterIndex.mockReturnValue({
      runs: allTwelve,
      count: 12,
      isLoading: false,
    });
    useEnvironmentRuns.mockImplementation(
      (_e, _s, { page = 0, pageSize = 10, ids } = {}) => {
        const list = ids
          ? allTwelve.filter((r) => ids.includes(r.id))
          : allTwelve;
        return {
          runs: list.slice(page * pageSize, (page + 1) * pageSize),
          count: list.length,
          isLoading: false,
        };
      },
    );

    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <MemoryRouter>
        <QueryClientProvider client={client}>
          <RunsSummary
            env={env}
            envState={envState}
            onStart={vi.fn()}
            onOpenRun={vi.fn()}
            onGo={vi.fn()}
          />
        </QueryClientProvider>
      </MemoryRouter>,
    );

    // Move to page 2 first so we prove filtering resets pagination to page 1.
    const pager = screen.getByText("1–10 of 12").parentElement;
    fireEvent.click(within(pager).getAllByRole("button").at(-1));
    expect(screen.getByText("11–12 of 12")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Filter" }));
    await pickFilterChoice("Agent version", "v2");
    closeFilterPanel();

    await waitFor(() => {
      expect(screen.getByText("Runs (4 of 12)")).toBeInTheDocument();
    });
    expect(
      screen.getByRole("button", { name: "Filter (1)" }),
    ).toBeInTheDocument();
    const filteredCalls = useEnvironmentRuns.mock.calls
      .map((c) => c[2])
      .filter((p) => p?.ids);
    expect(filteredCalls.at(-1)).toEqual({
      page: 0,
      pageSize: 10,
      ids: v2Ids,
    });
  });

  it("clears filters from the empty state", async () => {
    const allTwelve = Array.from({ length: 12 }, (_, idx) => {
      const ordinal = 12 - idx;
      return run(ordinal, {
        agentVersion: ordinal <= 4 ? "v2" : "v1",
        runState: ordinal <= 4 ? "finished" : "timed_out",
      });
    });

    useRunFilterIndex.mockReturnValue({
      runs: allTwelve,
      count: 12,
      isLoading: false,
    });
    useEnvironmentRuns.mockImplementation(
      (_e, _s, { page = 0, pageSize = 10, ids } = {}) => {
        const list = ids
          ? allTwelve.filter((r) => ids.includes(r.id))
          : allTwelve;
        return {
          runs: list.slice(page * pageSize, (page + 1) * pageSize),
          count: list.length,
          isLoading: false,
        };
      },
    );

    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <MemoryRouter>
        <QueryClientProvider client={client}>
          <RunsSummary
            env={env}
            envState={envState}
            onStart={vi.fn()}
            onOpenRun={vi.fn()}
            onGo={vi.fn()}
          />
        </QueryClientProvider>
      </MemoryRouter>,
    );

    fireEvent.click(screen.getByRole("button", { name: "Filter" }));
    await pickFilterChoice("Agent version", "v2");
    fireEvent.click(await screen.findByRole("button", { name: /add filter/i }));
    await pickFilterChoice("Status", "Timed out");
    closeFilterPanel();

    expect(
      await screen.findByText("No runs match these filters"),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Clear filters" }));
    await waitFor(() => {
      expect(screen.getByText("Runs (12)")).toBeInTheDocument();
    });
  });

  it("prunes the selection on filter change", async () => {
    const mixed = [
      run(2, { agentVersion: "v2" }),
      run(1, { agentVersion: "v1" }),
    ];

    useRunFilterIndex.mockReturnValue({
      runs: mixed,
      count: 2,
      isLoading: false,
    });
    useEnvironmentRuns.mockImplementation(
      (_e, _s, { page = 0, pageSize = 10, ids } = {}) => {
        const list = ids ? mixed.filter((r) => ids.includes(r.id)) : mixed;
        return {
          runs: list.slice(page * pageSize, (page + 1) * pageSize),
          count: list.length,
          isLoading: false,
        };
      },
    );

    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <MemoryRouter>
        <QueryClientProvider client={client}>
          <RunsSummary
            env={env}
            envState={envState}
            onStart={vi.fn()}
            onOpenRun={vi.fn()}
            onGo={vi.fn()}
          />
        </QueryClientProvider>
      </MemoryRouter>,
    );

    fireEvent.click(box("Run 1"));
    expect(screen.getByText("1 of 8 selected")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Set as baseline" }),
    ).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Filter" }));
    await pickFilterChoice("Agent version", "v2");
    closeFilterPanel();

    await waitFor(() => {
      expect(screen.queryByText("1 of 8 selected")).toBeNull();
    });
    expect(
      screen.queryByRole("button", { name: "Set as baseline" }),
    ).toBeNull();
  });

  it("clamps back to page 1 with rows and no false empty banner when matches shrink from 11 to 10", async () => {
    let currentAll = Array.from({ length: 12 }, (_, idx) => {
      const ordinal = 12 - idx;
      return run(ordinal, {
        runState: ordinal >= 2 ? "running" : "finished",
      });
    });

    useRunFilterIndex.mockImplementation(() => ({
      runs: currentAll,
      count: currentAll.length,
      isLoading: false,
      error: null,
    }));
    useEnvironmentRuns.mockImplementation(
      (_e, _s, { page = 0, pageSize = 10, ids } = {}) => {
        const list = ids
          ? currentAll.filter((r) => ids.includes(r.id))
          : currentAll;
        return {
          runs: list.slice(page * pageSize, (page + 1) * pageSize),
          count: list.length,
          isLoading: false,
        };
      },
    );

    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const ui = () => (
      <MemoryRouter>
        <QueryClientProvider client={client}>
          <RunsSummary
            env={env}
            envState={envState}
            onStart={vi.fn()}
            onOpenRun={vi.fn()}
            onGo={vi.fn()}
          />
        </QueryClientProvider>
      </MemoryRouter>
    );
    const { rerender } = render(ui());

    fireEvent.click(screen.getByRole("button", { name: "Filter" }));
    await pickFilterChoice("Status", "Running");
    closeFilterPanel();

    await waitFor(() => {
      expect(screen.getByText("Runs (11 of 12)")).toBeInTheDocument();
    });
    const pager = screen.getByText("1–10 of 11").parentElement;
    fireEvent.click(within(pager).getAllByRole("button").at(-1));
    expect(screen.getByText("11–11 of 11")).toBeInTheDocument();
    expect(screen.getByText(/^Run 2/)).toBeInTheDocument();

    // One running run settles so only 10 match "Running" now.
    currentAll = currentAll.map((r) =>
      r.ordinal === 2 ? { ...r, runState: "finished" } : r,
    );
    rerender(ui());

    await waitFor(() => {
      expect(screen.getByText("Runs (10 of 12)")).toBeInTheDocument();
    });
    expect(screen.getByText(/^Run 12/)).toBeInTheDocument();
    expect(screen.getByText(/^Run 3/)).toBeInTheDocument();
    expect(screen.queryByText("No runs match these filters")).toBeNull();
  });

  it("shows an inline retry error in the Filter popover when the filter index fails", async () => {
    const retry = vi.fn();
    renderSummary(
      {},
      RUNS,
      false,
      {},
      {
        runs: [],
        count: null,
        isLoading: false,
        error: new Error("index failed"),
        refetch: retry,
      },
    );

    fireEvent.click(screen.getByRole("button", { name: "Filter" }));
    expect(
      await screen.findByText("Couldn't load filters."),
    ).toBeInTheDocument();
    expect(screen.queryByText(/No properties found/i)).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(retry).toHaveBeenCalledTimes(1);
  });
});
