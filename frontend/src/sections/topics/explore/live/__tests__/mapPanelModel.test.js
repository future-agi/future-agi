import { describe, expect, it } from "vitest";
import {
  factText,
  failText,
  groupChip,
  insidePolygon,
  joinSelection,
  mapAskSeed,
  mapReportSeed,
  namedValue,
  overallShare,
  partFact,
  pointsInLasso,
  selectionTop,
  selectionWhere,
  sizeChange,
  standingRows,
  summarizeDots,
  topicAskSeed,
  worseGrowth,
} from "../mapPanelModel";

// mapdata.js summarizeRaw: "mostly <group>" at half or more, Other too,
// else "across N topics" ("behaviours" on What the AI did).
describe("where a selection lies", () => {
  it("says mostly the lead group, Other included, else across how many", () => {
    const other = [
      { name: "Other", share: 0.6 },
      { name: "Refunds", share: 0.4 },
    ];
    expect(selectionWhere(other, "want")).toBe("mostly Other");
    const split = [
      { name: "Refunds", share: 0.4 },
      { name: "Delivery", share: 0.35 },
      { name: "Other", share: 0.25 },
    ];
    expect(selectionWhere(split, "want")).toBe("across 3 topics");
    expect(selectionWhere(split, "did")).toBe("across 3 behaviours");
    expect(selectionWhere([], "want")).toBeNull();
  });
});

const unit = { key: "sessions", one: "session", many: "sessions" };
const dot = (id, extra = {}) => ({ id, sessions: 10, ...extra });

describe("a value that says what it is", () => {
  it("names a bare value's attribute, and leaves a named one alone", () => {
    const plan = { label: "Plan tier", v: "plus", v_label: "plus" };
    expect(namedValue(plan)).toBe("Plan tier plus");
    const version = {
      label: "Prompt version",
      v: "v2.4",
      v_label: "Prompt v2.4",
    };
    expect(namedValue(version)).toBe("Prompt v2.4");
    expect(namedValue({ v: "UK", v_label: "UK" })).toBe("UK");
  });
});

describe("a failing part's fact line", () => {
  const said = {
    key: "short",
    v: "s1",
    v_label: "Said it was done but the tool failed",
    share: 1,
    overall: 0.04,
  };
  const uk = { key: "country", v: "UK", v_label: "UK", share: 0.2 };
  const v24 = {
    key: "prompt_version",
    v: "v2.4",
    v_label: "Prompt v2.4",
    share: 0.96,
    overall: 0.85,
  };

  it("never restates a part named after a paired group, and leads with the value on nearly all of it", () => {
    const lobe = {
      name: "Said it was done but the tool failed",
      top_attrs: [said, uk, v24],
    };
    expect(partFact(lobe)).toBe(v24);
    expect(factText(partFact(lobe), 0.85)).toBe(
      "Prompt v2.4 · 96% here vs 85% overall",
    );
  });

  it("keeps the value a part is named by, and says nothing with no overall", () => {
    const spanish = {
      key: "language",
      v: "Spanish",
      v_label: "Spanish",
      share: 1,
      overall: 0.2,
    };
    expect(partFact({ name: "Spanish part", top_attrs: [spanish] })).toBe(
      spanish,
    );
    expect(partFact({ name: "Said done", top_attrs: [said, uk] })).toBeNull();
  });
});

describe("the group panel's words", () => {
  it("compares a value here with the whole map, weighted by units", () => {
    const points = [
      dot("a", { attrs: { prompt_version: "v2.4" } }),
      dot("b", { attrs: { prompt_version: "v2.4" }, sessions: 30 }),
      dot("c", { attrs: { prompt_version: "v2.3" } }),
    ];
    expect(overallShare(points, "prompt_version", "v2.4")).toBe(0.8);
    const row = { v: "v2.4", v_label: "Prompt v2.4", share: 1 };
    expect(factText(row, 0.86)).toBe("Prompt v2.4 · 100% here vs 86% overall");
  });

  it("says how much more a value fails", () => {
    expect(failText({ bad_here: 0.4, bad_rest: 0.125 })).toBe(
      "Fails 3.2× · 40% vs 13%",
    );
    // A rest that never fails counts as 2%, and ten times or more is whole.
    // The base then reads "<2%", never "0%" beside a ratio it cannot make.
    expect(failText({ bad_here: 0.5, bad_rest: 0 })).toBe(
      "Fails 25× · 50% vs <2%",
    );
    expect(failText({ bad_here: 0.46, bad_rest: 0.012 })).toBe(
      "Fails 23× · 46% vs <2%",
    );
  });

  it("keeps real differences, failures first, without the part's value", () => {
    const rows = [
      { key: "a", v: "x", share: 0.5, kind: "more" },
      { key: "b", v: "y", share: 0.31, kind: "more" },
      { key: "c", v: "z", share: 0.2, kind: "fails" },
      { key: "d", v: "w", share: 0.9, kind: "more" },
    ];
    const overall = { a: 0.2, b: 0.3, c: 0.2, d: 0.1 };
    const shown = standingRows(rows, (row) => overall[row.key], {
      key: "d",
      v: "w",
    });
    expect(shown.map((row) => row.key)).toEqual(["c", "a"]);
  });

  it("names a group's chip and its change against last week", () => {
    expect(groupChip({ kind: "topic", flags: { no_tool: true } })).toBe(
      "No tool",
    );
    expect(groupChip({ kind: "topic", lens: "did", flags: {} })).toBe(
      "Map only",
    );
    expect(groupChip({ kind: "added", flags: {} })).toBe("Sorting");
    expect(groupChip({ kind: "topic", flags: { hidden: true } })).toBe(
      "Hidden",
    );
    expect(groupChip({ kind: "topic", flags: {} })).toBeNull();
    expect(sizeChange({ size: 150, prevSize: 100, flags: {} })).toEqual({
      label: "+50%",
      dir: "up",
    });
    expect(sizeChange({ size: 50, prevSize: 100, flags: {} }).label).toBe(
      "−50%",
    );
    const fresh = sizeChange({ size: 9, prevSize: 0, flags: { new: true } });
    expect(fresh).toEqual({ label: "New", dir: "new" });
    // Only a part of last week is there: more says nothing, fewer does.
    const part = { prevSize: 36, flags: { part_before: true } };
    expect(sizeChange({ ...part, size: 84 })).toBeNull();
    expect(sizeChange({ ...part, size: 9 }).label).toBe("−75%");
  });

  it("worries about more of a group only where it grew against all", () => {
    const grew = { size: 165, prevSize: 100, flags: { grew: true } };
    expect(worseGrowth(grew, 0.5)).toBe(true);
    expect(worseGrowth(grew, 0.4)).toBe(false);
    // As many more of it as of everything else.
    expect(worseGrowth({ ...grew, flags: { grew: false } }, 0.9)).toBe(false);
    expect(worseGrowth({ size: 165, prevSize: 100 }, 0.9)).toBe(false);
  });
});

