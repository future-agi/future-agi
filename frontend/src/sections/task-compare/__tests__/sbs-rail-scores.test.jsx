// Side by side · the task rail reads the same result as the lanes. A task
// whose runs finished with a score but no pass / fail reads "Score 0.90" /
// "Score 0.25" in its lanes; the rail used to call every such task
// "— — Ran · not scored". It now shows each shown run's score in run order.
import React from "react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { cleanup, render, screen, within } from "@testing-library/react";
import { palette } from "src/theme/palette";
import { afterEach, describe, expect, it, vi } from "vitest";
import TaskRail, { RAIL_WIDTH, passedOf } from "../TaskRail";
import { dotOf, laneVerdict } from "../workspaceModel";

const theme = createTheme({ palette: palette("light") });
const UNSCORED = "Ran · not scored";

const RUN_A = { run_id: "run-a", label: "#1A", name: "Policy agent" };
const RUN_B = { run_id: "run-b", label: "#1B", name: "Draft agent" };
const RUNS = [RUN_A, RUN_B];

// A matrix cell of a finished try whose eval has no pass / fail rule.
const scoreCell = (value) => ({
  trials: [null],
  trace_ids: ["trace"],
  trace_summary: [{ status: "completed" }],
  scores: { completeness: { value, status: "assessed", n: 1 } },
});
const ranCell = () => ({
  trials: [null],
  trace_ids: ["trace"],
  trace_summary: [{ status: "completed" }],
});
const row = (id, label, title, a, b) => ({
  row_id: id,
  label,
  title,
  cells: { [RUN_A.run_id]: a, [RUN_B.run_id]: b },
});

const ROWS = [
  row("t1", "T1", "Refund policy answer", scoreCell(0.9), scoreCell(0.25)),
  row("t2", "T2", "Tone check", scoreCell(0.85), scoreCell(0.85)),
  row("t3", "T3", "Order lookup", scoreCell(0.6), scoreCell(0.4)),
  row("t4", "T4", "Greeting", ranCell(), ranCell()),
  row("t5", "T5", "Invoice follow-up", { trials: [1] }, { trials: [0] }),
  row("t6", "T6", "Score beside no score", scoreCell(0.7), ranCell()),
  row("t7", "T7", "Never ran", undefined, undefined),
];

const mountRail = () =>
  render(
    <ThemeProvider theme={theme}>
      <TaskRail
        rows={ROWS}
        sets={{ all: ROWS.map((r) => r.row_id) }}
        rail="all"
        runs={RUNS}
        laneIds={RUNS.map((r) => r.run_id)}
        width={RAIL_WIDTH}
        onRail={vi.fn()}
        onSelectRow={vi.fn()}
        onCollapse={vi.fn()}
      />
    </ThemeProvider>,
  );
const rowEl = (label) =>
  within(screen.getByRole("navigation", { name: "Tasks" }))
    .getAllByRole("button")
    .find((b) => b.getAttribute("data-row-label") === label);

afterEach(() => {
  cleanup();
});

describe("the rail shows the score each run's lane shows", () => {
  it("reads each shown run's score in run order, never 'Ran · not scored'", () => {
    mountRail();
    expect(within(rowEl("T1")).getByText("0.90 · 0.25")).toBeVisible();
    expect(within(rowEl("T2")).getByText("0.85 · 0.85")).toBeVisible();
    expect(within(rowEl("T3")).getByText("0.60 · 0.40")).toBeVisible();
    for (const label of ["T1", "T2", "T3"]) {
      expect(within(rowEl(label)).queryByText(UNSCORED)).toBeNull();
      expect(within(rowEl(label)).queryByText(/passed/)).toBeNull();
    }
  });

  it("draws the score dots in the score tone, labelled as the lanes label them", () => {
    mountRail();
    const t1 = within(rowEl("T1"));
    expect(t1.getByLabelText("#1A · Score 0.90")).toHaveAttribute(
      "data-tone",
      "score",
    );
    expect(t1.getByLabelText("#1B · Score 0.25")).toHaveAttribute(
      "data-tone",
      "score",
    );
  });

  it("agrees with the lane verdict for the same score", () => {
    const lane = {
      run_id: RUN_A.run_id,
      kind: "sdk",
      ran_row: true,
      trials: [
        {
          trial: 1,
          outcome: "unknown",
          scores: { completeness: { value: 0.9, passed: null } },
        },
      ],
    };
    const v = laneVerdict(lane);
    expect(v).toMatchObject({ key: "score", label: "Score 0.90" });
    expect(dotOf(scoreCell(0.9))).toMatchObject({
      tone: "score",
      summary: v.label,
      score: v.score,
    });
  });

  it("names a run without a score beside a scored one, in run order", () => {
    mountRail();
    expect(within(rowEl("T6")).getByText("0.70 · —")).toBeVisible();
    expect(within(rowEl("T6")).queryByText(UNSCORED)).toBeNull();
  });

  it("keeps 'Ran · not scored' only when no shown run has a score or a pass / fail", () => {
    mountRail();
    expect(within(rowEl("T4")).getByText(UNSCORED)).toBeVisible();
    expect(
      within(rowEl("T4")).getByLabelText(`#1A · ${UNSCORED}`),
    ).toBeInTheDocument();
  });

  it("keeps the pass / fail tally and 'not run' unchanged", () => {
    mountRail();
    expect(within(rowEl("T5")).getByText("1/2 passed")).toBeVisible();
    expect(within(rowEl("T7")).getByText("not run")).toBeVisible();
    expect(passedOf(ROWS[0], RUNS)).toMatchObject({ pass: 0, total: 0 });
    expect(passedOf(ROWS[4], RUNS)).toMatchObject({ pass: 1, total: 2 });
  });
});
