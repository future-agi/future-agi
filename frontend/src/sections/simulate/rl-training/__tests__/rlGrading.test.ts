import { describe, expect, it } from "vitest";

import { GRADE_CHECKLIST, LADDER, NO_GRADE_STATUSES, OTHER_NOT_SCORED, trainerSees } from "../rlGrading";

const AUDIT_CODES = [
  "caller_off_script",
  "evidence_unmeasured",
  "judge_undecided",
  "check_broken",
  "customer_failed",
  "policy_not_called",
  "skipped",
  "reward_definition_mismatch",
];

describe("grading", () => {
  it("walks eight questions in the grader's order", () => {
    expect(GRADE_CHECKLIST.map((q) => [q.n, q.outcome])).toEqual([
      [1, "not_scored"],
      [2, "not_scored"],
      [3, "not_scored"],
      [4, "fail"],
      [5, "not_scored"],
      [6, "not_scored"],
      [7, "fail"],
      [8, "pass"],
    ]);
    expect(GRADE_CHECKLIST[0].codes).toEqual(["caller_off_script"]);
    expect(GRADE_CHECKLIST[4].codes).toContain("judge_undecided");
  });

  it("names every grading code once across the checklist's own codes and the other Not scored reasons", () => {
    const firstUse = new Map<string, number>();
    [...GRADE_CHECKLIST.flatMap((q) => q.codes), ...OTHER_NOT_SCORED.map((o) => o.code)]
      .filter((c) => AUDIT_CODES.includes(c))
      .forEach((c) => firstUse.set(c, (firstUse.get(c) ?? 0) + 1));
    AUDIT_CODES.forEach((code) => expect(firstUse.get(code), code).toBeGreaterThanOrEqual(1));
    // The other Not scored table lists each of its codes exactly once.
    const others = OTHER_NOT_SCORED.map((o) => o.code);
    expect(new Set(others).size).toBe(others.length);
  });

  it("gives each example a grade that matches its outcome", () => {
    GRADE_CHECKLIST.forEach((q) => {
      const want = q.outcome === "pass" ? 1 : q.outcome === "fail" ? 0 : null;
      expect(q.example.reward, `question ${q.n}`).toBe(want);
    });
  });

  it("lists the four no-grade statuses", () => {
    expect(NO_GRADE_STATUSES.map((s) => s.label)).toEqual(["Cancelled", "Expired", "Abandoned", "Did not start"]);
  });

  it("has Strict on and the other two rungs planned", () => {
    expect(LADDER.map((l) => [l.id, l.status])).toEqual([
      ["strict", "review"],
      ["partial", "planned"],
      ["custom", "planned"],
    ]);
  });

  it("tells the trainer each rule's result by name, never the evidence", () => {
    const seen = trainerSees(GRADE_CHECKLIST[3].example);
    expect(seen).toEqual({ reward: 0, usable: true, sub_goals: { verify: true, policy: false, confirm: true }, grading_code: "graded" });
    expect(JSON.stringify(seen)).not.toContain("41 days");
  });
});