describe("a selection on the map", () => {
  const groups = [
    {
      points: [
        { id: "a", x: 1, y: 1 },
        { id: "b", x: 9, y: 9 },
        { id: "c", x: 4, y: 6 },
      ],
    },
  ];

  it("takes the dots inside a freehand lasso", () => {
    const square = [
      { x: 0, y: 0 },
      { x: 5, y: 0 },
      { x: 5, y: 7 },
      { x: 0, y: 7 },
    ];
    expect(insidePolygon({ x: 2, y: 2 }, square)).toBe(true);
    expect(insidePolygon({ x: 6, y: 2 }, square)).toBe(false);
    expect([...pointsInLasso(groups, square)]).toEqual(["a", "c"]);
    // A stroke too short to close takes nothing.
    expect(pointsInLasso(groups, square.slice(0, 2)).size).toBe(0);
  });

  it("adds to the dots already chosen only with Shift", () => {
    const now = new Set(["a"]);
    expect([...joinSelection(now, new Set(["b"]), true)]).toEqual(["a", "b"]);
    expect([...joinSelection(now, new Set(["b"]), false)]).toEqual(["b"]);
  });

  it("sums the units the dots stand for, the groups and the failures", () => {
    const refunds = { id: "r", name: "Refunds" };
    const promo = { id: "p", name: "Promo" };
    const points = [
      dot("a", { source: refunds, outcome: "unresolved" }),
      dot("b", { source: refunds, outcome: "resolved" }),
      dot("c", { source: refunds, outcome: "escalated" }),
      dot("d", { source: promo, outcome: "resolved" }),
    ];
    const sum = summarizeDots(points, (id) => (id === "r" ? "Refunds" : "P"));
    expect(sum.sessions).toBe(40);
    expect(sum.bad).toBe(0.5);
    expect(sum.top).toMatchObject({ id: "r", name: "Refunds", share: 0.75 });
    expect(selectionTop(points)).toMatchObject({
      id: "r",
      inTop: 30,
      sessions: 40,
      groups: 2,
    });
  });

  // The dots are a sample of the selection: each stands for its sessions.
  // Ask and Reports read the dots handed over and say what they stand for.
  it("hands Ask and Reports the units it holds, named by the selection they stand for", () => {
    const points = [dot("a"), dot("b")];
    const back = { label: "Back to map", href: "/x", from: "From the map" };
    const ask = mapAskSeed({ points, unit, question: "Q?", back });
    expect(ask).toMatchObject({
      unit: "sessions",
      label: "Map selection of 20 sessions",
      questions: [{ question: "Q?", answerType: "yes_no" }],
      back,
    });
    expect(ask.population.map((row) => row.id)).toEqual(["a", "b"]);
    const report = mapReportSeed({ points, unit, back });
    expect(report.question).toBe("What do these 20 sessions have in common?");
    expect(report.label).toBe("Map selection · 2 of 20 sessions");
    // The selection it samples, so New report never calls the rows "all".
    expect(report.represents).toBe(20);
    const many = Array.from({ length: 400 }, (_, i) => dot(`d${i}`));
    const big = mapReportSeed({ points: many, unit });
    expect(big.population).toHaveLength(300);
    expect(big.label).toBe("Map selection · 300 of 4,000 sessions");
    // Dots that stand for one session each are counted as they are.
    const single = [dot("x", { sessions: 1 }), dot("y", { sessions: 1 })];
    expect(mapAskSeed({ points: single, unit, question: "Q?" }).label).toBe(
      "Map selection",
    );
    expect(mapReportSeed({ points: single, unit }).label).toBe(
      "Map selection · 2 sessions",
    );
  });

  it("asks about a whole topic by its id, not its dots", () => {
    const seed = topicAskSeed({
      topic: { topic_id: "t1", name: "Refunds", size: 12480 },
      lens: "want",
      unit,
      window: ["2026-12-01", "2026-12-08"],
      question: "Was it resolved?",
    });
    expect(seed.topic).toEqual({
      lens: "want",
      topicId: "t1",
      name: "Refunds",
      total: 12480,
    });
    expect(seed.population).toBeUndefined();
  });
});
