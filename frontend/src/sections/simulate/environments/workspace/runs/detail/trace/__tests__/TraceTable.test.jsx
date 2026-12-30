import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, within } from "src/utils/test-utils";

import TraceTable from "../TraceTable";
import { STATUS_META } from "../../../runs.constants";

// These tests read which groups are open; a group's rows fade in the app.
vi.mock("@mui/material", async (importOriginal) => ({
  ...(await importOriginal()),
  Fade: ({ in: shown, children }) => (shown ? children : null),
}));

const row = (id) => ({
  id,
  scenario: `Scenario ${id}`,
  goal: `Goal ${id}`,
  status: "passed",
  critical: false,
  csat: 5,
  turns: 3,
  latencyMs: 100,
  tokens: null,
  durationMs: 1000,
  personaDetails: { name: "P", voice: null, age: null, traits: [] },
  evalResults: [],
});
const group = (label, ids) => ({
  label,
  count: ids.length,
  rows: ids.map(row),
  agg: {},
});
const PAGE1 = [group("A", ["a1", "a2"]), group("B", ["b1", "b2"])];
// Group-by-goal repeats labels across pages.
const PAGE2 = [group("A", ["a3", "a4"]), group("B", ["b3", "b4"])];

const table = (props) => (
  <TraceTable groups={PAGE1} evals={[]} onOpen={vi.fn()} {...props} />
);
const activeRow = () => document.querySelector('tr[aria-selected="true"]');

describe("TraceTable interruption metrics", () => {
  const columns = new Set(["callDetails", "stopLatency", "aiInterruptions"]);

  it.each([
    [1281, 2, "1,281ms", "2"],
    [0, 0, "0ms", "0"],
    [null, null, "-", "-"],
  ])(
    "renders call metrics %s and %s",
    (stopLatencyMs, aiInterruptions, latencyText, countText) => {
      render(
        table({
          rows: [{ ...row("metrics"), stopLatencyMs, aiInterruptions }],
          columns,
        }),
      );

      expect(
        within(document.querySelector("thead tr:last-of-type"))
          .getAllByRole("columnheader")
          .map((cell) => cell.textContent),
      ).toEqual(["Run details", "Stop latency", "AI interruptions"]);
      const cells = within(screen.getAllByRole("row")[2]).getAllByRole("cell");
      expect(cells[1]).toHaveTextContent(latencyText);
      expect(cells[2]).toHaveTextContent(countText);
    },
  );

  it.each([
    [640.5, 1.5, "640.5msAvg", "1.5Avg"],
    [0, 0, "0msAvg", "0Avg"],
    [null, null, "-", "-"],
  ])(
    "renders server group averages %s and %s across unloaded pages",
    (stopLatency, aiInterruptions, latencyText, countText) => {
      render(
        table({
          groups: [
            {
              ...group("Metrics", ["metrics"]),
              count: 100,
              agg: { stopLatency, aiInterruptions },
            },
          ],
          columns,
        }),
      );
      const cells = within(
        screen.getByText("Metrics").closest("tr"),
      ).getAllByRole("cell");
      expect(cells[1]).toHaveTextContent(latencyText);
      expect(cells[2]).toHaveTextContent(countText);
    },
  );
});

// The open call's row must end up on screen — groups start collapsed, and the
// row only mounts once its group expands, so the scroll has to wait for it.
describe("TraceTable — the open call's row scrolls into view", () => {
  let scrollIntoView;
  beforeEach(() => {
    scrollIntoView = vi.fn();
    Element.prototype.scrollIntoView = scrollIntoView;
  });

  it("when a call is first opened in a group that starts collapsed", () => {
    render(table({ activeCallId: "a2" }));
    expect(activeRow()).not.toBeNull();
    expect(scrollIntoView).toHaveBeenCalledTimes(1);
  });

  it("when a step lands in another, collapsed group", () => {
    const { rerender } = render(table({ activeCallId: "a2" }));
    scrollIntoView.mockClear();

    rerender(table({ activeCallId: "b1" }));

    expect(activeRow()).toHaveTextContent("Scenario b1");
    expect(scrollIntoView).toHaveBeenCalledTimes(1);
  });

  it("when a step crosses a page into a group that is still collapsed", () => {
    const { rerender } = render(table({ activeCallId: "a2" }));
    scrollIntoView.mockClear();

    rerender(table({ groups: PAGE2, activeCallId: "b3" }));

    expect(activeRow()).toHaveTextContent("Scenario b3");
    expect(scrollIntoView).toHaveBeenCalledTimes(1);
  });

  it("but not again on a live refresh of the same call", () => {
    const { rerender } = render(table({ activeCallId: "a2" }));
    scrollIntoView.mockClear();

    for (let i = 0; i < 3; i += 1) {
      rerender(
        table({ groups: PAGE1.map((g) => ({ ...g })), activeCallId: "a2" }),
      );
    }

    expect(scrollIntoView).not.toHaveBeenCalled();
  });

  it("and a group the user collapses stays collapsed across refreshes", () => {
    const { rerender } = render(table({ activeCallId: "a2" }));

    fireEvent.click(screen.getAllByText("A")[0]);
    rerender(
      table({ groups: PAGE1.map((g) => ({ ...g })), activeCallId: "a2" }),
    );

    expect(activeRow()).toBeNull();
  });
});

// Scrolling a long run must keep the column names and the current group's
// scores on screen, or the eval columns become unlabeled numbers.
describe("TraceTable — sticky header and group rows", () => {
  const position = (el) => window.getComputedStyle(el).position;

  it("pins every column header cell", () => {
    render(table());
    const heads = document.querySelectorAll("thead th");
    expect(heads.length).toBeGreaterThan(0);
    heads.forEach((th) => expect(position(th)).toBe("sticky"));
  });

  it("pins every group row just under the header", () => {
    render(table({ activeCallId: "a1" }));
    ["A", "B"].forEach((label) => {
      const td = screen.getByText(label).closest("td");
      expect(position(td)).toBe("sticky");
      expect(window.getComputedStyle(td).top).toBe("72px");
    });
  });

  it("scrolls inside the table box, not the page", () => {
    render(table());
    const scroller = document.querySelector("table").parentElement;
    expect(window.getComputedStyle(scroller).getPropertyValue("overflow")).toBe(
      "auto",
    );
  });
});

describe("TraceTable — outcome labels", () => {
  it("shows the outcome under Run details without a lifecycle status column", () => {
    render(table({ activeCallId: "a1" }));
    const heads = [
      ...document.querySelectorAll("thead tr:last-of-type th"),
    ].map((th) => th.textContent.trim());
    expect(heads.slice(0, 2)).toEqual(["Run details", "Persona"]);
    expect(heads).not.toContain("Status");
    expect(within(activeRow()).getByText("Passed")).toBeInTheDocument();
  });
});

