// "Open full results" from a leaderboard showed an uploaded `latency_ms`
// evaluation as a bare number (1192.95) in red pass / fail cells. The read
// types the uploaded number as a score; the grid reads it as a time, in
// ms / s with no pass / fail colour, as the board does.
/* eslint-disable react/prop-types */
import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen } from "src/utils/test-utils";
import { heatColor } from "src/sections/common/Metrics/metricFormat";
import { ScoreCellRenderer } from "../MetricCells";
import { gridMetricDef } from "../../gridMetricDef";

vi.mock("src/components/iconify", () => ({
  default: ({ icon }) => <span data-icon={icon} />,
}));

const RUN = "run-1";
const METRIC = "metric-latency";
// summary.metrics item for an uploaded numeric metric (results_catalog).
const latency = {
  key: METRIC,
  name: "latency_ms",
  kind: "eval",
  output_type: "score",
  higher_is_better: false,
  pass_threshold: null,
};
const correctness = {
  key: "metric-correctness",
  name: "answer_correctness",
  kind: "eval",
  output_type: "score",
  higher_is_better: true,
};

const renderCell = (def, value) =>
  render(
    <ScoreCellRenderer
      data={{
        example_id: "e1",
        expected: { value: null },
        results: {
          [RUN]: {
            status: "completed",
            scores: { [def.key]: { value, n: 1, status: "assessed" } },
          },
        },
      }}
      context={{
        defsByKey: { [def.key]: def },
        runsById: { [RUN]: { run_id: RUN, status: "Completed" } },
      }}
      runId={RUN}
      metricKey={def.key}
    />,
  );

afterEach(cleanup);

describe("a latency evaluation's cell on the results grid", () => {
  it("reads in seconds with its unit", () => {
    renderCell(latency, 1192.95);
    expect(screen.getByText("1.19 s")).toBeInTheDocument();
    expect(screen.queryByText(/1,?192/)).toBeNull();
  });

  it("reads in ms under a second", () => {
    renderCell(latency, 711.85);
    expect(screen.getByText("712 ms")).toBeInTheDocument();
  });

  it("gets no pass / fail colour", () => {
    expect(heatColor(latency, 1192.95)).not.toBeNull();
    expect(heatColor(gridMetricDef(latency), 1192.95)).toBeNull();
  });

  it("leaves a 0-1 score as it was", () => {
    expect(gridMetricDef(correctness)).toBe(correctness);
    renderCell(correctness, 0.82);
    expect(screen.getByText("0.82")).toBeInTheDocument();
  });
});
