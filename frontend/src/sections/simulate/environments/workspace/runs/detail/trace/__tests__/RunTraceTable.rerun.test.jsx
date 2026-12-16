import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, waitFor } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";

const useCapabilities = vi.fn();
vi.mock("src/hooks/useCapabilities", async (orig) => ({
  ...(await orig()),
  useCapabilities: () => useCapabilities(),
}));
const useRunCalls = vi.fn();
vi.mock("src/api/simulate-environments/runDetail", () => ({
  useRunCalls: (...args) => useRunCalls(...args),
}));
const listMatchingCalls = vi.fn();
vi.mock("src/api/simulate-environments/rerunScenarios", async (orig) => ({
  ...(await orig()),
  listMatchingCalls: (...args) => listMatchingCalls(...args),
}));
// The calls "select all matching" reads, one per scenario key.
const matching = (...keys) =>
  keys.map((key, index) => ({ id: `m${index}`, sourceScenarioKey: key }));

const { default: RunTraceTable } = await import("../RunTraceTable");

// Two scenarios run three times each, plus one call the harness never tagged.
const task = (id, key, trial, status = "passed") => ({
  id,
  scenario: key ? `${key} · Trial ${trial}` : "Untagged call",
  goal: "Refunds",
  subGoalResults: [],
  persona: "Caller",
  personaDetails: null,
  status,
  critical: false,
  csat: null,
  turns: null,
  latencyMs: null,
  tokens: null,
  durationMs: null,
  evalResults: [],
  sourceScenarioKey: key,
  trialIndex: trial,
});
const TASKS = [
  task("r1", "refund", 1),
  task("r2", "refund", 2, "failed"),
  task("r3", "refund", 3),
  task("e1", "escalate", 1, "failed"),
  task("e2", "escalate", 2),
  task("e3", "escalate", 3),
  task("u1", null, null),
];

let total = TASKS.length;
beforeEach(() => {
  total = TASKS.length;
  listMatchingCalls.mockReset();
  useCapabilities.mockReturnValue({ data: {} });
  useRunCalls.mockImplementation((_id, opts = {}) => {
    const status = opts.filters?.status?.[0];
    const tasks = TASKS.filter((t) => !status || t.status === status);
    return {
      tasks,
      columns: [],
      groups: [
        {
          label: "Refunds",
          rows: tasks,
          count: tasks.length,
          measured: tasks.length,
          passed: 0,
          agg: { evals: {} },
        },
      ],
      facets: {
        status: [
          { value: "passed", count: 4 },
          { value: "failed", count: 2 },
        ],
      },
      statusCounts: { passed: 4, failed: 2 },
      count: status ? tasks.length : total,
      totalPages: !status && total > tasks.length ? 3 : 1,
      isLoading: false,
    };
  });
});

const renderTable = (props = {}) => {
  const onOpenCall = vi.fn();
  const onRerunScenarios = vi.fn();
  const utils = render(
    <RunTraceTable
      executionId="ex1"
      onOpenCall={onOpenCall}
      onRerunScenarios={onRerunScenarios}
      runTrials={3}
      {...props}
    />,
  );
  return { ...utils, onOpenCall, onRerunScenarios };
};

// The table opens grouped and folded; open the group so the rows show.
const openRows = async (user) =>
  user.click(screen.getByRole("checkbox", { name: /Expand all/ }));
const rowBox = (name) =>
  screen.getByRole("checkbox", { name: `Select ${name}` });
const pageBox = () =>
  screen.getByRole("checkbox", { name: "Select all calls on this page" });
const groupBox = (label) =>
  screen.getByRole("checkbox", { name: `Select calls in ${label}` });
// The page's calls split into groups, each `count` long in the whole run.
const mockGroups = (groups) =>
  useRunCalls.mockImplementation(() => {
    const tasks = groups.flatMap((g) => g.rows);
    return {
      tasks,
      columns: [],
      groups: groups.map((g) => ({
        measured: g.rows.length,
        passed: 0,
        agg: { evals: {} },
        count: g.rows.length,
        ...g,
      })),
      facets: {},
      count: tasks.length,
      totalPages: 1,
      isLoading: false,
    };
  });

