// A run whose matrix records no time but whose own latency_p50_ms is set
// shows that time in its cell, the same number the column sorts by.
import React from "react";
import { afterEach, describe, expect, it } from "vitest";
import { cleanup, render } from "src/utils/test-utils";
import { TimePerTaskCell, shownTimeMs } from "../LeaderboardSummaryCells";
import { leaderboardNumbers } from "../leaderboardVersions";
import { fmtSecs1 } from "../leaderboardHeadline";

const run = {
  run_id: "r1",
  label: "#r1",
  status: "Completed",
  listed: true,
  progress: { done: 1, total: 1 },
  latency_p50_ms: 2000,
};
const matrix = {
  rows: [
    {
      row_id: "row-0",
      cells: {
        r1: {
          trials: [1],
          trace_summary: [{ status: "completed" }],
          cost_usd: [null],
          wall_ms: [null],
        },
      },
    },
  ],
  columns: { r1: {} },
};
const context = {
  numbers: leaderboardNumbers([run], matrix, { noun: "task" }),
  baselineRun: null,
  baselineId: null,
  baselineLabel: null,
  showDeltas: false,
};

afterEach(cleanup);

describe("rr-time-cell-ignores-own-latency", () => {
  it("renders the run's own latency instead of 'Not recorded'", () => {
    const { container } = render(
      <TimePerTaskCell node={{ group: false, data: run }} data={run} context={context} />,
    );
    expect(shownTimeMs(run, context)).toBe(2000);
    expect(container.textContent).toContain(fmtSecs1(2000));
    expect(container.textContent).not.toContain("Not recorded");
  });
});
