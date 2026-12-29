import { describe, expect, it } from "vitest";
import {
  HOT_FLOOR,
  MAX_TRACE_SPANS,
  MAX_TURNS,
  PATH_TOGGLE,
  WORD_CAP,
  alignSpans,
  behaviourOf,
  behaviourQuestion,
  changeWindowsOf,
  dumbbellOf,
  examplePairOf,
  failingQuestion,
  flipWords,
  flipsOf,
  foldPath,
  hotColor,
  lastStepIndex,
  msText,
  pairText,
  pathOf,
  pathWords,
  ranElsewhere,
  restingRowWords,
  rowTitle,
  rowsOf,
  sectionOf,
  seeAllSeed,
  seeAllText,
  shareText,
  shortText,
  showsPairs,
  sideName,
  stepLabel,
  stepTip,
  storyQuestions,
  traceScale,
  traceSpans,
  valueText,
  versionSplitOf,
} from "../whyBehaviour";
import { countWords } from "../whyApi";
import { MODEL_EVENT, explanation } from "./whyFixtures";
import {
  AFTER_TRACE,
  BEFORE_TRACE,
  EXAMPLE_PAIR,
  FLIPS,
  LONG_PATH,
  PATH,
  ROWS,
  STAGE_EXAMPLE_PAIR,
  STAGE_FLIPS,
  behaviour,
} from "./whyBehaviourFixtures";

describe("sectionOf", () => {
  it.each([
    [
      { verdict: { kind: "overlap" }, family: "agent" },
      "What runs do differently",
      false,
    ],
    [
      { verdict: { kind: "cause" }, family: "measurement" },
      "What the new eval does differently",
      false,
    ],
    [
      { verdict: { kind: "cause" }, family: "users" },
      "How new requests differ",
      true,
    ],
    [
      { verdict: { kind: "cause" }, family: "agent" },
      "What the agent does differently",
      false,
    ],
  ])("titles %j", (result, title, folded) => {
    expect(sectionOf(result)).toEqual({ title, folded });
  });

  it.each([
    [null],
    [{}],
    [{ verdict: { kind: "noise" }, family: "noise" }],
    [{ verdict: { kind: "unknown" }, family: null }],
    [{ verdict: { kind: "overlap" }, family: "noise" }],
  ])("draws no section for %j", (result) => {
    expect(sectionOf(result)).toBeNull();
  });

  it("puts the flip bar and the example on a cause or a new eval only", () => {
    expect(showsPairs({ verdict: { kind: "cause" }, family: "agent" })).toBe(
      true,
    );
    expect(
      showsPairs({ verdict: { kind: "cause" }, family: "measurement" }),
    ).toBe(true);
    // A single cause that is a new mix of requests, or a verdict that is not
    // a single cause, gets neither.
    expect(showsPairs({ verdict: { kind: "cause" }, family: "users" })).toBe(
      false,
    );
    expect(showsPairs({ verdict: { kind: "cause" } })).toBe(false);
    expect(
      showsPairs({ verdict: { kind: "partial" }, family: "measurement" }),
    ).toBe(false);
    expect(showsPairs({ verdict: { kind: "overlap" }, family: "agent" })).toBe(
      false,
    );
    expect(showsPairs(null)).toBe(false);
  });
});

