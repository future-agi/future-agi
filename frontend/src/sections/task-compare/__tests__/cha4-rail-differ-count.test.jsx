// The rail's "Tasks where runs differ" count uses the same rule as the
// "Scores differ" marker, including a difference that is only a score.
import React from "react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { render, screen } from "@testing-library/react";
import { palette } from "src/theme/palette";
import { expect, it, vi } from "vitest";
import TaskRail, { RAIL_WIDTH } from "../TaskRail";
import {
  railFilterOf,
  railSets,
  scoresDiffer,
  trialScore,
} from "../workspaceModel";

const theme = createTheme({ palette: palette("light") });
const scored = (value, trials = [1]) => ({
  trials,
  failed_evals: trials.map(() => []),
  scores: { helpfulness: { value, status: "assessed", n: 1 } },
});
const matrix = (cellsByRow) => ({
  rows: cellsByRow.map((cells, i) => ({
    row_id: `r${i + 1}`,
    n: i + 1,
    label: `T${i + 1}`,
    cells,
  })),
});
const setsOf = (cellsByRow) =>
  railSets(matrix(cellsByRow), { runIds: ["A", "B"], baselineId: "A" });

it("lists a task whose runs differ only by score", () => {
  const sets = setsOf([{ A: scored(0.9), B: scored(0.4) }]);
  expect(sets.differ).toEqual(["r1"]);
  // The marker's rule on the same two scores.
  expect(
    scoresDiffer([trialScore(scored(0.9)), trialScore(scored(0.4))]),
  ).toBe(true);
});

it("does not list a task whose runs agree on result and score", () => {
  const sets = setsOf([{ A: scored(0.7), B: scored(0.7) }]);
  expect(sets.differ).toEqual([]);
  expect(scoresDiffer([0.7, 0.7])).toBe(false);
  expect(scoresDiffer([0.7, null])).toBe(false);
});

it("still lists a pass/fail difference", () => {
  const sets = setsOf([
    {
      A: { trials: [1], failed_evals: [[]] },
      B: { trials: [0], failed_evals: [["order_found"]] },
    },
  ]);
  expect(sets.differ).toEqual(["r1"]);
});

it("renders the filtered rail count from the shared rule", () => {
  const rows = matrix([
    { A: scored(0.9), B: scored(0.4) },
    { A: scored(0.5), B: scored(0.5) },
  ]).rows;
  const sets = railSets({ rows }, { runIds: ["A", "B"], baselineId: "A" });
  render(
    <ThemeProvider theme={theme}>
      <TaskRail
        rows={rows}
        sets={sets}
        rail="differ"
        runs={[
          { run_id: "A", label: "#1A" },
          { run_id: "B", label: "#1B" },
        ]}
        laneIds={["A", "B"]}
        width={RAIL_WIDTH}
        onRail={vi.fn()}
        onSelectRow={vi.fn()}
        onCollapse={vi.fn()}
      />
    </ThemeProvider>,
  );
  expect(
    screen.getByText(`${railFilterOf("differ").long} (1)`),
  ).toBeInTheDocument();
});
