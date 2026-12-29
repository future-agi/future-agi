import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { render, screen } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";
import { act, within } from "@testing-library/react";

// The wrapper owns the network hook; feed it a fixed set of mapped tasks.
const useRunCalls = vi.fn();
// These tests read which groups are open; a group's rows fade in the app.
vi.mock("@mui/material", async (importOriginal) => ({
  ...(await importOriginal()),
  Fade: ({ in: shown, children }) => (shown ? children : null),
}));

vi.mock("src/api/simulate-environments/runDetail", () => ({
  useRunCalls: (...args) => useRunCalls(...args),
}));

// The eval column menu owns its own data; here it only has to receive the
// right column, and the run page's actions as they were handed in.
vi.mock("../../EvalColumnActions", () => ({
  default: ({ menuFor, runTestId, rerunPending, onRerun, onEdit }) => (
    <div data-testid="eval-actions">
      {`eval-actions:${menuFor?.evalId ?? "-"}:${runTestId}:${rerunPending}`}
      <button type="button" onClick={() => onRerun([{ id: "eval-1" }])}>
        menu re-run
      </button>
      <button type="button" onClick={() => onEdit({ id: "eval-1" })}>
        menu edit
      </button>
    </div>
  ),
}));

const { default: RunTraceTable } = await import("../RunTraceTable");
const { default: TraceGroupHeaderRow } = await import("../TraceGroupHeaderRow");
const { TRACE_COLUMNS, VOICE_ONLY_COLUMNS } = await import(
  "../traceTable.constants"
);

const TASKS = [
  {
    id: "t1",
    scenario: "Refund a double charge",
    goal: "Refund a double charge",
    subGoalResults: [
      {
        name: "Identity verified",
        display_name: "Identity verified",
        passed: true,
      },
      { name: "Refund created", display_name: "Refund created", passed: true },
    ],
    persona: "Impatient caller",
    personaDetails: {
      name: "The Hungry Customer in a Rush",
      voice: "US male",
      age: "34",
      traits: ["impatient", "in a hurry"],
    },
    status: "passed",
    critical: false,
    csat: 8,
    turns: 5,
    latencyMs: 300,
    tokens: null,
    durationMs: 40000,
    evalResults: [{ id: "eval-1", name: "Tone", score: 0.9, passed: true }],
  },
  {
    id: "t2",
    scenario: "Escalate to a human",
    goal: "Escalate to a human",
    subGoalResults: [
      {
        name: "Transferred to human",
        display_name: "Transferred to human",
        passed: false,
      },
    ],
    persona: "Angry caller",
    personaDetails: {
      name: "Angry caller",
      voice: null,
      age: null,
      traits: [],
    },
    status: "failed",
    critical: false,
    csat: 3,
    turns: 12,
    latencyMs: 600,
    tokens: null,
    durationMs: 80000,
    evalResults: [{ id: "eval-1", name: "Tone", score: 0.3, passed: false }],
  },
  {
    id: "t3",
    scenario: "Handle a timeout",
    goal: "Handle a timeout",
    subGoalResults: [],
    persona: "Caller",
    personaDetails: {
      name: "Caller",
      voice: null,
      age: null,
      traits: [],
    },
    status: "error",
    critical: false,
    csat: null,
    turns: null,
    latencyMs: null,
    tokens: null,
    durationMs: null,
    evalResults: [],
  },
];
const COLUMNS = [{ key: "eval-1", label: "Tone", group: "Evaluations" }];

const groupsFor = (tasks, groupBy = "goal") => {
  const grouped = new Map();
  tasks.forEach((task) => {
    const key = groupBy === "status" ? task.status : task.goal;
    if (!grouped.has(key)) grouped.set(key, []);
    grouped.get(key).push(task);
  });
  const labels = {
    passed: "Passed",
    failed: "Failed",
    error: "Error",
  };
  return [...grouped].map(([key, rows]) => ({
    label: labels[key] || key,
    rows,
    count: rows.length,
    measured: rows.length,
    passed: rows.filter((row) => row.status === "passed").length,
    agg: { csat: null, turns: null, latency: null, tokens: null, evals: {} },
  }));
};

const FACETS = {
  goal: TASKS.map((task) => ({ value: task.goal, count: 1 })),
  sub_goal: [
    { value: "Identity verified", count: 1 },
    { value: "Refund created", count: 1 },
    { value: "Transferred to human", count: 1 },
  ],
  status: [
    { value: "passed", count: 1 },
    { value: "failed", count: 1 },
    { value: "error", count: 1 },
  ],
};
// The status chips' counts, which the API sends apart from the facets.
const STATUS_COUNTS = { passed: 1, failed: 1, error: 1 };

const renderTable = (props = {}) =>
  render(<RunTraceTable executionId="ex1" onOpenCall={vi.fn()} {...props} />);

