import { describe, expect, it } from "vitest";
import { cellTraceChipProps } from "../traceChipModel";

describe("cellTraceChipProps missing trace handling", () => {
  it("returns state none / No trace when terminal row has missing, null, or blank trace_ids", () => {
    const missing = cellTraceChipProps({
      trace_summary: [{ status: "ok", steps: 2 }],
    });
    expect(missing.state).toBe("none");
    expect(missing.label).toBe("No trace");

    const nullEntry = cellTraceChipProps({
      trace_summary: [{ status: "ok", steps: 2 }],
      trace_ids: [null],
    });
    expect(nullEntry.state).toBe("none");
    expect(nullEntry.label).toBe("No trace");

    const blankEntry = cellTraceChipProps({
      trace_summary: [{ status: "ok", steps: 2 }],
      trace_ids: ["   "],
    });
    expect(blankEntry.state).toBe("none");
    expect(blankEntry.label).toBe("No trace");
  });

  it("returns ok chip when trace_summary and trace_id are both present", () => {
    const tid = "a".repeat(32);
    const ok = cellTraceChipProps({
      trace_summary: [{ status: "ok", steps: 2, tool_calls: 1 }],
      trace_ids: [tid],
    });
    expect(ok.state).toBe("ok");
    expect(ok.label).not.toBe("No trace");
  });
});
