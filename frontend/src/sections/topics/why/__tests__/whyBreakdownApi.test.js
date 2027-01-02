import { describe, expect, it } from "vitest";
import { scopeFromSeed } from "src/sections/projects/observeScope";
import {
  alsoMovedOf,
  askQuestions,
  askSeed,
  asksAboutChange,
  causeHeadline,
  causeRows,
  changeWindows,
  compactNames,
  countWords,
  eventById,
  explainedTopic,
  formatLevel,
  formatPart,
  formatPartSize,
  formatSpan,
  groupNameOf,
  httpLink,
  keptWhereModel,
  landedAt,
  largestRemainder,
  notItReason,
  partDigits,
  promptDiffLines,
  promptDiffTitle,
  releaseNotes,
  releasedAs,
  releaseTools,
  reportQuestion,
  reportSeed,
  rolloutText,
  roundLikeHeadline,
  ruledOutRows,
  scopeText,
  segmentName,
  segmentPlural,
  segmentWord,
  sourceTip,
  versionSplit,
  waterfallDigits,
  waterfallModel,
  whereModel,
  wholePoints,
  changeChip,
  changePair,
  writtenPoints,
  windowLabel,
} from "../whyApi";
import {
  AGENT_AFTER,
  AGENT_AFTER_EVENT,
  AGENT_AFTER_SOURCE,
  ALL_STATES_SOURCES,
  ALSO_MOVED,
  EVEN_SPLIT,
  MODEL_EVENT,
  PROMPT_EVENT,
  PROMPT_WATERFALL,
  breakdownExplanation,
  explanation,
  serviceSplit,
} from "./whyFixtures";

const resultWith = (result) => breakdownExplanation({ result }).result;
// The same on a score, which keeps the headline's rounding at any size; a
// rate that moved 10 points or more is written in whole points instead.
const scoreWith = (result) =>
  resultWith({
    ...result,
    series: { ...explanation().result.series, unit: "" },
  });

const step = (label, d, eventId, source) => ({
  kind: "step",
  label,
  d,
  event_id: eventId,
  source,
});

const waterfall = (before, after, steps, rest, leads = null) => [
  { kind: "anchor", label: "Before", value: before },
  ...steps,
  { kind: "rest", label: "Not explained", d: rest, leads },
  { kind: "anchor", label: "After", value: after },
];

describe("largestRemainder, as the backend rounds a split", () => {
  // Each expectation is what the backend's largest_remainder returns for
  // the same input.
  it.each([
    ["the cause and a small rest", [-30.24, -0.76], -31, 0, [-30, -1], -31],
    ["a tie at a half", [-10.5, -10.5, -10], -31, 0, [-10, -11, -10], -31],
    ["tenths at a half", [-1.25, -1.25, -0.5], -3, 1, [-1.2, -1.3, -0.5], -3],
    ["a rise with a tie", [2.5, 2.5], 5, 0, [3, 2], 5],
    ["a rest that rounds to nothing", [-30.8, -0.2], -31, 0, [-31, 0], -31],
  ])("%s", (_label, parts, total, digits, shown, rounded) => {
    expect(largestRemainder(parts, total, digits)).toEqual([shown, rounded]);
  });

  it("keeps the rounded parts adding up where rounding each would not", () => {
    const [shown, total] = largestRemainder([-10.5, -10.5, -10], -31, 0);
    expect(shown.reduce((sum, part) => sum + part, 0)).toBe(total);
    const each = [-10.5, -10.5, -10].map((part) => Math.round(part));
    expect(each.reduce((sum, part) => sum + part, 0)).not.toBe(total);
  });

  it("rounds the total half away from zero", () => {
    expect(largestRemainder([], -2.5, 0)[1]).toBe(-3);
    expect(largestRemainder([], 2.5, 0)[1]).toBe(3);
    // A small drop rounds to 0, not to −0.
    expect(Object.is(largestRemainder([-0.2], -0.2, 0)[1], -0)).toBe(false);
  });
});

describe("partDigits and formatPart", () => {
  it("uses tenths below 5 and whole numbers from 5, like the backend", () => {
    expect(partDigits(-31, "%")).toBe(0);
    expect(partDigits(-4.9, "%")).toBe(1);
    expect(partDigits(5, "ms")).toBe(0);
    expect(partDigits(0.4, "USD")).toBe(3);
    expect(partDigits(2, "USD")).toBe(2);
    expect(partDigits(null, "%")).toBe(1);
  });

  it.each([
    [-30, "%", 0, "−30"],
    [2.5, "%", 1, "+2.5"],
    [120, "ms", 0, "+120 ms"],
    [0.015, "USD", 3, "+$0.015"],
    [-0.04, "%", 1, "0"],
    [null, "%", 0, "–"],
  ])("writes %s %s at %s decimals as %s", (value, unit, digits, text) => {
    expect(formatPart(value, unit, digits)).toBe(text);
  });

  it("keeps the trailing zeros when fixed, so parts read alike", () => {
    expect(formatPart(-10.45, "%", 2, true)).toBe("−10.45");
    expect(formatPart(-9.8, "%", 2, true)).toBe("−9.80");
    expect(formatPart(-9.8, "%", 2)).toBe("−9.8");
    expect(formatPart(120, "ms", 0, true)).toBe("+120 ms");
    // A part that rounds to nothing reads "0", not "0.000000".
    expect(formatPart(0, "%", 6, true)).toBe("0");
    expect(formatPart(-1e-9, "%", 6, true)).toBe("0");
  });
});

describe("the headline's rounding", () => {
  it.each([
    ["a part", 30.24, 1, 30.2],
    ["a drop", -30.87, 1, -30.9],
    ["an exact half, to the even neighbour", -30.25, 1, -30.2],
    // Written as halves, stored just off them: rounded as stored.
    ["30.15, stored as 30.1499…", 30.15, 1, 30.1],
    ["-30.85, stored as -30.8500…01", -30.85, 1, -30.9],
    ["30.95, stored as 30.9499…", 30.95, 1, 30.9],
    ["an exact half up to even", 3.5, 0, 4],
    ["an exact half down to even", 2.5, 0, 2],
    ["a small drop, as 0 not −0", -0.04, 1, 0],
  ])("rounds %s", (_label, value, digits, rounded) => {
    expect(Object.is(roundLikeHeadline(value, digits), rounded)).toBe(true);
  });

  it("uses the decimals the headline writes its numbers with", () => {
    // "30.2 of 31 points": three significant digits each.
    expect(waterfallDigits(-31, -30.24)).toBe(1);
    // "6.37 of 12 points": the points need two decimals.
    expect(waterfallDigits(-12, -6.37)).toBe(2);
    expect(waterfallDigits(-150, null)).toBe(0);
    expect(waterfallDigits(-0.015, null)).toBe(4);
    expect(waterfallDigits(null, null)).toBe(1);
    // A vanishing change stops at 6 decimals.
    expect(waterfallDigits(-1e-12, null)).toBe(6);
  });

  it.each([
    [92.3, "%", 1, "92.3%"],
    [92, "%", 1, "92%"],
    [1240, "ms", 0, "1,240 ms"],
    [0.042, "USD", 3, "$0.042"],
    [null, "%", 1, "–"],
  ])("writes the level %s %s at %s decimals as %s", (value, unit, d, text) => {
    expect(formatLevel(value, unit, d)).toBe(text);
  });
});

describe("one string for the cause's points", () => {
  const modelFor = (after, d, rest, make = scoreWith) =>
    waterfallModel(
      make({
        waterfall: waterfall(
          92,
          after,
          [step("Prompt v2.4", d, PROMPT_EVENT, "prompt")],
          rest,
        ),
      }),
    );
  // The cause's points as the bar and the row print them.
  const partText = (model) => {
    const cause = model.columns.find((c) => c.cause);
    return formatPart(cause.shown, model.unit, model.partDecimals, true);
  };

  it("writes a part's size with no sign and no unit, keeping its zeros", () => {
    expect(formatPartSize(-10.45, 2)).toBe("10.45");
    expect(formatPartSize(-10.4, 2)).toBe("10.40");
    expect(formatPartSize(10.4, 2)).toBe("10.40");
    expect(formatPartSize(-10.4, 2, false)).toBe("10.4");
    expect(formatPartSize(1240, 0)).toBe("1,240");
    expect(formatPartSize(0, 6)).toBe("0");
    expect(formatPartSize(null, 1)).toBe("–");
  });

  it.each([
    // A cause of −10.45 in a change of −9.8: two decimals.
    [82.2, -10.45, 0.65, "Prompt v2.4 · 10.4 of 9.8 points", "10.45"],
    // A cause of −10.4 beside +0.65: padded to "10.40".
    [82.25, -10.4, 0.65, "Prompt v2.4 · 10.4 of 9.75 points", "10.40"],
    // A rate that moved 31 points: whole points, as the title writes it.
    [61, -30.24, -0.76, "Prompt v2.4 · 30.2 of 31 points", "30", resultWith],
  ])(
    "writes the headline's cause as the bar does (after %s, cause %s)",
    (after, d, rest, saved, points, make) => {
      const model = modelFor(after, d, rest, make);
      expect(partText(model)).toBe(`−${points}`);
      const shown = causeHeadline(saved, model);
      expect(shown).toBe(saved.replace(/ · [\d.]+ of /, ` · ${points} of `));
      expect(shown.match(/([\d.,]+) of/)[1]).toBe(points);
    },
  );

  it("keeps a $ in front of the cause's points and the unit after them", () => {
    const model = {
      unit: "USD",
      partDecimals: 3,
      columns: [{ kind: "step", cause: true, d: -0.0153, shown: -0.015 }],
    };
    expect(causeHeadline("Model swap · $0.0153 of $0.02", model)).toBe(
      "Model swap · $0.015 of $0.02",
    );
    const ms = {
      unit: "ms",
      partDecimals: 1,
      columns: [{ kind: "step", cause: true, d: 120.4, shown: 120.4 }],
    };
    expect(formatPart(120.4, "ms", ms.partDecimals, true)).toBe("+120.4 ms");
    expect(causeHeadline("Model swap · 120 ms of 130 ms", ms)).toBe(
      "Model swap · 120.4 ms of 130 ms",
    );
  });

  it("keeps the saved headline with no cause, or a number that is not the cause's", () => {
    const model = modelFor(82.25, -10.4, 0.65);
    expect(causeHeadline("Prompt v2.4 · 12 of 9.75 points", model)).toBe(
      "Prompt v2.4 · 12 of 9.75 points",
    );
    expect(causeHeadline("Prompt v2.4 caused the drop", model)).toBe(
      "Prompt v2.4 caused the drop",
    );
    expect(causeHeadline("Prompt v2.4 · 10.4 of 9.75 points", null)).toBe(
      "Prompt v2.4 · 10.4 of 9.75 points",
    );
    const noCause = waterfallModel(
      resultWith({
        cause_event_id: null,
        waterfall: waterfall(
          92,
          82.25,
          [step("Prompt v2.4", -10.4, PROMPT_EVENT, "prompt")],
          0.65,
        ),
      }),
    );
    expect(causeHeadline("Prompt v2.4 · 10.4 of 9.75 points", noCause)).toBe(
      "Prompt v2.4 · 10.4 of 9.75 points",
    );
  });
});

