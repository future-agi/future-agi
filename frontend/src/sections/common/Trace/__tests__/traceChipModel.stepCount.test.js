// regression matrix step 02: a Matrix cell's trace_summary carries only the
// try's status (results_grid.result_cell), so the chip has no step count.
// Side by side counts the recorded steps (task-compare trialMetrics) and
// read "1 step" for the same trace while the chip read "0 steps". Like
// alignSteps.totalsText(), a count of zero or an unknown count is not shown.
import { describe, expect, it } from "vitest";
import { cellTraceChipProps, traceSummaryLabel } from "../traceChipModel";

const cell = (summary) => ({ trace_summary: [summary] });

describe("trace chip step count matches Side by side", () => {
  it("does not say 0 steps for a Matrix cell whose summary has no counts", () => {
    const chip = cellTraceChipProps(
      cell({ status: "completed", trial_number: 1, carried: false }),
    );
    expect(chip.state).toBe("ok");
    expect(chip.label).not.toMatch(/\b0 (steps|tool calls)\b/);
    expect(chip.label).toBe("Trace");
    expect(chip.tooltip).toBe("Trace");
  });

  it("leaves zero counts out of the label, as totalsText does", () => {
    expect(traceSummaryLabel({ steps: 3, tool_calls: 0, llm_calls: 1 })).toBe(
      "3 steps",
    );
    expect(traceSummaryLabel({ steps: 0, tool_calls: 0 })).toBe("Trace");
    expect(traceSummaryLabel({ steps: 1, tool_calls: 1, llm_calls: 0 })).toBe(
      "1 step · 1 tool call",
    );
  });

  it("does not name step 0 for a failed try with no step count", () => {
    expect(cellTraceChipProps(cell({ status: "error" })).label).toBe("Failed");
    expect(
      cellTraceChipProps(
        cell({ status: "error", error: { text: "lookup_customer 404" } }),
      ).label,
    ).toBe("Failed · lookup_customer 404");
    expect(
      cellTraceChipProps(
        cell({ status: "error", error: { text: "timed out", timeout_s: 600 } }),
      ).label,
    ).toBe("Timed out · 600 s");
  });
});

describe("missing trace_id guard", () => {
  it("shows No trace when trace_ids entry is null even if trace_summary status is completed", () => {
    const props = cellTraceChipProps(
      {
        trace_ids: [null],
        trace_summary: [{ status: "completed", steps: 0 }],
      },
      1,
    );
    expect(props.state).toBe("none");
    expect(props.label).toBe("No trace");
  });
});
