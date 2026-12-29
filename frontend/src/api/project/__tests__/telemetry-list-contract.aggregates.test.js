import { describe, expect, it } from "vitest";
import { parsePrototypeTraceListResponse } from "../telemetry-list-contract";

describe("parsePrototypeTraceListResponse aggregates", () => {
  const basePayload = {
    status: true,
    result: {
      column_config: [],
      metadata: {
        total_rows: 2,
      },
      table: [{ trace_id: "trace-1" }, { trace_id: "trace-2" }],
    },
  };

  it("preserves trace-level aggregates when present", () => {
    const aggregates = {
      total_traces: 2,
      total_cost: 0.25,
      avg_cost: 0.125,
      avg_tokens: 450,
      avg_latency: 320,
    };

    const parsed = parsePrototypeTraceListResponse({
      ...basePayload,
      result: {
        ...basePayload.result,
        aggregates,
      },
    });

    expect(parsed.aggregates).toEqual(aggregates);
  });

  it("returns null aggregates when omitted by the response", () => {
    const parsed = parsePrototypeTraceListResponse(basePayload);
    expect(parsed.aggregates).toBeNull();
  });
});
