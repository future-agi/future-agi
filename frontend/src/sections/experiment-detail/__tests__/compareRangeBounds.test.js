// Two success rates, or two 0 to 1 scores, differ by at most 100 pts: no 95%
// range on a compare screen goes past that. The level is decided on the range
// before it is bounded.
import { describe, expect, it } from "vitest";
import {
  confidenceOf,
  noiseRangeOf,
  pairSignificanceText,
  scoreConfidenceOf,
} from "../compareSummary";

const deltas = (...ds) => [new Map(ds.map((d, i) => [`r${i + 1}`, d]))];

describe("the 95% range of a score-only pair", () => {
  it("stays within -100 to 100 pts for row deltas -1, -1, 0", () => {
    const c = scoreConfidenceOf(deltas(-1, -1, 0));
    // Unbounded: -0.667 +/- 0.653 = -1.32 to -0.013.
    expect(c.range.lo).toBe(-1);
    expect(c.range.hi).toBeCloseTo(-0.0133, 3);
    expect(c.range.mean).toBeCloseTo(-2 / 3, 9);
    expect(c.level).toBe("drop");
    expect(
      pairSignificanceText({
        summary: { range: null, scoreRange: c.range, confidence: c },
      }),
    ).toBe(
      "Confidence: Worse beyond noise (95% range \u2212100 to \u22121 pts of score).",
    );
  });

  it("bounds the upper end the same way", () => {
    const c = scoreConfidenceOf(deltas(1, 1, 0));
    expect(c.range.hi).toBe(1);
    expect(c.level).toBe("gain");
  });

  it("leaves a range inside the bounds as it is", () => {
    const { range } = scoreConfidenceOf(deltas(0.1, 0.2, 0.3));
    expect(range.lo).toBeCloseTo(0.0868, 3);
    expect(range.hi).toBeCloseTo(0.3132, 3);
  });

  it("does not bound a number output on a wider scale", () => {
    const { range } = scoreConfidenceOf(deltas(-10, -10, -4));
    expect(range.lo).toBeLessThan(range.mean);
    expect(range.hi).toBeGreaterThan(range.mean);
  });
});

describe("the 95% range of a success difference", () => {
  it("bounds a served paired interval and keeps its level", () => {
    const compare = { deltaPts: -66.7, ci95Pts: 65.3 };
    const range = noiseRangeOf(compare);
    expect(range.lo).toBe(-100);
    expect(range.hi).toBeCloseTo(-1.4, 9);
    expect(confidenceOf(compare).level).toBe("drop");
    expect(noiseRangeOf({ deltaPts: 66.7, ci95Pts: 65.3 }).hi).toBe(100);
  });

  it("bounds the compare's own range", () => {
    expect(noiseRangeOf({ range: { lo: -132, hi: 104 } })).toEqual({
      lo: -100,
      hi: 100,
    });
  });
});
