import { describe, expect, it } from "vitest";
import { resolveBindings } from "../resolveBindings";

const spans = [
  {
    id: "llm-1",
    name: "llm turn 1",
    observation_type: "llm",
    latency_ms: 420,
  },
  {
    id: "llm-2",
    name: "llm turn 2",
    observation_type: "llm",
    latency_ms: 640,
  },
  {
    id: "tool-1",
    name: "search",
    observation_type: "tool",
    latency_ms: 140,
  },
];

const traceData = {
  spans,
  summary: {
    totalSpans: 3,
    errorCount: 1,
    totalDurationMs: 1000,
    zero: 0,
  },
  trace: { id: "trace-1" },
};

const computeMetric = (compute, valueFormat) =>
  resolveBindings(
    [
      {
        id: "metric",
        type: "metric_card",
        dataBinding: { compute, valueFormat },
      },
    ],
    traceData,
  )[0].config.value;

describe("Imagine metric_card compute expression parser", () => {
  it("respects multiplication and division precedence over addition and subtraction", () => {
    expect(
      computeMetric("summary.totalSpans + summary.totalSpans * 2"),
    ).toBe("9");
    expect(computeMetric("10 - 6 / 2")).toBe("7");
    expect(computeMetric("20 / 4 / 2")).toBe("2.5");
    expect(computeMetric("10 - 3 - 2")).toBe("5");
  });

  it("evaluates parenthesized and nested expressions", () => {
    expect(computeMetric("(summary.totalSpans + 1) * 2")).toBe("8");
    expect(
      computeMetric("((summary.totalSpans + 2) * (summary.errorCount + 3)) / 4"),
    ).toBe("5");
    expect(
      computeMetric("(summary.errorCount / summary.totalSpans) * 100", "{value}%"),
    ).toBe("33.33%");
  });

  it("supports unary minus and unary plus", () => {
    expect(computeMetric("-summary.totalSpans + 10")).toBe("7");
    expect(computeMetric("-(summary.totalSpans + 1)")).toBe("-4");
    expect(computeMetric("2 * -summary.totalSpans")).toBe("-6");
    expect(computeMetric("+summary.totalSpans + 2")).toBe("5");
  });

  it("combines span aggregates with parentheses and precedence", () => {
    expect(
      computeMetric(
        "(max(spans.latency_ms, observation_type=llm) + min(spans.latency_ms, observation_type=llm)) / 2",
        "{value}ms",
      ),
    ).toBe("530ms");
    expect(
      computeMetric(
        "summary.totalDurationMs - avg(spans.latency_ms, observation_type=llm) / 2",
        "{value}ms",
      ),
    ).toBe("735ms");
  });

  it("renders a dash on division by zero or malformed arithmetic expressions", () => {
    expect(computeMetric("summary.totalDurationMs / summary.zero")).toBe("—");
    expect(computeMetric("10 / (2 - 2)")).toBe("—");
    expect(computeMetric("(summary.totalSpans + 1")).toBe("—");
    expect(computeMetric("summary.totalSpans + 1)")).toBe("—");
    expect(computeMetric("()")).toBe("—");
    expect(computeMetric("summary.totalSpans + * 2")).toBe("—");
    expect(computeMetric("1.2.3 + 4")).toBe("—");
  });
});
