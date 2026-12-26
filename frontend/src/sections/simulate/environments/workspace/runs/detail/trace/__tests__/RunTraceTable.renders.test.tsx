import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { render, screen } from "src/utils/test-utils";
import RunTraceTable from "../RunTraceTable";

const { rows, useRunCalls } = vi.hoisted(() => ({
  rows: { rendered: 0 },
  useRunCalls: vi.fn(),
}));

vi.mock("@mui/material", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  Fade: ({ in: shown, children }: { in: boolean; children: ReactNode }) =>
    shown ? children : null,
}));
vi.mock("src/api/simulate-environments/runDetail", () => ({ useRunCalls }));
vi.mock("../../EvalColumnActions", () => ({
  default: ({ menuFor }: { menuFor: { name: string } | null }) => (
    <div data-testid="eval-menu">{menuFor?.name ?? "closed"}</div>
  ),
}));
// Drawn once by every call row, so it counts the rows that render.
vi.mock("../TraceCheckLines", () => ({
  default: () => {
    rows.rendered += 1;
    return null;
  },
}));

const GROUPS = 4;
const ROWS_PER_GROUP = 50;
const TASKS = Array.from({ length: GROUPS * ROWS_PER_GROUP }, (_, i) => ({
  id: `call-${i}`,
  sourceScenarioKey: `scenario-${i}`,
  scenario: `Scenario ${i}`,
  status: "passed",
  evalResults: [{ id: "tone", name: "Tone", score: 0.9, passed: true }],
}));
const CALLS = {
  tasks: TASKS,
  columns: [{ key: "tone", label: "Tone", group: "Evaluations" }],
  groups: Array.from({ length: GROUPS }, (_, g) => ({
    label: `Group ${g}`,
    count: ROWS_PER_GROUP,
    rows: TASKS.slice(g * ROWS_PER_GROUP, (g + 1) * ROWS_PER_GROUP),
    agg: {},
  })),
  facets: {},
  statusCounts: { passed: TASKS.length },
  count: TASKS.length,
  totalPages: 1,
  isLoading: false,
};

const table = () => (
  <RunTraceTable
    executionId="run-1"
    onOpenCall={() => {}}
    onRerunScenarios={() => {}}
    evalActions={{ runTestId: "test-1", canRun: true }}
  />
);

// Opens every group, then counts from zero.
const renderAllRows = async () => {
  const user = userEvent.setup();
  const view = render(table());
  await user.click(screen.getByRole("checkbox", { name: "Expand all" }));
  expect(screen.getAllByText("Scenario 199").length).toBeGreaterThan(0);
  rows.rendered = 0;
  return { user, view };
};

beforeEach(() => {
  rows.rendered = 0;
  useRunCalls.mockReturnValue(CALLS);
});

describe("RunTraceTable with 200 calls on screen", () => {
  it("renders only the ticked call's row", async () => {
    const { user } = await renderAllRows();
    const tick = screen.getByRole("checkbox", { name: "Select Scenario 60" });
    await user.click(tick);
    expect(tick).toBeChecked();
    expect(rows.rendered).toBe(1);

    await user.click(
      screen.getByRole("checkbox", { name: "Select Scenario 61" }),
    );
    expect(rows.rendered).toBe(2);
  });

  it("renders only a group's rows when the group is ticked", async () => {
    const { user } = await renderAllRows();
    await user.click(
      screen.getByRole("checkbox", { name: "Select calls in Group 2" }),
    );
    expect(
      screen.getByRole("checkbox", { name: "Select Scenario 149" }),
    ).toBeChecked();
    expect(rows.rendered).toBe(ROWS_PER_GROUP);
  });

  it("renders no row when an eval column's menu opens", async () => {
    const { user } = await renderAllRows();
    await user.click(screen.getByRole("button", { name: "Actions for Tone" }));
    expect(screen.getByTestId("eval-menu")).toHaveTextContent("Tone");
    expect(rows.rendered).toBe(0);
  });

  it("renders no row when the run page renders again with new handlers", async () => {
    const { view } = await renderAllRows();
    view.rerender(table());
    expect(rows.rendered).toBe(0);
  });

  it("leaves the other groups' rows alone when a group closes", async () => {
    const { user } = await renderAllRows();
    await user.click(screen.getByText("Group 1"));
    expect(screen.queryByText("Scenario 60")).toBeNull();
    expect(rows.rendered).toBe(0);
  });

  it("opens a call with the handler the page passed last", async () => {
    const { user, view } = await renderAllRows();
    const onOpenCall = vi.fn();
    view.rerender(
      <RunTraceTable
        executionId="run-1"
        onOpenCall={onOpenCall}
        onRerunScenarios={() => {}}
        evalActions={{ runTestId: "test-1", canRun: true }}
      />,
    );
    await user.click(screen.getAllByText("Scenario 3")[0]);
    expect(onOpenCall).toHaveBeenCalledWith(TASKS[3]);
  });
});