describe("TraceTable — sub-goal verdicts", () => {
  it("lists the call's sub-goal names in the Sub-goals column", () => {
    render(
      table({
        columns: new Set(["callDetails", "subGoals"]),
        groups: [
          {
            ...group("A", ["a1"]),
            rows: [
              {
                ...row("a1"),
                subGoalResults: [
                  {
                    name: "pin_verified",
                    passed: true,
                    display_name: "pin_verified",
                  },
                  {
                    name: "exact_greeting",
                    passed: false,
                    display_name: "exact_greeting",
                  },
                  {
                    name: "read_only",
                    display_name: "read_only (Order-lookup worker)",
                    passed: false,
                    subject: "worker:order_lookup",
                    subject_kind: "worker",
                    worker_id: "order_lookup",
                  },
                ],
              },
            ],
          },
        ],
        activeCallId: "a1",
      }),
    );
    const cells = activeRow().querySelectorAll("td");
    expect(cells[cells.length - 1]).toHaveTextContent(
      // A worker's own check reads as the server names it, with the worker's name, never its id.
      /pin_verified.*exact_greeting.*read_only \(Order-lookup worker\)/,
    );
  });

  it("keeps duplicate names and their verdicts distinct across refreshes", () => {
    const consoleError = vi
      .spyOn(console, "error")
      .mockImplementation(() => {});
    const duplicateGoals = (verdicts) =>
      table({
        groups: [
          {
            ...group("A", ["a1"]),
            rows: [
              {
                ...row("a1"),
                subGoalResults: verdicts.map((passed) => ({
                  name: "Verify identity",
                  display_name: "Verify identity",
                  passed,
                })),
              },
            ],
          },
        ],
        activeCallId: "a1",
      });
    const expectVerdicts = (verdicts) => {
      const goals = within(activeRow()).getAllByText("Verify identity");
      expect(goals).toHaveLength(verdicts.length);
      goals.forEach((goal, index) => {
        expect(
          within(goal.parentElement).getByRole("img", {
            name: verdicts[index],
          }),
        ).toBeInTheDocument();
      });
    };

    try {
      const { rerender } = render(duplicateGoals([true, false]));
      expectVerdicts(["Failed", "Passed"]);

      rerender(duplicateGoals([false, null, true]));
      expectVerdicts(["Failed", "Inconclusive", "Passed"]);

      rerender(duplicateGoals([null]));
      expectVerdicts(["Inconclusive"]);
      expect(
        consoleError.mock.calls.some((args) =>
          args.some((arg) => String(arg).includes("same key")),
        ),
      ).toBe(false);
    } finally {
      consoleError.mockRestore();
    }
  });

  it("shows the exact verdict beside each sub-goal under Run details", () => {
    render(
      table({
        groups: [
          {
            ...group("A", ["a1"]),
            rows: [
              {
                ...row("a1"),
                status: "failed",
                subGoalResults: [
                  {
                    name: "Verify identity",
                    passed: true,
                    display_name: "Verify identity",
                  },
                  {
                    name: "Create refund",
                    passed: false,
                    display_name: "Create refund",
                  },
                  {
                    name: "Send confirmation",
                    passed: null,
                    display_name: "Send confirmation",
                  },
                ],
              },
            ],
          },
        ],
        activeCallId: "a1",
      }),
    );
    const details = within(activeRow())
      .getAllByText("Scenario a1")[0]
      .closest("td");
    for (const [name, verdict] of [
      ["Verify identity", "Passed"],
      ["Create refund", "Failed"],
      ["Send confirmation", "Inconclusive"],
    ]) {
      const result = within(details).getByText(name).parentElement;
      expect(
        within(result).getByRole("img", { name: verdict }),
      ).toBeInTheDocument();
      expect(within(result).queryByText(verdict)).not.toBeInTheDocument();
    }
    const names = within(details)
      .getAllByText(/^(Verify identity|Create refund|Send confirmation)$/)
      .map((one) => one.textContent);
    expect(names).toEqual([
      "Create refund",
      "Send confirmation",
      "Verify identity",
    ]);
  });

  it("says a check whose evidence never arrived is not measured, and what each check was decided from", () => {
    render(
      table({
        groups: [
          {
            ...group("A", ["a1"]),
            rows: [
              {
                ...row("a1"),
                status: "failed",
                subGoalResults: [
                  {
                    name: "Refund row",
                    display_name: "Refund row",
                    passed: false,
                    evidence: ["world_state", "tool_calls"],
                  },
                  {
                    name: "Polite",
                    display_name: "Polite",
                    passed: null,
                    result: "unmeasured",
                    evidence: ["transcript"],
                  },
                  {
                    name: "Refund once",
                    display_name: "Refund once",
                    passed: null,
                    result: "unmeasured",
                    reason:
                      "Unmeasured: the world's action log could not be read",
                    evidence: ["world_state"],
                  },
                ],
              },
            ],
          },
        ],
        activeCallId: "a1",
      }),
    );
    const details = within(activeRow())
      .getAllByText("Scenario a1")[0]
      .closest("td");
    expect(
      within(details).getAllByRole("img", { name: "Unmeasured" }),
    ).toHaveLength(2);
    expect(
      within(details).getByText("Refund row").parentElement,
    ).toHaveAccessibleName(
      "Refund row: Failed. No reason recorded. From the world, the agent's calls",
    );
    expect(
      within(details).getByText("Polite").parentElement,
    ).toHaveAccessibleName(
      "Polite: Skipped · Not measured. No reason recorded. From the transcript",
    );
    expect(
      within(details).getByText("Refund once").parentElement,
    ).toHaveAccessibleName(
      "Refund once: Skipped · Not measured. Unmeasured: the world's action log could not be read. From the world",
    );
  });

  const subGoalTable = () =>
    table({
      columns: new Set(["callDetails", "subGoalEvals"]),
      subGoalEvals: [{ id: "sg-1", name: "resolves_due_dates" }],
      groups: [
        {
          label: "Due dates",
          count: 1,
          agg: { evals: { "sg-1": { scored: 1, scoreSum: 0 } } },
          rows: [
            {
              ...row("a1"),
              status: "failed",
              subGoalResults: [
                {
                  name: "resolves_due_dates",
                  display_name: "resolves_due_dates",
                  passed: false,
                  verdict: "failed",
                  reason: "Agent quoted Friday instead of Tuesday.",
                  cited_turn: 4,
                },
              ],
              evalResults: [
                {
                  id: "sg-1",
                  kind: "sub_goal",
                  name: "resolves_due_dates",
                  score: 0,
                  passed: false,
                  reason: "Agent quoted Friday instead of Tuesday.",
                  status: "succeeded",
                },
              ],
            },
          ],
        },
      ],
      activeCallId: "a1",
    });

  it("shows sub-goal verdict and reason tooltip on group header cells", async () => {
    render(subGoalTable());

    const groupRow = screen.getByText("Due dates").closest("tr");
    fireEvent.mouseOver(within(groupRow).getByText("Avg · 1 scored"));
    const groupTooltip = await screen.findByRole("tooltip");
    expect(groupTooltip).toHaveTextContent("resolves_due_dates");
    expect(groupTooltip).toHaveTextContent("Failed");
    expect(groupTooltip).toHaveTextContent(
      "Agent quoted Friday instead of Tuesday.",
    );
  });

  it("shows sub-goal verdict, reason, and cited turn tooltip on row cells", async () => {
    render(subGoalTable());

    fireEvent.mouseOver(within(activeRow()).getByText("0%"));
    const cellTooltip = await screen.findByRole("tooltip");
    expect(cellTooltip).toHaveTextContent("resolves_due_dates");
    expect(cellTooltip).toHaveTextContent("Failed");
    expect(cellTooltip).toHaveTextContent(
      "Agent quoted Friday instead of Tuesday.",
    );
    expect(cellTooltip).toHaveTextContent("Turn 4");
  });

  it("shows Partial pass count without a single row reason on partial group headers", async () => {
    render(
      table({
        columns: new Set(["callDetails", "subGoalEvals"]),
        subGoalEvals: [{ id: "sg-1", name: "resolves_due_dates" }],
        groups: [
          {
            label: "Due dates",
            count: 10,
            agg: { evals: { "sg-1": { scored: 10, scoreSum: 9 } } },
            rows: [
              {
                ...row("a1"),
                status: "failed",
                subGoalResults: [
                  {
                    name: "resolves_due_dates",
                    display_name: "resolves_due_dates",
                    passed: false,
                    verdict: "failed",
                    reason: "Row 1 failed reason",
                    cited_turn: 4,
                  },
                ],
                evalResults: [
                  {
                    id: "sg-1",
                    kind: "sub_goal",
                    name: "resolves_due_dates",
                    score: 0,
                    passed: false,
                    reason: "Row 1 failed reason",
                    status: "succeeded",
                  },
                ],
              },
            ],
          },
        ],
      }),
    );

    const groupRow = screen.getByText("Due dates").closest("tr");
    fireEvent.mouseOver(within(groupRow).getByText("Avg · 10 scored"));
    const groupTooltip = await screen.findByRole("tooltip");
    expect(groupTooltip).toHaveTextContent("resolves_due_dates");
    expect(groupTooltip).toHaveTextContent("Partial: 9 of 10 passed");
    expect(groupTooltip).toHaveTextContent("90% avg · 10 scored");
    expect(groupTooltip).not.toHaveTextContent("Failed");
    expect(groupTooltip).not.toHaveTextContent("Row 1 failed reason");
    expect(groupTooltip).not.toHaveTextContent("No reason recorded");
    expect(groupTooltip).not.toHaveTextContent("Turn 4");
  });

  it("derives group header verdict when unscored rows failed or timed out", async () => {
    render(
      table({
        columns: new Set(["callDetails", "subGoalEvals"]),
        subGoalEvals: [
          { id: "sg-fail", name: "refund_created" },
          { id: "sg-timeout", name: "assigns_team" },
        ],
        groups: [
          {
            label: "Unscored group",
            count: 1,
            agg: { evals: {} },
            rows: [
              {
                ...row("u1"),
                status: "failed",
                evalResults: [
                  {
                    id: "sg-fail",
                    kind: "sub_goal",
                    name: "refund_created",
                    score: null,
                    passed: false,
                    verdict: "failed",
                    reason: "never refunded",
                  },
                  {
                    id: "sg-timeout",
                    kind: "sub_goal",
                    name: "assigns_team",
                    score: null,
                    status: "timed_out",
                    reason: "",
                  },
                ],
              },
            ],
          },
        ],
      }),
    );

    const groupRow = screen.getByText("Unscored group").closest("tr");
    const cells = within(groupRow).getAllByRole("cell");
    const failedTrigger = within(cells[1]).getByText("-");
    expect(failedTrigger).toHaveAttribute(
      "aria-label",
      "refund_created: Failed. never refunded",
    );
    const timedOutTrigger = within(cells[2]).getByText("-");
    expect(timedOutTrigger).toHaveAttribute(
      "aria-label",
      "assigns_team: Timed out. Scoring timed out",
    );
    fireEvent.mouseOver(failedTrigger);
    const tooltip = await screen.findByRole("tooltip");
    expect(tooltip).toHaveTextContent("Failed");
    expect(tooltip).toHaveTextContent("never refunded");
    expect(tooltip).not.toHaveTextContent("Skipped");
  });

  const workerAndTaskSubGoalTable = () =>
    table({
      columns: new Set(["callDetails", "subGoalEvals"]),
      subGoalEvals: [{ id: "sg-ro", name: "read_only" }],
      groups: [
        {
          label: "Permissions",
          count: 1,
          agg: { evals: { "sg-ro": { scored: 1, scoreSum: 1 } } },
          rows: [
            {
              ...row("p1"),
              status: "passed",
              subGoalResults: [
                {
                  name: "read_only",
                  display_name: "read_only (Order-lookup worker)",
                  subject: "worker:order_lookup",
                  subject_kind: "worker",
                  worker_id: "order_lookup",
                  passed: false,
                  verdict: "failed",
                  reason: "Worker mutated an order.",
                  cited_turn: 2,
                },
                {
                  name: "read_only",
                  display_name: "read_only",
                  subject_kind: "task",
                  passed: true,
                  verdict: "passed",
                  reason: "Task stayed read-only.",
                  cited_turn: 6,
                },
              ],
              evalResults: [
                {
                  id: "sg-ro",
                  kind: "sub_goal",
                  name: "read_only",
                  score: 1,
                  passed: true,
                  reason: "",
                  status: "succeeded",
                },
              ],
            },
          ],
        },
      ],
      activeCallId: "p1",
    });

  it("matches task sub-goals by subject_kind on row cells when a worker check shares the name", async () => {
    render(workerAndTaskSubGoalTable());

    fireEvent.mouseOver(within(activeRow()).getByText("100%"));
    const cellTooltip = await screen.findByRole("tooltip");
    expect(cellTooltip).toHaveTextContent("Passed");
    expect(cellTooltip).toHaveTextContent("Task stayed read-only.");
    expect(cellTooltip).toHaveTextContent("Turn 6");
    expect(cellTooltip).not.toHaveTextContent("Worker mutated an order.");
  });

  it("matches task sub-goals by subject_kind on group headers when a worker check shares the name", async () => {
    render(workerAndTaskSubGoalTable());

    const groupRow = screen.getByText("Permissions").closest("tr");
    fireEvent.mouseOver(within(groupRow).getByText("Avg · 1 scored"));
    const groupTooltip = await screen.findByRole("tooltip");
    expect(groupTooltip).toHaveTextContent("Passed");
    expect(groupTooltip).toHaveTextContent("Task stayed read-only.");
    expect(groupTooltip).not.toHaveTextContent("Worker mutated an order.");
  });

  const workerSubjectSubGoalTable = () =>
    table({
      columns: new Set(["callDetails", "subGoalEvals"]),
      subGoalEvals: [
        {
          id: "sg-worker-ro",
          name: "read_only",
          subjectKind: "worker",
          subject: "worker:order_lookup",
          workerId: "order_lookup",
        },
        {
          id: "sg-task-ro",
          name: "read_only",
        },
      ],
      groups: [
        {
          label: "Worker checks",
          count: 1,
          agg: {
            evals: {
              "sg-worker-ro": { scored: 1, scoreSum: 0 },
              "sg-task-ro": { scored: 1, scoreSum: 1 },
            },
          },
          rows: [
            {
              ...row("w1"),
              status: "failed",
              subGoalResults: [
                {
                  name: "read_only",
                  display_name: "read_only",
                  subject_kind: "task",
                  passed: true,
                  verdict: "passed",
                  reason: "Task stayed read-only.",
                  cited_turn: 6,
                },
                {
                  name: "read_only",
                  display_name: "read_only (Order-lookup worker)",
                  subject: "worker:order_lookup",
                  subject_kind: "worker",
                  worker_id: "order_lookup",
                  passed: false,
                  verdict: "failed",
                  reason: "Worker mutated an order.",
                  cited_turn: 2,
                },
              ],
              evalResults: [
                {
                  id: "sg-worker-ro",
                  kind: "sub_goal",
                  name: "read_only",
                  subjectKind: "worker",
                  subject: "worker:order_lookup",
                  workerId: "order_lookup",
                  score: 0,
                  passed: false,
                  reason: "",
                  status: "succeeded",
                },
                {
                  id: "sg-task-ro",
                  kind: "sub_goal",
                  name: "read_only",
                  subjectKind: "task",
                  score: 1,
                  passed: true,
                  reason: "",
                  status: "succeeded",
                },
              ],
            },
          ],
        },
      ],
      activeCallId: "w1",
    });

  it("matches worker sub-goals by subject_kind on row cells instead of defaulting to task", async () => {
    render(workerSubjectSubGoalTable());

    fireEvent.mouseOver(within(activeRow()).getByText("0%"));
    const workerTooltip = await screen.findByRole("tooltip");
    expect(workerTooltip).toHaveTextContent("Failed");
    expect(workerTooltip).toHaveTextContent("Worker mutated an order.");
    expect(workerTooltip).toHaveTextContent("Turn 2");
    expect(workerTooltip).not.toHaveTextContent("Task stayed read-only.");
  });

  it("matches worker sub-goals by subject_kind on group headers instead of defaulting to task", async () => {
    render(workerSubjectSubGoalTable());

    const groupRow = screen.getByText("Worker checks").closest("tr");
    const cells = within(groupRow).getAllByRole("cell");
    fireEvent.mouseOver(within(cells[1]).getByText("Avg · 1 scored"));
    const groupTooltip = await screen.findByRole("tooltip");
    expect(groupTooltip).toHaveTextContent("Failed");
    expect(groupTooltip).toHaveTextContent("Worker mutated an order.");
    expect(groupTooltip).not.toHaveTextContent("Task stayed read-only.");
  });

  it("does not show a task sub-goal tooltip in a worker column when no worker sub-goal matches", async () => {
    render(
      table({
        columns: new Set(["callDetails", "subGoalEvals"]),
        subGoalEvals: [
          {
            id: "sg-worker-ro",
            name: "read_only",
            subjectKind: "worker",
            subject: "worker:order_lookup",
            workerId: "order_lookup",
          },
        ],
        groups: [
          {
            label: "Task-only row",
            count: 1,
            agg: { evals: {} },
            rows: [
              {
                ...row("t1"),
                status: "passed",
                subGoalResults: [
                  {
                    name: "read_only",
                    display_name: "read_only",
                    subject_kind: "task",
                    passed: true,
                    verdict: "passed",
                    reason: "Task stayed read-only.",
                    cited_turn: 6,
                  },
                ],
                evalResults: [],
              },
            ],
          },
        ],
        activeCallId: "t1",
      }),
    );

    const rowCells = within(activeRow()).getAllByRole("cell");
    fireEvent.mouseOver(within(rowCells[1]).getByText("-"));
    const tooltip = await screen.findByRole("tooltip");
    expect(tooltip).toHaveTextContent("Not applicable to this scenario");
    expect(tooltip).not.toHaveTextContent("Task stayed read-only.");
  });
});