describe("waterfallModel", () => {
  // The design's one rounding rule per story: a rate that moved 10 points
  // or more reads in whole points everywhere ("92% → −30 → −1 → 61%"), as
  // the title does. Its parts used to keep the headline's tenths ("−30.2").
  it("rounds a rate that moved 10 points or more in whole points, adding up to the change", () => {
    const model = waterfallModel(resultWith({}));
    expect(model.columns.map((c) => [c.kind, c.label])).toEqual([
      ["anchor", "Before"],
      ["step", "Prompt v2.4"],
      ["rest", "Not explained"],
      ["anchor", "After"],
    ]);
    const parts = model.columns.filter((c) => c.kind !== "anchor");
    expect(parts.map((c) => c.shown)).toEqual([-30, -1]);
    expect(model.total).toBe(-31);
    expect(model.digits).toBe(0);
    expect(model.written).toBe(true);
    const ends = model.columns.filter((c) => c.kind === "anchor");
    expect(ends.map((c) => c.shown)).toEqual([92, 61]);
    expect(model.columns[1]).toMatchObject({
      eventIds: [PROMPT_EVENT],
      lanes: ["prompt"],
      cause: true,
      head: true,
    });
  });

  it("gives the cause its rollout, and no other column", () => {
    const model = waterfallModel(resultWith({}));
    const rolled = model.columns.filter((c) => typeof c.rollout === "number");
    expect(rolled.map((c) => [c.label, c.rollout])).toEqual([
      ["Prompt v2.4", 0.84],
    ]);
    expect(rolloutText(rolled[0].rollout)).toBe("84% rolled out");
    // The rollout does not touch the rounding.
    expect(model.columns.map((c) => c.shown)).toEqual([92, -30, -1, 61]);
  });

  it("writes the title's levels and a whole change where the cause is a half", () => {
    // 92.1% to 60.6% with a cause of −31.5: the title reads "61% ↓31", so
    // the waterfall reads 92% −31 61%, with nothing left not explained.
    const model = waterfallModel(
      resultWith({
        waterfall: waterfall(
          92.1,
          60.6,
          [step("Prompt v2.4", -31.5, PROMPT_EVENT, "prompt")],
          0,
        ),
      }),
    );
    expect(model.columns.map((c) => c.shown)).toEqual([92, -31, 61]);
    expect(model.total).toBe(-31);
    expect(wholePoints(92.1, 60.6, "%")).toBe(-31);
    expect(causeHeadline("Prompt v2.4 · 31.5 of 31.5 points", model)).toBe(
      "Prompt v2.4 · 31 of 31 points",
    );
  });

  it("keeps tenths for a small move, a low level or any other unit", () => {
    expect(wholePoints(92, 82.2, "%")).toBeNull();
    expect(wholePoints(25, 4, "%")).toBeNull();
    expect(wholePoints(1200, 880, "ms")).toBeNull();
    expect(wholePoints(null, 61, "%")).toBeNull();
    expect(waterfallModel(scoreWith({})).written).toBe(false);
  });

  it("gives no rollout without a cause, or to a cause with neither ramp nor share", () => {
    const noCause = waterfallModel(resultWith({ cause_event_id: null }));
    expect(noCause.columns.some((c) => typeof c.rollout === "number")).toBe(
      false,
    );
    const base = explanation().result;
    const events = base.events.map((e) =>
      e.id === PROMPT_EVENT ? { ...e, ramp: null } : e,
    );
    // A live prompt version keeps no ramp: the share of the compared
    // sessions that had it says how far it had rolled out.
    const noRamp = waterfallModel(resultWith({ events }));
    expect(noRamp.columns[1].rollout).toBe(0.84);
    const { share: _share, ...unshared } = base.comparisons[PROMPT_EVENT];
    const neither = waterfallModel(
      resultWith({
        events,
        comparisons: { ...base.comparisons, [PROMPT_EVENT]: unshared },
      }),
    );
    expect(neither.columns[1].rollout).toBeNull();
  });

  it("keeps the cause at the headline's points where a shared rounding would not", () => {
    const parts = [-30.24, -0.63];
    // Rounded together, the spare tenth would go to the cause: −30.3.
    expect(largestRemainder(parts, -30.87, 1)[0]).toEqual([-30.3, -0.6]);
    const model = waterfallModel(
      scoreWith({
        waterfall: waterfall(
          92,
          61.13,
          [step("Prompt v2.4", parts[0], PROMPT_EVENT, "prompt")],
          parts[1],
        ),
      }),
    );
    // The headline reads "30.2 of 30.9 points".
    expect(model.columns.map((c) => c.shown)).toEqual([92, -30.2, -0.7, 61.1]);
    expect(model.total).toBe(-30.9);
  });

  it("rounds a cause written as a half the way the headline does", () => {
    // −30.15 is stored as −30.1499…, so the headline reads "30.1 of 31
    // points"; scaling it first would make an exact half and −30.2.
    const model = waterfallModel(
      scoreWith({
        waterfall: waterfall(
          92,
          61,
          [step("Prompt v2.4", -30.15, PROMPT_EVENT, "prompt")],
          -0.85,
        ),
      }),
    );
    expect(model.columns[1].shown).toBe(-30.1);
    expect(model.total).toBe(-31);
  });

  it("rounds Before like the parts, and After as Before plus the change", () => {
    const model = waterfallModel(
      scoreWith({
        waterfall: waterfall(
          92.25,
          61.5,
          [step("Prompt v2.4", -29.5, PROMPT_EVENT, "prompt")],
          -1.25,
        ),
      }),
    );
    const shown = model.columns.map((c) => c.shown);
    expect(shown).toEqual([92.3, -29.5, -1.3, 61.5]);
    expect(Number((shown[0] + shown[1] + shown[2]).toFixed(1))).toBe(shown[3]);
  });

  it("writes a cause of 10 or more and a change under 10 at the same decimals", () => {
    // The change needs two decimals (9.80), the cause one (10.4): both
    // are written with two, not "−10.45" beside "−9.8".
    const model = waterfallModel(
      scoreWith({
        waterfall: waterfall(
          92,
          82.2,
          [step("Prompt v2.4", -10.45, PROMPT_EVENT, "prompt")],
          0.65,
        ),
      }),
    );
    expect(model.digits).toBe(2);
    const cause = model.columns.find((c) => c.cause);
    expect(cause.shown).toBe(-10.45);
    expect(model.total).toBe(-9.8);
    expect(model.partDecimals).toBe(2);
    const text = (value) =>
      formatPart(value, model.unit, model.partDecimals, true);
    const parts = model.columns.filter((c) => c.kind !== "anchor");
    expect(parts.map((c) => text(c.shown))).toEqual(["−10.45", "+0.65"]);
  });

  it("writes a rate split by kind of request in the title's tenths", () => {
    // All topics: 75.17% → 70.06% beside the title's "↓5.1" read
    // "75.17% −2.98 −2.18 +0.05 70.06%"; one rounding now, a tenth.
    const model = waterfallModel(
      resultWith({
        verdict: { kind: "mix" },
        cause_event_id: "traffic:cancel",
        waterfall: waterfall(
          75.17,
          70.06,
          [
            step("Cancel subscription", -2.98, "traffic:cancel", "traffic"),
            step("Refund status", -2.18, "traffic:refund", "traffic"),
          ],
          0.05,
        ),
      }),
    );
    expect(model.digits).toBe(1);
    const text = (c) =>
      c.kind === "anchor"
        ? formatLevel(c.shown, model.unit, model.digits)
        : formatPart(c.shown, model.unit, model.partDecimals, true);
    const shown = model.columns.map(text);
    expect(shown[0]).toBe("75.2%");
    expect(shown[1]).toBe("−3.0");
    expect(shown.at(-1)).toBe("70.1%");
    // Every part at one decimal, adding up to the title's −5.1.
    shown.slice(1, -1).forEach((part) => expect(part).toMatch(/^[−+]\d\.\d$/));
    expect(model.total).toBe(-5.1);
  });

  it("takes a small move of a rate from its two levels as they are written", () => {
    // 5.128 points between them, but "75.2%" and "70.0%" are 5.2 apart.
    expect(writtenPoints(75.158, 70.03, "%")).toBe(-5.2);
    expect(writtenPoints(92.1, 60.6, "%")).toBe(-31);
    expect(writtenPoints(75.158, 75.161, "%")).toBeNull();
    expect(writtenPoints(1200, 880, "ms")).toBeNull();
    // Whatever is printed, the two levels are the change apart.
    for (const [before, after, written] of [
      [75.158, 70.03, ["75.2%", "70.0%", "↓5.2"]],
      [92, 85, ["92%", "85%", "↓7"]],
      [92.1, 60.6, ["92%", "61%", "↓31"]],
      [25.4, 4.3, ["25.4%", "4.3%", "↓21.1"]],
      [1.234, 1.301, ["1.2%", "1.3%", "↑0.1"]],
    ]) {
      const change = { before, after, delta: after - before };
      expect([
        ...changePair(before, after, "%"),
        changeChip(change, "%"),
      ]).toEqual(written);
    }
    // A level a tenth can't show, or two that meet there, keep more decimals.
    expect(changePair(0.04, 0.31, "%")).toEqual(["0.04%", "0.31%"]);
    expect(changePair(75.158, 75.161, "%")).toEqual(["75.158%", "75.161%"]);
    const model = waterfallModel(
      resultWith({
        verdict: { kind: "mix" },
        cause_event_id: "traffic:cancel",
        waterfall: waterfall(
          75.158,
          70.03,
          [step("Cancel subscription", -2.98, "traffic:cancel", "traffic")],
          -2.148,
        ),
      }),
    );
    const shown = model.columns.map((column) => column.shown);
    expect(shown).toEqual([75.2, -3, -2.2, 70]);
    // The two levels are written alike: "75.2%" and "70.0%".
    expect(model.fixedLevels).toBe(true);
    expect(formatLevel(70, "%", model.digits, true)).toBe("70.0%");
  });

  it("writes a small move of a rate with a cause as its title does", () => {
    const modelOf = (before, after, d, rest) =>
      waterfallModel(
        resultWith({
          waterfall: waterfall(
            before,
            after,
            [step("Prompt v2.4", d, PROMPT_EVENT, "prompt")],
            rest,
          ),
        }),
      );
    const shownOf = (model) => model.columns.map((column) => column.shown);
    // The title reads "70.0% ↓5.2": 5.13 points nowhere on its page.
    const model = modelOf(75.158, 70.03, -4, -1.128);
    expect(shownOf(model)).toEqual([75.2, -4, -1.2, 70]);
    expect(model.total).toBe(-5.2);
    expect(model.fixedLevels).toBe(true);
    expect(causeHeadline("Prompt v2.4 · 4 of 5.13 points", model)).toBe(
      "Prompt v2.4 · 4.0 of 5.2 points",
    );
    // A cause of all of it leaves nothing not explained.
    const all = modelOf(75.158, 70.03, -5.128, 0);
    expect(shownOf(all)).toEqual([75.2, -5.2, 70]);
    // Two whole levels have no tenth, as in the title: "92%" and "85%".
    const whole = modelOf(92, 85, -6, -1);
    expect(shownOf(whole)).toEqual([92, -6, -1, 85]);
    expect(whole.fixedLevels).toBe(false);
    // A tenth would write 0.04% as 0: all of the page keeps more decimals.
    expect(writtenPoints(0.04, 0.351, "%")).toBeNull();
    const low = { before: 0.04, after: 0.351, delta: 0.311 };
    expect(changeChip(low, "%")).toBe("↑0.3");
    expect(shownOf(modelOf(0.04, 0.31, 0.2, 0.07))).toEqual([
      0.04, 0.2, 0.07, 0.31,
    ]);
  });

  it("pads a part to the decimals another part needs", () => {
    // −10.4 beside +0.65: "−10.40", not "−10.4".
    const model = waterfallModel(
      scoreWith({
        waterfall: waterfall(
          92,
          82.25,
          [step("Prompt v2.4", -10.4, PROMPT_EVENT, "prompt")],
          0.65,
        ),
      }),
    );
    expect(model.digits).toBe(2);
    expect(model.partDecimals).toBe(2);
    const text = (value) => formatPart(value, model.unit, 2, true);
    const parts = model.columns.filter((c) => c.kind !== "anchor");
    expect(parts.map((c) => text(c.shown))).toEqual(["−10.40", "+0.65"]);
  });

  it.each([
    ["whole parts", -20, -11, 0],
    ["a whole cause and no rest", -31, 0, 0],
    ["parts that need a tenth", -30.24, -0.76, 1],
  ])("writes %s with the decimals they need", (_label, d, rest, decimals) => {
    const cause = step("Prompt v2.4", d, PROMPT_EVENT, "prompt");
    const model = waterfallModel(
      scoreWith({ waterfall: waterfall(92, 61, [cause], rest) }),
    );
    // A score's change of 31 is written with a tenth; whole parts need
    // none.
    expect(model.digits).toBe(1);
    expect(model.partDecimals).toBe(decimals);
  });

  it("leaves out a rest that rounds to nothing, but counts it", () => {
    const model = waterfallModel(
      resultWith({
        waterfall: waterfall(
          92,
          61,
          [step("Prompt v2.4", -30.96, PROMPT_EVENT, "prompt")],
          -0.04,
        ),
      }),
    );
    expect(model.columns.map((c) => c.kind)).toEqual([
      "anchor",
      "step",
      "anchor",
    ]);
    expect(model.columns[1].shown).toBe(-31);
  });

  it("shares the rounding by largest remainder when no change is the cause", () => {
    const model = waterfallModel(
      scoreWith({
        cause_event_id: null,
        waterfall: waterfall(
          92,
          61,
          [
            step("Prompt v2.4", -10.25, PROMPT_EVENT, "prompt"),
            step("claude-haiku-5-5", -10.25, MODEL_EVENT, "model"),
          ],
          -10.5,
        ),
      }),
    );
    const parts = model.columns.filter((c) => c.kind !== "anchor");
    expect(parts.map((c) => c.shown)).toEqual([-10.2, -10.3, -10.5]);
    expect(parts.some((c) => c.cause)).toBe(false);
  });

  it("colours the largest part when no change is the cause", () => {
    const model = waterfallModel(
      resultWith({
        cause_event_id: null,
        waterfall: waterfall(
          92,
          61,
          [
            step("Prompt v2.4", -12, PROMPT_EVENT, "prompt"),
            step("claude-haiku-5-5", -9, MODEL_EVENT, "model"),
          ],
          -10,
        ),
      }),
    );
    const steps = model.columns.filter((c) => c.kind === "step");
    expect(steps.map((c) => [c.cause, c.head])).toEqual([
      [false, true],
      [false, false],
    ]);
  });

  it("reads changes that landed together as one part", () => {
    const model = waterfallModel(
      resultWith({
        cause_event_id: null,
        waterfall: [
          { kind: "anchor", label: "Before", value: 92 },
          {
            kind: "joint",
            label: "Prompt v2.4 + claude-haiku-5-5",
            d: -31,
            event_ids: [PROMPT_EVENT, MODEL_EVENT],
            sources: ["prompt", "model"],
          },
          { kind: "rest", label: "Not explained", d: 0, leads: null },
          { kind: "anchor", label: "After", value: 61 },
        ],
      }),
    );
    expect(model.columns[1]).toMatchObject({
      kind: "joint",
      eventIds: [PROMPT_EVENT, MODEL_EVENT],
      lanes: ["prompt", "model"],
      shown: -31,
      head: true,
      cause: false,
    });
    expect(model.columns).toHaveLength(3);
  });

  it("names the open leads of a large rest", () => {
    const leads = { state: "not_tested", sources: ["kb", "nope"] };
    const model = waterfallModel(
      resultWith({
        waterfall: waterfall(
          92,
          61,
          [step("Prompt v2.4", -20, PROMPT_EVENT, "prompt")],
          -11,
          leads,
        ),
      }),
    );
    expect(model.columns[2].leads).toEqual({
      state: "not_tested",
      lanes: ["kb"],
    });
  });

  it.each([
    ["timing alone", waterfall(92, 61, [], -31)],
    ["nothing that moved", []],
    ["no Before", [step("Prompt v2.4", -31, PROMPT_EVENT, "prompt")]],
    ["junk", [null, "x", { kind: "step", d: "big" }]],
    ["no waterfall", undefined],
  ])("draws nothing for %s", (_label, rows) => {
    expect(waterfallModel(resultWith({ waterfall: rows }))).toBeNull();
  });
});

