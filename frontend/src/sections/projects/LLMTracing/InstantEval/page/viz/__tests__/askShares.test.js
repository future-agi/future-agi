import { describe, expect, it, vi } from "vitest";
import {
  compactCount,
  formatShares,
  shortCount,
  wholePercents,
} from "../askAnswers";
import { legendAnswers } from "../vizParts";

vi.mock("src/components/iconify", () => ({ default: () => null }));

const sum = (values) => values.reduce((total, value) => total + value, 0);

// A group's "k of n" fits its column: "2.4k of 2.4k", not "2,417 of 2,4…".
describe("shortCount", () => {
  it("shortens past a thousand and keeps smaller counts whole", () => {
    expect(shortCount(2417)).toBe("2.4k");
    expect(shortCount(12480)).toBe("12.5k");
    expect(shortCount(999)).toBe("999");
    expect(shortCount(undefined)).toBe("–");
  });

  it("writes large counts as the design does: no decimal from 100k, M for millions", () => {
    expect(shortCount(184230)).toBe("184k");
    expect(shortCount(99940)).toBe("99.9k");
    expect(shortCount(1234567)).toBe("1.2M");
    expect(shortCount(12345678)).toBe("12M");
    expect(shortCount(999999)).toBe("1M");
    expect(shortCount(2000)).toBe("2k");
  });
});

describe("compactCount", () => {
  it("rounds small counts whole and keeps the design's units", () => {
    expect(compactCount(940)).toBe("940");
    expect(compactCount(999.6)).toBe("1k");
    expect(compactCount(12400)).toBe("12.4k");
    expect(compactCount(1200000)).toBe("1.2M");
    expect(compactCount(null)).toBe("–");
  });
});

describe("wholePercents", () => {
  it("gives a 70.5 / 29.5 split 71 / 29, not 71 / 30", () => {
    const percents = wholePercents([705, 295], 1000);
    expect(percents).toEqual([71, 29]);
    expect(sum(percents)).toBe(100);
  });

  it("rounds as usual when there is no tie", () => {
    expect(wholePercents([50, 3], 53)).toEqual([94, 6]);
    expect(wholePercents([708, 292], 1000)).toEqual([71, 29]);
  });

  it("gives the points left to the largest remainders, ties to the earlier answer", () => {
    expect(wholePercents([1, 1, 1], 3)).toEqual([34, 33, 33]);
    const sevenths = wholePercents([1, 1, 1, 1, 1, 1, 1], 7);
    expect(sevenths).toEqual([15, 15, 14, 14, 14, 14, 14]);
    expect(sum(sevenths)).toBe(100);
    // 33.4 / 33.3 / 33.3: the largest remainder takes the point.
    expect(wholePercents([333, 334, 333], 1000)).toEqual([33, 34, 33]);
  });

  it("adds up to what the counts cover when some answers are elsewhere", () => {
    // 66.6% listed, the rest under a label the question no longer lists.
    const percents = wholePercents([333, 333], 1000);
    expect(percents).toEqual([34, 33]);
    expect(sum(percents)).toBe(67);
    expect(wholePercents([50, 30], 100)).toEqual([50, 30]);
  });

  it("is all zero with nothing answered", () => {
    expect(wholePercents([0, 0], 0)).toEqual([0, 0]);
    expect(wholePercents([0, 0], Number.NaN)).toEqual([0, 0]);
  });
});

describe("formatShares", () => {
  it("shows the shares of one whole adding up to 100%", () => {
    expect(formatShares([705, 295], 1000)).toEqual(["71%", "29%"]);
    expect(formatShares([1000, 0], 1000)).toEqual(["100%", "0%"]);
  });

  it("never shows 0% for an answer someone gave, nor 100% beside one", () => {
    expect(formatShares([996, 4], 1000)).toEqual([">99%", "<1%"]);
    expect(formatShares([9990, 5, 5], 10000)).toEqual([">99%", "<1%", "<1%"]);
  });

  it("shows 0% for each answer with nothing answered", () => {
    expect(formatShares([0, 0], 0)).toEqual(["0%", "0%"]);
  });
});

describe("legendAnswers", () => {
  it("carries each answer's share as the legend shows it", () => {
    const question = {
      configId: "cfg",
      answerType: "yes_no",
      labels: ["Yes", "No"],
    };
    const summary = { total: 1000, counts: { cfg: { Yes: 705, No: 295 } } };
    const legend = legendAnswers(summary, question);
    expect(legend.map((entry) => entry.shareText)).toEqual(["71%", "29%"]);
    // The share itself stays exact for the charts.
    expect(legend.map((entry) => entry.share)).toEqual([0.705, 0.295]);
  });

  it("keeps each shown share with its answer when a category legend sorts", () => {
    const question = {
      configId: "cfg",
      answerType: "category",
      labels: ["Refund", "Order status", "Account"],
    };
    // 14.3 / 71.4 / 14.3: rounded one by one they would add up to 99.
    const summary = {
      total: 7,
      counts: { cfg: { Refund: 1, "Order status": 5, Account: 1 } },
    };
    expect(
      legendAnswers(summary, question).map((entry) => [
        entry.answer,
        entry.shareText,
      ]),
    ).toEqual([
      ["Order status", "72%"],
      ["Refund", "14%"],
      ["Account", "14%"],
    ]);
  });
});
