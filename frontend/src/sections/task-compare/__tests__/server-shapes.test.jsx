/* eslint-disable react/prop-types */
// Side by side on the server's own answers. The matrix sends a row's inputs as
// `values` and no `title` (services/results_matrix.py), so the task list showed
// only row numbers. A check's `key` is the evaluator's id and its `name` the
// evaluator's name (services/task_comparison.py), so the page showed ids. And
// a failed check never names a step, so the last step must not be blamed.
import React from "react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";
import { toLaneSteps } from "src/sections/common/Align/milestones";
import { marksOfLane } from "src/sections/common/Trajectory/trajectoryMarkers";
import CheckChips from "../CheckChips";
import ExpectedCard from "../ExpectedCard";
import TaskRail, { RAIL_WIDTH } from "../TaskRail";
import { firstWrongLineOf } from "../whyModel";
import { pipTooltip } from "../workspaceModel";

const theme = createTheme({ palette: palette("light") });
const wrapper = ({ children }) => (
  <ThemeProvider theme={theme}>{children}</ThemeProvider>
);
afterEach(cleanup);

const matrixRow = (id, label, values) => ({
  row_id: id,
  label,
  expected: { value: null },
  metadata: {},
  group_values: {},
  values,
  source: null,
  cells: { "run-a": { trials: [1] }, "run-b": { trials: [0] } },
});
const ROWS = [
  matrixRow("r1", "1", { question: "Where is my parcel?", tone: "calm" }),
  matrixRow("r2", "2", { question: "Refund my broken mixer" }),
  // An older native run keeps the stored envelope, keyed by column id.
  matrixRow("r3", "3", { values: { "6d1f": "Cancel my subscription" } }),
];
const RUNS = [
  { run_id: "run-a", label: "#1" },
  { run_id: "run-b", label: "#2" },
];
const rail = (props) =>
  render(
    <TaskRail
      rows={ROWS}
      sets={{ all: ROWS.map((r) => r.row_id) }}
      rail="all"
      runs={RUNS}
      laneIds={["run-a", "run-b"]}
      width={RAIL_WIDTH}
      onRail={vi.fn()}
      onSelectRow={vi.fn()}
      onCollapse={vi.fn()}
      {...props}
    />,
    { wrapper },
  );
const shownLabels = () =>
  [...document.querySelectorAll("[data-row-label]")].map((el) =>
    el.getAttribute("data-row-label"),
  );

describe("the task list", () => {
  it("shows the text of each task beside its number", () => {
    rail();
    const nav = within(screen.getByRole("navigation", { name: "Tasks" }));
    expect(nav.getByText("Where is my parcel?")).toBeInTheDocument();
    expect(nav.getByText("Refund my broken mixer")).toBeInTheDocument();
    expect(nav.getByText("Cancel my subscription")).toBeInTheDocument();
  });

  it("finds a task by its words, and nothing by 'undefined'", () => {
    rail();
    fireEvent.click(screen.getByRole("button", { name: "Find a task" }));
    const field = screen.getByRole("textbox", { name: "Find a task" });
    fireEvent.change(field, { target: { value: "broken mixer" } });
    expect(shownLabels()).toEqual(["2"]);
    fireEvent.change(field, { target: { value: "undefined" } });
    expect(shownLabels()).toEqual([]);
  });

  it("names the task on the folded strip", () => {
    rail({ collapsed: true });
    expect(
      screen.getByRole("button", { name: "2 · Refund my broken mixer" }),
    ).toBeInTheDocument();
  });
});

const ID = "3f1c9a52-6d1e-4a3b-9c55-2f6f0f1f7a10";
const TWIN = "8b7e2d40-1111-4a3b-9c55-2f6f0f1f7a10";
const rowCheck = (key, name) => ({
  key,
  name,
  description: name,
  kind: "check",
});
const trialCheck = {
  key: ID,
  name: "Correctness",
  passed: false,
  score: 0,
  reason: null,
};

describe("evaluator names", () => {
  it("reads the name on the Expected card, also for two evaluators of one name", () => {
    render(
      <ExpectedCard
        row={{
          expected_summary: "It arrives on Friday",
          checks: [rowCheck(ID, "Correctness"), rowCheck(TWIN, "Correctness")],
        }}
      />,
      { wrapper },
    );
    fireEvent.click(screen.getByRole("button", { name: /^Expected:/ }));
    expect(screen.getAllByText("Correctness")).toHaveLength(2);
    expect(screen.queryByText(ID)).toBeNull();
  });

  it("leaves the results grid's chips as they are", () => {
    render(<CheckChips checks={[rowCheck("order_found", "Order found")]} />, {
      wrapper,
    });
    expect(screen.getByText("order_found")).toBeInTheDocument();
  });

  it("reads the name on a failed trial's dot and on its card", () => {
    const trial = { trial: 2, outcome: "fail", checks: [trialCheck] };
    expect(pipTooltip(trial)).toBe("Trial 2 · failed · Correctness ✕");
    // An answer from before the name was sent keeps the key.
    expect(
      pipTooltip({ ...trial, checks: [{ key: "k", passed: false }] }),
    ).toBe("Trial 2 · failed · k ✕");
  });
});

// services/task_trace_steps.py steps_of: plain spans, never an end state.
const span = (n, type, name, failed = false) => ({
  n,
  id: `span-${n}`,
  trace_id: "trace-1",
  type,
  name,
  ms: 12,
  input: { q: "x" },
  output: failed ? null : { a: "y" },
  status: failed ? "error" : "ok",
  error: failed ? "Timeout" : null,
  model: null,
  provider: null,
  tokens: null,
  cost: null,
  mode: null,
});
const lane = (steps) => ({
  id: "run-a",
  label: "#1",
  steps: toLaneSteps(steps, { runKind: "agent" }),
  checks: [trialCheck],
});

describe("the first wrong step of a failed run", () => {
  it("is not claimed when no step failed", () => {
    const l = lane([span(1, "llm", "plan"), span(2, "tool", "lookup_order")]);
    expect(l.steps).toHaveLength(2);
    expect(marksOfLane(l)).toMatchObject({
      firstWrongStepN: null,
      firstWrongStep: null,
      failedChecks: [trialCheck],
    });
    expect(firstWrongLineOf(l)).toBeNull();
  });

  it("is the step that failed when there is one", () => {
    const l = lane([
      span(1, "llm", "plan"),
      span(2, "tool", "lookup_order", true),
      span(3, "llm", "answer"),
    ]);
    expect(marksOfLane(l).firstWrongStepN).toBe(2);
    expect(firstWrongLineOf(l)).toBe(
      "First wrong step · step 2 · failed Correctness",
    );
  });
});