describe("TraceTable — column group band", () => {
  it("heads sub-goal checks with Sub-goal Results, ahead of the evaluations", () => {
    render(
      table({
        columns: new Set(["callDetails", "subGoalEvals"]),
        subGoalEvals: [{ id: "sg-1", name: "pin_verified" }],
        evals: [{ id: "e1", name: "Tone" }],
      }),
    );
    const band = [
      ...document.querySelectorAll("thead tr:first-of-type th"),
    ].map((th) => th.textContent.trim());
    expect(band).toEqual(["Run details", "Sub-goal Results", "Evaluations"]);
    const heads = [
      ...document.querySelectorAll("thead tr:last-of-type th"),
    ].map((th) => th.textContent.trim());
    expect(heads.slice(-2)).toEqual(["pin_verified", "Tone"]);
  });
});

describe("TraceTable — group row grid", () => {
  it("keeps the column dividers on the group row", () => {
    render(table());
    const cells = screen.getByText("A").closest("tr").querySelectorAll("td");
    expect(cells.length).toBeGreaterThan(1);
    [...cells].slice(1).forEach((td) => {
      expect(window.getComputedStyle(td).borderLeftStyle).toBe("solid");
    });
  });
});

describe("TraceTable — group row while its calls run", () => {
  const blank = {
    csat: null,
    turns: null,
    latencyMs: null,
    tokens: null,
    evalResults: [],
  };
  const call = (id, executionStatus) => ({
    ...row(id),
    ...blank,
    executionStatus,
  });
  const renderGroup = (groupProps, tableProps = {}) =>
    render(
      <TraceTable
        groups={[{ label: "G", count: 2, agg: {}, ...groupProps }]}
        evals={[{ id: "e1", name: "Tone" }]}
        onOpen={vi.fn()}
        {...tableProps}
      />,
    );
  // The group row's cell under a column header, so the checks hold whatever
  // other columns the table has.
  const cellUnder = (heading) => {
    const heads = [
      ...document.querySelectorAll("thead tr:last-of-type th"),
    ].map((th) => th.textContent.trim());
    return screen.getByText("G").closest("tr").children[heads.indexOf(heading)];
  };
  const COLUMNS = ["CSAT", "Turns", "Latency", "Tokens", "Tone"];
  const loads = (heading) =>
    cellUnder(heading).querySelector(".MuiSkeleton-root") !== null;
  // The sub-goal count comes from the rows on this page, so it only shows
  // once the whole group is here.
  const subGoalColumns = new Set(["callDetails", "subGoals"]);
  const subGoalCalls = [
    {
      ...call("g1", "completed"),
      subGoalResults: [
        { name: "pin_verified", passed: true, display_name: "pin_verified" },
        {
          name: "exact_greeting",
          passed: null,
          display_name: "exact_greeting",
        },
      ],
    },
  ];

  it("hides the sub-goal count while some of the group's calls are on another page", () => {
    renderGroup({ rows: subGoalCalls, count: 2 }, { columns: subGoalColumns });
    expect(cellUnder("Sub-goals")).toHaveTextContent("-");
  });

  it("counts the group's distinct sub-goals once every call is on the page", () => {
    renderGroup({ rows: subGoalCalls, count: 1 }, { columns: subGoalColumns });
    expect(cellUnder("Sub-goals")).toHaveTextContent("2 sub-goals");
  });

  it("shows a skeleton in each empty metric and eval cell while a call is running", () => {
    renderGroup({ rows: [call("g1", "ongoing"), call("g2", "completed")] });
    COLUMNS.forEach((heading) => expect(loads(heading)).toBe(true));
  });

  it("treats a queued call as still coming too", () => {
    renderGroup({ rows: [call("g1", "pending"), call("g2", "completed")] });
    COLUMNS.forEach((heading) => expect(loads(heading)).toBe(true));
  });

  it("keeps an aggregate it already has instead of a skeleton", () => {
    renderGroup({
      rows: [call("g1", "ongoing"), call("g2", "completed")],
      agg: { turns: 4 },
    });
    expect(loads("Turns")).toBe(false);
    expect(cellUnder("Turns")).toHaveTextContent("4");
    expect(loads("CSAT")).toBe(true);
  });

  it("shows a dash once every call in the group has finished", () => {
    renderGroup({ rows: [call("g1", "completed"), call("g2", "failed")] });
    COLUMNS.forEach((heading) => {
      expect(loads(heading)).toBe(false);
      expect(cellUnder(heading)).toHaveTextContent("-");
    });
  });

  it("loads only the eval cell while a finished call's eval is still grading", () => {
    renderGroup({
      rows: [
        {
          ...call("g1", "completed"),
          evalResults: [{ id: "e1", status: "pending", score: null }],
        },
        call("g2", "completed"),
      ],
    });
    expect(loads("Tone")).toBe(true);
    ["CSAT", "Turns", "Latency", "Tokens"].forEach((heading) =>
      expect(loads(heading)).toBe(false),
    );
  });

  it("loads while the run is going and some of the group's calls are on another page", () => {
    renderGroup(
      { rows: [call("g1", "completed")], count: 3 },
      { runActive: true },
    );
    COLUMNS.forEach((heading) => expect(loads(heading)).toBe(true));
  });

  it("doesn't load a group split across pages once the run has finished", () => {
    renderGroup(
      { rows: [call("g1", "completed")], count: 3 },
      { runActive: false },
    );
    COLUMNS.forEach((heading) => expect(loads(heading)).toBe(false));
  });
});

