import { describe, expect, it } from "vitest";
import { getEnvironment } from "../environments";
import { fairExamOf } from "../fairExam";
import { gradingSampleOf } from "../rlGrading";
import { rlOverviewRowOf } from "../rlOverview";

const env = getEnvironment("env-chat-banking");
const sc = (id, useCase, subGoals) => ({
  id,
  title: id,
  useCase,
  subGoals,
  subActors: [],
});
const split = (train, test) => ({ train, test });

describe("fairExamOf", () => {
  const scenarios = [
    sc("a", "Refund a card payment", [
      "Verify the caller",
      "Refund the payment",
    ]),
    sc("b", "Refund a card payment", ["Verify the caller"]),
    sc("c", "Close an account", ["Close the account"]),
    sc("d", "Close an account", ["Verify the caller"]),
    sc("e", "Dispute a charge", ["Open a dispute"]),
  ];
  const state = { scenarios };

  it("is fair when test covers every rule and use case", () => {
    const fair = [
      sc("t1", "Refund", ["Verify the caller"]),
      sc("t2", "Refund", ["Verify the caller"]),
      sc("t3", "Refund", ["Verify the caller"]),
      sc("t4", "Refund", ["Verify the caller"]),
    ];
    expect(
      fairExamOf(env, { scenarios: fair }, split(["t1", "t2", "t3"], ["t4"])),
    ).toEqual([]);
  });

  it("names pass rules only train has", () => {
    const issues = fairExamOf(env, state, split(["a", "c", "e"], ["b", "d"]));
    const rules = issues.find((i) => i.id === "rules");
    expect(rules.label).toBe("3 pass rules are never tested");
    expect(rules.names).toEqual(
      expect.arrayContaining(["Refund the payment", "Close the account"]),
    );
    expect(rules.hint).toBe("Move one to test");
  });

  it("counts use cases with no test scenario", () => {
    const issues = fairExamOf(env, state, split(["a", "c", "e"], ["b", "d"]));
    const cases = issues.find((i) => i.id === "cases");
    expect(cases.label).toBe("1 use case has no test scenario");
    expect(cases.names).toEqual(["Dispute a charge"]);
  });

  it("warns when test is under 15%", () => {
    const issues = fairExamOf(
      env,
      state,
      split(["a", "b", "c", "d", "e"].slice(0, 4), []),
    );
    expect(issues.find((i) => i.id === "share").label).toBe("Test is only 0%");
    const ok = fairExamOf(env, state, split(["a", "c", "e"], ["b", "d"]));
    expect(ok.find((i) => i.id === "share")).toBeUndefined();
  });

  it("says nothing without scenarios", () => {
    expect(fairExamOf(env, { scenarios: [] }, split([], []))).toEqual([]);
  });
});

describe("how grading works sample", () => {
  const state = {
    scenarios: [sc("a", "Refund", ["Verify the caller", "Refund the payment"])],
    lockedRelease: {
      version: "v1",
      at: "2026-12-01T10:00:00.000Z",
      splits: { train: ["a"], test: [] },
    },
  };
  it("passes with 1, fails with 0 and a failed rule, and gives none unscored", () => {
    const pass = gradingSampleOf(env, state, "pass");
    expect(pass.reward).toBe(1);
    expect(pass.rules.every((r) => r.state === "held")).toBe(true);
    const fail = gradingSampleOf(env, state, "fail");
    expect(fail.reward).toBe(0);
    expect(fail.rules.filter((r) => r.state === "failed")).toHaveLength(1);
    const none = gradingSampleOf(env, state, "unscored");
    expect(none.reward).toBeNull();
    expect(none.grade).toBe("Not scored");
    expect(Object.keys(pass.rules[0])).not.toContain("reason");
  });
});

describe("rl overview row", () => {
  it("walks the next step from try to lock to key", () => {
    const scenarios = [sc("a", "x", ["Do it"]), sc("b", "x", ["Do it"])];
    expect(rlOverviewRowOf(env, { scenarios }).next).toBe("Try a task");
    const locked = {
      scenarios,
      lockedRelease: {
        version: "v1",
        at: "2026-12-01T10:00:00.000Z",
        splits: { train: ["a"], test: ["b"] },
      },
    };
    expect(rlOverviewRowOf(env, locked).next).toBe("Create key");
    const keyed = {
      ...locked,
      rlKeys: [
        {
          id: "k",
          masked: "fi_rl_••••1",
          createdAt: "2026-12-01T10:05:00.000Z",
        },
      ],
    };
    const row = rlOverviewRowOf(
      env,
      keyed,
      Date.parse("2026-12-01T10:05:00.000Z"),
    );
    expect(row.hasKey).toBe(true);
    expect(row.next).toBe("Run the command");
    const later = rlOverviewRowOf(
      env,
      keyed,
      Date.parse("2026-12-01T14:00:00.000Z"),
    );
    expect(later.runs).toBeGreaterThan(0);
    expect(later.next).toBe("Score on test");
  });
});