describe("RunTraceTable", () => {
  it("renders full-group aggregates independently of the visible page", () => {
    render(
      <table>
        <tbody>
          <TraceGroupHeaderRow
            group={{
              label: "Refunds",
              rows: [TASKS[0]],
              count: 8,
              measured: 8,
              passed: 6,
              agg: {
                csat: 7.5,
                turns: 4.5,
                latency: 250,
                tokens: 1200,
                evals: { "eval-1": { scored: 8, scoreSum: 6 } },
              },
            }}
            collapsed={false}
            onToggle={vi.fn()}
            show={() => true}
            showEvals
            evals={[{ id: "eval-1" }]}
            selected={new Set()}
          />
        </tbody>
      </table>,
    );
    for (const value of [
      "7.5",
      "4.5",
      "250ms",
      "1,200",
      "75%",
      "Avg · 8 scored",
      "Total",
    ]) {
      expect(screen.getByText(value)).toBeInTheDocument();
    }
  });

  beforeEach(() => {
    useRunCalls.mockImplementation((_executionId, opts = {}) => {
      const status = opts.filters?.status?.[0];
      const ids = opts.filters?.call_execution_id;
      const tasks = TASKS.filter(
        (task) =>
          (!status || task.status === status) &&
          (!ids || ids.includes(task.id)),
      );
      return {
        tasks,
        columns: COLUMNS,
        groups: groupsFor(tasks, opts.groupBy),
        facets: FACETS,
        statusCounts: STATUS_COUNTS,
        count: tasks.length,
        totalPages: 1,
        isLoading: false,
      };
    });
  });

  it("shows a status chip when its count goes from 0 to more on a live run", () => {
    const result = (counts) => ({
      tasks: TASKS,
      columns: COLUMNS,
      groups: groupsFor(TASKS),
      facets: FACETS,
      statusCounts: counts,
      count: TASKS.length,
      totalPages: 1,
      isLoading: false,
    });
    useRunCalls.mockImplementation(() => result({ passed: 1, failed: 1 }));
    const view = renderTable();
    expect(screen.queryByRole("button", { name: "Error" })).toBeNull();

    useRunCalls.mockImplementation(() =>
      result({ passed: 1, failed: 1, error: 1 }),
    );
    view.rerender(<RunTraceTable executionId="ex1" onOpenCall={vi.fn()} />);
    expect(screen.getByRole("button", { name: "Error" })).toHaveTextContent(
      "1",
    );
  });

  it("does not grow the status bar when a reload follows an empty result", () => {
    useRunCalls.mockImplementation(() => ({
      tasks: [],
      columns: COLUMNS,
      groups: [],
      facets: {},
      statusCounts: {},
      count: 0,
      totalPages: 1,
      // A reload showing the previous (empty) page: loading, but not first.
      isLoading: true,
      isFirstLoad: false,
    }));
    renderTable();
    expect(screen.queryByRole("button", { name: "Queued" })).toBeNull();
  });

  it("measures the table box again when the toolbar changes height", () => {
    const observers = [];
    const original = globalThis.ResizeObserver;
    globalThis.ResizeObserver = class {
      constructor(callback) {
        this.callback = callback;
        this.targets = [];
        observers.push(this);
      }
      observe(target) {
        this.targets.push(target);
      }
      unobserve() {}
      disconnect() {
        this.targets = [];
      }
    };
    let top = 100;
    const rect = vi
      .spyOn(Element.prototype, "getBoundingClientRect")
      .mockImplementation(() => ({ top, bottom: top, height: 0 }));
    try {
      renderTable();
      // The box that scrolls the table runs to the window bottom.
      const boxHeight = () => {
        let el = screen.getByRole("table");
        while (el && getComputedStyle(el).overflowY !== "auto") {
          el = el.parentElement;
        }
        // Outermost auto-scroll ancestor is the fixed-height box.
        let outer = el;
        for (let p = el?.parentElement; p; p = p.parentElement) {
          if (getComputedStyle(p).overflowY === "auto") outer = p;
        }
        return parseFloat(getComputedStyle(outer).height);
      };
      const watching = observers.filter((o) => o.targets.length);
      expect(watching.length).toBeGreaterThan(0);
      const first = boxHeight();

      const before = rect.mock.calls.length;
      top = 138; // the toolbar wrapped to a second row
      act(() => watching.forEach((o) => o.callback()));
      expect(rect.mock.calls.length).toBeGreaterThan(before);
      expect(boxHeight()).toBe(first - 38);
    } finally {
      rect.mockRestore();
      globalThis.ResizeObserver = original;
    }
  });

  it.each([
    ["queued", "Queued"],
    ["in_progress", "In progress"],
    ["passed", "Passed"],
    ["failed", "Failed"],
    ["inconclusive", "Inconclusive"],
    ["error", "Error"],
  ])(
    "uses the %s outcome for both row labels and filtering",
    async (outcome, label) => {
      const user = userEvent.setup();
      useRunCalls.mockReturnValue({
        tasks: [{ ...TASKS[0], status: outcome }],
        columns: COLUMNS,
        groups: groupsFor([{ ...TASKS[0], status: outcome }]),
        facets: { status: [{ value: outcome, count: 1 }] },
        statusCounts: { [outcome]: 1 },
        count: 1,
        totalPages: 1,
        isLoading: false,
      });
      renderTable({ activeCallId: TASKS[0].id });
      expect(screen.getAllByText(label)).toHaveLength(2);
      await user.click(screen.getByRole("button", { name: label }));
      expect(useRunCalls).toHaveBeenLastCalledWith(
        "ex1",
        expect.objectContaining({ filters: { status: [outcome] } }),
      );
    },
  );

  describe("which groups are open", () => {
    const persona = {
      refund: () => screen.queryByText("The Hungry Customer in a Rush"),
      escalate: () => screen.queryByText("Angry caller"),
      timeout: () => screen.queryByText("Caller"),
    };
    const header = (label) =>
      within(screen.getByRole("table")).getAllByText(label)[0];
    const expandAll = () =>
      screen.getByRole("checkbox", { name: /Expand all/ });

    it("leaves the other groups closed after opening the only group a filter showed", async () => {
      const user = userEvent.setup();
      renderTable();
      await user.click(screen.getByRole("button", { name: "Failed" }));
      await user.click(header("Escalate to a human"));
      await user.click(screen.getByRole("button", { name: /^All/ }));

      expect(persona.escalate()).toBeInTheDocument();
      expect(persona.refund()).toBeNull();
      expect(persona.timeout()).toBeNull();
    });

    it("hides the Scenario column while every group is closed and shows it once one opens", async () => {
      const user = userEvent.setup();
      renderTable();
      const scenarioHead = () =>
        screen.queryByRole("columnheader", { name: "Scenario" });
      expect(scenarioHead()).toBeNull();
      await user.click(header("Refund a double charge"));
      expect(scenarioHead()).toBeInTheDocument();
      await user.click(header("Refund a double charge"));
      expect(scenarioHead()).toBeNull();
    });

    it("turns Expand all on only once every group is open", async () => {
      const user = userEvent.setup();
      renderTable();
      expect(expandAll()).not.toBeChecked();
      await user.click(header("Refund a double charge"));
      await user.click(header("Escalate to a human"));
      expect(expandAll()).not.toBeChecked();
      await user.click(header("Handle a timeout"));
      expect(expandAll()).toBeChecked();

      await user.click(expandAll());
      expect(persona.refund()).toBeNull();
      expect(persona.escalate()).toBeNull();
      expect(persona.timeout()).toBeNull();
    });

    it("keeps Expand all on through a Group by change", async () => {
      const user = userEvent.setup();
      renderTable();
      await user.click(expandAll());
      await user.click(screen.getByRole("button", { name: /Group by/ }));
      await user.click(screen.getByRole("menuitem", { name: "Status" }));

      expect(expandAll()).toBeChecked();
      expect(persona.refund()).toBeInTheDocument();
      expect(persona.escalate()).toBeInTheDocument();
      expect(persona.timeout()).toBeInTheDocument();
    });

    it("keeps the open call's group closed once the user closes it, across a filter's loading", async () => {
      const user = userEvent.setup();
      let loading = false;
      const base = useRunCalls.getMockImplementation();
      useRunCalls.mockImplementation((...args) =>
        loading
          ? { ...base(...args), tasks: [], groups: [], isLoading: true }
          : base(...args),
      );
      const { rerender } = renderTable({ activeCallId: "t2" });
      expect(persona.escalate()).toBeInTheDocument();
      await user.click(header("Escalate to a human"));
      expect(persona.escalate()).toBeNull();

      loading = true;
      await user.click(screen.getByRole("button", { name: "Failed" }));
      expect(screen.getByLabelText("Loading scenarios")).toBeInTheDocument();
      loading = false;
      rerender(
        <RunTraceTable
          executionId="ex1"
          onOpenCall={vi.fn()}
          activeCallId="t2"
        />,
      );

      expect(persona.escalate()).toBeNull();
    });
  });

  it("loads a group row while the run is going and the group's calls are on other pages", () => {
    const group = {
      label: "Refunds",
      rows: [{ ...TASKS[0], executionStatus: "completed" }],
      count: 3,
      agg: {},
    };
    useRunCalls.mockReturnValue({
      tasks: group.rows,
      columns: COLUMNS,
      groups: [group],
      facets: FACETS,
      statusCounts: STATUS_COUNTS,
      count: 3,
      totalPages: 2,
      isLoading: false,
      runActive: true,
    });
    renderTable();
    const groupRow = screen.getByText("Refunds").closest("tr");
    expect(groupRow.querySelector(".MuiSkeleton-root")).not.toBeNull();
  });

  it("renders the real calls, grouped by scenario, with the eval column", async () => {
    const user = userEvent.setup();
    renderTable();

    // Groups (one per scenario) render; the eval column header is present.
    expect(screen.getByText("Refund a double charge")).toBeInTheDocument();
    expect(screen.getByText("Tone")).toBeInTheDocument();

    // Groups start collapsed — expand to reveal the rows, then the persona cell.
    await user.click(screen.getByRole("checkbox", { name: /Expand all/ }));
    expect(
      screen.getByText("The Hungry Customer in a Rush"),
    ).toBeInTheDocument();
    expect(screen.getByText("US male")).toBeInTheDocument();
    expect(screen.getByText("34")).toBeInTheDocument();
    expect(screen.getByText("impatient, in a hurry")).toBeInTheDocument();
    for (const [name, verdict] of [
      ["Identity verified", "Passed"],
      ["Refund created", "Passed"],
      ["Transferred to human", "Failed"],
    ]) {
      const goal = screen.getByText(name).parentElement;
      expect(
        within(goal).getByRole("img", { name: verdict }),
      ).toBeInTheDocument();
    }
  });

  it("fires onOpenCall with the task on a row click", async () => {
    const user = userEvent.setup();
    const onOpenCall = vi.fn();
    renderTable({ onOpenCall });

    await user.click(screen.getByRole("checkbox", { name: /Expand all/ }));
    await user.click(screen.getByText("The Hungry Customer in a Rush"));

    expect(onOpenCall).toHaveBeenCalledWith(
      expect.objectContaining({ id: "t1" }),
    );
  });

  it("reports the exact list query it reads, and clears it on unmount", async () => {
    const user = userEvent.setup();
    const onQueryChange = vi.fn();
    const { unmount } = renderTable({ onQueryChange });

    const base = {
      page: 1,
      limit: 50,
      search: "",
      filters: {},
      groupBy: "goal",
      unit: "scenario",
    };
    expect(onQueryChange).toHaveBeenLastCalledWith(base);
    // What it reports is what it asked the list for — the drawer reads the
    // same cache entry.
    expect(useRunCalls).toHaveBeenLastCalledWith("ex1", {
      ...base,
      keepPrevious: true,
    });

    await user.click(screen.getByRole("button", { name: /Group by/ }));
    await user.click(screen.getByRole("menuitem", { name: "Status" }));
    expect(onQueryChange).toHaveBeenLastCalledWith({
      ...base,
      groupBy: "status",
    });

    await user.click(screen.getByRole("button", { name: "Failed" }));
    expect(onQueryChange).toHaveBeenLastCalledWith({
      ...base,
      groupBy: "status",
      filters: { status: ["failed"] },
    });

    unmount();
    expect(onQueryChange).toHaveBeenLastCalledWith(null);
  });

  it("forwards chart goal-outcome filters to the server", () => {
    renderTable({ initialFilters: { goal_outcome: ["escalated"] } });
    expect(useRunCalls).toHaveBeenLastCalledWith(
      "ex1",
      expect.objectContaining({ filters: { goal_outcome: ["escalated"] } }),
    );
  });

  it("forwards actor filters to the server", () => {
    renderTable({
      initialFilters: { callActor: ["friend"], callActor_not: ["none"] },
    });
    expect(useRunCalls).toHaveBeenLastCalledWith(
      "ex1",
      expect.objectContaining({
        filters: { actor: ["friend"], actor_not: ["none"] },
      }),
    );
  });

  it("says how many calls each actor was planned for and how many it never reached", async () => {
    const user = userEvent.setup();
    const base = useRunCalls.getMockImplementation();
    useRunCalls.mockImplementation((...args) => ({
      ...base(...args),
      facets: {
        ...FACETS,
        actor: [
          { value: "none", count: 3, label: "Simulated user only" },
          {
            value: "friend",
            count: 4,
            label: "Rowan",
            delivered: 2,
            dropped: 1,
            not_triggered: 1,
          },
          {
            value: "kid",
            count: 2,
            label: "Sam",
            delivered: 2,
            dropped: 0,
            not_triggered: 0,
          },
        ],
      },
    }));
    renderTable();
    await user.click(screen.getByRole("button", { name: /^Filter/ }));
    await user.click(screen.getAllByRole("combobox")[0]);
    await user.click(await screen.findByRole("option", { name: "Actor" }));
    await user.click(screen.getByText(/Select values/));
    expect(
      await screen.findByText("Rowan (4; 1 dropped, 1 not triggered)"),
    ).toBeInTheDocument();
    expect(screen.getByText("Sam (2)")).toBeInTheDocument();
    expect(screen.getByText("Simulated user only (3)")).toBeInTheDocument();
  });

  it("keeps the Actor filter on offer while the next results load", async () => {
    const user = userEvent.setup();
    const base = useRunCalls.getMockImplementation();
    useRunCalls.mockImplementation((...args) => ({
      ...base(...args),
      facets: {
        ...FACETS,
        actor: [{ value: "friend", count: 2, label: "Rowan" }],
      },
    }));
    const { rerender } = renderTable();
    // `keepPrevious` keeps the last facets while the next page loads.
    useRunCalls.mockImplementation((...args) => ({
      ...base(...args),
      facets: {
        ...FACETS,
        actor: [{ value: "friend", count: 2, label: "Rowan" }],
      },
      isLoading: true,
    }));
    rerender(<RunTraceTable executionId="ex1" onOpenCall={vi.fn()} />);
    await user.click(screen.getByRole("button", { name: /^Filter/ }));
    await user.click(screen.getAllByRole("combobox")[0]);
    expect(
      await screen.findByRole("option", { name: "Actor" }),
    ).toBeInTheDocument();
  });

  it("follows the drawer: switches page, expands the call's group, highlights its row", () => {
    const onQueryChange = vi.fn();
    const { rerender } = renderTable({ onQueryChange });
    // Groups start collapsed, so no call rows are visible.
    expect(screen.queryByText("Escalate to a human · Trial 1")).toBeNull();
    expect(screen.queryAllByRole("row", { selected: true })).toHaveLength(0);

    rerender(
      <RunTraceTable
        executionId="ex1"
        onOpenCall={vi.fn()}
        onQueryChange={onQueryChange}
        activeCallId="t2"
        activePage={2}
      />,
    );

    expect(useRunCalls).toHaveBeenLastCalledWith(
      "ex1",
      expect.objectContaining({ page: 2 }),
    );
    expect(onQueryChange).toHaveBeenLastCalledWith(
      expect.objectContaining({ page: 2 }),
    );
    const selected = screen.getAllByRole("row", { selected: true });
    expect(selected).toHaveLength(1);
    expect(selected[0]).toHaveTextContent("Angry caller");
    // Only the open call's group expanded; the others stay collapsed.
    expect(screen.queryByText("Impatient caller")).toBeNull();
  });

  it("narrows the rows when a status chip is clicked", async () => {
    const user = userEvent.setup();
    renderTable();

    // All three scenarios show at first.
    expect(screen.getByText("Refund a double charge")).toBeInTheDocument();
    // The chip is translated into an API filter; the server result replaces
    // the rendered rows.
    await user.click(screen.getByRole("button", { name: "Failed" }));

    expect(screen.queryByText("Refund a double charge")).toBeNull();
    expect(screen.getByText("Escalate to a human")).toBeInTheDocument();
    expect(screen.queryByText("Handle a timeout")).toBeNull();
    expect(useRunCalls).toHaveBeenLastCalledWith(
      "ex1",
      expect.objectContaining({ filters: { status: ["failed"] } }),
    );

    await user.click(screen.getByRole("button", { name: "Error" }));
    expect(screen.queryByText("Escalate to a human")).toBeNull();
    expect(screen.getByText("Handle a timeout")).toBeInTheDocument();
    expect(useRunCalls).toHaveBeenLastCalledWith(
      "ex1",
      expect.objectContaining({ filters: { status: ["error"] } }),
    );
  });

  // A status chip the list hasn't fetched yet shows the loading rows in the
  // table's place, so the table unmounts. The groups the user opened must
  // survive that. A row's persona name only shows while its group is open.
  it("keeps a group the user expanded open while a filter loads", async () => {
    const user = userEvent.setup();
    let loading = false;
    const base = useRunCalls.getMockImplementation();
    useRunCalls.mockImplementation((...args) =>
      loading
        ? { ...base(...args), tasks: [], groups: [], isLoading: true }
        : base(...args),
    );
    const { rerender } = renderTable();

    await user.click(screen.getByText("Escalate to a human"));
    expect(screen.getByText("Angry caller")).toBeInTheDocument();

    loading = true;
    await user.click(screen.getByRole("button", { name: "Failed" }));
    expect(screen.getByLabelText("Loading scenarios")).toBeInTheDocument();

    loading = false;
    rerender(<RunTraceTable executionId="ex1" onOpenCall={vi.fn()} />);
    expect(screen.getByText("Angry caller")).toBeInTheDocument();
  });

  it("keeps each group's own state through a filter with no matches", async () => {
    const user = userEvent.setup();
    // The chip's count says one call is inconclusive, but the list comes back
    // empty (the count is from before a refetch), so the table gives way to
    // the empty state.
    const base = useRunCalls.getMockImplementation();
    useRunCalls.mockImplementation((...args) => ({
      ...base(...args),
      facets: {
        ...FACETS,
        status: [...FACETS.status, { value: "inconclusive", count: 1 }],
      },
      statusCounts: { ...STATUS_COUNTS, inconclusive: 1 },
    }));
    renderTable();

    await user.click(screen.getByRole("checkbox", { name: /Expand all/ }));
    // Expanded, the label shows in the group header and again in the row; the
    // header comes first.
    await user.click(screen.getAllByText("Refund a double charge")[0]);
    expect(screen.queryByText("The Hungry Customer in a Rush")).toBeNull();

    await user.click(screen.getByRole("button", { name: /Inconclusive/ }));
    expect(
      screen.getByText("No scenarios match that filter"),
    ).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Clear filter" }));

    expect(screen.queryByText("The Hungry Customer in a Rush")).toBeNull();
    expect(screen.getByText("Angry caller")).toBeInTheDocument();
    expect(screen.getByText("Caller")).toBeInTheDocument();
  });

  it("keeps the open call's row visible after changing group-by", async () => {
    const user = userEvent.setup();
    renderTable({ activeCallId: "t2" });
    expect(screen.getAllByRole("row", { selected: true })).toHaveLength(1);
    await user.click(screen.getByRole("button", { name: /Group by/ }));
    await user.click(screen.getByRole("menuitem", { name: "Status" }));
    expect(screen.getAllByRole("row", { selected: true })).toHaveLength(1);
  });

  // A row's persona name only shows while its group is open: Refund holds
  // "The Hungry Customer in a Rush", Escalate "Angry caller", Timeout "Caller".
  describe("which groups stay open", () => {
    const persona = {
      refund: () => screen.queryByText("The Hungry Customer in a Rush"),
      escalate: () => screen.queryByText("Angry caller"),
      timeout: () => screen.queryByText("Caller"),
    };
    const header = (label) =>
      within(screen.getByRole("table")).getAllByText(label)[0];
    const chip = (name) => screen.getByRole("button", { name });
    const expandAll = () =>
      screen.getByRole("checkbox", { name: /Expand all/ });

    it("leaves other groups closed after opening the only group a filter showed", async () => {
      const user = userEvent.setup();
      renderTable();
      await user.click(chip("Failed"));
      await user.click(header("Escalate to a human"));
      await user.click(chip(/^All/));

      expect(persona.escalate()).toBeInTheDocument();
      expect(persona.refund()).toBeNull();
      expect(persona.timeout()).toBeNull();
    });

    it("opens groups from another filter after Expand all", async () => {
      const user = userEvent.setup();
      renderTable();
      await user.click(chip("Failed"));
      await user.click(expandAll());
      await user.click(chip(/^All/));

      expect(persona.refund()).toBeInTheDocument();
      expect(persona.escalate()).toBeInTheDocument();
      expect(persona.timeout()).toBeInTheDocument();
    });

    it("keeps the rest open when one group is closed after Expand all", async () => {
      const user = userEvent.setup();
      renderTable();
      await user.click(expandAll());
      await user.click(header("Refund a double charge"));

      expect(persona.refund()).toBeNull();
      expect(persona.escalate()).toBeInTheDocument();
      expect(persona.timeout()).toBeInTheDocument();
      expect(expandAll()).not.toBeChecked();
    });

    it("keeps groups seen under Expand all open after one is closed elsewhere", async () => {
      const user = userEvent.setup();
      renderTable();
      await user.click(chip("Failed"));
      await user.click(expandAll());
      await user.click(chip(/^All/));
      await user.click(header("Refund a double charge"));

      expect(persona.refund()).toBeNull();
      expect(persona.escalate()).toBeInTheDocument();
      expect(persona.timeout()).toBeInTheDocument();
    });

    it("reads Collapse all once every group is opened by hand, and closes them", async () => {
      const user = userEvent.setup();
      renderTable();
      await user.click(header("Refund a double charge"));
      expect(expandAll()).not.toBeChecked();
      await user.click(header("Escalate to a human"));
      await user.click(header("Handle a timeout"));
      expect(expandAll()).toBeChecked();

      await user.click(expandAll());
      expect(persona.refund()).toBeNull();
      expect(persona.escalate()).toBeNull();
      expect(persona.timeout()).toBeNull();
    });

    it("keeps Expand all through a group-by change", async () => {
      const user = userEvent.setup();
      renderTable();
      await user.click(expandAll());
      await user.click(screen.getByRole("button", { name: /Group by/ }));
      await user.click(screen.getByRole("menuitem", { name: "Status" }));

      expect(persona.refund()).toBeInTheDocument();
      expect(persona.escalate()).toBeInTheDocument();
      expect(persona.timeout()).toBeInTheDocument();
    });

    const groupBy = async (user, name) => {
      await user.click(screen.getByRole("button", { name: /Group by/ }));
      await user.click(screen.getByRole("menuitem", { name }));
    };

    it("keeps the groups Expand all opened after a Group by round trip", async () => {
      const user = userEvent.setup();
      renderTable();
      await user.click(expandAll());
      await groupBy(user, "Status");
      await user.click(header("Failed"));
      await groupBy(user, "Use case");

      expect(persona.refund()).toBeInTheDocument();
      expect(persona.escalate()).toBeInTheDocument();
      expect(persona.timeout()).toBeInTheDocument();
    });

    it("keeps a group opened by hand after touching another Group by", async () => {
      const user = userEvent.setup();
      renderTable();
      await user.click(header("Refund a double charge"));
      await groupBy(user, "Status");
      await user.click(header("Failed"));
      await groupBy(user, "Use case");

      expect(persona.refund()).toBeInTheDocument();
      expect(persona.escalate()).toBeNull();
    });

    it("closes groups under every Group by on Collapse all", async () => {
      const user = userEvent.setup();
      renderTable();
      await user.click(header("Refund a double charge"));
      await groupBy(user, "Status");
      await user.click(expandAll());
      await user.click(expandAll());
      await groupBy(user, "Use case");

      expect(persona.refund()).toBeNull();
    });

    it("keeps groups first seen under Expand all open after one closes on another filter", async () => {
      const user = userEvent.setup();
      renderTable();
      await user.click(chip("Failed"));
      await user.click(expandAll());
      await user.click(chip(/^All/));
      await user.click(chip(/^Error/));
      await user.click(header("Handle a timeout"));
      await user.click(chip(/^All/));

      expect(persona.refund()).toBeInTheDocument();
      expect(persona.escalate()).toBeInTheDocument();
      expect(persona.timeout()).toBeNull();
    });

    // The table unmounts while a filter loads; the parent keeps the "already
    // opened for this call" marker so the remount doesn't reopen its group.
    it("keeps the open call's group closed after the user closes it and a filter loads", async () => {
      const user = userEvent.setup();
      let loading = false;
      const base = useRunCalls.getMockImplementation();
      useRunCalls.mockImplementation((...args) =>
        loading
          ? { ...base(...args), tasks: [], groups: [], isLoading: true }
          : base(...args),
      );
      const props = {
        executionId: "ex1",
        onOpenCall: vi.fn(),
        activeCallId: "t2",
      };
      const { rerender } = render(<RunTraceTable {...props} />);
      expect(persona.escalate()).toBeInTheDocument();

      await user.click(header("Escalate to a human"));
      expect(persona.escalate()).toBeNull();

      loading = true;
      await user.click(chip("Failed"));
      expect(screen.getByLabelText("Loading scenarios")).toBeInTheDocument();

      loading = false;
      rerender(<RunTraceTable {...props} />);
      expect(persona.escalate()).toBeNull();
    });

    it("starts other filters closed after Collapse all", async () => {
      const user = userEvent.setup();
      renderTable();
      await user.click(expandAll());
      await user.click(expandAll());
      await user.click(chip("Failed"));

      expect(persona.escalate()).toBeNull();
    });

    it("opens the groups of handed-over calls, so their rows show without a click", () => {
      renderTable({ initialFilters: { callExecutionId: ["t1", "t2"] } });

      expect(persona.refund()).toBeInTheDocument();
      expect(persona.escalate()).toBeInTheDocument();
      expect(persona.timeout()).toBeNull();
      expect(expandAll()).toBeChecked();
    });

    it("keeps the handed-over groups the user saw open once the chip is dismissed", async () => {
      const user = userEvent.setup();
      const { container } = renderTable({
        initialFilters: { callExecutionId: ["t2"] },
      });
      expect(persona.escalate()).toBeInTheDocument();

      await user.click(container.querySelector(".MuiChip-deleteIcon"));

      expect(persona.escalate()).toBeInTheDocument();
      expect(persona.refund()).toBeNull();
      expect(persona.timeout()).toBeNull();
      expect(expandAll()).not.toBeChecked();
    });

    // The calls API only returns the groups on the page it sends, so a group
    // the user never paged to was never seen, and comes back closed.
    it("closes a handed-over group on a page the user never opened once the chip is dismissed", async () => {
      const user = userEvent.setup();
      useRunCalls.mockImplementation((_executionId, opts = {}) => {
        const handedOver = !!opts.filters?.call_execution_id;
        const tasks = !handedOver
          ? TASKS
          : opts.page === 2
            ? [TASKS[2]]
            : [TASKS[0], TASKS[1]];
        return {
          tasks,
          columns: COLUMNS,
          groups: groupsFor(tasks, opts.groupBy),
          facets: FACETS,
          statusCounts: STATUS_COUNTS,
          count: handedOver ? 51 : TASKS.length,
          totalPages: handedOver ? 2 : 1,
          isLoading: false,
        };
      });
      const { container } = renderTable({
        initialFilters: { callExecutionId: ["t1", "t2", "t3"] },
      });

      await user.click(container.querySelector(".MuiChip-deleteIcon"));

      expect(persona.refund()).toBeInTheDocument();
      expect(persona.escalate()).toBeInTheDocument();
      expect(persona.timeout()).toBeNull();
    });

    it("leaves an Expand all the user switched on themselves on when the chip is dismissed", async () => {
      const user = userEvent.setup();
      const { container } = renderTable({
        initialFilters: { callExecutionId: ["t2"] },
      });
      await user.click(expandAll());
      await user.click(expandAll());

      await user.click(container.querySelector(".MuiChip-deleteIcon"));

      expect(expandAll()).toBeChecked();
      expect(persona.refund()).toBeInTheDocument();
      expect(persona.timeout()).toBeInTheDocument();
    });

    it("starts an analytics hand-off closed, like any other filter", () => {
      renderTable({ initialFilters: { goal_outcome: ["escalated"] } });

      expect(persona.refund()).toBeNull();
      expect(persona.escalate()).toBeNull();
      expect(persona.timeout()).toBeNull();
      expect(expandAll()).not.toBeChecked();
    });

    it("opens the groups on a later page of handed-over calls too", async () => {
      const user = userEvent.setup();
      useRunCalls.mockImplementation((_executionId, opts = {}) => {
        const tasks = opts.page === 2 ? [TASKS[2]] : [TASKS[0], TASKS[1]];
        return {
          tasks,
          columns: COLUMNS,
          groups: groupsFor(tasks, opts.groupBy),
          facets: FACETS,
          statusCounts: STATUS_COUNTS,
          count: 51,
          totalPages: 2,
          isLoading: false,
        };
      });
      renderTable({ initialFilters: { callExecutionId: ["t1", "t2", "t3"] } });
      expect(persona.refund()).toBeInTheDocument();

      await user.click(screen.getByRole("button", { name: "Go to page 2" }));

      expect(persona.timeout()).toBeInTheDocument();
    });
  });

  it("scopes to handed-over calls until the affected-calls chip is dismissed", async () => {
    const user = userEvent.setup();
    const { container } = renderTable({
      initialFilters: { callExecutionId: ["t1", "t2"] },
    });

    expect(useRunCalls).toHaveBeenLastCalledWith(
      "ex1",
      expect.objectContaining({ filters: { call_execution_id: ["t1", "t2"] } }),
    );
    expect(screen.getByText("2 affected calls")).toBeInTheDocument();
    // The Filter button counts only the panel's own filters.
    expect(screen.getByRole("button", { name: "Filter" })).toBeInTheDocument();

    await user.click(container.querySelector(".MuiChip-deleteIcon"));

    expect(screen.queryByText("2 affected calls")).toBeNull();
    expect(useRunCalls).toHaveBeenLastCalledWith(
      "ex1",
      expect.objectContaining({ filters: {} }),
    );
  });

  it("keeps the affected-calls scope while a status chip narrows within it", async () => {
    const user = userEvent.setup();
    renderTable({ initialFilters: { callExecutionId: ["t1", "t2"] } });

    await user.click(screen.getByRole("button", { name: "Failed" }));

    expect(useRunCalls).toHaveBeenLastCalledWith(
      "ex1",
      expect.objectContaining({
        filters: { call_execution_id: ["t1", "t2"], status: ["failed"] },
      }),
    );
  });

  it("sends Is not filters to the server", () => {
    renderTable({
      initialFilters: {
        goal_not: ["Refund a double charge"],
        subGoal_not: ["Refund created"],
        status_not: ["failed"],
      },
    });

    expect(useRunCalls).toHaveBeenLastCalledWith(
      "ex1",
      expect.objectContaining({
        filters: {
          goal_not: ["Refund a double charge"],
          sub_goal_not: ["Refund created"],
          status_not: ["failed"],
        },
      }),
    );
  });

  it("counts the status chips from the server's status counts", () => {
    const base = useRunCalls.getMockImplementation();
    useRunCalls.mockImplementation((...args) => ({
      ...base(...args),
      statusCounts: { passed: 2, failed: 7 },
    }));
    renderTable();

    expect(
      within(screen.getByRole("button", { name: "Failed" })).getByText("7"),
    ).toBeInTheDocument();
    expect(
      within(screen.getByRole("button", { name: "All" })).getByText("9"),
    ).toBeInTheDocument();
    // A status with no calls has no chip.
    expect(screen.queryByRole("button", { name: "Queued" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Error" })).toBeNull();
  });

  it("keeps the selected status chip, pressed, when it has no calls", () => {
    const base = useRunCalls.getMockImplementation();
    useRunCalls.mockImplementation((...args) => ({
      ...base(...args),
      statusCounts: { passed: 2 },
    }));
    renderTable({ initialFilters: { status: ["failed"] } });

    const failed = screen.getByRole("button", { name: "Failed" });
    expect(failed).toHaveAttribute("aria-pressed", "true");
    expect(within(failed).getByText("0")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Error" })).toBeNull();
  });

  // Before the first response there are no counts or eval columns, so the
  // status chips, the Columns count and the rows all wait as placeholders
  // instead of showing every status at 0 and then swapping.
  it("holds the status chips, columns and rows as placeholders until the first load", () => {
    const base = useRunCalls.getMockImplementation();
    useRunCalls.mockImplementation((...args) => ({
      ...base(...args),
      tasks: [],
      groups: [],
      statusCounts: {},
      isLoading: true,
      isFirstLoad: true,
    }));
    renderTable();

    expect(
      screen.getByRole("status", { name: "Loading calls" }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("group", { name: "Filter by status" }),
    ).toBeNull();
    expect(screen.queryByRole("button", { name: /Columns/ })).toBeNull();
    expect(screen.queryByText("Loading calls…")).toBeNull();
  });

  it("keeps the status chips through a reload after the first load", () => {
    const base = useRunCalls.getMockImplementation();
    useRunCalls.mockImplementation((...args) => ({
      ...base(...args),
      tasks: [],
      groups: [],
      isLoading: true,
      isFirstLoad: false,
    }));
    renderTable();

    expect(
      screen.getByRole("group", { name: "Filter by status" }),
    ).toBeInTheDocument();
    expect(screen.getByLabelText("Loading scenarios")).toBeInTheDocument();
    expect(screen.queryByRole("status", { name: "Loading calls" })).toBeNull();
  });

  it("lets a status chip replace the panel's status filter", async () => {
    const user = userEvent.setup();
    renderTable({
      initialFilters: {
        goal: ["Refund a double charge"],
        status_not: ["passed"],
      },
    });

    await user.click(screen.getByRole("button", { name: "Error" }));
    expect(useRunCalls).toHaveBeenLastCalledWith(
      "ex1",
      expect.objectContaining({
        filters: { goal: ["Refund a double charge"], status: ["error"] },
      }),
    );

    await user.click(screen.getByRole("button", { name: "All" }));
    expect(useRunCalls).toHaveBeenLastCalledWith(
      "ex1",
      expect.objectContaining({
        filters: { goal: ["Refund a double charge"] },
      }),
    );
  });

  it.each([
    [{ status: ["failed"] }, "Failed"],
    [{}, "All"],
    [{ status: ["failed", "error"] }, null],
    [{ status_not: ["failed"] }, null],
  ])("lights the chip that alone describes %j", (initialFilters, lit) => {
    renderTable({ initialFilters });

    const pressed = ["All", "Failed", "Error", "Passed"].filter(
      (name) =>
        screen.getByRole("button", { name }).getAttribute("aria-pressed") ===
        "true",
    );
    expect(pressed).toEqual(lit ? [lit] : []);
  });

  it("counts a chip's status in the Filter badge and shows it in the panel", async () => {
    const user = userEvent.setup();
    renderTable();

    await user.click(screen.getByRole("button", { name: "Failed" }));
    const filterButton = screen.getByRole("button", { name: /Filter/ });
    expect(filterButton).toHaveTextContent("1");

    await user.click(filterButton);
    const [fieldPicker] = screen.getAllByRole("combobox");
    expect(fieldPicker).toHaveTextContent("Status");
  });

  it("exposes later server pages for runs with more than 100 trials", async () => {
    const user = userEvent.setup();
    const finalTrial = {
      ...TASKS[0],
      id: "trial-200",
      goal: "Scenario 200",
      scenario: "Scenario 200 · Trial 20",
    };
    useRunCalls.mockImplementation((_executionId, opts = {}) => {
      const tasks = opts.page === 2 ? [finalTrial] : TASKS;
      return {
        tasks,
        columns: COLUMNS,
        groups: groupsFor(tasks, opts.groupBy),
        facets: FACETS,
        statusCounts: STATUS_COUNTS,
        count: 200,
        totalPages: 2,
        isLoading: false,
      };
    });
    renderTable();
    expect(screen.getByText("Showing 1–50 of 200")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Go to page 2" }));

    expect(screen.getByText("Scenario 200")).toBeInTheDocument();
    expect(useRunCalls).toHaveBeenLastCalledWith(
      "ex1",
      expect.objectContaining({ page: 2, limit: 50 }),
    );
    // Same pager as the Scenarios tab: the range on the left, rounded pages.
    expect(screen.getByText("Showing 51–100 of 200")).toBeInTheDocument();
  });

  it("opens a new page at the top of the table's own scroll box", async () => {
    const user = userEvent.setup();
    useRunCalls.mockImplementation((_executionId, opts = {}) => ({
      tasks: TASKS,
      columns: COLUMNS,
      groups: groupsFor(TASKS, opts.groupBy),
      facets: FACETS,
      statusCounts: STATUS_COUNTS,
      count: 200,
      totalPages: 2,
      isLoading: false,
    }));
    const scrollTo = vi.fn();
    const original = Element.prototype.scrollTo;
    Element.prototype.scrollTo = scrollTo;
    try {
      renderTable();
      await user.click(screen.getByRole("button", { name: "Go to page 2" }));

      expect(scrollTo).toHaveBeenCalledWith({ top: 0 });
      // The box holding the table, not the card around it.
      const scrolled = scrollTo.mock.contexts.at(-1);
      expect(scrolled.querySelector(":scope > table")).not.toBeNull();
    } finally {
      Element.prototype.scrollTo = original;
    }
  });

  it("applies column picker choices to the rendered table", async () => {
    const user = userEvent.setup();
    renderTable();

    expect(
      screen.getByRole("columnheader", { name: "Latency" }),
    ).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /Columns/ }));
    await user.click(screen.getByRole("menuitem", { name: "Latency" }));

    expect(screen.queryByRole("columnheader", { name: "Latency" })).toBeNull();
  });

  describe("evaluation columns in the picker", () => {
    const withEvals = () => {
      const impl = useRunCalls.getMockImplementation();
      useRunCalls.mockImplementation((...args) => ({
        ...impl(...args),
        columns: [
          { key: "eval-1", label: "Tone", group: "Evaluations" },
          { key: "eval-2", label: "Fact checker", group: "Evaluations" },
        ],
      }));
    };
    const openPicker = (user) =>
      user.click(screen.getByRole("button", { name: /Columns/ }));

    it("offers each of the run's evaluations, not one Evaluations toggle", async () => {
      const user = userEvent.setup();
      withEvals();
      renderTable();
      await openPicker(user);

      expect(
        screen.getByRole("menuitem", { name: "Tone" }),
      ).toBeInTheDocument();
      expect(
        screen.getByRole("menuitem", { name: "Fact checker" }),
      ).toBeInTheDocument();
      expect(
        screen.queryByRole("menuitem", { name: "Evaluations" }),
      ).toBeNull();
    });

    it("hides only the unticked evaluation's column, and Reset brings it back", async () => {
      const user = userEvent.setup();
      withEvals();
      renderTable();
      await openPicker(user);
      await user.click(screen.getByRole("menuitem", { name: "Tone" }));
      // The open menu hides the table from the accessibility tree.
      await user.keyboard("{Escape}");

      expect(screen.queryByRole("columnheader", { name: "Tone" })).toBeNull();
      expect(
        screen.getByRole("columnheader", { name: "Fact checker" }),
      ).toBeInTheDocument();

      await openPicker(user);
      await user.click(
        screen.getByRole("menuitem", { name: "Reset to defaults" }),
      );
      await user.keyboard("{Escape}");
      expect(
        screen.getByRole("columnheader", { name: "Tone" }),
      ).toBeInTheDocument();
    });

    it("has no Evaluations section when the run has no evaluations", async () => {
      const user = userEvent.setup();
      const impl = useRunCalls.getMockImplementation();
      useRunCalls.mockImplementation((...args) => ({
        ...impl(...args),
        columns: [],
      }));
      renderTable();
      await openPicker(user);

      expect(screen.queryByText("Evaluations")).toBeNull();
    });

    it("caps the menu's height so a long evaluation list scrolls", async () => {
      const user = userEvent.setup();
      withEvals();
      renderTable();
      await openPicker(user);

      const paper = screen.getByRole("menu").closest(".MuiPaper-root");
      expect(window.getComputedStyle(paper).maxHeight).toBe("420px");
    });

    it("keeps a long evaluation name on one line inside a capped width", async () => {
      const user = userEvent.setup();
      withEvals();
      renderTable();
      await openPicker(user);

      const paper = screen.getByRole("menu").closest(".MuiPaper-root");
      expect(window.getComputedStyle(paper).maxWidth).toBe("320px");
      const label = within(screen.getByRole("menu")).getByText("Fact checker");
      expect(window.getComputedStyle(label).whiteSpace).toBe("nowrap");
      expect(window.getComputedStyle(label).textOverflow).toBe("ellipsis");
    });

    it("counts the evaluations in the Columns total", async () => {
      const user = userEvent.setup();
      withEvals();
      renderTable();
      const button = screen.getByRole("button", { name: /Columns/ });
      const shownCount = () => Number(button.textContent.match(/(\d+)\//)[1]);
      const before = shownCount();
      expect(button).toHaveTextContent(`/${TRACE_COLUMNS.length + 2}`);

      await openPicker(user);
      await user.click(screen.getByRole("menuitem", { name: "Tone" }));
      expect(shownCount()).toBe(before - 1);
    });

    it("keeps the evaluation entries and total while the next page loads", async () => {
      const user = userEvent.setup();
      withEvals();
      const impl = useRunCalls.getMockImplementation();
      useRunCalls.mockImplementation((id, opts = {}) =>
        opts.filters?.status
          ? { ...impl(id, opts), columns: [], isLoading: true }
          : impl(id, opts),
      );
      renderTable();
      const button = screen.getByRole("button", { name: /Columns/ });
      const before = button.textContent;
      await user.click(screen.getByRole("button", { name: /Failed/ }));

      expect(button.textContent).toBe(before);
      await openPicker(user);
      expect(
        screen.getByRole("menuitem", { name: "Fact checker" }),
      ).toBeInTheDocument();
    });

    it("shows an evaluation the run adds later, ticked, and keeps a hidden one hidden", async () => {
      const user = userEvent.setup();
      const impl = useRunCalls.getMockImplementation();
      let columns = [{ key: "eval-1", label: "Tone", group: "Evaluations" }];
      useRunCalls.mockImplementation((...args) => ({
        ...impl(...args),
        columns,
      }));
      const { rerender } = renderTable();
      await openPicker(user);
      await user.click(screen.getByRole("menuitem", { name: "Tone" }));
      await user.keyboard("{Escape}");

      columns = [
        { key: "eval-1", label: "Tone", group: "Evaluations" },
        { key: "eval-2", label: "Fact checker", group: "Evaluations" },
      ];
      rerender(<RunTraceTable executionId="ex1" onOpenCall={vi.fn()} />);

      expect(
        screen.getByRole("columnheader", { name: "Fact checker" }),
      ).toBeInTheDocument();
      expect(screen.queryByRole("columnheader", { name: "Tone" })).toBeNull();
      await openPicker(user);
      const checkbox = (name) =>
        within(screen.getByRole("menuitem", { name })).getByRole("checkbox");
      expect(checkbox("Fact checker")).toBeChecked();
      expect(checkbox("Tone")).not.toBeChecked();
    });

    describe("the full name on hover", () => {
      const LONG = "Checks every fact the agent states against the policy";

      beforeEach(() => {
        vi.stubGlobal(
          "ResizeObserver",
          class {
            observe() {}
            disconnect() {}
          },
        );
        // jsdom lays nothing out: report the long name as overflowing its box.
        ["scrollWidth", "clientWidth"].forEach((prop) => {
          Object.defineProperty(HTMLElement.prototype, prop, {
            configurable: true,
            get() {
              const cut = this.textContent === LONG;
              return prop === "scrollWidth" && cut ? 400 : 200;
            },
          });
        });
      });

      afterEach(() => {
        vi.unstubAllGlobals();
        ["scrollWidth", "clientWidth"].forEach((prop) => {
          delete HTMLElement.prototype[prop];
        });
      });

      const withNames = () => {
        const impl = useRunCalls.getMockImplementation();
        useRunCalls.mockImplementation((...args) => ({
          ...impl(...args),
          columns: [
            { key: "eval-1", label: "Tone", group: "Evaluations" },
            { key: "eval-2", label: LONG, group: "Evaluations" },
          ],
        }));
      };

      it("shows a tooltip on a name cut off with an ellipsis", async () => {
        const user = userEvent.setup();
        withNames();
        renderTable();
        await openPicker(user);
        await user.hover(within(screen.getByRole("menu")).getByText(LONG));

        expect(await screen.findByRole("tooltip")).toHaveTextContent(LONG);
      });

      it("shows no tooltip on a name that fits", async () => {
        const user = userEvent.setup();
        withNames();
        renderTable();
        await openPicker(user);
        await user.hover(within(screen.getByRole("menu")).getByText("Tone"));

        await new Promise((r) => setTimeout(r, 300));
        expect(screen.queryByRole("tooltip")).toBeNull();
      });
    });
  });

  describe("voice-only metrics on a chat run", () => {
    const withRun = (agentType, simulationCallType) => {
      const impl = useRunCalls.getMockImplementation();
      useRunCalls.mockImplementation((...args) => {
        const result = impl(...args);
        return {
          ...result,
          agentType,
          tasks: result.tasks.map((t) => ({ ...t, simulationCallType })),
          groups: result.groups.map((g) => ({
            ...g,
            rows: g.rows.map((t) => ({ ...t, simulationCallType })),
          })),
        };
      });
    };
    const VOICE_ONLY = [
      "AI interruptions",
      "Stop latency",
      "Background noise",
    ];
    const headers = () =>
      VOICE_ONLY.map((name) => screen.queryByRole("columnheader", { name }));
    const pickerItems = async (user) => {
      await user.click(screen.getByRole("button", { name: /Columns/ }));
      return VOICE_ONLY.map((name) => screen.queryByRole("menuitem", { name }));
    };

    it("shows the columns and picker entries on a voice run", async () => {
      const user = userEvent.setup();
      withRun("voice", "voice");
      renderTable();
      headers().forEach((h) => expect(h).toBeInTheDocument());
      (await pickerItems(user)).forEach((item) =>
        expect(item).toBeInTheDocument(),
      );
    });

    it("hides the columns and picker entries on a chat run", async () => {
      const user = userEvent.setup();
      withRun("text", "text");
      renderTable();
      headers().forEach((h) => expect(h).toBeNull());
      expect(screen.getByRole("button", { name: /Columns/ })).toHaveTextContent(
        `/${TRACE_COLUMNS.length - VOICE_ONLY_COLUMNS.size + COLUMNS.length}`,
      );
      (await pickerItems(user)).forEach((item) => expect(item).toBeNull());
    });

    it("falls back to the calls when the run has no agent type", () => {
      withRun(null, "text");
      renderTable();
      headers().forEach((h) => expect(h).toBeNull());
    });

    it("keeps the column when the run's type and calls are unknown", () => {
      withRun(null, undefined);
      renderTable();
      headers().forEach((h) => expect(h).toBeInTheDocument());
    });
  });

  it("re-buckets the rows when the group-by axis changes to Status", async () => {
    const user = userEvent.setup();
    renderTable();

    await user.click(screen.getByRole("button", { name: /Group by/ }));
    await user.click(screen.getByRole("menuitem", { name: "Status" }));

    expect(useRunCalls).toHaveBeenLastCalledWith(
      "ex1",
      expect.objectContaining({ groupBy: "status" }),
    );

    expect(screen.getAllByText("Passed")).not.toHaveLength(0);
    expect(screen.getAllByText("Failed")).not.toHaveLength(0);
    expect(screen.getAllByText("Error")).not.toHaveLength(0);
  });

  it("offers the Scenarios tab's axes plus Status and requests the chosen one", async () => {
    const user = userEvent.setup();
    renderTable();

    expect(useRunCalls).toHaveBeenLastCalledWith(
      "ex1",
      expect.objectContaining({ groupBy: "goal" }),
    );
    await user.click(screen.getByRole("button", { name: /Group by/ }));
    expect(
      screen.getAllByRole("menuitem").map((item) => item.textContent),
    ).toEqual([
      "Use case",
      "Sub-goal",
      "Accent",
      "Age",
      "Attack",
      "Task",
      "Status",
      "No grouping",
    ]);
    await user.click(screen.getByRole("menuitem", { name: "Task" }));

    expect(useRunCalls).toHaveBeenLastCalledWith(
      "ex1",
      expect.objectContaining({ groupBy: "task" }),
    );
  });

  it("lists every call flat, without group rows, under No grouping", async () => {
    const user = userEvent.setup();
    renderTable();
    await user.click(screen.getByRole("button", { name: /Group by/ }));
    await user.click(screen.getByRole("menuitem", { name: "No grouping" }));

    expect(useRunCalls).toHaveBeenLastCalledWith(
      "ex1",
      expect.objectContaining({ groupBy: "" }),
    );
    expect(screen.queryByText(/Expand all|Collapse all/)).toBeNull();
    TASKS.forEach((task) => {
      expect(screen.getAllByText(task.scenario).length).toBeGreaterThan(0);
    });
  });

  it("has no AI filter box — it isn't wired for run calls", async () => {
    const user = userEvent.setup();
    renderTable();

    await user.click(screen.getByRole("button", { name: /Filter/ }));

    expect(screen.getByRole("tab", { name: "Basic" })).toBeInTheDocument();
    expect(screen.queryByPlaceholderText(/Ask AI/)).toBeNull();
  });

  it("offers the Scenarios tab's filters that have values", async () => {
    const user = userEvent.setup();
    renderTable();

    await user.click(screen.getByRole("button", { name: /Filter/ }));

    const [fieldPicker] = screen.getAllByRole("combobox");
    await user.click(fieldPicker);
    expect(
      screen.getAllByRole("option").map((option) => option.textContent),
    ).toEqual(["Scenario", "Use case", "Situation", "Sub-goal", "Status"]);
    // No persona or coverage facet here, so those fields stay hidden.
    expect(screen.queryByRole("option", { name: "Name" })).toBeNull();
    expect(screen.queryByRole("option", { name: "Persona" })).toBeNull();
  });

  it("shows an empty state instead of a table when there are no calls", () => {
    useRunCalls.mockReturnValue({
      tasks: [],
      columns: [],
      groups: [],
      facets: {},
      count: 0,
      totalPages: 1,
      isLoading: false,
    });
    renderTable();
    expect(
      screen.getByText(/No scenarios match that filter/),
    ).toBeInTheDocument();
    // Nothing to clear.
    expect(screen.queryByRole("button", { name: "Clear filter" })).toBeNull();
  });

  it("shows an error state, not the empty filter state, when the calls request fails", () => {
    useRunCalls.mockReturnValue({
      tasks: [],
      columns: [],
      groups: [],
      facets: {},
      count: 0,
      totalPages: 1,
      isLoading: false,
      error: new Error("boom"),
    });
    const onLoadErrorChange = vi.fn();
    const { unmount } = renderTable({ onLoadErrorChange });
    expect(screen.getByText(/Couldn't load calls/i)).toBeInTheDocument();
    expect(screen.queryByText(/No scenarios match that filter/)).toBeNull();
    // The run header reads this table's response, so it hears the failure too.
    expect(onLoadErrorChange).toHaveBeenLastCalledWith(
      expect.objectContaining({ message: "boom" }),
    );
    unmount();
    expect(onLoadErrorChange).toHaveBeenLastCalledWith(null);
  });

  it("asks for the calls again from Try again and shows it is retrying until the answer", async () => {
    const user = userEvent.setup();
    let answer;
    const refetch = vi.fn(
      () =>
        new Promise((resolve) => {
          answer = resolve;
        }),
    );
    useRunCalls.mockReturnValue({
      tasks: [],
      columns: [],
      groups: [],
      facets: {},
      count: 0,
      totalPages: 1,
      isLoading: false,
      error: new Error("Not found"),
      refetch,
    });
    renderTable();

    await user.click(screen.getByRole("button", { name: "Try again" }));
    expect(refetch).toHaveBeenCalledTimes(1);
    expect(screen.getByRole("button", { name: "Retrying…" })).toBeDisabled();

    await act(async () => answer());
    expect(screen.getByRole("button", { name: "Try again" })).toBeEnabled();
  });

  it("adds no column menu without eval actions", () => {
    renderTable();
    expect(
      screen.queryByRole("button", { name: "Actions for Tone" }),
    ).toBeNull();
    expect(screen.queryByTestId("eval-actions")).toBeNull();
  });

  it("opens the eval column's menu for that column, with the run page's actions", async () => {
    const user = userEvent.setup();
    const onRerun = vi.fn();
    const onEdit = vi.fn();
    renderTable({
      evalActions: {
        runTestId: "rt1",
        canRun: true,
        grading: false,
        rerunPending: true,
        onRerun,
        onEdit,
      },
    });
    expect(screen.getByText("eval-actions:-:rt1:true")).toBeInTheDocument();

    const button = screen.getByRole("button", { name: "Actions for Tone" });
    expect(button.closest("th")).toHaveTextContent("Tone");
    await user.click(button);
    expect(
      screen.getByText("eval-actions:eval-1:rt1:true"),
    ).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "menu re-run" }));
    expect(onRerun).toHaveBeenCalledWith([{ id: "eval-1" }]);
    await user.click(screen.getByRole("button", { name: "menu edit" }));
    expect(onEdit).toHaveBeenCalledWith({ id: "eval-1" });
  });

  it("preserves run-wide scenario result chip counts across pages under finishedOnly by subtracting dropped rows", () => {
    useRunCalls.mockReturnValue({
      tasks: [
        { ...TASKS[0], id: "c1", status: "passed", scenarioResult: "passed" },
        { ...TASKS[1], id: "c2", status: "failed", scenarioResult: "failed" },
        { ...TASKS[2], id: "c3", status: "cancelled", scenarioResult: "not_scored" },
      ],
      columns: COLUMNS,
      groups: [],
      facets: {},
      count: 83,
      totalPages: 2,
      statusCounts: { passed: 60, failed: 12, inconclusive: 11 },
      scenarioStatusCounts: {
        passed: 60,
        failed: 12,
        flaky: 3,
        not_scored: 8,
        running: 5,
      },
      isLoading: false,
      error: null,
    });

    renderTable({
      finishedOnly: true,
      liveTrials: [
        { call_execution_id: "c1", state: "done" },
        { call_execution_id: "c2", state: "done" },
        { call_execution_id: "c3", state: "interrupted" },
      ],
    });

    expect(screen.getByRole("button", { name: "Passed" })).toHaveTextContent(
      "60",
    );
    expect(screen.getByRole("button", { name: "Failed" })).toHaveTextContent(
      "12",
    );
    expect(screen.getByRole("button", { name: "Flaky" })).toHaveTextContent(
      "3",
    );
    expect(
      screen.getByRole("button", { name: "Not scored" }),
    ).toHaveTextContent("7");
  });
});
