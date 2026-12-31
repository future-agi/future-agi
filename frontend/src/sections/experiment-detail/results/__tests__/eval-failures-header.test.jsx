// A finished experiment whose evals all failed read `Completed` in the
// header while every eval cell read `Not scored · the evaluation failed` in
// faint grey, cut off. The header now says how many evals were not scored
// and why; the cell text is readable and shows its full text on hover.
/* eslint-disable react/prop-types */
import React from "react";
import { describe, expect, it, vi } from "vitest";
import { Typography } from "@mui/material";
import { render, screen } from "src/utils/test-utils";
import { ScoreCellRenderer } from "../cells/MetricCells";
import {
  evalFailures,
  evalFailuresTip,
  withEvalFailures,
} from "../evalFailureShare";

vi.mock("src/components/iconify", () => ({
  default: ({ icon }) => <span data-icon={icon} />,
}));

const RUN = "run-1";
const EXECUTOR_DOWN =
  "Code executor unavailable: the code-executor service could not be reached";
const SANDBOX =
  "The code sandbox could not be reached; ask your administrator.";
const failed = (explanation) => ({
  value: null,
  status: "not_assessed",
  n: 0,
  error_trials: 1,
  ...(explanation ? { explanation } : {}),
});
const row = (id, scores) => ({
  example_id: id,
  results: { [RUN]: { status: "completed", scores } },
});

describe("Experiment header with evals that failed", () => {
  const rows = [
    row("e1", { a: failed(EXECUTOR_DOWN), b: failed(), c: { value: 1 } }),
    row("e2", { a: failed(EXECUTOR_DOWN), b: { value: 0, error_trials: 0 } }),
  ];

  it("counts the failed eval cells of the runs shown", () => {
    expect(evalFailures(rows, [RUN])).toEqual({ count: 3, reason: SANDBOX });
    expect(evalFailures(rows, ["other"]).count).toBe(0);
  });

  it("says next to Completed how many evals were not scored and why", () => {
    const f = evalFailures(rows, [RUN]);
    expect(withEvalFailures("Completed", f)).toBe(
      "Completed · 3 scores missing",
    );
    expect(withEvalFailures("Completed", { count: 1 })).toBe(
      "Completed · 1 score missing",
    );
    expect(withEvalFailures("Completed", { count: 0 })).toBe("Completed");
    expect(evalFailuresTip(f)).toBe(
      `3 scores are missing. ${SANDBOX} Get them on the experiment's Data tab: open the menu of the evaluator's column and choose Re-score this eval.`,
    );
  });
});

describe("Failed eval cell", () => {
  it("is readable and shows its full text on hover", () => {
    render(
      <>
        <Typography color="text.disabled">faint</Typography>
        <ScoreCellRenderer
          data={row("e1", { m: failed(EXECUTOR_DOWN) })}
          context={{
            defsByKey: { m: { key: "m", name: "Code eval" } },
            runsById: { [RUN]: { run_id: RUN, status: "Completed" } },
          }}
          runId={RUN}
          metricKey="m"
        />
      </>,
    );
    const text = screen.getByText("Not scored · the evaluation failed");
    expect(text.getAttribute("aria-label")).toBe(
      `Not scored: the evaluation failed. It is left out of the pass rate.\n${SANDBOX}`,
    );
    expect(getComputedStyle(text).color).not.toBe(
      getComputedStyle(screen.getByText("faint")).color,
    );
  });
});
