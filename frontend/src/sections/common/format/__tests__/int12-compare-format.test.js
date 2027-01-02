// The compare formatter: every number on the compare page (Matrix, Data,
// hover cards, legends) is rounded the same way, and other screens keep
// fmtCost exactly as it was.
import { describe, expect, it } from "vitest";
import {
  fmtCompareLatency,
  fmtCompareLatencyDelta,
  fmtComparePct,
  fmtComparePts,
  fmtCompareRatio,
  fmtCompareUsd,
  fmtCompareUsdDelta,
  fmtCost,
} from "../fmt";
import { evaluatorLabel } from "../evaluatorLabel";

describe("compare amount (USD)", () => {
  it("keeps 2 significant figures under one cent", () => {
    expect(fmtCompareUsd(0.0013333333333)).toBe("$0.0013");
    expect(fmtCompareUsd(0.00133333333333)).toBe("$0.0013");
    expect(fmtCompareUsd(0.0012)).toBe("$0.0012");
    expect(fmtCompareUsd(0.000041)).toBe("$0.000041");
    expect(fmtCompareUsd("0.0013333333333")).toBe("$0.0013");
  });

  it("uses cents from one cent up", () => {
    expect(fmtCompareUsd(1.2389)).toBe("$1.24");
    expect(fmtCompareUsd(0.0032)).toBe("$0.0032");
    expect(fmtCompareUsd(0.011)).toBe("$0.01");
    expect(fmtCompareUsd(0.21)).toBe("$0.21");
    expect(fmtCompareUsd(1240)).toBe("$1,240.00");
    expect(fmtCompareUsd(0.00999)).toBe("$0.01");
  });

  it("reads $0.00 for zero and a dash when missing", () => {
    expect(fmtCompareUsd(0)).toBe("$0.00");
    expect(fmtCompareUsd(null)).toBe("—");
    expect(fmtCompareUsd(undefined)).toBe("—");
    expect(fmtCompareUsd("abc")).toBe("—");
  });

  it("signs deltas with the true minus sign", () => {
    expect(fmtCompareUsd(-0.0013333)).toBe("−$0.0013");
    expect(fmtCompareUsdDelta(0.00041234)).toBe("+$0.00041");
    expect(fmtCompareUsdDelta(-1.234)).toBe("−$1.23");
    expect(fmtCompareUsdDelta(0)).toBe("±$0.00");
    expect(fmtCompareUsdDelta(1e-15)).toBe("±$0.00");
  });

  it("leaves the shared amount formatter unchanged for other screens", () => {
    expect(fmtCost(0.0041)).toBe("$0.0041");
    expect(fmtCost(0.00133333333333)).toBe("$0.00133333333333");
  });
});

describe("compare latency", () => {
  it("is whole ms under a second and one decimal above", () => {
    expect(fmtCompareLatency(914.4)).toBe("914 ms");
    expect(fmtCompareLatency(1234)).toBe("1.2 s");
    expect(fmtCompareLatency(1300)).toBe("1.3 s");
    expect(fmtCompareLatency(42_160)).toBe("42.2 s");
    expect(fmtCompareLatency(999.6)).toBe("1.0 s");
    expect(fmtCompareLatency(null)).toBe("—");
  });

  it("signs latency deltas", () => {
    expect(fmtCompareLatencyDelta(120)).toBe("+120 ms");
    expect(fmtCompareLatencyDelta(-1234)).toBe("−1.2 s");
    expect(fmtCompareLatencyDelta(0.2)).toBe("±0 ms");
  });
});

describe("compare percent, points and ratios", () => {
  it("prints percentages with 1 decimal", () => {
    expect(fmtComparePct(0.9)).toBe("90.0%");
    expect(fmtComparePct(1)).toBe("100.0%");
    expect(fmtComparePct(0)).toBe("0.0%");
    expect(fmtComparePct(0.86666)).toBe("86.7%");
  });

  it("prints points signed with 1 decimal", () => {
    expect(fmtComparePts(-40)).toBe("−40.0 pts");
    expect(fmtComparePts(2.25)).toBe("+2.3 pts");
    expect(fmtComparePts(0.01)).toBe("±0.0 pts");
  });

  it("prints ratios as 1.3×", () => {
    expect(fmtCompareRatio(0.0016, 0.0012)).toBe("1.3×");
    expect(fmtCompareRatio(1.333333)).toBe("1.3×");
    expect(fmtCompareRatio(1, 0)).toBe("—");
  });
});

describe("evaluator label", () => {
  it("prefers the saved display name", () => {
    expect(
      evaluatorLabel({ name: "answer_correctness", display_name: "Accuracy" }),
    ).toBe("Accuracy");
    expect(evaluatorLabel({ id: "x", displayName: "Tone check" })).toBe(
      "Tone check",
    );
  });

  it("turns an id into words when nothing is saved", () => {
    expect(evaluatorLabel("answer_correctness")).toBe("Answer correctness");
    expect(evaluatorLabel({ name: "answer_correctness" })).toBe(
      "Answer correctness",
    );
    expect(
      evaluatorLabel({
        name: "answer_correctness",
        display_name: "answer_correctness",
      }),
    ).toBe("Answer correctness");
    expect(evaluatorLabel({ eval_name: "toxicity" })).toBe("Toxicity");
  });

  it("keeps names that are already words", () => {
    expect(evaluatorLabel("Answer correctness")).toBe("Answer correctness");
    expect(evaluatorLabel(null)).toBe("");
  });
});
