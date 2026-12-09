/* eslint-disable react/prop-types -- the grid stub only reads the props it renders */
import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import TaskUsageTab from "../TaskUsageTab";

const run = vi.hoisted(() => ({
  id: "run-1",
  eval_name: "mock-judge-1",
  status: "success",
  score: 1,
  result: "Passed",
  created_at: "2026-11-27T16:57:10Z",
  detail: {
    eval_name: "mock-judge-1",
    model: "mock-model-1",
    span_name: "mock-span",
    span_id: "span-1",
    trace_id: "trace-1",
  },
}));

vi.mock("../../hooks/useTaskUsage", () => ({
  useTaskUsageChart: () => ({ data: { stats: {}, chart: [], evals: [] } }),
  useTaskUsageLogs: () => ({ data: { results: [run], count: 1 } }),
}));
vi.mock("src/components/data-table", () => ({
  DataTable: ({ data, onRowClick }) =>
    data.map((row) => (
      <button key={row.id} type="button" onClick={() => onRowClick(row)}>
        {row.eval_name}
      </button>
    )),
  DataTablePagination: () => null,
}));
vi.mock("../TaskRunTraceDrawer", () => ({ default: () => null }));
vi.mock("src/sections/evals/components/UsageChart", () => ({
  default: () => null,
}));
vi.mock("src/sections/evals/components/DatasetTestMode", () => ({
  JsonValueTree: () => null,
}));
vi.mock("src/sections/projects/DateTimeRangePicker", () => ({
  default: () => null,
}));
vi.mock("@monaco-editor/react", () => ({ default: () => null }));

function openRunAt(width, height) {
  vi.stubGlobal("innerWidth", width);
  vi.stubGlobal("innerHeight", height);
  render(<TaskUsageTab taskId="task-1" projectId="project-1" />);
  fireEvent.click(screen.getByRole("button", { name: run.eval_name }));

  let panel = screen.getByText("Ran at").parentElement;
  while (panel && getComputedStyle(panel).position !== "absolute") {
    panel = panel.parentElement;
  }
  expect(panel).not.toBeNull();
  expect(getComputedStyle(panel.parentElement).position).toBe("relative");
  return panel;
}

// jsdom doesn't lay out boxes. The Usage tab's containing block spans the
// viewport on a phone, so resolve the panel's width cap against that width.
function panelWidth({ width, maxWidth }) {
  const resolve = (value) =>
    /(?:%|vw)$/.test(value)
      ? (parseFloat(value) / 100) * window.innerWidth
      : parseFloat(value);
  return Math.min(resolve(width), resolve(maxWidth) || Infinity);
}

describe("TaskUsageTab run panel fit", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("keeps the detail panel and its labels inside a 390px viewport", () => {
    const panel = openRunAt(390, 844);
    [
      "Ran at",
      "Score",
      "Result",
      "Status",
      "Eval",
      "Model",
      "Span",
      "Span ID",
      "Trace ID",
    ].forEach((label) => expect(screen.getByText(label)).toBeVisible());

    const style = getComputedStyle(panel);
    expect(style.right).toBe("0px");
    expect(parseFloat(style.marginRight || "0")).toBe(0);
    expect(style.transform).toBe("none");
    expect(window.innerWidth - panelWidth(style)).toBeGreaterThanOrEqual(0);
  });

  it("keeps the detail panel 480px wide on desktop", () => {
    const panel = openRunAt(1440, 900);
    expect(panelWidth(getComputedStyle(panel))).toBe(480);
  });
});