describe("rowsOf", () => {
  it("orders by the size of the change and colours the largest only", () => {
    const rows = rowsOf([...ROWS].reverse());
    expect(rows.map((row) => row.key)).toEqual([
      "tool:reminder.create",
      "llm_calls",
      "output_tokens",
      "spans",
      "errored_runs",
    ]);
    expect(rows.map((row) => row.hot)).toEqual([
      true,
      false,
      false,
      false,
      false,
    ]);
  });

  it("colours the first of two equal changes, and none with no change", () => {
    const tie = rowsOf([
      { label: "One", a: 1, b: 2, change: -1 },
      { label: "Two", a: 1, b: 2, change: 1 },
    ]);
    expect(tie.map((row) => [row.label, row.hot])).toEqual([
      ["One", true],
      ["Two", false],
    ]);
    const still = rowsOf([
      { label: "One", a: 1, b: 1, change: 0 },
      { label: "Two", a: 1, b: null, change: null },
    ]);
    expect(still.some((row) => row.hot)).toBe(false);
  });

  it("leaves out a row whose two sides read the same", () => {
    const rows = rowsOf([
      { label: "LLM calls", a: 1, b: 1, change: 0.4 },
      { label: "Spans", a: 2.2181, b: 2.2183, change: 0.2 },
      { label: "Tokens per call", a: 250, b: 255, change: 0.3 },
    ]);
    expect(rows.map((row) => row.label)).toEqual(["Tokens per call"]);
    expect(rows[0].hot).toBe(true);
  });

  it("colours no row when the largest change is trivial", () => {
    // A topic's rows over thousands of runs: a tool called 0.6 times in 100
    // runs with the change and never without it is the largest change, but
    // too small to be coloured.
    const rows = rowsOf([
      {
        key: "tool:refund.create",
        label: "refund.create",
        a: 0,
        b: 0.0062,
        unit: "per run",
        change: 0.1118,
      },
      {
        key: "output_tokens",
        label: "Tokens per call",
        a: 250.2962,
        b: 255.0224,
        unit: "tokens",
        change: 0.0825,
      },
    ]);
    expect(HOT_FLOOR).toBe(0.2);
    expect(rows.map((row) => row.key)).toEqual([
      "tool:refund.create",
      "output_tokens",
    ]);
    expect(rows.some((row) => row.hot)).toBe(false);
    // A change of at least the floor is coloured.
    const [small] = rowsOf([{ label: "Spans", a: 2, b: 2.5, change: 0.2 }]);
    expect(small.hot).toBe(true);
  });

  it("drops rows with no label or no values, and keeps one missing side", () => {
    const rows = rowsOf([
      null,
      "row",
      { a: 1, b: 2 },
      { label: "Empty", a: null, b: undefined },
      { label: "Half", a: null, b: 4, unit: "tokens", change: "big" },
    ]);
    expect(rows).toEqual([
      {
        key: "Half",
        label: "Half",
        a: null,
        b: 4,
        unit: "",
        per: false,
        change: null,
        hot: false,
      },
    ]);
    expect(rowsOf(undefined)).toEqual([]);
    expect(rowsOf({})).toEqual([]);
  });

  it("writes the values with the row's unit", () => {
    const [share] = rowsOf([ROWS[4]]);
    expect(pairText(share)).toBe("2.1% → 2.3%");
    const [count] = rowsOf([ROWS[2]]);
    expect(pairText(count)).toBe("182 → 121");
    expect(pairText({ a: null, b: 4, unit: "" })).toBe("– → 4");
    expect(pairText({ a: 3, b: 3, unit: "" })).toBe("3 → 3");
    // A count under 1 keeps two decimals, and one too small for them reads
    // "<0.01", so a rare call never reads 0.
    const [rare] = rowsOf([ROWS[0]]);
    expect(pairText(rare)).toBe("0.92 → 0.04");
    expect(pairText({ a: 0, b: 0.004, unit: "" })).toBe("0 → <0.01");
    expect(pairText({ a: 0, b: 0.04, unit: "%" })).toBe("0% → <0.1%");
  });

  it("writes both values of a row with one number of decimals", () => {
    expect(pairText({ a: 9.1, b: 12.4, unit: "" })).toBe("9.1 → 12.4");
    expect(pairText({ a: 0.92, b: 1.4, unit: "" })).toBe("0.92 → 1.40");
    expect(pairText({ a: 9.5, b: 12.3, unit: "%" })).toBe("9.5% → 12.3%");
    expect(pairText({ a: 2, b: 3.5, unit: "" })).toBe("2.0 → 3.5");
  });

  it("never writes two different values the same", () => {
    expect(pairText({ a: 12.2, b: 12.4, unit: "" })).toBe("12.2 → 12.4");
    expect(pairText({ a: 0.004, b: 0.003, unit: "" })).toBe("0.004 → 0.003");
    expect(pairText({ a: 40.2, b: 40.4, unit: "%" })).toBe("40.2% → 40.4%");
  });

  it("writes the sides of a new mix of requests as groups", () => {
    const [rare] = rowsOf([ROWS[0]]);
    expect(pairText(rare, true)).toBe("0.92 vs 0.04");
  });

  it("prints a per-run count's unit on its last value, adding no word", () => {
    const [tool, llm, tokens, spans, errors] = rowsOf(ROWS);
    expect(valueText(tool)).toBe("0.92 → 0.04/run");
    expect(valueText(llm)).toBe("3.4 → 2.6/run");
    expect(valueText(spans, true)).toBe("9.1 vs 8.2/run");
    // A mean per call names its unit in its label; a share has its "%".
    expect(valueText(tokens)).toBe("182 → 121");
    expect(valueText(errors)).toBe("2.1% → 2.3%");
    // A side with no value has no unit to print.
    expect(valueText({ ...tool, b: null })).toBe("0.92 → –");
    expect(countWords(valueText(tool))).toBe(countWords(pairText(tool)));
  });

  it("names a per-run count's unit in its full name", () => {
    const [tool, llm, tokens, spans, errors] = rowsOf(ROWS);
    expect(rowTitle(tool)).toBe("reminder.create, calls per run");
    expect(rowTitle(llm)).toBe("LLM calls per run");
    expect(rowTitle(tokens)).toBe("Tokens per call");
    expect(rowTitle(spans)).toBe("Spans per run");
    expect(rowTitle(errors)).toBe("Runs with errors");
  });
});