describe("TraceTable — eval cells without a score", () => {
  const evals = [{ id: "e1", name: "Tone" }];
  const oneCall = (overrides) => [
    {
      label: "A",
      count: 1,
      rows: [{ ...row("x1"), executionStatus: "completed", ...overrides }],
      agg: {},
    },
  ];
  const renderCell = (overrides) =>
    render(
      <TraceTable
        groups={oneCall(overrides)}
        evals={evals}
        onOpen={vi.fn()}
        activeCallId="x1"
      />,
    );
  const evalCell = () =>
    document.querySelector('tr[aria-selected="true"]').lastElementChild;
  // The eval cell is the call row's last cell; other cells can show "-" too.
  const hoverText = async (text) => {
    const cell = document.querySelector(
      'tr[aria-selected="true"]',
    ).lastElementChild;
    fireEvent.mouseOver(within(cell).getByText(text));
    return screen.findByRole("tooltip");
  };

  it("shows a dash for a finished call with no result: the eval doesn't apply", async () => {
    renderCell({ evalResults: [] });
    expect(within(evalCell()).queryByText("N/A")).toBeNull();
    expect(await hoverText("-")).toHaveTextContent(
      "Not applicable to this scenario",
    );
  });

  it.each(["pending", "queued", "ongoing", "analyzing"])(
    "shows a loading skeleton while the call is %s and has no result",
    (executionStatus) => {
      renderCell({ evalResults: [], executionStatus });
      const cell = document.querySelector(
        'tr[aria-selected="true"]',
      ).lastElementChild;
      expect(cell.querySelector(".MuiSkeleton-root")).not.toBeNull();
      expect(within(cell).queryByText("N/A")).toBeNull();
      expect(within(cell).queryByText("-")).toBeNull();
    },
  );

  it("says a cancelled call was never evaluated, instead of N/A", async () => {
    renderCell({
      evalResults: [],
      status: "cancelled",
      executionStatus: "cancelled",
    });
    expect(within(evalCell()).queryByText("N/A")).toBeNull();
    expect(await hoverText("-")).toHaveTextContent(
      "Not evaluated: the call was cancelled",
    );
  });

  it("explains an errored call's empty cell with its reason, though its lifecycle completed", async () => {
    renderCell({
      evalResults: [],
      status: "error",
      executionStatus: "completed",
      outcomeReason: "Teardown timed out",
    });
    const tip = await hoverText("-");
    expect(tip).toHaveTextContent("Teardown timed out");
    expect(tip).not.toHaveTextContent("Not applicable to this scenario");
  });

  it("names an errored call with no reason by its outcome label", async () => {
    renderCell({
      evalResults: [],
      status: "error",
      executionStatus: "completed",
      outcomeReason: null,
    });
    expect((await hoverText("-")).textContent).toBe("Error");
  });

  it("never says a graded failed call failed to run", async () => {
    renderCell({
      evalResults: [],
      status: "failed",
      executionStatus: "completed",
    });
    const tip = await hoverText("-");
    expect(tip).toHaveTextContent("Not applicable to this scenario");
    expect(tip).not.toHaveTextContent("the call failed");
  });

  it("keeps a usage-refused call's tooltip, without the raw usage code", async () => {
    renderCell({
      evalResults: [],
      status: "error",
      executionStatus: "failed",
      failureCode: "usage_exhausted",
      outcomeReason: "usage_exhausted: workspace limit reached",
    });
    const tip = await hoverText("-");
    expect(tip).toHaveTextContent("Not evaluated: the call failed");
    expect(tip).not.toHaveTextContent("usage_exhausted");
  });

  it("marks a failed eval Couldn't score and explains it with its reason", async () => {
    renderCell({
      evalResults: [
        { id: "e1", score: null, status: "failed", reason: "Model quota hit" },
      ],
    });
    expect(await hoverText("Couldn't score")).toHaveTextContent(
      "Evaluation failed: Model quota hit",
    );
  });

  it("marks a failed eval with no reason Couldn't score, with a generic tip", async () => {
    renderCell({ evalResults: [{ id: "e1", score: null, status: "failed" }] });
    expect(await hoverText("Couldn't score")).toHaveTextContent(
      "Evaluation failed",
    );
  });

  it("marks a timed-out eval Timed out and shows the server's reason", async () => {
    renderCell({
      evalResults: [
        {
          id: "e1",
          score: null,
          status: "timed_out",
          reason: "Scoring timed out: no progress for 10 minutes.",
        },
      ],
    });
    expect(within(evalCell()).queryByText("N/A")).toBeNull();
    expect(await hoverText("Timed out")).toHaveTextContent(
      "Scoring timed out: no progress for 10 minutes.",
    );
  });

  it("marks a skipped eval Not scored, with its reason", async () => {
    renderCell({
      evalResults: [
        {
          id: "e1",
          score: null,
          status: "skipped",
          reason: "No transcript data available",
        },
      ],
    });
    expect(await hoverText("Not scored")).toHaveTextContent(
      "No transcript data available",
    );
  });

  it("shows a loading skeleton for an eval the backend marks pending", () => {
    renderCell({ evalResults: [{ id: "e1", score: null, status: "pending" }] });
    expect(evalCell().querySelector(".MuiSkeleton-root")).not.toBeNull();
  });

  it("explains an eval with status error like a failed one", async () => {
    renderCell({
      evalResults: [{ id: "e1", score: null, status: "error", reason: "Boom" }],
    });
    expect(await hoverText("Couldn't score")).toHaveTextContent(
      "Evaluation failed: Boom",
    );
  });

  it("shows a dash for a scored result with neither a score nor a label", () => {
    renderCell({
      evalResults: [
        { id: "e1", score: null, label: null, status: "succeeded" },
      ],
    });
    expect(within(evalCell()).queryByText("N/A")).toBeNull();
    expect(within(evalCell()).getByText("-")).toBeInTheDocument();
  });

  it("shows a label-only result as its label, with no tooltip", () => {
    renderCell({ evalResults: [{ id: "e1", score: null, label: "Yes" }] });
    const label = within(evalCell()).getByText("Yes");
    fireEvent.mouseOver(label);
    expect(screen.queryByRole("tooltip")).toBeNull();
    expect(within(evalCell()).queryByText("N/A")).toBeNull();
  });

  it("still shows the score of a stored result that carries no status", () => {
    renderCell({ evalResults: [{ id: "e1", score: 0.8, label: null }] });
    expect(within(evalCell()).getByText("80%")).toBeInTheDocument();
  });
});

