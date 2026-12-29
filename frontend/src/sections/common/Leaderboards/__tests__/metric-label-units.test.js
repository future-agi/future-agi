import { describe, expect, it } from "vitest";
import { metricLabel, metricUnitOf, metricValueText } from "../metricDisplay";

describe("metricLabel", () => {
  it("turns a snake_case key into words with its unit in brackets", () => {
    expect(metricLabel({ name: "latency_ms" })).toBe("Latency");
    expect(metricLabel({ name: "cost_usd" })).toBe("Cost (USD)");
    expect(metricLabel({ name: "response_time_s" })).toBe("Response time");
  });

  it("humanizes a key with no unit", () => {
    expect(metricLabel({ name: "answer_correctness" })).toBe(
      "Answer correctness",
    );
    expect(metricLabel({ key: "eval:task_completion" })).toBe(
      "Task completion",
    );
  });

  it("keeps a name the author wrote in words", () => {
    expect(metricLabel({ name: "Helpfulness" })).toBe("Helpfulness");
    expect(metricLabel({ name: "Answer correctness" })).toBe(
      "Answer correctness",
    );
  });

  it("adds a declared unit once", () => {
    expect(metricLabel({ name: "Latency", unit: "ms" })).toBe("Latency");
    expect(metricLabel({ name: "latency_ms", unit: "ms" })).toBe("Latency");
  });

  it("says nothing for a missing metric", () => {
    expect(metricLabel(null)).toBe("");
  });
});

describe("metricUnitOf", () => {
  it("reads a declared unit, else a unit suffix of the name", () => {
    expect(metricUnitOf({ name: "x", unit: "ms" })).toBe("ms");
    expect(metricUnitOf({ name: "latency_ms" })).toBe("ms");
    expect(metricUnitOf({ name: "cost_usd" })).toBe("usd");
    expect(metricUnitOf({ name: "answer_correctness" })).toBe(null);
  });
});

describe("metricValueText", () => {
  it("shows a millisecond metric the way Time (p50) shows time", () => {
    expect(metricValueText({ name: "latency_ms" }, 718)).toBe("0.7 s");
    expect(metricValueText({ name: "latency_ms" }, 1192.95)).toBe("1.2 s");
  });

  it("shows a rate and a percentage metric as percentages", () => {
    expect(
      metricValueText({ name: "ok", output_type: "pass_fail" }, 0.85),
    ).toBe("85.0%");
    expect(
      metricValueText({ name: "helpfulness", output_type: "percentage" }, 0.72),
    ).toBe("72.0%");
  });

  it("shows a USD metric with a dollar sign", () => {
    expect(metricValueText({ name: "cost_usd" }, 0.0016)).toBe("$0.0016");
  });

  it("shows a missing value as a dash", () => {
    expect(metricValueText({ name: "latency_ms" }, null)).toBe("—");
  });
});