describe("the story's own question for Ask", () => {
  const withRows = (rows, result = {}) =>
    explanation({
      result: { behaviour: behaviour({ summary: { rows } }), ...result },
    });

  it.each([
    [ROWS[0], "Fewer reminder.create calls with Prompt v2.4?"],
    [{ ...ROWS[1], b: 4.1 }, "More LLM calls with Prompt v2.4?"],
    [ROWS[2], "Fewer output tokens with Prompt v2.4?"],
    [{ ...ROWS[4], change: 0.6 }, "More errors with Prompt v2.4?"],
  ])("asks about the coloured row %#", (row, label) => {
    const story = behaviourQuestion(withRows([row]));
    expect(story.key).toBe("behaviour");
    expect(story.label).toBe(label);
    expect(countWords(story.label)).toBeLessThanOrEqual(6);
    expect(story.question).toMatch(/^Why do runs with Prompt v2\.4 have /);
  });

  it("asks nothing without a coloured row, a named change or an agent change", () => {
    const trivial = [{ ...ROWS[0], change: 0.1 }];
    expect(behaviourQuestion(withRows(trivial))).toBeNull();
    const unknown = [{ key: "turns", label: "Turns", a: 3, b: 5, change: 2 }];
    expect(behaviourQuestion(withRows(unknown))).toBeNull();
    expect(
      behaviourQuestion(withRows([ROWS[0]], { family: "measurement" })),
    ).toBeNull();
    expect(behaviourQuestion(null)).toBeNull();
  });

  it("puts it first in place of the general question, three at most", () => {
    const asked = [
      { key: "cause", question: "Did replies change after Prompt v2.4?" },
      { key: "failures", question: "Which Prompt v2.4 traces went wrong?" },
      { key: "where", question: "What went wrong in checkout?" },
    ];
    const story = { key: "behaviour", label: "x", question: "y" };
    expect(storyQuestions(asked, story).map((item) => item.key)).toEqual([
      "behaviour",
      "failures",
      "where",
    ]);
    expect(storyQuestions(asked, null)).toEqual(asked);
  });
});

describe("hotColor", () => {
  it("colours the row by whether the metric got worse or better", () => {
    expect(hotColor(true)).toBe("status.danger.solid");
    expect(hotColor(false)).toBe("status.success.solid");
    expect(hotColor(null)).toBe("text.primary");
  });
});

describe("dumbbellOf", () => {
  it("puts shares on 0–100 and other measures on their own scale", () => {
    expect(dumbbellOf({ a: 20, b: 80, unit: "%" })).toEqual({
      from: 20,
      to: 80,
    });
    const own = dumbbellOf({ a: 0, b: 2, unit: "" });
    expect(own.from).toBe(0);
    expect(own.to).toBeCloseTo(100 / 1.15);
    expect(dumbbellOf({ a: 0, b: 0, unit: "" })).toEqual({ from: 0, to: 0 });
  });

  it("has no dots when a side has no value", () => {
    expect(dumbbellOf({ a: null, b: 2 })).toBeNull();
    expect(dumbbellOf(undefined)).toBeNull();
  });
});

describe("pathOf", () => {
  it("keeps both sides' steps, ghosts included, and their shares", () => {
    const path = pathOf(PATH);
    expect(path.b.steps[2]).toEqual({
      name: "reminder.create",
      ghost: true,
      ms: null,
    });
    expect(shareText(path.a.share)).toBe("64%");
    expect(path.a.truncated).toBe(false);
  });

  it("names an empty step and keeps a share within 0–100%", () => {
    const path = pathOf({
      a: { share: 1.4, steps: [{ name: "" }, { name: "x" }] },
      b: { share: "most", steps: [{ name: "x" }] },
    });
    expect(path.a.steps[0].name).toBe("Unnamed step");
    expect(shareText(path.a.share)).toBe("100%");
    expect(shareText(path.b.share)).toBe("");
  });

  it.each([
    [null],
    [{ a: PATH.a }],
    [{ a: PATH.a, b: { steps: [] } }],
    [{ a: PATH.a, b: { steps: [{ name: "x", ghost: true }] } }],
    [{ a: PATH.a, b: { steps: "x" } }],
  ])("has no path for %j", (path) => {
    expect(pathOf(path)).toBeNull();
  });
});

describe("shortText", () => {
  it("cuts after three words", () => {
    expect(shortText("Runs with errors")).toBe("Runs with errors");
    expect(shortText("Calls to the refund lookup")).toBe("Calls to the…");
    expect(shortText("  a   b  ")).toBe("a b");
    expect(shortText(null)).toBe("");
  });
});

describe("sideName", () => {
  it("names a long prompt side by its version, as the strip does", () => {
    // "support-agent system prompt…" hid the one word that tells the
    // sides apart.
    expect(sideName("support-agent system prompt v2.4")).toBe("Prompt v2.4");
    expect(sideName("Other versions")).toBe("Other versions");
    expect(sideName("Calls to the refund lookup")).toBe("Calls to the…");
  });
});