describe("TraceTable — metric cells while the call runs", () => {
  const empty = { csat: null, turns: null, latencyMs: null, tokens: null };
  const renderCall = (executionStatus) =>
    render(
      <TraceTable
        groups={[
          {
            label: "A",
            count: 1,
            rows: [{ ...row("m1"), ...empty, executionStatus }],
            agg: {},
          },
        ]}
        evals={[]}
        onOpen={vi.fn()}
        activeCallId="m1"
      />,
    );
  // CSAT, Turns, Latency, Tokens are the four cells before the evals.
  const metricCells = () =>
    [...document.querySelector('tr[aria-selected="true"]').children].slice(-4);

  it("shows a skeleton in each empty metric cell while the call is live", () => {
    renderCall("ongoing");
    metricCells().forEach((cell) => {
      expect(cell.querySelector(".MuiSkeleton-root")).not.toBeNull();
      expect(cell).not.toHaveTextContent("-");
    });
  });

  it("shows a dash for a metric still missing once the call has finished", () => {
    renderCall("completed");
    metricCells().forEach((cell) => {
      expect(cell.querySelector(".MuiSkeleton-root")).toBeNull();
      expect(cell).toHaveTextContent("-");
    });
  });
});

describe("TraceTable — CSAT cell from the call's CSAT status", () => {
  const renderCsat = (overrides) =>
    render(
      <TraceTable
        groups={[
          {
            label: "A",
            count: 1,
            rows: [
              {
                ...row("c1"),
                csat: null,
                executionStatus: "completed",
                ...overrides,
              },
            ],
            agg: {},
          },
        ]}
        evals={[]}
        onOpen={vi.fn()}
        activeCallId="c1"
      />,
    );
  // The call row's cell under the CSAT header, whatever columns are on.
  const csatCell = () => {
    const heads = [
      ...document.querySelectorAll("thead tr:last-of-type th"),
    ].map((th) => th.textContent.trim());
    return document.querySelector('tr[aria-selected="true"]').children[
      heads.indexOf("CSAT")
    ];
  };
  const hoverCsat = async (text) => {
    fireEvent.mouseOver(within(csatCell()).getByText(text));
    return screen.findByRole("tooltip");
  };

  it("loads while CSAT is pending on a finished call", () => {
    renderCsat({ csatStatus: "pending" });
    expect(csatCell().querySelector(".MuiSkeleton-root")).not.toBeNull();
  });

  it("shows the score once CSAT succeeded", () => {
    renderCsat({ csatStatus: "succeeded", csat: 7.5 });
    expect(csatCell()).toHaveTextContent("7.5");
  });

  it("marks timed-out CSAT and shows its reason", async () => {
    renderCsat({
      csatStatus: "timed_out",
      csatReason: "CSAT timed out: no result within 10 minutes.",
    });
    expect(await hoverCsat("Timed out")).toHaveTextContent(
      "CSAT timed out: no result within 10 minutes.",
    );
  });

  it("marks failed CSAT and shows its reason", async () => {
    renderCsat({
      csatStatus: "failed",
      csatReason: "CSAT could not be scored.",
    });
    expect(await hoverCsat("Couldn't score")).toHaveTextContent(
      "CSAT could not be scored.",
    );
  });

  it("marks skipped CSAT Not scored, with its reason", async () => {
    renderCsat({
      csatStatus: "skipped",
      csatReason: "Nothing to score: the call has no transcript or recording.",
    });
    expect(await hoverCsat("Not scored")).toHaveTextContent(
      "Nothing to score: the call has no transcript or recording.",
    );
  });

  it("shows a plain dash when CSAT doesn't apply", () => {
    renderCsat({ csatStatus: "not_applicable" });
    expect(csatCell().querySelector(".MuiSkeleton-root")).toBeNull();
    expect(csatCell()).toHaveTextContent("-");
  });

  it("falls back to the call's own status when there is no CSAT status", () => {
    renderCsat({ executionStatus: "ongoing" });
    expect(csatCell().querySelector(".MuiSkeleton-root")).not.toBeNull();
  });
});

