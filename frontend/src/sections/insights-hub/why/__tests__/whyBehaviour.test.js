import { describe, expect, it } from "vitest";
import {
  MAX_TURNS,
  PATH_TOGGLE,
  WORD_CAP,
  behaviourOf,
  dumbbellOf,
  examplePairOf,
  flipWords,
  flipsOf,
  foldPath,
  hotColor,
  pairText,
  pathOf,
  pathWords,
  restingRowWords,
  rowTitle,
  rowsOf,
  sectionOf,
  shareText,
  shortText,
  showsPairs,
} from "../whyBehaviour";
import { countWords } from "../whyApi";
import {
  EXAMPLE_PAIR,
  FLIPS,
  LONG_PATH,
  PATH,
  ROWS,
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
    expect(
      showsPairs({ verdict: { kind: "cause" }, family: "agent" }),
    ).toBe(true);
    expect(
      showsPairs({ verdict: { kind: "cause" }, family: "measurement" }),
    ).toBe(true);
    // A single cause that is a new mix of requests, or a verdict that is not
    // a single cause, gets neither.
    expect(
      showsPairs({ verdict: { kind: "cause" }, family: "users" }),
    ).toBe(false);
    expect(showsPairs({ verdict: { kind: "cause" } })).toBe(false);
    expect(
      showsPairs({ verdict: { kind: "partial" }, family: "measurement" }),
    ).toBe(false);
    expect(
      showsPairs({ verdict: { kind: "overlap" }, family: "agent" }),
    ).toBe(false);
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

  it("names a per-run count's unit in its full name", () => {
    const [tool, llm, tokens, spans, errors] = rowsOf(ROWS);
    expect(rowTitle(tool)).toBe("reminder.create, calls per run");
    expect(rowTitle(llm)).toBe("LLM calls per run");
    expect(rowTitle(tokens)).toBe("Tokens per call");
    expect(rowTitle(spans)).toBe("Spans per run");
    expect(rowTitle(errors)).toBe("Runs with errors");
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
    expect(path.b.steps[2]).toEqual({ name: "reminder.create", ghost: true });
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

describe("behaviourOf", () => {
  it("reads the rows, the path and the two sides", () => {
    const model = behaviourOf({ behaviour: behaviour() });
    expect(model.sides).toEqual({ a: "Other versions", b: "Prompt v2.4" });
    expect(model.rows).toHaveLength(5);
    expect(model.path).not.toBeNull();
    expect(model.reason).toBeNull();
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
    // "200 matched pairs", "61 worse", "4 better", "135 unchanged".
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
    expect(
      flipsOf({ flips: { worse: 3, better: 0, same: 0 } }).matchedOn,
    ).toBe("");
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
});
