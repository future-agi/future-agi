// Side by side · the "N of M steps match" count agrees with the per-step
// difference marks. A milestone row where only one riding model call
// (draft_answer) differs used to count every step of the row as a
// mismatch: "0 of 6 steps match · 1 row differs" beside a table where
// retrieve_policy and check_tone read identical (frame f236).
import React from "react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { cleanup, render, screen } from "@testing-library/react";
import { alignLanes } from "src/sections/common/Align/milestones";
import { palette } from "src/theme/palette";
import { afterEach, describe, expect, it, vi } from "vitest";
import { OneStep } from "../StepCell";
import { changeOf } from "../StepsView";
import { stepRows } from "../stepModel";
import { stepsMatchText } from "../workspaceModel";

const theme = createTheme({ palette: palette("light") });

// One milestone (retrieve_policy) with two model calls riding after it.
const laneSteps = (draft) => [
  {
    n: 1,
    kind: "tool",
    name: "retrieve_policy",
    input: { topic: "refunds" },
    output: "Refunds within 30 days",
    isMilestone: true,
    ms: 950,
  },
  { n: 2, kind: "think", name: "draft_answer", output: draft, ms: 500 },
  { n: 3, kind: "think", name: "check_tone", output: "polite", ms: 120 },
];
const lane = (id, draft) => ({ id, label: id, steps: laneSteps(draft) });

const F236 = alignLanes(lane("run-1", "You can get a refund."), [
  lane("run-2", "Refunds are not possible."),
]);
const F250 = alignLanes(lane("run-1", "You can get a refund."), [
  lane("run-2", "You can get a refund."),
]);

const marks = (align) =>
  stepRows({
    rows: align.rows,
    lanes: [
      { id: "run-1", steps: laneSteps("x") },
      { id: "run-2", steps: laneSteps("y") },
    ],
    level: "all",
  }).rows.map((b) =>
    b.cells.map((c) =>
      [...c.lines]
        .sort((x, y) => x.n - y.n)
        .map((ln) => [ln.step.name, ln.differs]),
    ),
  );

afterEach(() => {
  cleanup();
});

describe("the step-match count reads the per-step marks", () => {
  it("reproduces f236: one milestone row whose draft_answer differs", () => {
    expect(F236.rows).toHaveLength(1);
    const [row] = F236.rows;
    expect(row.cells.map((c) => c.subSteps.length)).toEqual([2, 2]);
    expect(row.change).toBe("changed");
    expect(changeOf(row, 1)).toBe("steps");
  });

  it("counts only the differing draft_answer steps as not matching", () => {
    expect(stepsMatchText(F236)).toBe("4 of 6 steps match · 1 row differs");
  });

  it("marks exactly the steps the count leaves out, in both lanes", () => {
    expect(marks(F236)).toEqual([
      [
        [
          ["retrieve_policy", false],
          ["draft_answer", true],
          ["check_tone", false],
        ],
        [
          ["retrieve_policy", false],
          ["draft_answer", true],
          ["check_tone", false],
        ],
      ],
    ]);
  });

  it("keeps f250's identical task at every step", () => {
    expect(F250.rows.map((r) => r.change)).toEqual(["same"]);
    expect(stepsMatchText(F250)).toBe("6 of 6 steps match");
    expect(
      marks(F250)
        .flat(2)
        .every(([, d]) => d === false),
    ).toBe(true);
  });

  it("counts a differing milestone step and keeps its identical riders", () => {
    const a = lane("run-1", "same");
    const b = lane("run-2", "same");
    b.steps[0] = { ...b.steps[0], output: "Refunds within 14 days" };
    const align = alignLanes(a, [b]);
    expect(changeOf(align.rows[0], 1)).toBe("output");
    expect(stepsMatchText(align)).toBe("4 of 6 steps match · 1 row differs");
  });

  it("shows the difference mark on a differing line only", () => {
    const [{ cells }] = stepRows({
      rows: F236.rows,
      lanes: [
        { id: "run-1", steps: laneSteps("x") },
        { id: "run-2", steps: laneSteps("y") },
      ],
      level: "all",
    }).rows;
    render(
      <ThemeProvider theme={theme}>
        {cells[1].lines.map((ln) => (
          <OneStep key={ln.n} line={ln} onToggle={vi.fn()} />
        ))}
      </ThemeProvider>,
    );
    const marked = screen.getAllByLabelText("Differs from the baseline");
    expect(marked).toHaveLength(1);
    expect(marked[0]).toHaveTextContent("~");
    expect(marked[0].closest("[data-step-n]")).toHaveAttribute(
      "data-step-n",
      "2",
    );
  });
});

describe("a differing model call always shows with its mark", () => {
  // Level `milestones` hides a model call without a story beat. One that
  // differs would then be counted as not matching with no mark on screen.
  const storyLane = (id, draft) => ({
    id,
    steps: laneSteps(draft),
    story: [{ step_n: 1, text: "Looked up the refund policy" }],
  });
  const linesOf = (align, lanes) =>
    stepRows({ rows: align.rows, lanes, level: "milestones" }).rows.map((b) =>
      b.cells.map((c) =>
        [...c.lines]
          .sort((x, y) => x.n - y.n)
          .map((ln) => [ln.step.name, ln.differs]),
      ),
    );

  it("shows the differing call, marked, and hides the identical one", () => {
    const lanes = [storyLane("run-1", "yes"), storyLane("run-2", "no")];
    const shown = [
      ["retrieve_policy", false],
      ["draft_answer", true],
    ];
    expect(linesOf(F236, lanes)).toEqual([[shown, shown]]);
    expect(stepsMatchText(F236)).toBe("4 of 6 steps match · 1 row differs");
  });

  it("keeps every model call of an identical row hidden", () => {
    const lanes = [storyLane("run-1", "yes"), storyLane("run-2", "yes")];
    const shown = [["retrieve_policy", false]];
    expect(linesOf(F250, lanes)).toEqual([[shown, shown]]);
  });
});