describe("causeRows", () => {
  it("gives the cause its comparison and the prompt's diff", () => {
    const [row] = causeRows(resultWith({}));
    expect(row).toMatchObject({
      label: "Prompt v2.4",
      eventId: PROMPT_EVENT,
      at: "2026-11-24T22:10:00+00:00",
      until: null,
      // The waterfall's whole points for a 31-point drop.
      shown: -30,
      cause: true,
    });
    expect(row.comparison).toMatchObject({ withValue: 55, withoutValue: 91 });
    expect(row.diff.map((line) => line.op)).toEqual(["same", "del", "add"]);
    expect(row.diffTitle).toBe("Prompt (v2.4)");
    expect(row.alsoMoved).toEqual([]);
    expect(row.notes).toEqual([]);
  });

  it("has no diff for a prompt change that saved none", () => {
    const saved = explanation({ result: { waterfall: PROMPT_WATERFALL } });
    const [row] = causeRows(saved.result);
    expect(row.diff).toEqual([]);
  });

  it("has no rows without a waterfall", () => {
    expect(causeRows(explanation().result)).toEqual([]);
  });

  it("carries a topic step's own explanation from the waterfall", () => {
    const linked = {
      ...step("Refund status", -2, null, "traffic"),
      topic_id: "t-refund",
      explanation_id: "e-refund",
    };
    const plain = step("Talk to a human", 0.5, null, "traffic");
    const rows = causeRows(
      resultWith({ waterfall: waterfall(75, 73.5, [linked, plain], 0) }),
    );
    expect(rows.map((row) => [row.label, row.explanationId])).toEqual([
      ["Refund status", "e-refund"],
      ["Talk to a human", null],
    ]);
  });

  it("gives the cause the other measures its comparison kept", () => {
    const { comparisons } = explanation().result;
    const [row] = causeRows(
      resultWith({
        comparisons: {
          ...comparisons,
          [PROMPT_EVENT]: {
            ...comparisons[PROMPT_EVENT],
            also_moved: ALSO_MOVED,
          },
        },
      }),
    );
    expect(row.alsoMoved.map((item) => item.label)).toEqual([
      "Error rate",
      "Cost per trace",
    ]);
  });

  it("adds the other topics the change ran in, a small move as no change", () => {
    // The design's "Track an order: no change": the same measure in each
    // other topic, without the change and with it on the same days.
    const { comparisons } = explanation().result;
    const result = resultWith({
      comparisons: {
        ...comparisons,
        [PROMPT_EVENT]: {
          ...comparisons[PROMPT_EVENT],
          also_moved: ALSO_MOVED,
          elsewhere: [
            { topic_id: "t2", name: "Order status", with: 80, without: 84 },
            {
              topic_id: "t3",
              name: "Track an order",
              with: 90.3,
              without: 90,
            },
            { topic_id: "t4", name: "No sides", gap: 2 },
          ],
        },
      },
    });
    const items = alsoMovedOf(result, PROMPT_EVENT);
    const read = items.map((item) => [item.label, item.deltaText, item.same]);
    expect(read.map(([label]) => label)).toEqual([
      "Error rate",
      "Cost per trace",
      "Order status",
      "Track an order",
    ]);
    expect(read.slice(2)).toEqual([
      ["Order status", "−4 points", false],
      ["Track an order", "no change", true],
    ]);
    expect(items[2]).toMatchObject({ withoutText: "84%", withText: "80%" });
  });

  it("gives a release its marker's notes", () => {
    const base = explanation().result;
    const release = {
      ...AGENT_AFTER_EVENT,
      metadata: { commit: "abc123", url: "https://ci.example.com/run/42" },
    };
    const [row] = causeRows(
      resultWith({
        events: [...base.events, release],
        cause_event_id: AGENT_AFTER,
        waterfall: waterfall(
          92,
          61,
          [step("release-42", -30, AGENT_AFTER, "agent")],
          -1,
        ),
      }),
    );
    expect(row.lanes).toEqual(["agent"]);
    expect(row.diff).toEqual([]);
    expect(row.diffTitle).toBe("");
    const link = "https://ci.example.com/run/42";
    expect(row.notes.map((note) => [note.name, note.text, note.href])).toEqual([
      ["commit", "abc123", null],
      ["url", link, link],
    ]);
  });

  it("gives changes that landed together no notes or measures of their own", () => {
    const [row] = causeRows(
      resultWith({
        cause_event_id: null,
        waterfall: [
          { kind: "anchor", label: "Before", value: 92 },
          {
            kind: "joint",
            label: "Prompt v2.4 + claude-haiku-5-5",
            d: -31,
            event_ids: [PROMPT_EVENT, MODEL_EVENT],
            sources: ["prompt", "model"],
          },
          { kind: "rest", label: "Not explained", d: 0, leads: null },
          { kind: "anchor", label: "After", value: 61 },
        ],
      }),
    );
    expect(row).toMatchObject({
      diff: [],
      diffTitle: "",
      alsoMoved: [],
      notes: [],
    });
  });

  const jointRow = (eventIds) =>
    causeRows(
      resultWith({
        cause_event_id: null,
        waterfall: [
          { kind: "anchor", label: "Before", value: 92 },
          {
            kind: "joint",
            label: "Prompt v2.4 + claude-haiku-5-5",
            d: -31,
            event_ids: eventIds,
            sources: ["prompt", "model"],
          },
          { kind: "rest", label: "Not explained", d: 0, leads: null },
          { kind: "anchor", label: "After", value: 61 },
        ],
      }),
    )[0];

  it("dates changes that landed together from the first to the last", () => {
    const row = jointRow([MODEL_EVENT, PROMPT_EVENT]);
    expect(row.eventId).toBeNull();
    expect(row.at).toBe("2026-11-24T22:10:00+00:00");
    expect(row.until).toBe("2026-11-26T09:00:00+00:00");
  });

  it("lists each change that landed together, so their row can open", () => {
    // The joint row had no body: its bar and name opened nothing.
    const row = jointRow([PROMPT_EVENT, MODEL_EVENT, "missing:1"]);
    expect(row.members.map((m) => [m.id, m.label, m.lane, m.at])).toEqual([
      [PROMPT_EVENT, "Prompt v2.4", "prompt", "2026-11-24T22:10:00+00:00"],
      [MODEL_EVENT, "claude-haiku-5-5", "model", "2026-11-26T09:00:00+00:00"],
    ]);
    expect(causeRows(resultWith({}))[0].members).toEqual([]);
  });

  it("dates changes that landed together as their own lines do", () => {
    // The version read at Nov 24, 23:00 was shipped by its release of the
    // same name at 22:10: the row's header and its member line give 22:10.
    const events = breakdownExplanation().result.events.map((event) =>
      event.id === PROMPT_EVENT
        ? {
            ...event,
            at: "2026-11-24T23:00:00+00:00",
            release: {
              kind: "agent",
              label: event.label,
              at: "2026-11-24T22:10:00+00:00",
            },
          }
        : event,
    );
    const [row] = causeRows(
      resultWith({
        events,
        cause_event_id: null,
        waterfall: [
          { kind: "anchor", label: "Before", value: 92 },
          {
            kind: "joint",
            label: "Prompt v2.4 + claude-haiku-5-5",
            d: -31,
            event_ids: [PROMPT_EVENT, MODEL_EVENT],
            sources: ["prompt", "model"],
          },
          { kind: "rest", label: "Not explained", d: 0, leads: null },
          { kind: "anchor", label: "After", value: 61 },
        ],
      }),
    );
    expect(row.at).toBe("2026-11-24T22:10:00+00:00");
    expect(row.members[0].at).toBe(row.at);
  });

  it("leaves changes that landed together undated when none is saved", () => {
    expect(jointRow(["missing:1", "missing:2"])).toMatchObject({
      at: null,
      until: null,
    });
  });

  it("leaves changes that landed together undated when one has no time", () => {
    expect(jointRow([PROMPT_EVENT, "missing:1"])).toMatchObject({
      at: null,
      until: null,
    });
  });
});