describe("RunTraceTable — selecting calls to re-run", () => {
  it("keeps every checkbox pinned to the left edge while the table scrolls sideways", async () => {
    const user = userEvent.setup();
    renderTable();
    await openRows(user);

    const cells = [
      pageBox(),
      groupBox("Refunds"),
      rowBox("refund · Trial 1"),
    ].map((box) => box.closest("th, td"));
    cells.forEach((cell) => {
      expect(getComputedStyle(cell).position).toBe("sticky");
      expect(getComputedStyle(cell).left).toBe("0px");
    });
  });

  it("ticks a call without opening it", async () => {
    const user = userEvent.setup();
    const { onOpenCall } = renderTable();
    await openRows(user);

    await user.click(rowBox("refund · Trial 1"));

    expect(rowBox("refund · Trial 1")).toBeChecked();
    expect(onOpenCall).not.toHaveBeenCalled();
  });

  it("opens a call on row click and leaves its tick alone", async () => {
    const user = userEvent.setup();
    const { onOpenCall } = renderTable();
    await openRows(user);
    await user.click(rowBox("refund · Trial 1"));

    // The name shows in the details and Scenario columns; either opens it.
    await user.click(screen.getAllByText("refund · Trial 1")[0]);

    expect(onOpenCall).toHaveBeenCalledWith(
      expect.objectContaining({ id: "r1" }),
    );
    expect(rowBox("refund · Trial 1")).toBeChecked();
  });

  it("never ticks a trial's siblings for the user", async () => {
    const user = userEvent.setup();
    renderTable();
    await openRows(user);

    await user.click(rowBox("refund · Trial 1"));

    expect(rowBox("refund · Trial 2")).not.toBeChecked();
    expect(rowBox("refund · Trial 3")).not.toBeChecked();
  });

  it("tells the run page it has calls to tick", () => {
    const onTickableChange = vi.fn();
    renderTable({ onTickableChange });

    expect(onTickableChange).toHaveBeenLastCalledWith(true);
  });

  it("tells the run page when none of its calls can be ticked", () => {
    const untagged = [task("u1", null, null), task("u2", null, null)];
    useRunCalls.mockImplementation(() => ({
      tasks: untagged,
      columns: [],
      groups: [],
      facets: {},
      count: untagged.length,
      totalPages: 1,
      isLoading: false,
    }));
    const onTickableChange = vi.fn();
    renderTable({ onTickableChange });

    expect(onTickableChange).toHaveBeenLastCalledWith(false);
  });

  it("shows no checkbox column for a run with no call to tick, even once filtered", async () => {
    const user = userEvent.setup();
    const untagged = [task("u1", null, null), task("u2", null, null, "failed")];
    useRunCalls.mockImplementation((_id, opts = {}) => {
      const status = opts.filters?.status?.[0];
      const tasks = untagged.filter((t) => !status || t.status === status);
      return {
        tasks,
        columns: [],
        groups: [
          {
            label: "Refunds",
            rows: tasks,
            count: tasks.length,
            measured: tasks.length,
            passed: 0,
            agg: { evals: {} },
          },
        ],
        facets: {
          status: [
            { value: "passed", count: 1 },
            { value: "failed", count: 1 },
          ],
        },
        statusCounts: { passed: 1, failed: 1 },
        count: tasks.length,
        totalPages: 1,
        isLoading: false,
      };
    });
    renderTable();
    await openRows(user);

    expect(
      screen.queryByRole("checkbox", { name: "Select all calls on this page" }),
    ).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /Failed/ }));
    expect(
      screen.queryByRole("checkbox", { name: "Select all calls on this page" }),
    ).not.toBeInTheDocument();
  });

  it("says nothing while a filter decides which calls show", () => {
    useRunCalls.mockImplementation(() => ({
      tasks: [],
      columns: [],
      groups: [],
      facets: {},
      count: 0,
      totalPages: 1,
      isLoading: false,
    }));
    const onTickableChange = vi.fn();
    renderTable({ onTickableChange, initialFilters: { status: ["failed"] } });

    expect(onTickableChange).not.toHaveBeenCalled();
  });

  it("says nothing while the calls are still loading", () => {
    useRunCalls.mockImplementation(() => ({
      tasks: [],
      columns: [],
      groups: [],
      facets: {},
      count: 0,
      totalPages: 1,
      isLoading: true,
    }));
    const onTickableChange = vi.fn();
    renderTable({ onTickableChange });

    expect(onTickableChange).not.toHaveBeenCalled();
  });

  it("gives a call without a scenario no checkbox", async () => {
    const user = userEvent.setup();
    renderTable();
    await openRows(user);

    expect(screen.getAllByText("Untagged call").length).toBeGreaterThan(0);
    expect(
      screen.queryByRole("checkbox", { name: "Select Untagged call" }),
    ).not.toBeInTheDocument();
  });

  it("counts calls and the scenarios behind them", async () => {
    const user = userEvent.setup();
    renderTable();
    await openRows(user);

    await user.click(rowBox("refund · Trial 1"));
    await user.click(rowBox("refund · Trial 2"));
    await user.click(rowBox("escalate · Trial 1"));

    expect(
      screen.getByText("3 calls selected · 2 scenarios"),
    ).toBeInTheDocument();
  });

  it("selects only this page from the header checkbox", async () => {
    const user = userEvent.setup();
    total = 120;
    renderTable();
    await openRows(user);

    await user.click(pageBox());

    expect(rowBox("escalate · Trial 3")).toBeChecked();
    expect(
      screen.getByText("6 calls selected · 2 scenarios"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("All 6 scenarios on this page are selected."),
    ).toBeInTheDocument();
  });

  it("selects every matching call from the banner, and leaves out the ones unticked after", async () => {
    const user = userEvent.setup();
    total = 120;
    renderTable();
    await openRows(user);
    await user.click(pageBox());

    await user.click(
      screen.getByRole("button", { name: "Select all 120 matching scenarios" }),
    );
    expect(
      screen.getByText("All 120 matching scenarios are selected."),
    ).toBeInTheDocument();

    await user.click(rowBox("refund · Trial 2"));
    expect(rowBox("refund · Trial 2")).not.toBeChecked();
    expect(
      screen.getByText(
        "All 120 matching scenarios are selected except 1 you unticked.",
      ),
    ).toBeInTheDocument();
    expect(screen.getByText("119 calls selected")).toBeInTheDocument();
  });

  it("offers every matching call only when another page holds more", async () => {
    // One page: the untagged call makes the count larger than the page's
    // selectable calls, but there is nothing more to select.
    const user = userEvent.setup();
    renderTable();
    await openRows(user);

    await user.click(pageBox());

    expect(
      screen.getByText("6 calls selected · 2 scenarios"),
    ).toBeInTheDocument();
    expect(screen.queryByText(/matching scenarios/)).not.toBeInTheDocument();
  });

  it("clears the selection when the status filter changes", async () => {
    const user = userEvent.setup();
    renderTable();
    await openRows(user);
    await user.click(rowBox("refund · Trial 1"));

    await user.click(screen.getByRole("button", { name: /Failed/ }));

    expect(screen.queryByText(/selected/)).not.toBeInTheDocument();
  });
});

