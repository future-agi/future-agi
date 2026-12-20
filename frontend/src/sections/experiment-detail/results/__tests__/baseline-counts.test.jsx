import React from "react";
import { afterEach, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "src/utils/test-utils";
import {
  rowsWithOutput,
  withHideEmpty,
} from "src/sections/common/filters/hideEmpty";
import ResultMetricHeader from "../headers/ResultMetricHeader";
import { buildResultColumns } from "../resultsColumns";

vi.mock("src/components/iconify", () => ({ default: () => null }));
afterEach(cleanup);

const runs = ["base", "candidate", "other"].map((run_id) => ({ run_id }));
const metrics = ["eval:quality", "eval:safety"].map((key) => ({
  key,
  name: key,
}));
const counts = (improved, regressed, unchanged, not_comparable = 0) => ({
  improved,
  regressed,
  unchanged,
  not_comparable,
});
const aggregate = { n: 3, n_na: 1, improved: 2, regressed: 1 };
const emptyCell = {
  output: "",
  scores: { "eval:quality": { value: 1, status: "assessed" } },
};
const response = {
  rows: [
    { example_id: "empty", results: { base: emptyCell, candidate: emptyCell } },
  ],
  summary: {
    runs,
    metrics,
    aggregates: { "eval:quality": { candidate: aggregate } },
  },
  vs_baseline: {
    "eval:quality": {
      base: counts(12, 3, 40),
      candidate: counts(12, 3, 40),
      other: counts(0, 5, 8, 2),
    },
    "eval:safety": { candidate: counts(1, 0, 3) },
  },
};
const column = (
  data = response,
  runId = "candidate",
  key = "eval:quality",
  pills = [],
) =>
  buildResultColumns({
    summary: data.summary,
    vsBaseline: data.vs_baseline,
    baselineId: "base",
    pills,
    runsById: Object.fromEntries(runs.map((run) => [run.run_id, run])),
  })
    .find((group) => group.groupId === key)
    .children.find((child) => child.cellRendererParams.runId === runId);

it.each([
  ["candidate", "eval:quality", "12 improved · 3 regressed · 40 unchanged"],
  [
    "other",
    "eval:quality",
    "0 improved · 5 regressed · 8 unchanged · 2 not comparable",
  ],
  ["candidate", "eval:safety", "1 improved · 0 regressed · 3 unchanged"],
])("shows exact counts for %s and %s", (runId, key, text) => {
  const col = column(response, runId, key);
  render(<ResultMetricHeader {...col.headerComponentParams} />);
  expect(screen.getByTestId("result-baseline-counts").textContent).toBe(text);
  expect(col.autoHeaderHeight).toBe(true);
});

it.each([false, true])("labels server counts with hide-empty %s", (on) => {
  const data = on ? rowsWithOutput(response) : response;
  expect(data.rows).toHaveLength(on ? 0 : 1);
  const col = column(data, "candidate", "eval:quality", withHideEmpty([], on));
  render(<ResultMetricHeader {...col.headerComponentParams} />);
  expect(screen.getByTestId("result-baseline-counts").textContent).toBe(
    `12 improved · 3 regressed · 40 unchanged${on ? " · before hiding empty outputs" : ""}`,
  );
});

it.each([null, undefined, {}])(
  "hides unavailable counts (%#)",
  (vs_baseline) => {
    const col = column({ ...response, vs_baseline });
    render(<ResultMetricHeader {...col.headerComponentParams} />);
    expect(screen.queryByTestId("result-baseline-counts")).toBeNull();
  },
);

it("hides counts on the baseline even when supplied", () => {
  const props = column(response, "base").headerComponentParams;
  expect(props.baselineCounts).toBeUndefined();
  render(<ResultMetricHeader {...props} baselineCounts={counts(12, 3, 40)} />);
  expect(screen.queryByTestId("result-baseline-counts")).toBeNull();
});

it("preserves aggregate status and movement controls", () => {
  const props = column().headerComponentParams;
  const onMovement = vi.fn();
  render(<ResultMetricHeader {...props} onMovement={onMovement} />);
  expect(screen.getByTestId("metric-header-note").textContent).toBe(
    "1 N/A (25%)",
  );
  fireEvent.click(screen.getByRole("button", { name: "1 regressed" }));
  expect(onMovement).toHaveBeenCalledWith("regressed");
});