describe("TraceTable — eval header action", () => {
  const EVALS = [
    { id: "e1", name: "Tone" },
    { id: "e2", name: "Accuracy" },
  ];
  const evalHeader = (name) => screen.getByText(name).closest("th");

  it("shows only the eval's name without a header action", () => {
    render(table({ evals: EVALS }));
    expect(within(evalHeader("Tone")).queryByRole("button")).toBeNull();
  });

  it("puts the host's action inside that eval's header", () => {
    const renderEvalHeaderAction = vi.fn((e) => (
      <button type="button">{`act-${e.id}`}</button>
    ));
    render(table({ evals: EVALS, renderEvalHeaderAction }));

    expect(
      within(evalHeader("Tone")).getByRole("button", { name: "act-e1" }),
    ).toBeInTheDocument();
    expect(
      within(evalHeader("Accuracy")).getByRole("button", { name: "act-e2" }),
    ).toBeInTheDocument();
    expect(renderEvalHeaderAction).toHaveBeenCalledWith(EVALS[0]);
  });

  it("keeps an eval header with an action pinned", () => {
    render(
      table({
        evals: EVALS,
        renderEvalHeaderAction: () => <button type="button">act</button>,
      }),
    );
    expect(window.getComputedStyle(evalHeader("Tone")).position).toBe("sticky");
  });

  it("gives a sub-goal column no action", () => {
    const renderEvalHeaderAction = vi.fn(() => (
      <button type="button">act</button>
    ));
    render(
      table({
        evals: EVALS,
        columns: new Set(["callDetails", "subGoalEvals"]),
        subGoalEvals: [{ id: "sg-1", name: "pin_verified" }],
        renderEvalHeaderAction,
      }),
    );

    expect(within(evalHeader("pin_verified")).queryByRole("button")).toBeNull();
    expect(within(evalHeader("Tone")).getByRole("button")).toBeInTheDocument();
    expect(renderEvalHeaderAction).not.toHaveBeenCalledWith(
      expect.objectContaining({ id: "sg-1" }),
    );
  });
});