describe("RunTraceTable — ticking a whole group", () => {
  it("ticks every call in a folded group without opening it", async () => {
    const user = userEvent.setup();
    renderTable();

    await user.click(groupBox("Refunds"));

    expect(groupBox("Refunds")).toBeChecked();
    expect(
      screen.getByText("6 calls selected · 2 scenarios"),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("checkbox", { name: "Select refund · Trial 1" }),
    ).not.toBeInTheDocument();
  });

  it("shows a group as partly ticked once folded", async () => {
    const user = userEvent.setup();
    renderTable();
    await openRows(user);
    await user.click(rowBox("refund · Trial 1"));
    await openRows(user);

    expect(groupBox("Refunds")).not.toBeChecked();
    expect(groupBox("Refunds")).toHaveAttribute("data-indeterminate", "true");
  });

  it("clears a group from its checkbox", async () => {
    const user = userEvent.setup();
    renderTable();

    await user.click(groupBox("Refunds"));
    await user.click(groupBox("Refunds"));

    expect(groupBox("Refunds")).not.toBeChecked();
    expect(screen.queryByText(/calls? selected/)).not.toBeInTheDocument();
  });

  it("ticks a group that goes on to another page once its calls here are", async () => {
    const user = userEvent.setup();
    mockGroups([{ label: "Refunds", rows: TASKS.slice(0, 3), count: 9 }]);
    renderTable();

    await user.click(groupBox("Refunds"));

    expect(
      screen.getByText("3 calls selected · 1 scenario"),
    ).toBeInTheDocument();
    expect(groupBox("Refunds")).toBeChecked();
    expect(groupBox("Refunds")).toHaveAttribute("data-indeterminate", "false");
  });

  it("clears a group that goes on to another page from its box", async () => {
    const user = userEvent.setup();
    mockGroups([{ label: "Refunds", rows: TASKS.slice(0, 3), count: 9 }]);
    renderTable();

    await user.click(groupBox("Refunds"));
    await user.click(groupBox("Refunds"));

    expect(screen.queryByText(/calls? selected/)).not.toBeInTheDocument();
    expect(groupBox("Refunds")).toHaveAttribute("data-indeterminate", "false");
  });

  it("leaves a group out of every matching call when unticked", async () => {
    const user = userEvent.setup();
    total = 120;
    renderTable();
    await openRows(user);
    await user.click(pageBox());
    await user.click(
      screen.getByRole("button", { name: "Select all 120 matching scenarios" }),
    );
    expect(groupBox("Refunds")).toBeChecked();

    await user.click(groupBox("Refunds"));

    expect(
      screen.getByText(
        "All 120 matching scenarios are selected except 6 you unticked.",
      ),
    ).toBeInTheDocument();
    expect(screen.getByText("114 calls selected")).toBeInTheDocument();
  });

  it("gives a group of untagged calls no checkbox", () => {
    mockGroups([
      { label: "Refunds", rows: TASKS.slice(0, 3) },
      {
        label: "Untagged",
        rows: [task("u1", null, null), task("u2", null, null)],
      },
    ]);
    renderTable();

    expect(groupBox("Refunds")).toBeInTheDocument();
    expect(
      screen.queryByRole("checkbox", { name: "Select calls in Untagged" }),
    ).not.toBeInTheDocument();
  });
});