describe("behaviourOf", () => {
  it("reads the rows, the path and the two sides", () => {
    const model = behaviourOf({ behaviour: behaviour() });
    expect(model.sides).toEqual({ a: "Other versions", b: "Prompt v2.4" });
    expect(model.rows).toHaveLength(5);
    expect(model.path).not.toBeNull();
    expect(model.reason).toBeNull();
  });

  it("leaves out rows of which none moved by a small effect", () => {
    // Spans 2.242 → 2.238 a run, tokens 250.4 → 250.2: structural counts
    // that did not move say nothing the agent does differently.
    const flat = ROWS.map((row) => ({ ...row, change: 0.01 }));
    const withPath = behaviourOf({
      behaviour: behaviour({ summary: { rows: flat } }),
    });
    expect(withPath.rows).toEqual([]);
    expect(withPath.path).not.toBeNull();
    expect(withPath.reason).toBeNull();
    // With the pairs alone left, the section draws just them.
    const pairsOnly = behaviourOf({
      behaviour: behaviour({
        summary: { rows: flat, path: null, flips: FLIPS },
      }),
    });
    expect(pairsOnly).toBeNull();
    // With nothing else, it says nothing moved clearly.
    const none = behaviourOf({
      behaviour: behaviour({ summary: { rows: flat, path: null } }),
    });
    expect(none.reason).toBe("Nothing the runs do moved clearly");
  });

  it("names the sides plainly when the snapshot does not", () => {
    const model = behaviourOf({
      behaviour: behaviour({ summary: { a: null, b: { label: "" } } }),
    });
    expect(model.sides).toEqual({ a: "Without it", b: "With it" });
  });

  it.each([
    [undefined],
    [null],
    ["behaviour"],
    [{ event_id: null, summary: null, reason: "no_lead" }],
  ])("has nothing to say for %j", (part) => {
    expect(behaviourOf({ behaviour: part })).toBeNull();
  });

  it("leaves a topic release's pairs alone, with no rows owed", () => {
    // A release is read from the topic's sessions only: no rows, no path
    // and no reason, so the section draws just the pairs.
    const part = {
      event_id: "agent:1",
      reason: null,
      summary: {
        rows: null,
        path: null,
        reason: null,
        flips: { worse: 12, better: 2, same: 40 },
        example_pair: null,
      },
    };
    expect(behaviourOf({ behaviour: part })).toBeNull();
    expect(flipsOf({ behaviour: part }).pairs).toBe(54);
  });

  it.each([
    [
      { summary: { rows: null, path: null, reason: "too_few_traces" } },
      "Too few runs on the same days",
    ],
    [
      { summary: { rows: null, path: null, reason: "no_same_days" } },
      "No day had runs on both sides",
    ],
    [{ summary: null, reason: "unavailable" }, "Traces could not be read"],
    [
      { summary: null, reason: "not_found" },
      "The changed version is no longer there",
    ],
    [{ summary: null, reason: "something_new" }, "No runs to compare"],
  ])("gives the reason for %j", (part, text) => {
    expect(behaviourOf({ behaviour: part }).reason).toBe(text);
  });
});

describe("the word cap", () => {
  it("keeps three rows and +n more well under the cap", () => {
    const rows = rowsOf(
      ROWS.map((row) => ({ ...row, label: `${row.label} with many words` })),
    );
    expect(restingRowWords(rows)).toBeLessThanOrEqual(17);
    // "vs" adds a word to each value pair on a new mix of requests.
    expect(restingRowWords(rows, true)).toBeLessThanOrEqual(20);
  });

  it("counts the groups' words when it folds the path", () => {
    const model = behaviourOf({ family: "users", behaviour: behaviour() });
    expect(model.groups).toBe(true);
    expect(
      restingRowWords(model.rows, true) + pathWords(model.path, model.sides),
    ).toBeLessThanOrEqual(WORD_CAP);
    expect(foldPath(model)).toBe(false);
    expect(behaviourOf({ behaviour: behaviour() }).groups).toBe(false);
  });

  it("shows the saved path at rest and folds a long one", () => {
    const short = behaviourOf({ behaviour: behaviour() });
    expect(
      restingRowWords(short.rows) + pathWords(short.path, short.sides),
    ).toBeLessThanOrEqual(WORD_CAP);
    expect(foldPath(short)).toBe(false);

    const long = behaviourOf({
      behaviour: behaviour({ summary: { path: LONG_PATH } }),
    });
    expect(foldPath(long)).toBe(true);
    expect(foldPath({ ...long, path: null })).toBe(false);
  });

  it("counts the flip bar's heading and each part above zero", () => {
    const flips = flipsOf({ flips: FLIPS });
    // "200 matched pairs", "61 worse", "4 better", "135 same".
    expect(flipWords(flips)).toBe(9);
    // "200 runs re-scored with both versions" and the same three parts.
    expect(flipWords(flips, true)).toBe(12);
    // A part at zero has no legend item: "3 matched pairs", "3 worse".
    const one = flipsOf({ flips: { worse: 3, better: 0, same: 0 } });
    expect(flipWords(one)).toBe(5);
    expect(flipWords(null)).toBe(0);
  });

  it("folds the saved path when the flip bar would pass the cap", () => {
    const model = behaviourOf({ behaviour: behaviour() });
    const flips = flipsOf({ flips: FLIPS });
    // The saved rows and path with the flip bar come to 37 words.
    expect(
      restingRowWords(model.rows) +
        pathWords(model.path, model.sides) +
        flipWords(flips),
    ).toBeGreaterThan(WORD_CAP);
    expect(foldPath(model)).toBe(false);
    expect(foldPath(model, flipWords(flips))).toBe(true);
    expect(foldPath(model, flipWords(flips, true))).toBe(true);
  });

  it("keeps the saved path open with the flip bar when all of it fits", () => {
    // One row and the saved path come to 17 words; the flip bar adds 9, or
    // 12 with a new eval's heading, and the total stays within the cap.
    const model = behaviourOf({
      behaviour: behaviour({ summary: { rows: [ROWS[0]] } }),
    });
    const flips = flipsOf({ flips: FLIPS });
    const base =
      restingRowWords(model.rows) + pathWords(model.path, model.sides);
    expect(base).toBe(17);
    expect(base + flipWords(flips, true)).toBeLessThanOrEqual(WORD_CAP);
    expect(foldPath(model, flipWords(flips))).toBe(false);
    expect(foldPath(model, flipWords(flips, true))).toBe(false);
    // Exactly at the cap still fits; one word past it folds.
    expect(foldPath(model, WORD_CAP - base)).toBe(false);
    expect(foldPath(model, WORD_CAP - base + 1)).toBe(true);
  });

  it("keeps the worst case with the flip bar within the cap once folded", () => {
    // Long labels on every row, "+n more", a new eval's longer heading and
    // all three parts, with the path folded to its button.
    const rows = rowsOf(
      ROWS.map((row) => ({ ...row, label: `${row.label} with many words` })),
    );
    const flips = flipsOf({ flips: { worse: 1200, better: 1100, same: 1300 } });
    expect(
      restingRowWords(rows) + countWords(PATH_TOGGLE) + flipWords(flips, true),
    ).toBeLessThanOrEqual(WORD_CAP);
  });
});

