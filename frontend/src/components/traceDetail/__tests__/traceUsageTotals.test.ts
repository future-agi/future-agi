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
    id: "root-span",
    parent_span_id: null,
    total_tokens: 149583,
    prompt_tokens: 106023,
    completion_tokens: 43560,
    cost: 0,
  };

  const traceSummary = {
    total_tokens: 179401,
    total_prompt_tokens: 130160,
    total_completion_tokens: 49241,
    total_cost: 0.052542,
  };

  it("uses rolled-up trace summary metrics when the canonical root span is shown", () => {
    expect(
      resolveSpanUsageMetrics(rootSpan, { isRootSpan: true, traceSummary }),
    ).toEqual({
      totalTokens: 179401,
      promptTokens: 130160,
      completionTokens: 49241,
      cost: 0.052542,
    });
  });

  it("keeps a child span's own metrics even when traceSummary is present", () => {
    const childSpan = {
      id: "llm-child",
      parent_span_id: "root-span",
      total_tokens: 1063,
      prompt_tokens: 150,
      completion_tokens: 913,
      cost: 0.004715,
    };
    expect(
      resolveSpanUsageMetrics(childSpan, { isRootSpan: false, traceSummary }),
    ).toEqual({
      totalTokens: 1063,
      promptTokens: 150,
      completionTokens: 913,
      cost: 0.004715,
    });
  });

  it("preserves explicit null summary total_cost instead of falling back to root span zero", () => {
    expect(
      resolveSpanUsageMetrics(rootSpan, {
        isRootSpan: true,
        traceSummary: { total_tokens: 43071, total_cost: null },
      }),
    ).toEqual({
      totalTokens: 43071,
      promptTokens: 106023,
      completionTokens: 43560,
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
      totalTokens: 149583,
      promptTokens: 106023,
      completionTokens: 43560,
      cost: 0,
    });
  });
});