describe("RunTraceTable — re-running as a new simulation", () => {
  const openMenu = async (user) =>
    user.click(screen.getByRole("button", { name: /^Re-run/ }));

  it("re-runs each selected scenario once, at this run's trials", async () => {
    const user = userEvent.setup();
    const { onRerunScenarios } = renderTable();
    await openRows(user);
    await user.click(rowBox("refund · Trial 1"));
    await user.click(rowBox("refund · Trial 3"));
    await user.click(rowBox("escalate · Trial 2"));

    await openMenu(user);
    expect(screen.getByText("Re-run 2 scenarios")).toBeInTheDocument();
    expect(screen.getByText("Repeats: 3")).toBeInTheDocument();
    expect(
      screen.getByText("2 scenarios × 3 repeats = 6 calls"),
    ).toBeInTheDocument();

    await user.click(
      screen.getByRole("menuitem", { name: /Run as a new simulation/ }),
    );
    expect(onRerunScenarios).toHaveBeenCalledWith(["refund", "escalate"], 3);
  });

  it("leaves trials to the run plan where a new simulation opens it", async () => {
    const user = userEvent.setup();
    const { onRerunScenarios } = renderTable({ trialsInPlan: true });
    await openRows(user);
    await user.click(rowBox("refund · Trial 1"));
    await openMenu(user);
    expect(screen.queryByText(/Repeats/)).toBeNull();
    await user.click(
      screen.getByRole("menuitem", { name: /Run as a new simulation/ }),
    );
    expect(onRerunScenarios).toHaveBeenCalledWith(["refund"], 3);
  });

  it("keeps the selection after starting, so a refused start can be tried again", async () => {
    const user = userEvent.setup();
    const { onRerunScenarios } = renderTable();
    await openRows(user);
    await user.click(rowBox("refund · Trial 1"));
    await openMenu(user);

    await user.click(
      screen.getByRole("menuitem", { name: /Run as a new simulation/ }),
    );

    expect(onRerunScenarios).toHaveBeenCalledTimes(1);
    expect(rowBox("refund · Trial 1")).toBeChecked();
    expect(screen.getByText("1 selected")).toBeInTheDocument();
  });

  it("re-runs the ticked calls inside this run, then clears the selection", async () => {
    const user = userEvent.setup();
    const onRerunInRun = vi.fn((_ids, { onSuccess }) => onSuccess());
    const { onRerunScenarios } = renderTable({ onRerunInRun });
    await openRows(user);
    await user.click(rowBox("refund · Trial 2"));
    await user.click(rowBox("escalate · Trial 1"));
    await openMenu(user);

    await user.click(
      screen.getByRole("menuitem", { name: /Re-run in this run/ }),
    );

    expect(onRerunInRun).toHaveBeenCalledWith(["r2", "e1"], {
      onSuccess: expect.any(Function),
    });
    expect(onRerunScenarios).not.toHaveBeenCalled();
    expect(rowBox("refund · Trial 2")).not.toBeChecked();
  });

  it("grades the ticked calls again inside this run, then clears the selection", async () => {
    const user = userEvent.setup();
    const onRerunInRun = vi.fn();
    const onRerunEvalsInRun = vi.fn((_ids, { onSuccess }) => onSuccess());
    const { onRerunScenarios } = renderTable({
      onRerunInRun,
      onRerunEvalsInRun,
    });
    await openRows(user);
    await user.click(rowBox("refund · Trial 2"));
    await user.click(rowBox("escalate · Trial 1"));
    await openMenu(user);

    await user.click(screen.getByRole("menuitem", { name: /Re-run evals/ }));

    expect(onRerunEvalsInRun).toHaveBeenCalledWith(["r2", "e1"], {
      onSuccess: expect.any(Function),
    });
    expect(onRerunInRun).not.toHaveBeenCalled();
    expect(onRerunScenarios).not.toHaveBeenCalled();
    expect(rowBox("refund · Trial 2")).not.toBeChecked();
  });

  it("keeps the ticks when the eval re-run is refused", async () => {
    const user = userEvent.setup();
    const onRerunEvalsInRun = vi.fn();
    renderTable({ onRerunEvalsInRun });
    await openRows(user);
    await user.click(rowBox("refund · Trial 2"));
    await openMenu(user);

    await user.click(screen.getByRole("menuitem", { name: /Re-run evals/ }));

    expect(onRerunEvalsInRun).toHaveBeenCalledWith(["r2"], {
      onSuccess: expect.any(Function),
    });
    expect(rowBox("refund · Trial 2")).toBeChecked();
  });

  it("offers no eval re-run when the page gives no way to grade again", async () => {
    const user = userEvent.setup();
    renderTable();
    await openRows(user);
    await user.click(rowBox("refund · Trial 2"));
    await openMenu(user);

    expect(screen.queryByRole("menuitem", { name: /Re-run evals/ })).toBeNull();
  });

  it("shows the latest scenario count when the menu is reopened mid-count", async () => {
    const user = userEvent.setup();
    total = 120;
    let finishFirst;
    listMatchingCalls
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            finishFirst = resolve;
          }),
      )
      .mockResolvedValueOnce(matching("refund", "escalate"));
    renderTable();
    await openRows(user);
    await user.click(pageBox());
    await user.click(
      screen.getByRole("button", { name: "Select all 120 matching scenarios" }),
    );

    await openMenu(user);
    expect(screen.getByText("Counting scenarios…")).toBeInTheDocument();
    await user.keyboard("{Escape}");
    await openMenu(user);
    expect(await screen.findByText("Re-run 2 scenarios")).toBeInTheDocument();

    finishFirst(matching("refund", "escalate", "timeout"));
    await new Promise((r) => setTimeout(r, 0));
    expect(screen.getByText("Re-run 2 scenarios")).toBeInTheDocument();
  });

  it("offers to try again when the scenarios can't be read", async () => {
    const user = userEvent.setup();
    total = 120;
    listMatchingCalls
      .mockRejectedValueOnce(new Error("Network Error"))
      .mockResolvedValueOnce(matching("refund", "escalate"));
    renderTable();
    await openRows(user);
    await user.click(pageBox());
    await user.click(
      screen.getByRole("button", { name: "Select all 120 matching scenarios" }),
    );

    await openMenu(user);
    expect(
      await screen.findByText("Couldn't read the selected scenarios"),
    ).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Try again" }));

    expect(await screen.findByText("Re-run 2 scenarios")).toBeInTheDocument();
    expect(listMatchingCalls).toHaveBeenCalledTimes(2);
  });

  it("sends the trials picked in the menu", async () => {
    const user = userEvent.setup();
    const { onRerunScenarios } = renderTable();
    await openRows(user);
    await user.click(rowBox("refund · Trial 1"));
    await openMenu(user);

    await user.click(screen.getByText("Repeats: 3"));
    await user.click(screen.getByText("1×"));
    expect(
      screen.getByText("1 scenario × 1 repeat = 1 call"),
    ).toBeInTheDocument();
    await user.click(
      screen.getByRole("menuitem", { name: /Run as a new simulation/ }),
    );

    expect(onRerunScenarios).toHaveBeenCalledWith(["refund"], 1);
  });

  it("lets a re-run within the per-run call limit through", async () => {
    const user = userEvent.setup();
    const { onRerunScenarios } = renderTable();
    await openRows(user);
    await user.click(rowBox("refund · Trial 1"));
    await user.click(rowBox("escalate · Trial 1"));
    await openMenu(user);

    await user.click(screen.getByText("Repeats: 3"));
    await user.click(screen.getByText("Custom…"));
    const custom = screen.getByRole("spinbutton");
    await user.clear(custom);
    await user.type(custom, "20");
    await user.click(screen.getByRole("button", { name: "Set" }));
    expect(
      screen.getByText("2 scenarios × 20 repeats = 40 calls"),
    ).toBeInTheDocument();
    // 2 × 20 is within the limit; the limit is about scenarios × trials.
    expect(screen.queryByText(/a run allows up to/)).not.toBeInTheDocument();
    await user.click(
      screen.getByRole("menuitem", { name: /Run as a new simulation/ }),
    );

    expect(onRerunScenarios).toHaveBeenCalledWith(["refund", "escalate"], 20);
  });

  it.each([
    [200, 1, false],
    [201, 1, false],
    [101, 2, false],
    [500, 2, false],
    [1001, 1, true],
  ])(
    "compares %i scenarios × %i repeats to the reported execution limit",
    async (count, trials, blocked) => {
      useCapabilities.mockReturnValue({
        data: { run_limits: { max_executions_per_run: 1000 } },
      });
      const user = userEvent.setup();
      total = count;
      listMatchingCalls.mockResolvedValue(
        matching(...Array.from({ length: count }, (_, i) => `s${i}`)),
      );
      const { onRerunScenarios } = renderTable({ runTrials: trials });
      await openRows(user);
      await user.click(pageBox());
      await user.click(
        screen.getByRole("button", { name: /Select all .* matching scenarios/ }),
      );
      await openMenu(user);
      await screen.findByText(`Re-run ${count.toLocaleString()} scenarios`);
      const option = screen.getByRole("menuitem", {
        name: /Run as a new simulation/,
      });
      expect(option).toHaveAttribute("aria-disabled", String(blocked));
      await user.click(option);
      expect(onRerunScenarios).toHaveBeenCalledTimes(blocked ? 0 : 1);
    },
  );

  it("disables the option when scenarios × trials passes 200", async () => {
    useCapabilities.mockReturnValue({
      data: { run_limits: { max_executions_per_run: 200 } },
    });
    const user = userEvent.setup();
    const many = Array.from({ length: 70 }, (_, i) =>
      task(`m${i}`, `scenario-${i}`, 1),
    );
    useRunCalls.mockImplementation(() => ({
      tasks: many,
      columns: [],
      groups: [
        {
          label: "All",
          rows: many,
          count: 70,
          measured: 70,
          passed: 0,
          agg: { evals: {} },
        },
      ],
      facets: {},
      count: 70,
      totalPages: 1,
      isLoading: false,
    }));
    const { onRerunScenarios } = renderTable();
    await openRows(user);
    await user.click(pageBox());
    await openMenu(user);

    expect(
      screen.getByText(
        "That is 210 calls; a run allows up to 200. Lower Repeats or select fewer scenarios.",
      ),
    ).toBeInTheDocument();
    const option = screen.getByRole("menuitem", {
      name: /Run as a new simulation/,
    });
    expect(option).toHaveAttribute("aria-disabled", "true");
    await user.click(option);
    expect(onRerunScenarios).not.toHaveBeenCalled();
  });

  it("reads every matching scenario when all matching scenarios are selected", async () => {
    const user = userEvent.setup();
    total = 120;
    listMatchingCalls.mockResolvedValue(
      matching("refund", "escalate", "timeout"),
    );
    const { onRerunScenarios } = renderTable();
    await openRows(user);
    await user.click(pageBox());
    await user.click(
      screen.getByRole("button", { name: "Select all 120 matching scenarios" }),
    );
    await user.click(rowBox("refund · Trial 2"));

    await openMenu(user);
    expect(await screen.findByText("Re-run 3 scenarios")).toBeInTheDocument();
    expect(listMatchingCalls).toHaveBeenCalledWith("ex1", {}, ["r2"]);

    await user.click(
      screen.getByRole("menuitem", { name: /Run as a new simulation/ }),
    );
    await waitFor(() =>
      expect(onRerunScenarios).toHaveBeenCalledWith(
        ["refund", "escalate", "timeout"],
        3,
      ),
    );
  });

  it("keeps Re-run off while it has a reason to", async () => {
    const user = userEvent.setup();
    renderTable({ rerunDisabledReason: "Wait for this run to finish" });
    await openRows(user);
    await user.click(rowBox("refund · Trial 1"));

    expect(screen.getByRole("button", { name: /^Re-run/ })).toBeDisabled();
  });
});