describe("flipsOf", () => {
  it("reads whole counts and sums them", () => {
    expect(flipsOf({ flips: FLIPS })).toEqual({
      pairs: 200,
      worse: 61,
      better: 4,
      same: 135,
      matchedOn: "same kind of request, same tool reply",
    });
    expect(flipsOf({ flips: { worse: 3, better: 0, same: 0 } }).matchedOn).toBe(
      "",
    );
  });

  it.each([
    [undefined],
    [[]],
    [{ worse: -1, better: 0, same: 1 }],
    [{ worse: 1, better: 0.5, same: 1 }],
    [{ worse: "1", better: 0, same: 1 }],
    [{ worse: 1, better: 0 }],
    [{ worse: 0, better: 0, same: 0 }],
  ])("draws nothing for %j", (flips) => {
    expect(flipsOf({ flips })).toBeNull();
  });

  it("reads the counts the behaviour stage saved in its summary", () => {
    const result = {
      behaviour: behaviour({ summary: { flips: STAGE_FLIPS } }),
    };
    expect(flipsOf(result)).toEqual({
      pairs: 200,
      worse: 31,
      better: 4,
      same: 165,
      matchedOn: "same day, service, entry span and first tool",
    });
    // The summary's counts come first.
    expect(flipsOf({ ...result, flips: FLIPS }).worse).toBe(31);
  });

  it.each([
    ["no flips in the summary", {}],
    [
      "null flips with a reason",
      { flips: null, pairs_reason: "too_few_pairs" },
    ],
  ])("falls back to the top-level counts with %s", (_l, summary) => {
    expect(
      flipsOf({ behaviour: behaviour({ summary }), flips: FLIPS }).pairs,
    ).toBe(200);
  });

  it("draws nothing when neither place has counts", () => {
    expect(
      flipsOf({
        behaviour: behaviour({
          summary: { flips: null, pairs_reason: "too_few_pairs" },
        }),
      }),
    ).toBeNull();
  });
});

