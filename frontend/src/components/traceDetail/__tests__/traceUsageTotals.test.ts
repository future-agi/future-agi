import { describe, expect, it } from "vitest";
import {
  getSummaryRootSpanId,
  resolveSpanUsageMetrics,
} from "../traceUsageTotals";

describe("getSummaryRootSpanId", () => {
  it("returns the first span without a parent_span_id", () => {
    const spans = [
      { observation_span: { id: "orphan-1", parent_span_id: "missing" } },
      { observation_span: { id: "root-1", parent_span_id: null } },
      { observation_span: { id: "root-2", parent_span_id: "" } },
    ];
    expect(getSummaryRootSpanId(spans)).toBe("root-1");
  });

  it("returns null when there are no spans or only orphan spans", () => {
    expect(getSummaryRootSpanId(null)).toBeNull();
    expect(getSummaryRootSpanId([])).toBeNull();
    expect(
      getSummaryRootSpanId([
        { observation_span: { id: "orphan-1", parent_span_id: "missing" } },
      ]),
    ).toBeNull();
  });
});

describe("resolveSpanUsageMetrics", () => {
  const rootSpan = {
    id: "0000000000000001",
    parent_span_id: null,
    total_tokens: 12000,
    prompt_tokens: 8000,
    completion_tokens: 4000,
    cost: 0,
  };

  const traceSummary = {
    total_tokens: 15400,
    total_prompt_tokens: 10200,
    total_completion_tokens: 5200,
    total_cost: 0.0525,
  };

  it("uses rolled-up trace summary metrics when the canonical root span is shown", () => {
    expect(
      resolveSpanUsageMetrics(rootSpan, { isRootSpan: true, traceSummary }),
    ).toEqual({
      totalTokens: 15400,
      promptTokens: 10200,
      completionTokens: 5200,
      cost: 0.0525,
    });
  });

  it("keeps a child span's own metrics even when traceSummary is present", () => {
    const childSpan = {
      id: "0000000000000002",
      parent_span_id: "0000000000000001",
      total_tokens: 1500,
      prompt_tokens: 900,
      completion_tokens: 600,
      cost: 0.0047,
    };
    expect(
      resolveSpanUsageMetrics(childSpan, { isRootSpan: false, traceSummary }),
    ).toEqual({
      totalTokens: 1500,
      promptTokens: 900,
      completionTokens: 600,
      cost: 0.0047,
    });
  });

  it("preserves explicit null summary total_cost instead of falling back to root span zero", () => {
    expect(
      resolveSpanUsageMetrics(rootSpan, {
        isRootSpan: true,
        traceSummary: { total_tokens: 25000, total_cost: null },
      }),
    ).toEqual({
      totalTokens: 25000,
      promptTokens: 8000,
      completionTokens: 4000,
      cost: null,
    });
  });

  it("preserves verified zero trace summary cost", () => {
    expect(
      resolveSpanUsageMetrics(
        { total_tokens: 0, prompt_tokens: 0, completion_tokens: 0, cost: null },
        {
          isRootSpan: true,
          traceSummary: {
            total_tokens: 18,
            total_prompt_tokens: 11,
            total_completion_tokens: 7,
            total_cost: 0,
          },
        },
      ),
    ).toEqual({
      totalTokens: 18,
      promptTokens: 11,
      completionTokens: 7,
      cost: 0,
    });
  });

  it("supports camelCase summary keys and falls back when traceSummary is omitted", () => {
    expect(
      resolveSpanUsageMetrics(rootSpan, {
        isRootSpan: true,
        traceSummary: {
          totalTokens: 500,
          totalPromptTokens: 300,
          totalCompletionTokens: 200,
          totalCost: 0.025,
        },
      }),
    ).toEqual({
      totalTokens: 500,
      promptTokens: 300,
      completionTokens: 200,
      cost: 0.025,
    });

    expect(
      resolveSpanUsageMetrics(rootSpan, {
        isRootSpan: true,
        traceSummary: null,
      }),
    ).toEqual({
      totalTokens: 12000,
      promptTokens: 8000,
      completionTokens: 4000,
      cost: 0,
    });
  });
});