describe("promptDiffTitle", () => {
  const prompt = (label, diff = null) => ({ kind: "prompt", label, diff });
  const lines = [
    { op: "-", text: "old" },
    { op: "+", text: "new" },
  ];

  it.each([
    [
      "the template, label and both versions",
      prompt("support-main v2.4", {
        lines,
        label: "refund flow",
        from: "v2.3",
      }),
      "support-main · refund flow (v2.3 → v2.4)",
    ],
    [
      "the versions in a unified diff's headers",
      prompt(
        "support-main v2.4",
        "--- v2.3\n+++ v2.4\n@@ -1 +1 @@\n-old\n+new",
      ),
      "support-main (v2.3 → v2.4)",
    ],
    [
      "bare version numbers, written as Prompts writes them",
      prompt("Prompt version 3f1c", {
        lines,
        template: "support-main",
        from: "3",
        to: "4",
      }),
      "support-main (v3 → v4)",
    ],
    [
      "a label moved to a version",
      prompt("production → v2.4"),
      "production (v2.4)",
    ],
    [
      "file names in the headers, which are not versions",
      prompt(
        "support-main v2.4",
        "--- a/prompt.txt\n+++ b/prompt.txt\n@@ -1 +1 @@\n-old\n+new",
      ),
      "support-main (v2.4)",
    ],
  ])("writes %s", (_label, event, title) => {
    expect(promptDiffTitle(event)).toBe(title);
  });

  it.each([
    ["a version known only by its id", prompt("Prompt version 3f1c9a52-0000")],
    ["a label removed", prompt("production removed from v2.4")],
    ["an old version with no new one", prompt("x", { lines, from: "v2.3" })],
    ["a change that is not a prompt", { kind: "model", label: "gpt-4o v2" }],
    ["nothing", null],
  ])("writes nothing for %s", (_label, event) => {
    expect(promptDiffTitle(event)).toBe("");
  });

  it("names the template and the version before from Restore's live plan", () => {
    const restore = {
      template_name: "support-agent system prompt",
      cause: { id: "v24", version: "v2.4", is_default: true },
      restore: { id: "v23", version: "v2.3", is_default: false },
    };
    const event = { ...prompt("Prompt v2.4", { lines }), ref: "v24" };
    expect(promptDiffTitle(event, restore)).toBe(
      "support-agent system prompt (v2.3 → v2.4)",
    );
    // A plan for another version names nothing here.
    const other = { ...event, ref: "v99" };
    expect(promptDiffTitle(other, restore)).toBe("Prompt (v2.4)");
  });
});

describe("alsoMovedOf", () => {
  const withMeasures = (alsoMoved) => {
    const base = explanation().result;
    return {
      ...base,
      comparisons: {
        ...base.comparisons,
        [PROMPT_EVENT]: {
          ...base.comparisons[PROMPT_EVENT],
          also_moved: alsoMoved,
        },
      },
    };
  };

  it("writes each measure without → with the change, in its unit", () => {
    expect(alsoMovedOf(withMeasures(ALSO_MOVED), PROMPT_EVENT)).toEqual([
      {
        key: "error_rate-0",
        label: "Error rate",
        withoutText: "1.2%",
        withText: "4.3%",
        deltaText: "+3.1 points",
        same: false,
      },
      {
        key: "cost_per_trace-1",
        label: "Cost per trace",
        withoutText: "$0.042",
        withText: "$0.042",
        deltaText: "no change",
        same: true,
      },
    ]);
  });

  it("says how far each measure moved in one number", () => {
    const rows = [
      // A rate moves in points, with one decimal however its sides read.
      { metric: "a", label: "A", with: 3.3, without: 2, unit: "%" },
      { metric: "b", label: "B", with: 41, without: 42, unit: "%" },
      { metric: "c", label: "C", with: 1.24, without: 1.21, unit: "%" },
      // Any other unit moves by its share of the value without the change.
      { metric: "d", label: "D", with: 0.0004, without: 0.0001, unit: "USD" },
      { metric: "e", label: "E", with: 0.051, without: 0.06, unit: "USD" },
      { metric: "f", label: "F", with: 1150, without: 1000, unit: "ms" },
      // From nothing, it moves by its amount.
      { metric: "g", label: "G", with: 0.004, without: 0, unit: "USD" },
    ];
    const moved = alsoMovedOf(withMeasures(rows), PROMPT_EVENT);
    expect(moved.map((item) => item.deltaText)).toEqual([
      "+1.3 points",
      "−1 point",
      "+0.03 points",
      "+300%",
      "−15%",
      "+15%",
      "+$0.004",
    ]);
  });

  it("tells two values apart that the unit's decimals write alike", () => {
    const rows = [
      // A fourfold cost: $0 → $0 at the unit's three decimals.
      {
        metric: "cost",
        label: "Cost",
        with: 0.0004,
        without: 0.0001,
        unit: "USD",
      },
      { metric: "rate", label: "Rate", with: 1.24, without: 1.21, unit: "%" },
    ];
    expect(
      alsoMovedOf(withMeasures(rows), PROMPT_EVENT).map((item) => [
        item.withoutText,
        item.withText,
        item.same,
      ]),
    ).toEqual([
      ["$0.0001", "$0.0004", false],
      ["1.21%", "1.24%", false],
    ]);
  });

  it("says no change only when the two values are the same", () => {
    const rows = [
      {
        metric: "cost",
        label: "Cost",
        with: 0.1 + 0.2,
        without: 0.3,
        unit: "USD",
      },
    ];
    const [item] = alsoMovedOf(withMeasures(rows), PROMPT_EVENT);
    // Apart only past six decimals: never "$0.3 → $0.3".
    expect(item).toMatchObject({ withoutText: "$0.3", same: true });
  });

  it("leaves out a measure with a side missing", () => {
    const rows = [
      { metric: "error_rate", label: "Error rate", with: null, without: 1 },
      { metric: "cost", label: "", with: 1, without: 2 },
      "x",
      null,
    ];
    expect(alsoMovedOf(withMeasures(rows), PROMPT_EVENT)).toEqual([]);
  });

  it("has nothing without measures, a comparison or a change", () => {
    expect(alsoMovedOf(explanation().result, PROMPT_EVENT)).toEqual([]);
    expect(alsoMovedOf(withMeasures(ALSO_MOVED), "nope")).toEqual([]);
    expect(alsoMovedOf(withMeasures(ALSO_MOVED), null)).toEqual([]);
  });
});

describe("releaseTools", () => {
  const release = (metadata) => ({ ...AGENT_AFTER_EVENT, metadata });

  it("reads the tools a release added and removed, each once", () => {
    expect(
      releaseTools(
        release({
          tools_added: " code_search, web_fetch,code_search ,",
          tools_removed: "docs_lookup",
        }),
      ),
    ).toEqual({
      added: ["code_search", "web_fetch"],
      removed: ["docs_lookup"],
    });
  });

  it("names none for a release without them, or another change", () => {
    const none = { added: [], removed: [] };
    expect(releaseTools(release({ commit: "abc123" }))).toEqual(none);
    expect(
      releaseTools({ kind: "prompt", metadata: { tools_added: "x" } }),
    ).toEqual(none);
    expect(releaseTools(null)).toEqual(none);
  });

  it("keeps the tool lists out of the notes", () => {
    const notes = releaseNotes(
      release({ commit: "abc123", tools_added: "code_search" }),
    );
    expect(notes.map((note) => note.key)).toEqual(["commit"]);
  });
});

describe("releaseNotes", () => {
  const release = (metadata) => ({ ...AGENT_AFTER_EVENT, metadata });

  it("reads the marker's notes as text, linking only its http(s) url", () => {
    const notes = releaseNotes(
      release({
        commit: "abc123",
        environment: "production",
        url: "https://ci.example.com/run/42",
      }),
    );
    expect(notes).toEqual([
      { key: "commit", name: "commit", text: "abc123", href: null },
      {
        key: "environment",
        name: "environment",
        text: "production",
        href: null,
      },
      {
        key: "url",
        name: "url",
        text: "https://ci.example.com/run/42",
        href: "https://ci.example.com/run/42",
      },
    ]);
  });

  it.each([
    // eslint-disable-next-line no-script-url -- A script address must stay plain text.
    ["a script address", "javascript:alert(1)"],
    ["a data address", "data:text/html,<b>x</b>"],
    ["another scheme", "ftp://files.example.com/x"],
    ["no address", "see the release page"],
  ])("keeps %s as text", (_label, url) => {
    const [note] = releaseNotes(release({ url }));
    expect(note).toMatchObject({ text: url, href: null });
  });

  it("lists the summary first as prose, and not what only names the release", () => {
    const notes = releaseNotes(
      release({
        current: "Agent 1.9",
        previous: "Agent 1.8",
        component: "code",
        // A CI marker's version only names the release too.
        version: "v2.4",
        commit: "abc123",
        summary: "Swaps docs_lookup for code_search",
      }),
    );
    expect(notes).toEqual([
      {
        key: "summary",
        name: "",
        text: "Swaps docs_lookup for code_search",
        href: null,
      },
      { key: "commit", name: "commit", text: "abc123", href: null },
    ]);
  });

  it("links no address inside another note", () => {
    const [note] = releaseNotes(
      release({ notes: "fixed refunds, see https://ci.example.com/run/42" }),
    );
    expect(note.href).toBeNull();
  });

  it("keeps at most ten string notes", () => {
    const metadata = Object.fromEntries(
      Array.from({ length: 12 }, (_, i) => [`k${i}`, `v${i}`]),
    );
    expect(releaseNotes(release({ build: 42, ...metadata }))).toHaveLength(10);
    expect(releaseNotes(release({ build: 42, empty: " " }))).toEqual([]);
  });

  it.each([
    ["no metadata", release(undefined)],
    ["a list", release(["a", "b"])],
    [
      "a change that is not a release",
      { kind: "prompt", metadata: { a: "b" } },
    ],
    ["nothing", null],
  ])("has no notes for %s", (_label, event) => {
    expect(releaseNotes(event)).toEqual([]);
  });

  it.each([
    ["https://ci.example.com/run/42", "https://ci.example.com/run/42"],
    ["  http://ci.example.com  ", "http://ci.example.com/"],
    // eslint-disable-next-line no-script-url -- A script address must not link.
    ["javascript:alert(1)", null],
    ["//ci.example.com", null],
    [42, null],
  ])("links %s as %s", (value, href) => {
    expect(httpLink(value)).toBe(href);
  });
});

