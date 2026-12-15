import { describe, expect, it } from "vitest";
import { scopeFromSeed } from "src/sections/projects/observeScope";
import {
  askQuestions,
  askSeed,
  causeHeadline,
  causeRows,
  changeWindows,
  formatLevel,
  formatPart,
  formatPartSize,
  largestRemainder,
  partDigits,
  promptDiffLines,
  reportQuestion,
  reportSeed,
  roundLikeHeadline,
  ruledOutRows,
  segmentWord,
  sourceTip,
  versionSplit,
  waterfallDigits,
  waterfallModel,
  whereModel,
  windowLabel,
} from "../whyApi";
import {
  MODEL_EVENT,
  PROMPT_EVENT,
  PROMPT_WATERFALL,
  breakdownExplanation,
  explanation,
  serviceSplit,
} from "./whyFixtures";

const resultWith = (result) => breakdownExplanation({ result }).result;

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
  const modelFor = (after, d, rest) =>
    waterfallModel(
      resultWith({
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
    // Already the same: the headline is left as saved.
    [61, -30.24, -0.76, "Prompt v2.4 · 30.2 of 31 points", "30.2"],
  ])(
    "writes the headline's cause as the bar does (after %s, cause %s)",
    (after, d, rest, saved, points) => {
      const model = modelFor(after, d, rest);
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
  it("rounds the bars as the headline writes them, adding up to the change", () => {
    const model = waterfallModel(resultWith({}));
    expect(model.columns.map((c) => [c.kind, c.label])).toEqual([
      ["anchor", "Before"],
      ["step", "Prompt v2.4"],
      ["rest", "Not explained"],
      ["anchor", "After"],
    ]);
    // The headline reads "30.2 of 31 points".
    const parts = model.columns.filter((c) => c.kind !== "anchor");
    expect(parts.map((c) => c.shown)).toEqual([-30.2, -0.8]);
    expect(model.total).toBe(-31);
    expect(model.digits).toBe(1);
    const ends = model.columns.filter((c) => c.kind === "anchor");
    expect(ends.map((c) => c.shown)).toEqual([92, 61]);
    expect(model.columns[1]).toMatchObject({
      eventIds: [PROMPT_EVENT],
      lanes: ["prompt"],
      cause: true,
      head: true,
    });
  });

  it("keeps the cause at the headline's points where a shared rounding would not", () => {
    const parts = [-30.24, -0.63];
    // Rounded together, the spare tenth would go to the cause: −30.3.
    expect(largestRemainder(parts, -30.87, 1)[0]).toEqual([-30.3, -0.6]);
    const model = waterfallModel(
      resultWith({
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
      resultWith({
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
      resultWith({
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
      resultWith({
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

  it("pads a part to the decimals another part needs", () => {
    // −10.4 beside +0.65: "−10.40", not "−10.4".
    const model = waterfallModel(
      resultWith({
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
      resultWith({ waterfall: waterfall(92, 61, [cause], rest) }),
    );
    // A change of 31 is written with a tenth; whole parts need none.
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
      resultWith({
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
      shown: -30.2,
      cause: true,
    });
    expect(row.comparison).toMatchObject({ withValue: 55, withoutValue: 91 });
    expect(row.diff.map((line) => line.op)).toEqual(["same", "del", "add"]);
  });

  it("has no diff for a prompt change that saved none", () => {
    const saved = explanation({ result: { waterfall: PROMPT_WATERFALL } });
    const [row] = causeRows(saved.result);
    expect(row.diff).toEqual([]);
  });

  it("has no rows without a waterfall", () => {
    expect(causeRows(explanation().result)).toEqual([]);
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
        eventId: MODEL_EVENT,
        label: "claude-haiku-5-5",
        at: "2026-11-26T09:00:00+00:00",
        comparison: expect.objectContaining({
          withValue: 60,
          withoutValue: 61,
          withN: 240,
          withoutN: 980,
        }),
      },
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

  it("lists nothing when no lane was ruled out", () => {
    const base = explanation().result;
    const sources = base.sources.map((s) =>
      s.state === "not_it" ? { ...s, state: "after" } : s,
    );
    expect(ruledOutRows({ ...base, sources })).toEqual([]);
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
    ]);
  });

  it("says an even split is even, and marks no row", () => {
    const where = whereModel(
      resultWith({ decompose: serviceSplit({ even: true, worst: null }) }),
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
      windows: { before: BEFORE, after: AFTER },
      split: SPLIT,
      questions: [{ question: "Which replies escalated?" }],
    });
    // Ask reads the window as a custom range over the explanation's days.
    const scope = scopeFromSeed(seed, "traces");
    expect(scope.window).toEqual(WINDOW);
    expect(scope.dateOption).toBe("Custom");
  });

  it("carries the scope, a question and the split to a new report", () => {
    const seed = reportSeed(explanation());
    expect(seed).toMatchObject({
      unit: "traces",
      window: WINDOW,
      label: "Whole project · Nov 18 – Dec 1",
      split: SPLIT,
      windows: { before: BEFORE, after: AFTER },
      question:
        "What do traces with Prompt v2.4 do differently from other versions?",
    });
    expect(scopeFromSeed(seed, "traces").window).toEqual(WINDOW);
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
  });

  it("suggests what changed around the day it started, and nothing made up", () => {
    // A prompt version leads, but the snapshot saves no check to run on
    // each trace, so no question about the version is suggested.
    expect(askQuestions(explanation())).toEqual([
      { key: "day", question: "What changed around Nov 24?" },
    ]);
    const nothing = explanation({
      result: { change: null, cause_event_id: null },
    });
    expect(askQuestions(nothing)).toEqual([]);
  });

  it("passes the request's own filters on", () => {
    const filters = [{ column_id: "service", filter_config: {} }];
    const scoped = explanation({
      request: { ...explanation().request, scope: { filters } },
    });
    expect(askSeed(scoped, "Why?").filters).toEqual(filters);
  });
});
