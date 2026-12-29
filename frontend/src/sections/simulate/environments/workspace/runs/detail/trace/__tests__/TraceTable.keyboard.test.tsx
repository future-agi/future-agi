import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { render, screen } from "src/utils/test-utils";
import RunTraceTable from "../RunTraceTable";

const { useRunCalls } = vi.hoisted(() => ({ useRunCalls: vi.fn() }));
vi.mock("@mui/material", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  Fade: ({ in: shown, children }: { in: boolean; children: ReactNode }) =>
    shown ? children : null,
}));
vi.mock("src/api/simulate-environments/runDetail", () => ({ useRunCalls }));

const TASK = {
  id: "call-1",
  sourceScenarioKey: "scenario-1",
  scenario: "Refund a late order",
  status: "passed",
};

const onOpenCall = vi.fn();
const renderTable = () => {
  render(
    <RunTraceTable
      executionId="run-1"
      onOpenCall={onOpenCall}
      onRerunScenarios={() => {}}
    />,
  );
  return userEvent.setup();
};
const rowOf = (text: string) => {
  const row = screen.getAllByText(text)[0].closest("tr");
  if (!row) throw new Error(`No row shows ${text}`);
  return row;
};

beforeEach(() => {
  onOpenCall.mockClear();
  useRunCalls.mockReturnValue({
    tasks: [TASK],
    columns: [],
    groups: [{ label: "Refunds", count: 1, rows: [TASK], agg: {} }],
    facets: {},
    statusCounts: { passed: 1 },
    count: 1,
    totalPages: 1,
    isLoading: false,
  });
});

describe("The calls table from the keyboard", () => {
  it("folds a group with Enter and Space", async () => {
    const user = renderTable();
    const group = rowOf("Refunds");
    expect(group).toHaveAttribute("aria-expanded", "false");
    group.focus();
    await user.keyboard("{Enter}");
    expect(group).toHaveAttribute("aria-expanded", "true");
    expect(rowOf(TASK.scenario)).toBeInTheDocument();
    await user.keyboard(" ");
    expect(screen.queryByText(TASK.scenario)).toBeNull();
  });

  it("opens a call with Enter, and leaves its tick to its own box", async () => {
    const user = renderTable();
    rowOf("Refunds").focus();
    await user.keyboard("{Enter}");
    await user.tab();
    await user.tab();
    expect(rowOf(TASK.scenario)).toHaveFocus();
    await user.keyboard("{Enter}");
    expect(onOpenCall).toHaveBeenCalledWith(TASK);

    onOpenCall.mockClear();
    const tick = screen.getByRole("checkbox", {
      name: `Select ${TASK.scenario}`,
    });
    tick.focus();
    await user.keyboard(" ");
    expect(tick).toBeChecked();
    await user.keyboard("{Enter}");
    expect(onOpenCall).not.toHaveBeenCalled();
  });
});
