import { describe, expect, it } from "vitest";

import { proposeSplit, splitCounts, splitWarnings } from "../rlSplit";
import type { RlScenario } from "../rlTypes";

const scenario = (i: number, over: Partial<RlScenario> = {}): RlScenario => ({
  key: `scn-${i}`,
  name: `Scenario ${i}`,
  useCase: `Use case ${i % 3}`,
  instruction: "",
  personaName: null,
  personality: null,
  ruleIds: ["verify", "policy"],
  ruleLabels: ["Verifies the customer", "Follows the policy"],
  maxTurns: 12,
  mustPass: false,
  usesActors: false,
  draft: false,
  row: {},
  ...over,
});

const many = (n: number) => Array.from({ length: n }, (_, i) => scenario(i));

describe("proposeSplit", () => {
  it("puts 9 of 30 scenarios in the exam", () => {
    const rows = many(30);
    expect(splitCounts(rows, proposeSplit(rows))).toEqual({ train: 21, test: 9 });
  });

  it("refuses 5 scenarios with too few exam tasks", () => {
    const rows = many(5);
    const warnings = splitWarnings(rows, proposeSplit(rows), null);
    expect(warnings.find((w) => w.code === "lock_too_few_test")?.severity).toBe("block");
  });

  it("gives the same split for the same input", () => {
    const rows = many(24);
    expect(proposeSplit(rows)).toEqual(proposeSplit([...rows].reverse()));
  });

  it("spreads each use case over both sets", () => {
    const rows = many(30);
    const sets = proposeSplit(rows);
    ["Use case 0", "Use case 1", "Use case 2"].forEach((uc) => {
      const inCase = rows.filter((r) => r.useCase === uc).map((r) => sets[r.key]);
      expect(new Set(inCase)).toEqual(new Set(["train", "test"]));
    });
  });

  it("never moves a scenario an earlier lock fixed", () => {
    const rows = many(30);
    const free = proposeSplit(rows);
    const flipped = rows.find((r) => free[r.key] === "train")!;
    const fixed = { [flipped.key]: "test" as const };
    expect(proposeSplit(rows, fixed)[flipped.key]).toBe("test");
  });
});

describe("splitWarnings", () => {
  it("warns when a rule appears only in exam tasks", () => {
    const rows = [...many(10), scenario(99, { ruleIds: ["refund_once"], ruleLabels: ["Refunds once"] })];
    const sets = { ...proposeSplit(rows), "scn-99": "test" as const };
    const w = splitWarnings(rows, sets, null).find((x) => x.id === "rule-exam-refund_once");
    expect(w?.text).toBe(
      "'Refunds once' appears only in exam tasks. Your AI can't practise it, so expect it to fail the exam. Move one scenario with this rule to practice.",
    );
  });

  it("says balanced when every rule and use case is on both sides", () => {
    const rows = many(30);
    const warnings = splitWarnings(rows, proposeSplit(rows), null);
    expect(warnings.some((w) => w.id === "balanced")).toBe(true);
    expect(warnings.some((w) => w.severity === "block")).toBe(false);
  });

  it("names practice tasks skipped on the whole-agent way", () => {
    const rows = many(30).map((r, i) => (i < 3 ? { ...r, usesActors: true } : r));
    const sets = Object.fromEntries(rows.map((r) => [r.key, "train" as const]));
    rows.slice(10, 20).forEach((r) => {
      sets[r.key] = "test" as never;
    });
    expect(splitWarnings(rows, sets, "whole_agent").find((w) => w.id === "skipped")?.text).toMatch(/^3 practice tasks use extra people/);
    expect(splitWarnings(rows, sets, "model_only").some((w) => w.id === "skipped")).toBe(false);
  });
});