describe("examplePairOf", () => {
  it("reads both sides' turns with their role words", () => {
    const pair = examplePairOf({ example_pair: EXAMPLE_PAIR });
    expect(pair.after.label).toBe("Prompt v2.4 · not resolved");
    expect(pair.after.turns.map((turn) => turn.role)).toEqual([
      "User",
      "Tool reply",
      "Agent",
    ]);
    expect(pair.after.turns[2].differs).toBe(true);
    expect(pair.after.turns[0].differs).toBe(false);
  });

  it("shows no role word for a role it does not know, and at most six turns", () => {
    const turns = Array.from({ length: 9 }, (_, i) => ({
      role: "system",
      text: `turn ${i}`,
    }));
    const pair = examplePairOf({
      example_pair: { before: { turns }, after: { turns } },
    });
    expect(pair.before.turns).toHaveLength(MAX_TURNS);
    expect(pair.before.turns[0].role).toBe("");
    expect(pair.before.label).toBe("");
  });

  it.each([
    [undefined],
    [{ before: EXAMPLE_PAIR.before }],
    [{ before: EXAMPLE_PAIR.before, after: { turns: [] } }],
    [{ before: EXAMPLE_PAIR.before, after: { turns: [{ text: "" }] } }],
    [{ before: { turns: "hi" }, after: EXAMPLE_PAIR.after }],
  ])("draws nothing for %j", (examplePair) => {
    expect(examplePairOf({ example_pair: examplePair })).toBeNull();
  });

  it("reads the pair the behaviour stage saved, with each side's trace", () => {
    const pair = examplePairOf({
      behaviour: behaviour({ summary: { example_pair: STAGE_EXAMPLE_PAIR } }),
      example_pair: EXAMPLE_PAIR,
    });
    expect(pair.before.traceId).toBe(BEFORE_TRACE);
    expect(pair.after.traceId).toBe(AFTER_TRACE);
    expect(pair.after.label).toBe("Prompt v2.4 · error");
    expect(pair.after.turns[2]).toEqual({
      role: "Agent",
      text: "Sorry, I can't change bookings.",
      differs: true,
    });
  });

  it("falls back to the top-level pair, with no trace to open", () => {
    const pair = examplePairOf({
      behaviour: behaviour({
        summary: { example_pair: null, pairs_reason: "pairs_unreadable" },
      }),
      example_pair: EXAMPLE_PAIR,
    });
    expect(pair.after.label).toBe("Prompt v2.4 · not resolved");
    expect(pair.before.traceId).toBe("");
    expect(pair.after.traceId).toBe("");
  });

  it("keeps the tools each side's whole session called", () => {
    const pair = examplePairOf({
      example_pair: {
        before: { ...EXAMPLE_PAIR.before, tools: ["refund.create", 3] },
        after: EXAMPLE_PAIR.after,
      },
    });
    expect(pair.before.tools).toEqual(["refund.create"]);
    expect(pair.after.tools).toEqual([]);
  });

  it("tells a span the session ran in another exchange", () => {
    const run = {
      tools: ["refund.create"],
      turns: [
        { role: "Tool reply", text: 'refund.status {"id": 7} -> issued' },
        { role: "Agent", text: "order.lookup is done" },
      ],
    };
    expect(ranElsewhere(run, "refund.create")).toBe(true);
    // A tool reply in the transcript names its tool first.
    expect(ranElsewhere(run, "refund.status")).toBe(true);
    // Words of an agent's reply do not count, nor a name it only starts.
    expect(ranElsewhere(run, "order.lookup")).toBe(false);
    expect(ranElsewhere(run, "refund")).toBe(false);
    expect(ranElsewhere(null, "refund.create")).toBe(false);
  });

  it("names the person in the project's words when the pair says who", () => {
    const pair = examplePairOf({
      example_pair: { ...EXAMPLE_PAIR, user_word: "Caller" },
    });
    expect(pair.before.turns.map((turn) => turn.role)).toEqual([
      "Caller",
      "Tool reply",
      "Agent",
    ]);
    expect(pair.after.turns[0].role).toBe("Caller");
  });

  it("keeps no trace id that is not text", () => {
    const pair = examplePairOf({
      example_pair: {
        before: { ...STAGE_EXAMPLE_PAIR.before, trace_id: 42 },
        after: { ...STAGE_EXAMPLE_PAIR.after, trace_id: " " },
      },
    });
    expect(pair.before.traceId).toBe("");
    expect(pair.after.traceId).toBe("");
  });
});

describe("the path's step times and failing reply", () => {
  it("reads a step's median time, never a ghost's", () => {
    const path = pathOf({
      a: {
        share: 0.5,
        steps: [
          { name: "x", ms: 420 },
          { name: "y", ms: 0 },
        ],
      },
      b: {
        share: 0.5,
        steps: [
          { name: "x", ms: "5" },
          { name: "y", ghost: true, ms: 90 },
        ],
      },
    });
    expect(path.a.steps.map((step) => step.ms)).toEqual([420, null]);
    expect(path.b.steps.map((step) => step.ms)).toEqual([null, null]);
  });

  it.each([
    [420, "420 ms"],
    [999.4, "999 ms"],
    [1200, "1.2 s"],
    [12_400, "12 s"],
    [151_000, "2m 31s"],
    [null, ""],
    [-1, ""],
  ])("writes %j ms as %j", (ms, text) => {
    expect(msText(ms)).toBe(text);
  });

  it("puts the median time and the failing reply in the pill's names", () => {
    const reply = { name: "reply", ghost: false, ms: 1200 };
    expect(stepTip(reply)).toBe("reply · median 1.2 s");
    expect(stepTip({ ...reply, ms: null }, true)).toBe(
      "reply · last step of runs with the change",
    );
    expect(stepTip({ name: "remind", ghost: true, ms: null }, true)).toBe(
      "remind · not called",
    );
    expect(stepLabel(reply, true)).toBe(
      "reply, last step of runs with the change",
    );
    expect(stepLabel({ name: "remind", ghost: true })).toBe(
      "remind, not called",
    );
  });

  it("finds the reply a path ends on, but not on a cut path", () => {
    expect(lastStepIndex(pathOf(PATH).b)).toBe(3);
    const ghostLast = {
      truncated: false,
      steps: [
        { name: "a", ghost: false },
        { name: "b", ghost: true },
      ],
    };
    expect(lastStepIndex(ghostLast)).toBe(0);
    expect(lastStepIndex(pathOf(LONG_PATH).b)).toBe(-1);
    expect(lastStepIndex(null)).toBe(-1);
  });
});

