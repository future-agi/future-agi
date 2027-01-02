// Side by side · a rail score over several tries is a mean. The matrix cell
// carries the mean of a run's tries, while a lane shows the one try it is
// showing, so a multi-try run's rail number is labelled "mean" (and its dot
// says "Mean score … over N tries"). A single-try run reads as before. The
// rail legend names the score dot.
import React from "react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { cleanup, render, screen, within } from "@testing-library/react";
import { palette } from "src/theme/palette";
import { afterEach, describe, expect, it, vi } from "vitest";
import TaskRail, { RAIL_WIDTH, passedOf } from "../TaskRail";
import { dotOf } from "../workspaceModel";

const theme = createTheme({ palette: palette("light") });

const RUN_A = { run_id: "run-a", label: "#1A", name: "Policy agent" };
const RUN_B = { run_id: "run-b", label: "#1B", name: "Draft agent" };
const RUNS = [RUN_A, RUN_B];

// A finished, score-only matrix cell over `tries` tries; `value` is the
// row's assessed mean, as the matrix sends it.
const scoreCell = (value, tries = 1) => ({
  trials: Array.from({ length: tries }, () => null),
  trace_ids: Array.from({ length: tries }, (_, i) => `trace-${i}`),
  trace_summary: Array.from({ length: tries }, () => ({ status: "completed" })),
  scores: { completeness: { value, status: "assessed", n: tries } },
});
const row = (id, label, title, a, b) => ({
  row_id: id,
  label,
  title,
  cells: { [RUN_A.run_id]: a, [RUN_B.run_id]: b },
});

const ROWS = [
  row("t1", "T1", "One try each", scoreCell(0.9), scoreCell(0.25)),
  row("t2", "T2", "Several tries", scoreCell(0.88, 3), scoreCell(0.4, 3)),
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

describe("a rail score over several tries says it is a mean", () => {
  it("labels a single-try score as the lane does", () => {
    expect(dotOf(scoreCell(0.9)).summary).toBe("Score 0.90");
    expect(passedOf(ROWS[0], RUNS).scoreIsMean).toBe(false);
  });

  it("labels a multi-try score as a mean over its tries", () => {
    expect(dotOf(scoreCell(0.88, 3)).summary).toBe(
      "Mean score 0.88 over 3 tries",
    );
    expect(passedOf(ROWS[1], RUNS).scoreIsMean).toBe(true);
  });

  it("prefixes the rail line with 'mean' only for multi-try runs", () => {
    mountRail();
    expect(within(rowEl("T1")).getByText("0.90 · 0.25")).toBeVisible();
    expect(within(rowEl("T2")).getByText("mean 0.88 · 0.40")).toBeVisible();
    expect(
      within(rowEl("T2")).getByLabelText("#1A · Mean score 0.88 over 3 tries"),
    ).toHaveAttribute("data-tone", "score");
  });

  it("names the score dot in the rail legend", () => {
    mountRail();
    const legend = document.querySelector("[data-rail-legend]");
    expect(legend).not.toBeNull();
    expect(legend.textContent).toMatch(/passed\s+failed\s+mixed\s+scored/);
  });
});