describe("promptDiffLines", () => {
  it("reads a list of lines, also under lines", () => {
    const lines = [
      { op: "-", text: "old" },
      { op: "+", text: "new" },
    ];
    const read = [
      { op: "del", text: "old" },
      { op: "add", text: "new" },
    ];
    expect(promptDiffLines(lines)).toEqual(read);
    expect(promptDiffLines({ lines })).toEqual(read);
  });

  it("reads unified diff text without its headers", () => {
    const text = [
      "--- v2.3",
      "+++ v2.4",
      "@@ -1,2 +1,2 @@",
      " You are a support agent.",
      "--- not a header inside the hunk",
      "+Confirm the refund to the customer.",
      "\\ No newline at end of file",
    ].join("\n");
    expect(promptDiffLines(text)).toEqual([
      { op: "same", text: "You are a support agent." },
      { op: "del", text: "-- not a header inside the hunk" },
      { op: "add", text: "Confirm the refund to the customer." },
    ]);
  });

  it("reads a paragraph out and one in by sentence", () => {
    // A prompt saved as one line: only the sentence that changed is marked.
    const lines = [
      {
        op: "-",
        text: "You are the support assistant. Be brief. Only confirm a refund after the refund tool returns issued.",
      },
      {
        op: "+",
        text: "You are the support assistant. Be brief. Confirm the refund once the refund tool replies.",
      },
    ];
    expect(promptDiffLines(lines)).toEqual([
      { op: "same", text: "You are the support assistant." },
      { op: "same", text: "Be brief." },
      {
        op: "del",
        text: "Only confirm a refund after the refund tool returns issued.",
      },
      { op: "add", text: "Confirm the refund once the refund tool replies." },
    ]);
    // Paragraphs that share no sentence stay whole.
    const apart = [
      { op: "-", text: "One. Two." },
      { op: "+", text: "Three. Four." },
    ];
    expect(promptDiffLines(apart)).toEqual([
      { op: "del", text: "One. Two." },
      { op: "add", text: "Three. Four." },
    ]);
  });

  it.each([
    ["null", null],
    ["nothing added or removed", [{ op: " ", text: "same" }]],
    ["lines of another shape", [{ op: "+", text: 3 }, "x"]],
    ["a number", 7],
  ])("shows nothing for %s", (_label, diff) => {
    expect(promptDiffLines(diff)).toEqual([]);
  });
});

describe("ruledOutRows", () => {
  it("lists the lanes ruled out with their proof", () => {
    expect(ruledOutRows(explanation().result)).toEqual([
      {
        lane: "model",
        state: "not_it",
        eventId: MODEL_EVENT,
        label: "claude-haiku-5-5",
        at: "2026-11-26T09:00:00+00:00",
        comparison: expect.objectContaining({
          withValue: 60,
          withoutValue: 61,
          withN: 240,
          withoutN: 980,
        }),
        grid: null,
        // Why it is not it, from its same-days comparison.
        reason:
          "On the same days: 60% with it, 61% for other models. It does not show the drop.",
        notes: [],
        tools: { added: [], removed: [] },
      },
    ]);
  });

  it("names the release a prompt version shipped in, at the release's own time", () => {
    const event = {
      kind: "prompt",
      label: "support-agent system prompt v2.4",
      at: "2026-12-10T21:59:00+00:00",
      release: {
        kind: "agent",
        label: "Prompt v2.4",
        at: "2026-12-10T23:59:00+00:00",
      },
    };
    expect(releasedAs(event)).toBe(
      "Released as Prompt v2.4 · Dec 10, 23:59 UTC",
    );
    expect(releasedAs({ ...event, release: null })).toBe("");
    // The same name at the same time says nothing new.
    expect(
      releasedAs({
        ...event,
        label: "Prompt v2.4",
        at: "2026-12-10T23:59:00+00:00",
      }),
    ).toBe("");
  });

  it("gives a change the time of the release that shipped it, within its bucket", () => {
    // The version read by the hour starts its bucket at Dec 13, 00:00; its
    // release of the same name shipped it at Dec 12, 23:59. Every title
    // gives the one time, and "Released as" is not said twice.
    const event = {
      kind: "prompt",
      label: "Prompt v2.4",
      at: "2026-12-13T00:00:00+00:00",
      release: {
        kind: "agent",
        label: "Prompt v2.4",
        at: "2026-12-12T23:59:00+00:00",
      },
    };
    expect(landedAt(event)).toBe("2026-12-12T23:59:00+00:00");
    expect(releasedAs(event)).toBe("");
    // A release of another name, or days earlier, keeps the change's time.
    expect(
      landedAt({ ...event, release: { ...event.release, label: "v9" } }),
    ).toBe(event.at);
    expect(
      landedAt({
        ...event,
        release: { ...event.release, at: "2026-12-10T23:59:00+00:00" },
      }),
    ).toBe(event.at);
    expect(landedAt({ ...event, release: null })).toBe(event.at);
  });

  it("says why a compared change is not it, and only the sides when nothing moved", () => {
    const base = explanation().result;
    expect(notItReason(base, MODEL_EVENT, "model")).toBe(
      "On the same days: 60% with it, 61% for other models. It does not show the drop.",
    );
    expect(notItReason({ ...base, change: null }, MODEL_EVENT, "model")).toBe(
      "On the same days: 60% with it, 61% for other models.",
    );
    expect(notItReason(base, "no-such-change", "model")).toBeNull();
    // A release is held against the releases before it, as its bars'
    // tooltip names them, not "the rest".
    expect(notItReason(base, MODEL_EVENT, "agent")).toBe(
      "On the same days: 60% with it, 61% for earlier releases. It does not show the drop.",
    );
    // A prompt version is held against the earlier versions, as the tool
    // proof and the design name them.
    expect(notItReason(base, MODEL_EVENT, "prompt")).toBe(
      "On the same days: 60% with it, 61% for earlier versions. It does not show the drop.",
    );
  });

  it("writes a rate's two sides in whole percent on every page", () => {
    const base = explanation().result;
    const close = {
      ...base,
      comparisons: {
        ...base.comparisons,
        [MODEL_EVENT]: {
          ...base.comparisons[MODEL_EVENT],
          with: { ...base.comparisons[MODEL_EVENT].with, value: 74.2 },
          without: { ...base.comparisons[MODEL_EVENT].without, value: 74.4 },
        },
      },
    };
    expect(notItReason(close, MODEL_EVENT, "model")).toBe(
      "On the same days: 74% with it, 74% for other models. It does not show the drop.",
    );
  });

  it("keeps one decimal when both sides of a rate are under 10%", () => {
    // An error rate of 1.0% against 1.3%, as its grid writes it, would
    // read "1% with it, 1%" in whole percent and hide the gap.
    const base = explanation().result;
    const small = {
      ...base,
      comparisons: {
        ...base.comparisons,
        [MODEL_EVENT]: {
          ...base.comparisons[MODEL_EVENT],
          with: { ...base.comparisons[MODEL_EVENT].with, value: 1.0 },
          without: { ...base.comparisons[MODEL_EVENT].without, value: 1.3 },
        },
      },
    };
    expect(notItReason(small, MODEL_EVENT, "model")).toBe(
      "On the same days: 1.0% with it, 1.3% for other models. It does not show the drop.",
    );
  });

  it("names a release's bars by the release beside Earlier", () => {
    expect(compactNames("agent", "Agent 1.9")).toEqual({
      with: "Agent 1.9",
      without: "Earlier",
    });
    // A long release name keeps its version alone.
    expect(compactNames("agent", "Concierge voice agent 3.2")).toEqual({
      with: "3.2",
      without: "Earlier",
    });
  });

  it("names a model's bars by the model, without its provider", () => {
    expect(compactNames("model", "anthropic/claude-haiku-5-5")).toEqual({
      with: "claude-haiku-5-5",
      without: "Other models",
    });
    expect(compactNames("prompt", "Prompt v2.4")).toEqual({
      with: "v2.4",
      without: "Earlier",
    });
    expect(compactNames("tool", "refund.create")).toEqual({
      with: "With",
      without: "Without",
    });
  });

  it("lists the changes that came after below those ruled out, with their reason", () => {
    const base = explanation().result;
    const result = {
      ...base,
      events: [...base.events, AGENT_AFTER_EVENT],
      sources: base.sources.map((s) =>
        s.source === "agent" ? AGENT_AFTER_SOURCE : s,
      ),
    };
    const rows = ruledOutRows(result);
    expect(rows.map((row) => [row.lane, row.state])).toEqual([
      ["model", "not_it"],
      ["agent", "after"],
    ]);
    expect(rows[1]).toMatchObject({
      eventId: AGENT_AFTER,
      label: "release-42",
      at: "2026-11-27T10:00:00+00:00",
      comparison: null,
      reason: "Landed Nov 27, after it started Nov 24",
    });
  });

  it("dates a change that came after by the release that shipped it", () => {
    // Read at Nov 27, 10:00; its release of the same name shipped at 09:30.
    const base = explanation().result;
    const shipped = {
      ...AGENT_AFTER_EVENT,
      release: {
        kind: "agent",
        label: AGENT_AFTER_EVENT.label,
        at: "2026-11-27T09:30:00+00:00",
      },
    };
    const [row] = ruledOutRows({
      ...base,
      events: [...base.events, shipped],
      sources: [AGENT_AFTER_SOURCE],
    });
    expect(row.at).toBe("2026-11-27T09:30:00+00:00");
    // A release before the onset (Nov 24, 22:00) does not make one that
    // came after read as landing before it started.
    const early = {
      ...shipped,
      at: "2026-11-25T08:00:00+00:00",
      release: { ...shipped.release, at: "2026-11-24T21:00:00+00:00" },
    };
    const [kept] = ruledOutRows({
      ...base,
      events: [...base.events, early],
      sources: [AGENT_AFTER_SOURCE],
    });
    expect(kept.at).toBe("2026-11-25T08:00:00+00:00");
    expect(kept.reason).toBe("Landed Nov 25, after it started Nov 24");
  });

  it("writes the day once with both times for a change that came after on the day it started", () => {
    const base = explanation().result;
    const sameDay = { ...AGENT_AFTER_EVENT, at: "2026-11-24T23:30:00+00:00" };
    const [row] = ruledOutRows({
      ...base,
      events: [...base.events, sameDay],
      sources: [AGENT_AFTER_SOURCE],
    });
    expect(row.reason).toBe("Nov 24 UTC: started 22:00, landed 23:30");
    expect(countWords(row.reason)).toBeLessThanOrEqual(10);
  });

  it("says that both of two compared stretches ran a change, not that it shows no drop", () => {
    const base = explanation().result;
    const reason = "Ran in 80% of sessions in both periods";
    const [row] = ruledOutRows({
      ...base,
      sources: base.sources.map((source) =>
        source.source === "model" ? { ...source, reason } : source,
      ),
    });
    expect(row).toMatchObject({ lane: "model", state: "not_it", reason });
  });

  it("lists a change that came after with no change saved, by its lane", () => {
    // The fixture's Evals lane came after, with no event id.
    const base = explanation().result;
    const rows = ruledOutRows({ ...base, sources: ALL_STATES_SOURCES });
    const after = rows.filter((row) => row.state === "after");
    expect(after).toHaveLength(1);
    expect(after[0]).toEqual({
      lane: "eval",
      state: "after",
      eventId: null,
      label: "Evals",
      at: null,
      comparison: null,
      grid: null,
      reason: "Tone v4, Nov 27, after it started",
      notes: [],
      tools: { added: [], removed: [] },
    });
  });

  it("keeps the tools a release added and removed on its row", () => {
    const base = explanation().result;
    const [row] = ruledOutRows({
      ...base,
      events: [
        ...base.events,
        {
          ...AGENT_AFTER_EVENT,
          metadata: {
            tools_added: "code_search",
            tools_removed: "docs_lookup",
          },
        },
      ],
      sources: [AGENT_AFTER_SOURCE],
    });
    expect(row.tools).toEqual({
      added: ["code_search"],
      removed: ["docs_lookup"],
    });
  });

  it("says a change came after without the day it started when nothing moved", () => {
    const base = explanation().result;
    const [row] = ruledOutRows({
      ...base,
      change: null,
      events: [...base.events, AGENT_AFTER_EVENT],
      sources: [AGENT_AFTER_SOURCE],
    });
    expect(row.reason).toBe("Landed Nov 27, after it started");
  });

  it("gives no reason for a change that came after with neither day known", () => {
    const base = explanation().result;
    const [row] = ruledOutRows({
      ...base,
      change: null,
      events: [...base.events, { ...AGENT_AFTER_EVENT, at: null }],
      sources: [AGENT_AFTER_SOURCE],
    });
    expect(row.reason).toBeNull();
  });

  it("names a change that came after by its source, not the strip's word", () => {
    const base = explanation().result;
    const [row] = ruledOutRows({ ...base, sources: [AGENT_AFTER_SOURCE] });
    expect(row.label).toBe("Agent versions");
    // No change saved under its id: the strip's word is its reason.
    expect(row.reason).toBe("release-42, Nov 27, after it started");
  });

  it("keeps a release's notes on a change that came after", () => {
    const base = explanation().result;
    const [row] = ruledOutRows({
      ...base,
      events: [
        ...base.events,
        { ...AGENT_AFTER_EVENT, metadata: { commit: "abc123" } },
      ],
      sources: [AGENT_AFTER_SOURCE],
    });
    expect(row.notes).toEqual([
      { key: "commit", name: "commit", text: "abc123", href: null },
    ]);
  });

  it("lists one change per lane, as the strip does", () => {
    // A second model change, also compared, that the strip does not name:
    // the snapshot keeps one row per lane and no role per change.
    const base = explanation().result;
    const other = "model:gpt-4o:20261125T0900";
    const result = {
      ...base,
      events: [
        ...base.events,
        {
          id: other,
          kind: "model",
          at: "2026-11-25T09:00:00+00:00",
          label: "gpt-4o",
          ref: "gpt-4o",
        },
      ],
      comparisons: {
        ...base.comparisons,
        [other]: {
          with: { value: 61, n: 90 },
          without: { value: 61, n: 900 },
        },
      },
    };
    expect(ruledOutRows(result).map((row) => row.eventId)).toEqual([
      MODEL_EVENT,
    ]);
  });

  it("names the source and when it landed in a row's tooltip", () => {
    expect(sourceTip(["prompt"], "2026-11-24T22:10:00+00:00")).toBe(
      "Prompts · Nov 24, 22:10 UTC",
    );
    expect(sourceTip(["prompt", "model"], null)).toBe(
      "Prompts + Model & provider",
    );
    expect(sourceTip([], "nope")).toBe("");
  });

  it("names when changes that landed together landed, first to last", () => {
    expect(
      sourceTip(
        ["prompt", "model"],
        "2026-11-24T22:10:00+00:00",
        "2026-11-26T09:00:00+00:00",
      ),
    ).toBe("Prompts + Model & provider · Nov 24, 22:10 – Nov 26, 09:00 UTC");
  });

  it("lists nothing when no lane was ruled out or came after", () => {
    const base = explanation().result;
    const sources = base.sources.map((s) =>
      s.state === "not_it" ? { ...s, state: "no_change" } : s,
    );
    expect(ruledOutRows({ ...base, sources })).toEqual([]);
  });
});