const node = (observed, children = []) => ({
  observation_span: observed,
  children,
});
const span = (id, name, more = {}) => ({
  id,
  name,
  observation_type: "tool",
  latency_ms: 100,
  status: "OK",
  ...more,
});
// Spans as traceSpans reads them: the first at the root, the rest under it.
const flat = (names, more = {}) =>
  names.map((name, index) => ({
    id: name,
    name,
    kind: "tool",
    depth: index ? 1 : 0,
    ms: 100,
    error: false,
    attrs: {},
    ...more[name],
  }));

describe("the example's span trees", () => {
  it("reads the tree in order with each span's depth", () => {
    const root = span("r", "agent.run", {
      observation_type: "AGENT",
      latency_ms: 900,
    });
    const plan = span("l", "plan", { observation_type: "llm", model: "gpt-5" });
    // A span that names its time `latency` rather than `latency_ms`.
    const reply = span("e", "reply", {
      status: "ERROR",
      latency_ms: undefined,
      latency: 40,
    });
    const spans = traceSpans({
      observation_spans: [
        node(root, [node(plan, [node(span("t", "search"))]), node(reply)]),
      ],
    });
    expect(spans.map((s) => [s.name, s.kind, s.depth, s.ms, s.error])).toEqual([
      ["agent.run", "agent", 0, 900, false],
      ["plan", "llm", 1, 100, false],
      ["search", "tool", 2, 100, false],
      ["reply", "tool", 1, 40, true],
    ]);
    expect(spans[1].attrs).toEqual({ model: "gpt-5" });
    expect(traceSpans(null)).toEqual([]);
  });

  it("compares the prompt version, release and speech model a span names", () => {
    const stt = (model) =>
      span("s", "stt", {
        observation_type: "llm",
        span_attributes: { "gen_ai.voice.stt.model": model, "tool.name": "x" },
      });
    const root = (version, release) =>
      span("r", "agent.run", {
        observation_type: "agent",
        span_attributes: { "llm.prompt_template.version": version },
        resource_attributes: { "service.version": release },
      });
    const before = traceSpans({
      observation_spans: [node(root("v2.3", "1.8"), [node(stt("nova-3"))])],
    });
    const after = traceSpans({
      observation_spans: [
        node(root("v2.4", "1.9"), [node(stt("nova-3-medical"))]),
      ],
    });
    expect(before[0].attrs).toEqual({
      prompt_version: "v2.3",
      "agent.version": "1.8",
    });
    const rows = alignSpans(before, after);
    expect(rows[0].diffs).toEqual([
      { key: "prompt_version", a: "v2.3", b: "v2.4" },
      { key: "agent.version", a: "1.8", b: "1.9" },
    ]);
    expect(rows[1].diffs).toEqual([
      { key: "stt.model", a: "nova-3", b: "nova-3-medical" },
    ]);
  });

  it("reads at most MAX_TRACE_SPANS spans", () => {
    const many = Array.from({ length: MAX_TRACE_SPANS + 5 }, (_, i) =>
      node(span(`s${i}`, `s${i}`)),
    );
    expect(traceSpans({ observation_spans: many })).toHaveLength(
      MAX_TRACE_SPANS,
    );
  });

  it("lines spans up by name, with ghosts, differences and folded runs", () => {
    const a = flat(["run", "plan", "lookup", "refund", "remind", "reply"], {
      plan: { attrs: { model: "gpt-5" } },
    });
    const b = flat(["run", "plan", "lookup", "refund", "reply"], {
      plan: { attrs: { model: "gpt-5-mini" } },
      reply: { error: true },
    });
    const rows = alignSpans(a, b);
    const named = (row) =>
      row.folded
        ? `same ${row.folded}`
        : `${row.a?.name ?? "-"}|${row.b?.name ?? "-"}`;
    expect(rows.map(named)).toEqual([
      "run|run",
      "plan|plan",
      "same 2",
      "remind|-",
      "reply|reply",
    ]);
    expect(rows[1].diffs).toEqual([
      { key: "model", a: "gpt-5", b: "gpt-5-mini" },
    ]);
    expect(rows[2].depth).toBe(1);
    // An errored span never folds away.
    expect(rows[4].same).toBe(false);
    expect(alignSpans([], [])).toEqual([]);
  });

  it("keeps a span that took over twice as long out of a fold", () => {
    const names = ["run", "lookup", "refund", "reply"];
    const named = (row) => row.folded ?? `${row.a.name}|${row.b.name}`;
    const slower = alignSpans(
      flat(names),
      flat(names, { refund: { ms: 400 } }),
    );
    expect(slower.map(named)).toEqual([2, "refund|refund", "reply|reply"]);
    expect(slower[1].same).toBe(false);
    // A gap within the ratio still folds, as does a span with no time.
    const close = flat(names, { refund: { ms: 150 }, reply: { ms: null } });
    expect(alignSpans(flat(names), close).map(named)).toEqual([4]);
  });

  it("shares one time scale, the longest span under a root", () => {
    const a = [
      { depth: 0, ms: 5000 },
      { depth: 1, ms: 1900 },
    ];
    const b = [
      { depth: 0, ms: 3000 },
      { depth: 1, ms: 1300 },
      { depth: 2, ms: null },
    ];
    expect(traceScale(a, b)).toBe(1900);
    expect(traceScale([{ depth: 0, ms: 800 }], [])).toBe(800);
    expect(traceScale([{ depth: 0, ms: null }], [])).toBeNull();
  });
});