describe("RunTraceTable — asking a question about ticked calls", () => {
  const askButton = () =>
    screen.getByRole("button", { name: "Ask a question" });

  // A1
  it("hands the ticked calls' ids to the question", async () => {
    const user = userEvent.setup();
    const onAskCalls = vi.fn();
    renderTable({ onAskCalls });
    await openRows(user);
    await user.click(rowBox("refund · Trial 1"));
    await user.click(rowBox("escalate · Trial 2"));

    await user.click(askButton());

    await waitFor(() => expect(onAskCalls).toHaveBeenCalledWith(["r1", "e2"]));
    expect(listMatchingCalls).not.toHaveBeenCalled();
  });

  // A2
  it("reads every matching call the table never loaded, less the unticked", async () => {
    const user = userEvent.setup();
    total = 120;
    listMatchingCalls.mockResolvedValue(matching("refund", "escalate"));
    const onAskCalls = vi.fn();
    renderTable({ onAskCalls });
    await openRows(user);
    await user.click(pageBox());
    await user.click(
      screen.getByRole("button", { name: "Select all 120 matching scenarios" }),
    );
    await user.click(rowBox("refund · Trial 1"));

    await user.click(askButton());

    await waitFor(() => expect(onAskCalls).toHaveBeenCalledWith(["m0", "m1"]));
    expect(listMatchingCalls).toHaveBeenCalledWith("ex1", {}, ["r1"]);
  });

  // A3
  it("holds the question back past 500 calls, reading nothing", async () => {
    const user = userEvent.setup();
    total = 600;
    const onAskCalls = vi.fn();
    renderTable({ onAskCalls });
    await openRows(user);
    await user.click(pageBox());
    await user.click(
      screen.getByRole("button", { name: "Select all 600 matching scenarios" }),
    );

    expect(askButton()).toBeDisabled();
    expect(listMatchingCalls).not.toHaveBeenCalled();
    expect(onAskCalls).not.toHaveBeenCalled();
  });

  // A4
  it("says so when the selected calls can't be read", async () => {
    const user = userEvent.setup();
    total = 120;
    listMatchingCalls.mockRejectedValue(new Error("network"));
    const onAskCalls = vi.fn();
    renderTable({ onAskCalls });
    await openRows(user);
    await user.click(pageBox());
    await user.click(
      screen.getByRole("button", { name: "Select all 120 matching scenarios" }),
    );

    await user.click(askButton());

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Couldn't read the selected calls",
    );
    expect(onAskCalls).not.toHaveBeenCalled();
  });

  // A8
  it("asks about every trial of a ticked scenario row", async () => {
    const user = userEvent.setup();
    mockGroups([
      {
        label: "Refunds",
        rows: [
          {
            ...task("t1", "refund", 1),
            trials: [{ callId: "t1" }, { callId: "t2" }, { callId: "t3" }],
          },
        ],
      },
    ]);
    const onAskCalls = vi.fn();
    renderTable({ onAskCalls });
    await openRows(user);
    await user.click(rowBox("refund · Trial 1"));

    await user.click(askButton());

    await waitFor(() =>
      expect(onAskCalls).toHaveBeenCalledWith(["t1", "t2", "t3"]),
    );
  });

  // A9
  it("holds the question back when the matching scenarios' trials pass 500 calls", async () => {
    const user = userEvent.setup();
    total = 300;
    listMatchingCalls.mockResolvedValue(
      Array.from({ length: 300 }, (_, i) => ({
        id: `m${i}`,
        sourceScenarioKey: `k${i}`,
        trialIds: [`m${i}`, `n${i}`],
      })),
    );
    const onAskCalls = vi.fn();
    renderTable({ onAskCalls });
    await openRows(user);
    await user.click(pageBox());
    await user.click(
      screen.getByRole("button", { name: "Select all 300 matching scenarios" }),
    );

    await user.click(askButton());

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "A question reads up to 500 calls; 600 are selected.",
    );
    expect(onAskCalls).not.toHaveBeenCalled();
  });

  // The reason the Ask button gives, read from its tooltip.
  const askReason = async (user) => {
    await user.hover(askButton().parentElement);
    return (await screen.findByRole("tooltip")).textContent;
  };
  // One scenario row on the page, run `n` times.
  const rowWithTrials = (n) =>
    mockGroups([
      {
        label: "Refunds",
        rows: [
          {
            ...task("t0", "refund", 1),
            trials: Array.from({ length: n }, (_, i) => ({ callId: `t${i}` })),
          },
        ],
      },
    ]);
  // "All matching" read as `rows` scenario rows, each run `trials` times, the
  // last one `extra` more.
  const matchingWithTrials = (rows, trials, extra = 0) =>
    Array.from({ length: rows }, (_, i) => ({
      id: `m${i}`,
      sourceScenarioKey: `k${i}`,
      trialIds: Array.from(
        { length: trials + (i === rows - 1 ? extra : 0) },
        (_, t) => `m${i}-${t}`,
      ),
    }));
  // A read the test finishes when it chooses.
  const deferred = () => {
    let resolve;
    const promise = new Promise((r) => {
      resolve = r;
    });
    return { promise, resolve };
  };

  // A10
  it("asks about a ticked row's 500 trials, the limit itself", async () => {
    const user = userEvent.setup();
    rowWithTrials(500);
    const onAskCalls = vi.fn();
    renderTable({ onAskCalls });
    await openRows(user);
    await user.click(rowBox("refund · Trial 1"));

    expect(askButton()).toBeEnabled();
    await user.click(askButton());

    await waitFor(() => expect(onAskCalls).toHaveBeenCalledTimes(1));
    expect(onAskCalls.mock.calls[0][0]).toHaveLength(500);
  });

  // A11
  it("holds the question back when a ticked row's trials pass 500, before reading", async () => {
    const user = userEvent.setup();
    rowWithTrials(501);
    renderTable({ onAskCalls: vi.fn() });
    await openRows(user);
    await user.click(rowBox("refund · Trial 1"));

    expect(askButton()).toBeDisabled();
    expect(await askReason(user)).toBe(
      "A question reads up to 500 calls; 501 are selected.",
    );
  });

  // A12
  it("says scenarios, not calls, when all matching passes 500 before reading", async () => {
    const user = userEvent.setup();
    total = 600;
    renderTable({ onAskCalls: vi.fn() });
    await openRows(user);
    await user.click(pageBox());
    await user.click(
      screen.getByRole("button", { name: "Select all 600 matching scenarios" }),
    );

    expect(await askReason(user)).toBe(
      "A question reads up to 500 calls; 600 scenarios are selected.",
    );
  });

  // A13
  it("hands over every trial all matching reads, up to exactly 500", async () => {
    const user = userEvent.setup();
    total = 250;
    listMatchingCalls.mockResolvedValue(matchingWithTrials(250, 2));
    const onAskCalls = vi.fn();
    renderTable({ onAskCalls });
    await openRows(user);
    await user.click(pageBox());
    await user.click(
      screen.getByRole("button", { name: "Select all 250 matching scenarios" }),
    );

    await user.click(askButton());

    await waitFor(() => expect(onAskCalls).toHaveBeenCalledTimes(1));
    const sent = onAskCalls.mock.calls[0][0];
    expect(sent).toHaveLength(500);
    expect(sent.slice(0, 4)).toEqual(["m0-0", "m0-1", "m1-0", "m1-1"]);
  });

  // A14
  it("holds the question back when all matching reads 501 calls", async () => {
    const user = userEvent.setup();
    total = 250;
    listMatchingCalls.mockResolvedValue(matchingWithTrials(250, 2, 1));
    const onAskCalls = vi.fn();
    renderTable({ onAskCalls });
    await openRows(user);
    await user.click(pageBox());
    await user.click(
      screen.getByRole("button", { name: "Select all 250 matching scenarios" }),
    );

    await user.click(askButton());

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "A question reads up to 500 calls; 501 are selected.",
    );
    expect(onAskCalls).not.toHaveBeenCalled();
  });

  // A15
  it("drops the limit's message once the selection changes", async () => {
    const user = userEvent.setup();
    total = 250;
    listMatchingCalls.mockResolvedValue(matchingWithTrials(250, 2, 1));
    renderTable({ onAskCalls: vi.fn() });
    await openRows(user);
    await user.click(pageBox());
    await user.click(
      screen.getByRole("button", { name: "Select all 250 matching scenarios" }),
    );
    await user.click(askButton());
    await screen.findByRole("alert");

    await user.click(rowBox("refund · Trial 1"));

    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  // A16
  it("hands nothing over when the selection is cleared during the read", async () => {
    const user = userEvent.setup();
    total = 120;
    const read = deferred();
    listMatchingCalls.mockReturnValue(read.promise);
    const onAskCalls = vi.fn();
    renderTable({ onAskCalls });
    await openRows(user);
    await user.click(pageBox());
    await user.click(
      screen.getByRole("button", { name: "Select all 120 matching scenarios" }),
    );
    await user.click(askButton());

    await user.click(screen.getByRole("button", { name: "Clear" }));
    read.resolve(matching("refund", "escalate"));

    await waitFor(() => expect(listMatchingCalls).toHaveBeenCalled());
    await new Promise((r) => setTimeout(r, 0));
    expect(onAskCalls).not.toHaveBeenCalled();
  });

  // A17
  it("hands nothing over when the table goes away during the read", async () => {
    const user = userEvent.setup();
    total = 120;
    const read = deferred();
    listMatchingCalls.mockReturnValue(read.promise);
    const onAskCalls = vi.fn();
    const { unmount } = renderTable({ onAskCalls });
    await openRows(user);
    await user.click(pageBox());
    await user.click(
      screen.getByRole("button", { name: "Select all 120 matching scenarios" }),
    );
    await user.click(askButton());

    unmount();
    read.resolve(matching("refund", "escalate"));

    await new Promise((r) => setTimeout(r, 0));
    expect(onAskCalls).not.toHaveBeenCalled();
  });

  // A19
  it("says nothing when a read fails after the selection changed", async () => {
    const user = userEvent.setup();
    total = 120;
    let reject;
    listMatchingCalls.mockReturnValue(
      new Promise((_, r) => {
        reject = r;
      }),
    );
    const onAskCalls = vi.fn();
    renderTable({ onAskCalls });
    await openRows(user);
    await user.click(pageBox());
    await user.click(
      screen.getByRole("button", { name: "Select all 120 matching scenarios" }),
    );
    await user.click(askButton());

    await user.click(rowBox("refund · Trial 1"));
    reject(new Error("network"));

    await new Promise((r) => setTimeout(r, 0));
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(onAskCalls).not.toHaveBeenCalled();
  });

  // A18
  it("asks about rows ticked on two pages", async () => {
    const user = userEvent.setup();
    useRunCalls.mockImplementation((_id, opts = {}) => {
      const tasks =
        opts.page === 2 ? [task("p1", "late", 1)] : TASKS.slice(0, 3);
      return {
        tasks,
        columns: [],
        groups: [
          {
            label: "Refunds",
            rows: tasks,
            count: tasks.length,
            measured: tasks.length,
            passed: 0,
            agg: { evals: {} },
          },
        ],
        facets: {},
        count: 4,
        totalPages: 2,
        isLoading: false,
      };
    });
    const onAskCalls = vi.fn();
    renderTable({ onAskCalls });
    await openRows(user);
    await user.click(rowBox("refund · Trial 1"));
    await user.click(screen.getByRole("button", { name: "Go to page 2" }));
    await user.click(rowBox("late · Trial 1"));

    await user.click(askButton());

    await waitFor(() => expect(onAskCalls).toHaveBeenCalledWith(["r1", "p1"]));
  });

  // A5
  it("keeps its own reason, apart from re-run's", async () => {
    const user = userEvent.setup();
    renderTable({
      onAskCalls: vi.fn(),
      askDisabledReason: "You don't have permission to ask about this run.",
    });
    await openRows(user);
    await user.click(rowBox("refund · Trial 1"));

    expect(askButton()).toBeDisabled();
    expect(screen.getByRole("button", { name: /^Re-run/ })).toBeEnabled();
  });

  // A6 (guard: passes on the base)
  it("offers no question when the page gives no way to ask", async () => {
    const user = userEvent.setup();
    renderTable();
    await openRows(user);
    await user.click(rowBox("refund · Trial 1"));

    expect(
      screen.queryByRole("button", { name: "Ask a question" }),
    ).not.toBeInTheDocument();
  });

  // A7 (guard: passes on the base). The real check-run gate: no re-run, no tick boxes, no question.
  it("offers no question without re-run, even when asking is wired", async () => {
    const user = userEvent.setup();
    renderTable({ onRerunScenarios: null, onAskCalls: vi.fn() });
    await openRows(user);

    expect(
      screen.queryByRole("checkbox", { name: "Select refund · Trial 1" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Ask a question" }),
    ).not.toBeInTheDocument();
  });
});