describe("formatSpan", () => {
  it.each([
    [
      "both days when they differ",
      "2026-11-24T22:10:00+00:00",
      "2026-11-26T09:00:00+00:00",
      "Nov 24, 22:10 – Nov 26, 09:00 UTC",
    ],
    [
      "the day once when both are on it",
      "2026-11-24T22:10:00+00:00",
      "2026-11-24T23:30:00+00:00",
      "Nov 24, 22:10 – 23:30 UTC",
    ],
    [
      "one time when both read the same",
      "2026-11-24T22:10:00+00:00",
      "2026-11-24T22:10:40+00:00",
      "Nov 24, 22:10 UTC",
    ],
    [
      "the first alone without a last",
      "2026-11-24T22:10:00+00:00",
      null,
      "Nov 24, 22:10 UTC",
    ],
    ["nothing without a first", null, "2026-11-26T09:00:00+00:00", ""],
  ])("writes %s", (_, at, until, text) => {
    expect(formatSpan(at, until)).toBe(text);
  });
});

describe("whereModel", () => {
  it("answers with the worst row and the split's own rounding", () => {
    const where = whereModel(resultWith({}));
    expect(where).toMatchObject({
      title: "Where it dropped",
      by: "service",
      answer: "checkout −37 · overall −31",
      even: false,
      unit: "%",
    });
    const rows = where.rows.map((r) => [r.label, r.changeText, r.worst]);
    expect(rows).toEqual([
      ["checkout", "−37", true],
      ["refunds", "−28", false],
      ["orders", "−27", false],
      ["Not set", "−20", false],
      // The rest together, so the rows account for the whole change.
      ["Other", "−22", false],
    ]);
  });

  it("calls a split even only when its rows moved alike", () => {
    // A few sessions each, −30 beside +6: no row stands out by more than
    // chance, which is not the same as even.
    const row = (key, n0, n1, r0, r1, extra = {}) => ({
      key,
      kind: "value",
      n0,
      n1,
      w1: n1 / 90,
      r0,
      r1,
      change: r1 - r0,
      range: 30,
      worst: false,
      ...extra,
    });
    const countries = [
      row("Russia", 17, 24, 47, 17),
      row("China", 14, 13, 36, 15),
      row("Egypt", 8, 1, 0, 0),
      row(null, 40, 52, 17, 23, { kind: "other" }),
    ];
    const split = (segments, rest = {}) =>
      whereModel(
        resultWith({
          decompose: serviceSplit(
            { even: true, worst: null, segments, ...rest },
            { segment_key: "attr:country" },
          ),
        }),
      );
    const where = split(countries);
    expect(where.answer).toBe("No clear gap between countries · −31 overall");
    expect(where.rows.map((r) => [r.label, r.changeText])).toEqual([
      ["Russia", "−30"],
      ["China", "−21"],
      // One session after: its 0 points say nothing.
      ["Egypt", "Too few"],
      ["Other", "+6"],
    ]);
    const alike = [
      row("Russia", 40, 50, 47, 17),
      row("China", 40, 40, 46, 15),
      row("Egypt", 8, 1, 0, 0),
    ];
    expect(split(alike).answer).toBe("Even across countries · −31 overall");
    // Two rows to compare at least.
    expect(split(alike.slice(1)).answer).toMatch(/^No clear gap between/);
  });

  it("names the days an older split left out of the change", () => {
    const side = (n, start, end, mean) => ({ n, start, end, mean });
    const stretch = (n1) =>
      whereModel(
        resultWith({
          series: { unit: "%", points: [], as_of: "2026-12-24T00:00:00+00:00" },
          change: {
            onset: { t: "2026-12-17T23:00:00+00:00", delta: -11 },
            segments: [
              side(79, "2026-12-10T23:00:00Z", "2026-12-17T22:59:59Z", 27),
              side(90, "2026-12-17T23:00:00Z", "2026-12-24T22:59:59Z", 16),
            ],
          },
          decompose: serviceSplit(
            {
              ...EVEN_SPLIT,
              delta: -9.1,
              delta_display: -9,
              segments: EVEN_SPLIT.segments
                .slice(0, 2)
                .map((row) => ({ ...row, n0: 40, n1 })),
            },
            { segment_key: "attr:country" },
          ),
        }),
      ).answer;
    expect(stretch(40)).toBe(
      "Even across countries · −9 overall, without Dec 24",
    );
    // A split over both stretches whole leaves none out.
    expect(stretch(45)).toBe("Even across countries · −9 overall");
  });

  it("says overall the change the title names, in its whole points", () => {
    // The title reads 92% → 61% "↓31" (a drop of 31.5 between 92.1% and
    // 60.6%); the split's own reading is −31.41, which used to print "−31"
    // or "−32" by its rounding, beside a "↓32" title.
    const base = explanation().result;
    const where = whereModel(
      resultWith({
        change: {
          ...base.change,
          onset: { ...base.change.onset, delta: -31.5 },
          segments: [
            { ...base.change.segments[0], mean: 92.1 },
            ...base.change.segments.slice(1),
          ],
        },
        decompose: serviceSplit({
          delta: -31.41,
          delta_display: -31.4,
          digits: 1,
        }),
      }),
    );
    expect(where.answer).toBe("checkout −37 · overall −31");
    // A score keeps the split's own reading.
    const score = whereModel(
      scoreWith({
        decompose: serviceSplit({ unit: "", delta_display: -31.4, digits: 1 }),
      }),
    );
    expect(score.answer).toBe("checkout −37 · overall −31.4");
  });

  it("writes money to the cents the title writes, not to whole dollars", () => {
    // Cost per session $0.049 → $0.061, a +$0.011 rise the split rounded
    // for a rate (one decimal), which wrote "$0 overall" and "$0" rows.
    const row = (key, r0, r1) => ({
      key,
      kind: "value",
      n0: 400,
      n1: 420,
      r0,
      r1,
      change: r1 - r0,
      range: 0.002,
    });
    const where = whereModel(
      resultWith({
        decompose: serviceSplit(
          {
            unit: "USD",
            before: 0.0491,
            after: 0.0605,
            delta: 0.0114,
            delta_display: 0,
            digits: 1,
            even: true,
            worst: null,
            segments: [row("US", 0.049, 0.061), row("DE", 0.05, 0.061)],
          },
          { segment_key: "attr:country" },
        ),
      }),
    );
    expect(where.title).toBe("Where it rose");
    expect(where.answer).toMatch(/· \+\$0\.011 overall$/);
    expect(where.rows.map((r) => r.changeText)).toEqual(["+$0.012", "+$0.011"]);
  });

  it("says an even split is even, and marks no row", () => {
    const where = whereModel(
      resultWith({ decompose: serviceSplit(EVEN_SPLIT) }),
    );
    expect(where.answer).toBe("Even across services · −31 overall");
    expect(where.rows.some((row) => row.worst)).toBe(false);
  });

  it("titles a rise", () => {
    const where = whereModel(
      resultWith({ decompose: serviceSplit({ delta: 4, delta_display: 4 }) }),
    );
    expect(where.title).toBe("Where it rose");
  });

  it("leaves out a split by the cause's own attribute", () => {
    const key = "attr:gen_ai.prompt.template.version";
    const byVersion = serviceSplit({}, { segment_key: key });
    expect(whereModel(resultWith({ decompose: byVersion }))).toBeNull();
    // The same split stays when the change leading is a model.
    const modelLeads = resultWith({
      decompose: byVersion,
      cause_event_id: MODEL_EVENT,
    });
    expect(whereModel(modelLeads).by).toBe("gen_ai.prompt.template.version");
    const byModel = serviceSplit({}, { segment_key: "attr:llm.model_name" });
    const modelByModel = resultWith({
      decompose: byModel,
      cause_event_id: MODEL_EVENT,
    });
    expect(whereModel(modelByModel)).toBeNull();
  });

  it("leaves out a split by a release's own service version", () => {
    const release = {
      id: "agent:Concierge 3.2:r1:20261124T2200",
      kind: "agent",
      label: "Concierge 3.2",
      at: "2026-11-24T22:00:00+00:00",
    };
    const byVersion = serviceSplit({}, { segment_key: "attr:service_version" });
    const releaseLeads = resultWith({
      decompose: byVersion,
      events: [...(resultWith({}).events ?? []), release],
      cause_event_id: release.id,
    });
    // Old and new release sessions read as a mix: the split says nothing.
    expect(whereModel(releaseLeads)).toBeNull();
    // With a prompt leading, the split by service version stays.
    expect(whereModel(resultWith({ decompose: byVersion }))).not.toBeNull();
  });

  const unsplit = (reason) => ({
    segment_key: "service_name",
    split: null,
    reason,
  });

  it("keeps the title and says why when the split could not be read", () => {
    const unread = whereModel(
      resultWith({ decompose: unsplit("unavailable") }),
    );
    expect(unread).toMatchObject({
      title: "Where it dropped",
      answer: "Could not be read for this window",
      rows: [],
    });
    const wide = whereModel(
      resultWith({ decompose: unsplit("too_many_segments") }),
    );
    expect(wide.answer).toBe("Too many values to split by");
  });

  it.each([
    ["no change", unsplit("no_change")],
    ["a metric it cannot split", unsplit("metric_not_supported")],
    ["nothing saved", undefined],
    ["junk", "x"],
    ["only the Other row", serviceSplit({ segments: [{ kind: "other" }] })],
  ])("shows nothing for %s", (_label, decompose) => {
    expect(whereModel(resultWith({ decompose }))).toBeNull();
  });

  it("reads rows with a side missing and no evenness", () => {
    const where = whereModel(
      resultWith({
        decompose: serviceSplit({
          even: null,
          segments: [
            { key: "new-api", kind: "value", r0: null, r1: 40, change: null },
            { key: "old-api", kind: "value", r0: 80, r1: null, change: null },
            { key: "", kind: "value", r0: 1, r1: 2, change: 1, worst: true },
          ],
        }),
      }),
    );
    expect(where.answer).toBe("−31 overall");
    expect(where.rows.map((row) => [row.label, row.changeText])).toEqual([
      ["new-api", "New"],
      ["old-api", "Gone"],
      ["Not set", "+1"],
    ]);
    expect(where.rows.some((row) => row.worst)).toBe(false);
  });

  it("names the segment key", () => {
    expect(segmentWord("service_name")).toBe("service");
    expect(segmentWord("attr:plan")).toBe("plan");
    expect(segmentWord(null)).toBe("");
  });

  it("names an attribute's values when the split is even", () => {
    const where = whereModel(
      resultWith({
        decompose: serviceSplit(EVEN_SPLIT, { segment_key: "attr:channel" }),
      }),
    );
    expect(where.answer).toBe("Even across channels · −31 overall");
    expect(segmentPlural("service_name")).toBe("services");
    expect(segmentPlural("attr:plans")).toBe("plans");
    expect(segmentPlural("attr: odd ")).toBe("values");
    // In words, and made plural as English does.
    expect(segmentPlural("attr:country")).toBe("countries");
    expect(segmentPlural("attr:plan_tier")).toBe("plan tiers");
    expect(segmentPlural("attr:day")).toBe("days");
    expect(segmentPlural("attr:box")).toBe("boxes");
  });

  it("leaves out a split with one value, and says when there were none", () => {
    const one = serviceSplit({
      segments: [
        { key: "coding-agent", kind: "value", r0: 1, r1: 3, change: 2 },
      ],
    });
    expect(whereModel(resultWith({ decompose: one }))).toBeNull();
    const none = whereModel(resultWith({ decompose: unsplit("no_segments") }));
    expect(none.answer).toBe("No values to split by in these windows");
    expect(none.rows).toEqual([]);
  });

  it("offers the splits the run kept, and counts those that were even", () => {
    const base = serviceSplit({}, { segment_key: "attr:channel" });
    const plan = serviceSplit(EVEN_SPLIT);
    const decompose = {
      ...base,
      scored: [
        { key: "attr:channel", score: 40, even: false },
        { key: "attr:plan", score: 2, even: true },
        { key: "attr:language", score: 1, even: true },
      ],
      splits: { "attr:channel": base.split, "attr:plan": plan.split },
    };
    const result = resultWith({ decompose });
    const where = whereModel(result);
    expect(where.options).toEqual(["attr:channel", "attr:plan"]);
    expect(where.moreEven).toBe(2);
    // Named in words, as the opened line lists them.
    expect(where.evenSplits).toEqual(["plan", "language"]);
    // The language split was not kept, so whether it was even is not known.
    expect(where.evenWord).toBe("no clear gap");
    const known = { ...decompose, scored: decompose.scored.slice(0, 2) };
    expect(whereModel(resultWith({ decompose: known })).evenWord).toBe("even");
    const picked = keptWhereModel(result, "attr:plan");
    expect(picked).toMatchObject({ key: "attr:plan", by: "plan" });
    expect(picked.answer).toBe("Even across plans · −31 overall");
    expect(keptWhereModel(result, "attr:language")).toBeNull();
  });

  it("names the even splits and their values in plain words", () => {
    // Raw keys read "plan_tier", "shop.coupon_code" and "Even across ides".
    expect(segmentName("attr:plan_tier")).toBe("plan tier");
    expect(segmentName("attr:shop.coupon_code")).toBe("shop coupon code");
    expect(segmentName("attr:ide")).toBe("IDE");
    expect(segmentPlural("attr:ide")).toBe("IDEs");
    expect(segmentPlural("attr:plan_tier")).toBe("plan tiers");
    expect(segmentName("service_name")).toBe("service");
    const base = serviceSplit({}, { segment_key: "attr:channel" });
    const decompose = {
      ...base,
      scored: [
        { key: "attr:channel", score: 40, even: false },
        { key: "attr:plan_tier", score: 2, even: true },
        { key: "attr:repo_language", score: 1, even: true },
      ],
    };
    expect(whereModel(resultWith({ decompose })).evenSplits).toEqual([
      "plan tier",
      "repo language",
    ]);
  });
});

