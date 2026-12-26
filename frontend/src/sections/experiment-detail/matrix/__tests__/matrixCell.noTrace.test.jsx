// A Matrix cell whose first try recorded no trace (its `trace_ids[0]` is
// null) shows a muted `No trace` chip that says why and opens nothing,
// never an active `Trace` button. A try with a trace keeps its button.
import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "src/utils/test-utils";
import MatrixCell from "../MatrixCell";

const cellOf = (traceIds) => ({
  trials: traceIds.map(() => true),
  trace_ids: traceIds,
  trace_summary: traceIds.map((_, i) => ({
    status: "completed",
    trial_number: i + 1,
    carried: false,
  })),
  failed_evals: traceIds.map(() => []),
});

afterEach(cleanup);

describe("a Matrix cell whose try has no trace", () => {
  it("shows No trace, not an active Trace button", () => {
    const onOpen = vi.fn();
    render(
      <MatrixCell
        cell={cellOf([null])}
        runLabel="#2"
        rowLabel="T1"
        runKind="upload"
        onOpen={onOpen}
      />,
    );
    expect(screen.queryByRole("button", { name: "Trace" })).toBeNull();
    const chip = screen.getByLabelText("No trace");
    expect(chip).toHaveAttribute("data-trace-state", "none");
    fireEvent.click(chip);
    expect(onOpen).not.toHaveBeenCalled();
  });

  it("keeps the Trace button for a try with a trace", () => {
    const onOpen = vi.fn();
    render(
      <MatrixCell
        cell={cellOf(["trace-1"])}
        runLabel="#1"
        rowLabel="T1"
        runKind="upload"
        onOpen={onOpen}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Trace" }));
    expect(onOpen).toHaveBeenCalledTimes(1);
  });
});