describe("See all", () => {
  // The design's See all hands a topic's story to Ask too (goAsk): the
  // topic's sessions, asked about the measure its pairs are scored on.
  it("hands a topic's pairs over as the topic's sessions, asked about its measure", () => {
    const base = explanation();
    const topic = explanation({
      request: {
        ...base.request,
        metric: {
          type: "topic_measure",
          id: "resolution_rate",
          topic_id: "t-refund",
          lens: "want",
          name: "Refund status",
        },
      },
    });
    const seed = seeAllSeed(topic);
    expect(seed.unit).toBe("sessions");
    expect(seed.topic).toEqual({
      lens: "want",
      topicId: "t-refund",
      name: "Refund status",
    });
    expect(seed.label).toBe("Refund status · Nov 24 – Dec 1");
    expect(seed.window).toEqual([
      "2026-11-24T22:00:00.000Z",
      "2026-12-02T00:00:00.000Z",
    ]);
    expect(seed.split?.label).toBe("Prompt v2.4");
    expect(seed.problem).toBe("Yes");
    expect(seed.questions).toEqual([
      { question: "Was this session left unresolved?", answerType: "yes_no" },
    ]);
    // A measure with no yes or no of its own asks the design's question.
    const latency = {
      ...topic,
      request: {
        ...topic.request,
        metric: { ...topic.request.metric, id: "latency_p95" },
      },
    };
    expect(failingQuestion(latency)).toBe(
      "Did this session show the new behaviour?",
    );
    // A report sample's topic has no live topic to hand over.
    const sample = {
      ...topic,
      request: {
        ...topic.request,
        metric: { ...topic.request.metric, run_id: "run-1" },
      },
    };
    expect(seeAllSeed(sample)).toBeNull();
  });

  it("asks every trace after the change about the failing behaviour", () => {
    const seed = seeAllSeed(explanation());
    expect(seed.window).toEqual([
      "2026-11-24T22:00:00.000Z",
      "2026-12-02T00:00:00.000Z",
    ]);
    // The before window is as long as the after one, within the window.
    expect(seed.windows.before).toEqual([
      "2026-11-18T00:00:00.000Z",
      "2026-11-24T22:00:00.000Z",
    ]);
    expect(seed.label).toBe("Whole project · Nov 24 – Dec 1");
    expect(seed.split).toEqual({
      lane: "prompt",
      value: "3f1c9a52-0000-4000-8000-000000000024",
      label: "Prompt v2.4",
    });
    expect(seed.questions).toEqual([
      {
        question: "Did this trace fail Task completion?",
        answerType: "yes_no",
      },
    ]);
    // Its run reads "Yes" as the answer that went wrong.
    expect(seed.problem).toBe("Yes");
    expect(seeAllText(1234)).toBe("See all 1,234");
  });

  it("asks about an error when the number is not an eval", () => {
    const base = explanation();
    const errors = {
      ...base,
      request: {
        ...base.request,
        metric: { type: "system_metric", id: "error_rate" },
        label: "Error rate",
      },
    };
    expect(failingQuestion(errors)).toBe("Did this trace have an error?");
  });

  it("asks over the whole window when no change falls inside it", () => {
    const base = explanation();
    const still = { ...base, result: { ...base.result, change: null } };
    expect(changeWindowsOf(still).after).toBeNull();
    expect(seeAllSeed(still).window).toEqual([
      "2026-11-18T00:00:00.000Z",
      "2026-12-02T00:00:00.000Z",
    ]);
    const noWindow = { ...base, request: { ...base.request, window: {} } };
    expect(seeAllSeed(noWindow)).toBeNull();
  });

  it("splits only by a version or a model", () => {
    const result = explanation().result;
    expect(versionSplitOf({ ...result, cause_event_id: MODEL_EVENT })).toEqual({
      lane: "model",
      value: "claude-haiku-5-5",
      label: "claude-haiku-5-5",
    });
    expect(
      versionSplitOf({ ...result, cause_event_id: null, waterfall: [] }),
    ).toBeNull();
  });
});