describe("the hand-off seeds", () => {
  const WINDOW = ["2026-11-18T00:00:00.000Z", "2026-12-02T00:00:00.000Z"];
  const BEFORE = ["2026-11-18T00:00:00.000Z", "2026-11-24T22:00:00.000Z"];
  const AFTER = ["2026-11-24T22:00:00.000Z", "2026-12-02T00:00:00.000Z"];
  const SPLIT = {
    lane: "prompt",
    value: "3f1c9a52-0000-4000-8000-000000000024",
    label: "Prompt v2.4",
  };

  it("compares windows of the same length either side of the onset", () => {
    expect(changeWindows(explanation())).toEqual({
      window: WINDOW,
      before: BEFORE,
      after: AFTER,
    });
    expect(windowLabel(explanation().request)).toBe("Nov 18 – Dec 1");
  });

  it("reads the same days as the headline's levels, not a window of equal length", () => {
    const base = explanation();
    const later = explanation({
      result: {
        change: {
          ...base.result.change,
          segments: [
            {
              start: "2026-11-21T00:00:00+00:00",
              end: "2026-11-24T21:00:00+00:00",
              mean: 92,
            },
            {
              start: "2026-11-24T22:00:00+00:00",
              end: "2026-11-30T23:00:00+00:00",
              mean: 61,
            },
          ],
        },
      },
    });
    expect(changeWindows(later)).toMatchObject({
      before: ["2026-11-21T00:00:00.000Z", "2026-11-24T22:00:00.000Z"],
      after: ["2026-11-24T22:00:00.000Z", "2026-12-01T00:00:00.000Z"],
    });
    // Ask and a report from it read and name the same days: the ones
    // compared.
    const days = ["2026-11-21T00:00:00.000Z", "2026-12-01T00:00:00.000Z"];
    expect(askSeed(later, "Why?").window).toEqual(days);
    expect(reportSeed(later).window).toEqual(days);
    expect(askSeed(later, "Why?").label).toBe(reportSeed(later).label);
    expect(askSeed(later, "Why?").label).not.toBe(scopeText(later));
  });

  it("has the window alone when nothing moved, and nothing without one", () => {
    const quiet = explanation({ result: { change: { is_noise: true } } });
    expect(changeWindows(quiet)).toEqual({
      window: WINDOW,
      before: null,
      after: null,
    });
    expect(changeWindows(explanation({ request: { window: {} } }))).toBeNull();
  });

  it("carries the scope, the windows and the split by version to Ask", () => {
    const seed = askSeed(explanation(), "Which replies escalated?");
    // No answer type: Ask's editor sets it.
    expect(seed).toEqual({
      unit: "traces",
      filters: [],
      dateOption: "Custom",
      window: WINDOW,
      label: "Whole project · Nov 18 – Dec 1",
      source: "Change explanation",
      title: "Why did Task completion drop?",
      explanationId: "e1",
      windows: { before: BEFORE, after: AFTER },
      split: SPLIT,
      // Ask's banner names the explanation and what the answers are split
      // by, and leads back to it.
      back: {
        label: "Back",
        href: "/dashboard/insights/p1/reports/why/e1",
        from: "From the explanation: Why did Task completion drop? · split by prompt version",
      },
      questions: [{ question: "Which replies escalated?" }],
    });
    // Ask reads the window as a custom range over the explanation's days.
    const scope = scopeFromSeed(seed, "traces");
    expect(scope.window).toEqual(WINDOW);
    expect(scope.dateOption).toBe("Custom");
  });

  // The design's before/after report: the traces that ran the version
  // against the ones that ran an earlier version, over both sides' days.
  it("seeds a before/after report with its two groups and a question", () => {
    const seed = reportSeed(explanation());
    expect(seed).toMatchObject({
      unit: "traces",
      filters: [],
      dateOption: "Custom",
      window: [BEFORE[0], AFTER[1]],
      label: "Whole project · Nov 18 – Dec 1",
      source: "Change explanation",
      title: "Why did Task completion drop?",
      explanationId: "e1",
      split: SPLIT,
      windows: { before: BEFORE, after: AFTER },
      // The server puts each trace in its group by the version its LLM
      // spans ran, so the groups are a real split, not the days.
      compare: {
        a: { label: "Prompt v2.4" },
        b: { label: "earlier versions" },
        split: { lane: "prompt", value: SPLIT.value },
      },
      question:
        "What do Prompt v2.4 traces do differently from earlier versions?",
    });
    // The split reads both groups over the same days, which a topic's
    // sessions handed over by id do not carry.
    expect(seed.compare.split.window).toEqual([BEFORE[0], AFTER[1]]);
    const scope = scopeFromSeed(seed, "traces");
    expect(scope.window).toEqual([BEFORE[0], AFTER[1]]);
    expect(scope.filters).toEqual([]);
  });

  it("compares the days after the change with the days before without a version", () => {
    const noLead = explanation({ result: { cause_event_id: null } });
    expect(reportSeed(noLead).compare).toEqual({
      a: { label: "After the change", window: AFTER },
      b: { label: "Before the change", window: BEFORE },
    });
  });

  it("keeps the whole window for a report when nothing moved inside it", () => {
    const quiet = explanation({ result: { change: { is_noise: true } } });
    const seed = reportSeed(quiet);
    expect(seed.window).toEqual(WINDOW);
    expect(seed.label).toBe("Whole project · Nov 18 – Dec 1");
  });

  it("compares the model's traces with other models' when a model leads", () => {
    const modelLeads = explanation({ result: { cause_event_id: MODEL_EVENT } });
    const seed = reportSeed(modelLeads);
    // No filter narrows it: both groups are read, each trace in the group
    // of the model its LLM spans ran.
    expect(seed.filters).toEqual([]);
    expect(seed.window).toEqual([BEFORE[0], AFTER[1]]);
    expect(seed.label).toBe("Whole project · Nov 18 – Dec 1");
    expect(seed.compare).toEqual({
      a: { label: "claude-haiku-5-5" },
      b: { label: "other models" },
      split: {
        lane: "model",
        value: "claude-haiku-5-5",
        window: [BEFORE[0], AFTER[1]],
      },
    });
  });

  it("splits by the model as the explanation names it", () => {
    const named = explanation({
      result: {
        cause_event_id: MODEL_EVENT,
        events: explanation().result.events.map((event) =>
          event.id === MODEL_EVENT
            ? { ...event, ref: "anthropic/claude-haiku-5-5" }
            : event,
        ),
      },
    });
    // The server's split names a model "provider/model", as the
    // explanation's model lane does.
    expect(reportSeed(named).compare.split).toEqual({
      lane: "model",
      value: "anthropic/claude-haiku-5-5",
      window: [BEFORE[0], AFTER[1]],
    });
  });

  // The change is named by both models; the sessions that had it ran on one.
  it("calls the sessions after a switch by the new model alone", () => {
    const events = explanation().result.events.map((event) =>
      event.id === MODEL_EVENT
        ? {
            ...event,
            label: "gpt-4o → gpt-5.1",
            ref: "openai/gpt-5.1",
            diff: { replaces: "openai/gpt-4o", model: "openai/gpt-5.1" },
          }
        : event,
    );
    const switched = explanation({
      result: { cause_event_id: MODEL_EVENT, events },
    });
    expect(groupNameOf(eventById(switched.result, MODEL_EVENT))).toBe(
      "openai/gpt-5.1",
    );
    expect(reportQuestion(switched)).toBe(
      "What do traces with openai/gpt-5.1 do differently from other models?",
    );
    expect(groupNameOf({ kind: "prompt", label: " Prompt v2.4 " })).toBe(
      "Prompt v2.4",
    );
    expect(groupNameOf(null)).toBe("");
  });

  it("splits by the model when a model leads, and not by other lanes", () => {
    const modelLeads = explanation({ result: { cause_event_id: MODEL_EVENT } });
    expect(versionSplit(modelLeads.result)).toEqual({
      lane: "model",
      value: "claude-haiku-5-5",
      label: "claude-haiku-5-5",
    });
    expect(reportQuestion(modelLeads)).toBe(
      "What do traces with claude-haiku-5-5 do differently from other models?",
    );
    const noLead = explanation({ result: { cause_event_id: null } });
    expect(versionSplit(noLead.result)).toBeNull();
    expect(askSeed(noLead, "Why?").split).toBeNull();
    expect(reportQuestion(noLead)).toBe("What changed around Nov 24?");
    // Neither a version nor a model leads: no model filter.
    expect(reportSeed(noLead).filters).toEqual([]);
  });

  it("asks a report in the units it reads", () => {
    expect(reportQuestion(explanation(), "sessions")).toBe(
      "What do Prompt v2.4 sessions do differently from earlier versions?",
    );
    // A topic's report reads the topic's sessions.
    const topic = explanation({
      request: {
        ...explanation().request,
        metric: {
          type: "topic_measure",
          id: "resolution_rate",
          topic_id: "t1",
          lens: "want",
          name: "Refund status",
          higher_is_better: true,
        },
      },
    });
    expect(reportSeed(topic, { unit: "sessions" }).question).toMatch(
      /^What do Prompt v2\.4 sessions /,
    );
    expect(askQuestions(topic).map((item) => item.question)).toContain(
      "Which Prompt v2.4 sessions went wrong?",
    );
  });

  it("suggests the cause, its failures and the day for an agent change, and nothing made up", () => {
    expect(askQuestions(explanation())).toEqual([
      {
        key: "cause",
        question: "Did replies change after Prompt v2.4?",
        bad: "Yes",
      },
      { key: "failures", question: "Which Prompt v2.4 traces went wrong?" },
      { key: "day", question: "What changed around Nov 24?" },
    ]);
    // A change for the better has no failures to ask about.
    const rose = explanation({
      result: {
        change: {
          ...explanation().result.change,
          onset: { ...explanation().result.change.onset, delta: 31 },
        },
      },
    });
    expect(askQuestions(rose).map((item) => item.key)).toEqual([
      "cause",
      "day",
    ]);
    const nothing = explanation({
      result: { change: null, cause_event_id: null },
    });
    expect(askQuestions(nothing)).toEqual([]);
  });

  it("asks about a number over all topics, but not a report sample's topic", () => {
    const asked = (metric, scope = {}) =>
      asksAboutChange({ request: { metric, scope } });
    const topic = {
      type: "topic_measure",
      id: "resolution_rate",
      lens: "want",
    };
    expect(asked({ type: "system_metric", id: "error_rate" })).toBe(true);
    // All topics of a grouping, and a live topic.
    expect(asked(topic)).toBe(true);
    expect(asked({ ...topic, topic_id: "refund" })).toBe(true);
    // A report sample's topic, and a topic inside filters.
    expect(asked({ ...topic, topic_id: "refund", run_id: "run-1" })).toBe(
      false,
    );
    expect(asked({ ...topic, topic_id: "refund" }, { filter_count: 2 })).toBe(
      false,
    );
    // Nor one that is no longer in the project.
    const metric = { ...topic, topic_id: "refund" };
    expect(asksAboutChange({ request: { metric }, topic_gone: true })).toBe(
      false,
    );
  });

  it("asks normal ups and downs about the day the page checked", () => {
    const noise = explanation({
      result: {
        family: "noise",
        cause_event_id: null,
        change: {
          is_noise: true,
          onset: null,
          segments: [
            {
              start: "2026-11-20T00:00:00+00:00",
              end: "2026-12-01T00:00:00+00:00",
              mean: 86,
            },
          ],
        },
      },
    });
    expect(askQuestions(noise)).toEqual([
      { key: "day", question: "What changed around Dec 1?" },
    ]);
  });

  it("adds the value where it dropped, three suggestions at most", () => {
    expect(askQuestions(breakdownExplanation())).toEqual([
      {
        key: "cause",
        question: "Did replies change after Prompt v2.4?",
        bad: "Yes",
      },
      { key: "failures", question: "Which Prompt v2.4 traces went wrong?" },
      { key: "where", question: "What went wrong in checkout?" },
    ]);
  });

  it("names an attribute's value with its attribute, and a prompt by its version", () => {
    const base = breakdownExplanation();
    const byPlan = breakdownExplanation({
      result: {
        decompose: { ...base.result.decompose, segment_key: "attr:plan_tier" },
        events: base.result.events.map((event) =>
          event.kind === "prompt"
            ? { ...event, label: "support-agent system prompt v2.4" }
            : event,
        ),
      },
    });
    const asked = askQuestions(byPlan).map((item) => item.question);
    expect(asked).toEqual([
      "Did replies change after Prompt v2.4?",
      "Which Prompt v2.4 traces went wrong?",
      "What went wrong for plan_tier checkout?",
    ]);
    asked.forEach((question) =>
      expect(countWords(question)).toBeLessThanOrEqual(6),
    );
  });

  it("asks what the family asks first", () => {
    const of = (family) =>
      askQuestions(explanation({ result: { family } })).map(
        (item) => item.question,
      );
    expect(of("users")).toEqual([
      "Is this a new kind of request?",
      "What changed around Nov 24?",
    ]);
    expect(of("measurement")).toEqual([
      "Was this scored correctly?",
      "What changed around Nov 24?",
    ]);
    // Normal ups and downs name no cause to ask about.
    expect(of("noise")).toEqual(["What changed around Nov 24?"]);
  });

  it("names the worse answer of a suggestion that has one", () => {
    const badOf = (item) =>
      askQuestions(item).find((entry) => entry.bad)?.bad ?? null;
    // Replies changing is worse when the number dropped.
    expect(badOf(explanation())).toBe("Yes");
    const rose = explanation({
      result: {
        change: {
          ...explanation().result.change,
          onset: { ...explanation().result.change.onset, delta: 31 },
        },
      },
    });
    expect(badOf(rose)).toBeNull();
    expect(badOf(explanation({ result: { family: "measurement" } }))).toBe(
      "No",
    );
    expect(badOf(explanation({ result: { family: "users" } }))).toBeNull();
  });

  it("carries the worse answer to Ask only with its own suggestion", () => {
    const chip = "Did replies change after Prompt v2.4?";
    expect(askSeed(explanation(), chip).bad).toBe("Yes");
    const typed = askSeed(explanation(), "Which replies escalated?");
    expect(typed).not.toHaveProperty("bad");
  });

  it("keeps each suggestion within 6 words", () => {
    askQuestions(breakdownExplanation()).forEach((item) =>
      expect(countWords(item.question)).toBeLessThanOrEqual(6),
    );
  });

  it("passes the request's own filters on", () => {
    const filters = [{ column_id: "service", filter_config: {} }];
    const scoped = explanation({
      request: { ...explanation().request, scope: { filters } },
    });
    expect(askSeed(scoped, "Why?").filters).toEqual(filters);
  });

  it("scopes a live topic's hand-offs to the topic, in Topics' units", () => {
    const topic = {
      type: "topic_measure",
      id: "resolution_rate",
      topic_id: "refund-status",
      lens: "want",
      name: "Refund status",
    };
    const asked = explanation({
      request: { ...explanation().request, metric: topic },
    });
    expect(explainedTopic(asked)).toEqual({
      lens: "want",
      topicId: "refund-status",
      name: "Refund status",
    });
    expect(scopeText(asked)).toBe("Refund status · Nov 18 – Dec 1");
    const seed = askSeed(asked, "Why?", { unit: "traces" });
    expect(seed.unit).toBe("traces");
    expect(seed.topic).toEqual(explainedTopic(asked));
    // A before/after report reads both groups' days.
    expect(reportSeed(asked).label).toBe("Refund status · Nov 18 – Dec 1");
    // A report sample's topic lives in its run, which Ask does not read.
    const sample = explanation({
      request: {
        ...explanation().request,
        metric: { ...topic, run_id: "r1" },
      },
    });
    expect(explainedTopic(sample)).toBeNull();
    expect(askSeed(sample, "Why?")).not.toHaveProperty("topic");
  });

  it("leaves the way back out without the ids that make the link", () => {
    const anonymous = explanation({ project_id: null });
    expect(askSeed(anonymous, "Why?")).not.toHaveProperty("back");
  });
});