describe("TraceTable — persona cell", () => {
  it("shows a persona that has no name but has other fields", () => {
    render(
      <TraceTable
        groups={[
          {
            label: "A",
            count: 1,
            rows: [
              {
                ...row("x1"),
                personaDetails: {
                  name: null,
                  voice: "Indian male",
                  age: "50-60",
                  traits: ["Anxious"],
                },
              },
            ],
            agg: {},
          },
        ]}
        evals={[]}
        onOpen={vi.fn()}
        activeCallId="x1"
      />,
    );
    expect(screen.getByText("Indian male")).toBeInTheDocument();
    expect(screen.getByText("Anxious")).toBeInTheDocument();
  });
});

describe("TraceTable skipped scenarios", () => {
  it("shows why a scenario was skipped beside its outcome", () => {
    render(
      table({
        rows: [
          {
            ...row("off"),
            status: "error",
            durationMs: null,
            outcomeReason: "actors are switched off",
            subGoalResults: [
              { name: "noticed", passed: null, display_name: "noticed" },
            ],
          },
        ],
        columns: new Set(["callDetails"]),
      }),
    );
    expect(screen.getByText("actors are switched off")).toBeInTheDocument();
    expect(screen.getByText("noticed")).toBeInTheDocument();
  });
});

describe("TraceTable calls with no pass or fail", () => {
  it("reads No score with the reason the server gives", () => {
    render(
      table({
        rows: [
          {
            ...row("ns"),
            status: "no_score",
            outcomeReason: "2 not applicable, 1 inconclusive",
            subGoalResults: [
              {
                name: "noticed",
                passed: null,
                result: "not_applicable",
                display_name: "noticed",
              },
            ],
          },
        ],
        columns: new Set(["callDetails"]),
      }),
    );
    expect(screen.getByText("No score")).toBeInTheDocument();
    expect(
      screen.getByText("2 not applicable, 1 inconclusive"),
    ).toBeInTheDocument();
  });

  it("reads Inconclusive with why the call was not scored", () => {
    render(
      table({
        rows: [
          {
            ...row("in"),
            status: "unmeasured",
            outcomeReason: "The deciding moment cannot be heard.",
            subGoalResults: [
              { name: "booked", passed: true, display_name: "booked" },
            ],
          },
        ],
        columns: new Set(["callDetails"]),
      }),
    );
    expect(screen.getByText("Inconclusive")).toBeInTheDocument();
    expect(
      screen.getByText("The deciding moment cannot be heard."),
    ).toBeInTheDocument();
  });

  it("says a sub-goal did not apply, and why, apart from an inconclusive one", () => {
    render(
      table({
        rows: [
          {
            ...row("na"),
            status: "no_score",
            subGoalResults: [
              {
                name: "noticed",
                display_name: "noticed",
                passed: null,
                result: "not_applicable",
                reason: "The roommate never spoke",
              },
            ],
          },
        ],
        columns: new Set(["callDetails"]),
      }),
    );
    const line = screen.getByText("noticed").parentElement;
    expect(
      within(line).getByRole("img", { name: STATUS_META.not_applicable.label }),
    ).toBeInTheDocument();
    expect(line).toHaveAccessibleName(
      "noticed: Skipped · Not applicable. The roommate never spoke",
    );
  });

  it("constrains a 500-character group header label within TRACE_HEAD_WIDTH.callDetails without overflowing", () => {
    const longPrompt = "A".repeat(500);
    render(
      table({
        groups: [group(longPrompt, ["long-1"])],
        columns: new Set(["callDetails", "turns"]),
      }),
    );
    const labelCell = screen.getByTestId("trace-group-label-cell");
    const style = window.getComputedStyle(labelCell);
    expect(style.maxWidth).toBe("360px");
    expect(style.overflow).toBe("hidden");
    expect(screen.getByTestId("trace-group-label")).toHaveTextContent(
      longPrompt,
    );
  });
});

describe("TraceTable — pinned Run details column", () => {
  const makeSelection = () => ({
    isSelected: () => false,
    canSelect: () => true,
    onToggle: vi.fn(),
    onTogglePage: vi.fn(),
    groupState: () => ({
      selectable: true,
      checked: false,
      indeterminate: false,
    }),
    onToggleGroup: vi.fn(),
    pageChecked: false,
    pageIndeterminate: false,
    pageSelectable: true,
  });

  it.each([
    ["at 44px when selectable", makeSelection(), "44px", 1],
    ["at 0px when not selectable", null, "0px", 0],
  ])(
    "pins callDetails band, header, group cell and call cell %s",
    (_label, selection, expectedLeft, colIndex) => {
      render(
        table({
          selection,
          activeCallId: "a1",
          firstColumnLabel: "Use case",
        }),
      );

      const bandCell = document.querySelectorAll("thead tr:first-of-type th")[
        colIndex
      ];
      const headCell = document.querySelectorAll("thead tr:last-of-type th")[
        colIndex
      ];
      const groupCell = screen.getAllByTestId("trace-group-label-cell")[0];
      const callCell = activeRow().children[colIndex];

      [bandCell, headCell, groupCell, callCell].forEach((cell) => {
        const style = window.getComputedStyle(cell);
        expect(style.position).toBe("sticky");
        expect(style.left).toBe(expectedLeft);
        expect(style.width).toBe("360px");
        expect(style.maxWidth).toBe("360px");
        expect(style.boxShadow).toMatch(/1px 0(?:px)? 0(?:px)?/);
      });

      expect(window.getComputedStyle(callCell).backgroundImage).toContain(
        "linear-gradient",
      );
    },
  );

  it("pins callDetails in No grouping mode too", () => {
    render(
      table({
        rows: [row("r1")],
        selection: makeSelection(),
      }),
    );
    const headCell = document.querySelectorAll("thead tr:last-of-type th")[1];
    const callCell = document.querySelectorAll("tbody tr")[0].children[1];
    [headCell, callCell].forEach((cell) => {
      const style = window.getComputedStyle(cell);
      expect(style.position).toBe("sticky");
      expect(style.left).toBe("44px");
      expect(style.width).toBe("360px");
    });
  });

  it.each([
    ["when selectable", makeSelection(), 1],
    ["when not selectable", null, 0],
  ])(
    "pins none of the other columns when callDetails is hidden %s",
    (_label, selection, startIndex) => {
      render(
        table({
          selection,
          activeCallId: "a1",
          columns: new Set(["persona", "scenario", "csat"]),
        }),
      );

      const bandCells = [
        ...document.querySelectorAll("thead tr:first-of-type th"),
      ].slice(startIndex);
      const headCells = [
        ...document.querySelectorAll("thead tr:last-of-type th"),
      ].slice(startIndex);
      const groupCells = [
        ...screen.getAllByTestId("trace-group-label-cell")[0].closest("tr")
          .children,
      ].slice(startIndex);
      const callCells = [...activeRow().children].slice(startIndex);

      [...bandCells, ...headCells, ...groupCells].forEach((cell) => {
        const { left } = window.getComputedStyle(cell);
        expect(left).not.toBe("0px");
        expect(left).not.toBe("44px");
      });

      callCells.forEach((cell) => {
        const { position, left } = window.getComputedStyle(cell);
        expect(position).not.toBe("sticky");
        expect(left).not.toBe("0px");
        expect(left).not.toBe("44px");
      });

      // The group label moved to the next descriptive column (persona) and keeps its inner cap.
      expect(
        window.getComputedStyle(groupCells[0].firstElementChild).maxWidth,
      ).toBe(selection ? "167px" : "168px");
    },
  );

  it("renders both the group title and scenario counts stacked without squeezing the title", () => {
    const longTitle =
      "Create a ticket in the tracker when a customer reports a billing issue across two accounts";
    render(
      table({
        groups: [
          {
            ...group(longTitle, ["a1", "a2", "a3"]),
            scenarioOutcomes: { running: 2, not_scored: 1 },
          },
        ],
      }),
    );

    const labelCell = screen.getByTestId("trace-group-label-cell");
    const titleEl = within(labelCell).getByTestId("trace-group-label");
    expect(titleEl).toHaveTextContent(longTitle);
    expect(labelCell).toHaveTextContent(
      "3 scenarios: 2 running · 1 not scored",
    );
    expect(window.getComputedStyle(labelCell.firstElementChild).maxWidth).toBe(
      "328px",
    );
    expect(window.getComputedStyle(titleEl.parentElement).flexDirection).toBe(
      "column",
    );
  });

  it("caps numeric metric columns to fixed right-aligned widths and keeps grader minimum widths", () => {
    render(
      table({
        activeCallId: "a1",
        columns: new Set(["callDetails", "turns", "latency", "tokens"]),
        evals: [
          { id: "task_success", name: "Task success" },
          { id: "policy_adherence", name: "Policy adherence" },
        ],
      }),
    );

    const headCells = within(
      document.querySelector("thead tr:last-of-type"),
    ).getAllByRole("columnheader");
    const groupCells = [
      ...screen.getAllByTestId("trace-group-label-cell")[0].closest("tr")
        .children,
    ];
    const callCells = [...activeRow().children];

    const expectedMetrics = [
      [1, "92px"],
      [2, "96px"],
      [3, "120px"],
    ];
    for (const [colIdx, expectedWidth] of expectedMetrics) {
      for (const cell of [
        headCells[colIdx],
        groupCells[colIdx],
        callCells[colIdx],
      ]) {
        const style = window.getComputedStyle(cell);
        expect(style.width).toBe(expectedWidth);
        expect(style.minWidth).toBe(expectedWidth);
        expect(style.maxWidth).toBe(expectedWidth);
        expect(style.textAlign).toBe("right");
      }
    }

    for (const evalIdx of [4, 5]) {
      expect(window.getComputedStyle(headCells[evalIdx]).minWidth).toBe(
        "150px",
      );
      expect(window.getComputedStyle(callCells[evalIdx]).minWidth).toBe(
        "150px",
      );
    }
  });
});
