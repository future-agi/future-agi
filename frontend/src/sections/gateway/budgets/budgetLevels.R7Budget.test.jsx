import { describe, it, expect } from "vitest";
import {
  budgetRows,
  budgetsEnabled,
  effectiveOrgLimit,
  orgEntryInForce,
} from "./budgetLevels";

// R7-BUDGET: the console reads budgets the way Django pushes them
// (agentcc/services/config_push.py _transform_budgets; the same cases as
// agentcc/tests/test_org_budget_in_force.py).

const T1 = "2026-10-21T08:00:00.000Z";
const T2 = "2026-10-21T09:00:00.000Z";
const levelRow = (budgets, level) =>
  budgetRows(budgets).find((r) => r.level === level);

describe("budgetLevels (R7-BUDGET)", () => {
  it("the org entry the server marked as saved last is in force", () => {
    const hardLast = {
      org_limit: { limit: 100, on_exceed: "warn", saved_at: T1 },
      hard_limit: {
        limit: 1e-6,
        on_exceed: "block",
        saved_at: T2,
        in_force: true,
      },
    };
    expect(orgEntryInForce(hardLast)).toBe("hard_limit");
    expect(effectiveOrgLimit(hardLast)).toBe(1e-6);
    expect(levelRow(hardLast, "org_limit")).toMatchObject({
      inForce: false,
      laterSave: true,
      saveAgain: false,
    });
    const orgLast = {
      hard_limit: { limit: 1e-6, on_exceed: "block", saved_at: T1 },
      org_limit: {
        limit: 100,
        on_exceed: "block",
        saved_at: T2,
        in_force: true,
      },
    };
    expect(orgEntryInForce(orgLast)).toBe("org_limit");
    expect(effectiveOrgLimit(orgLast)).toBe(100);
  });

  it("the mark decides, not the browser's clock in saved_at", () => {
    expect(
      orgEntryInForce({
        org_limit: { limit: 100, saved_at: T2 },
        hard_limit: { limit: 5, saved_at: T1, in_force: true },
      }),
    ).toBe("hard_limit");
  });

  it("a marked entry of 0 is no limit, whatever the other entry says", () => {
    const b = {
      org_limit: 1000,
      hard_limit: { limit: 0, on_exceed: "block", in_force: true },
    };
    expect(effectiveOrgLimit(b)).toBe(0);
  });

  it("entries saved before the mark: Organization is enforced, and a later Hard limit says how to enforce it", () => {
    const b = {
      org_limit: { limit: 1000, on_exceed: "warn", saved_at: T1 },
      hard_limit: { limit: 200, on_exceed: "block", saved_at: T2 },
    };
    expect(orgEntryInForce(b)).toBe("org_limit");
    expect(effectiveOrgLimit(b)).toBe(1000);
    expect(levelRow(b, "org_limit")).toMatchObject({
      inForce: true,
      action: "warn",
    });
    expect(levelRow(b, "hard_limit")).toMatchObject({
      inForce: false,
      laterSave: false,
      saveAgain: true,
    });
  });

  it("an unmarked Hard limit beside a flat Org Config limit gives that limit its action", () => {
    const b = {
      org_limit: 1000,
      hard_limit: {
        limit: 200,
        on_exceed: "throttle",
        throttle_rpm: 60,
        saved_at: T2,
      },
    };
    expect(orgEntryInForce(b)).toBe("org_limit");
    expect(levelRow(b, "org_limit")).toMatchObject({
      limit: 1000,
      action: "throttle",
      throttleRpm: 60,
    });
  });

  it("unstamped entries: Organization over Hard limit, as before", () => {
    const b = {
      org_limit: { limit: 100, on_exceed: "warn" },
      hard_limit: { limit: 5, on_exceed: "block" },
    };
    expect(orgEntryInForce(b)).toBe("org_limit");
    const rows = budgetRows(b);
    expect(rows.find((r) => r.level === "hard_limit").inForce).toBe(false);
    expect(rows.find((r) => r.level === "hard_limit").laterSave).toBe(false);
  });

  it("enabled: an explicit choice stays; else on exactly when a level has a limit", () => {
    expect(budgetsEnabled({ org_limit: { limit: 1e-6 } })).toBe(true);
    expect(budgetsEnabled({ enabled: false, org_limit: { limit: 1e-6 } })).toBe(
      false,
    );
    expect(budgetsEnabled({ enabled: true })).toBe(true);
    expect(budgetsEnabled({ org_limit: 0, teams: { ops: { limit: 0 } } })).toBe(
      false,
    );
    expect(budgetsEnabled({ teams: { eng: { limit: 50 } } })).toBe(true);
    expect(budgetsEnabled({})).toBe(false);
    expect(budgetsEnabled(undefined)).toBe(false);
  });

  it("a flat hard_limit flag is not a level", () => {
    const rows = budgetRows({ enabled: true, org_limit: 40, hard_limit: true });
    expect(rows.map((r) => r.level)).toEqual(["org_limit"]);
    expect(rows[0].action).toBe("block");
  });

  it("a saved Organization budget without an action shows the one it replaces, as it is enforced", () => {
    const org = { limit: 100, in_force: true };
    const action = (beside) =>
      levelRow({ org_limit: org, ...beside }, "org_limit").action;
    expect(action({ hard_limit: { limit: 50, on_exceed: "block" } })).toBe(
      "block",
    );
    expect(action({ hard_limit: { limit: 50 } })).toBe("block");
    expect(action({ organization: { limit: 50, action: "warn" } })).toBe(
      "warn",
    );
    expect(
      action({
        organization: { limit: 50, hard: false },
        hard_limit: { limit: 50, on_exceed: "block" },
      }),
    ).toBe("block");
    expect(
      levelRow(
        {
          org_limit: { ...org, on_exceed: "warn" },
          hard_limit: { limit: 50, on_exceed: "block" },
        },
        "org_limit",
      ).action,
    ).toBe("warn");
  });

  it("a saved budget without a period keeps the one that was in force", () => {
    const hard = { limit: 200, on_exceed: "block", in_force: true };
    const period = (stored) =>
      levelRow({ ...stored, hard_limit: hard }, "hard_limit").period;
    expect(period({ org_limit: { limit: 9, period: "daily" } })).toBe("daily");
    expect(
      period({
        org_period: "weekly",
        org_limit: { limit: 9, period: "daily" },
      }),
    ).toBe("daily");
    expect(
      period({
        org_period: "weekly",
        organization: { limit: 9, period: "daily" },
      }),
    ).toBe("weekly");
    expect(period({ org_limit: 9 })).toBe("monthly");
  });

  it("prefers server-computed effective_org_budget fields when supplied", () => {
    const rows = budgetRows(
      {
        org_limit: { limit: 100, on_exceed: "warn" },
        hard_limit: { limit: 25, on_exceed: "block" },
      },
      {
        effectiveOrgBudget: {
          level: "hard_limit",
          limit: 25,
          period: "weekly",
          action: "throttle",
          throttle_rpm: 30,
        },
      },
    );
    expect(rows.find((r) => r.level === "hard_limit")).toMatchObject({
      inForce: true,
      period: "weekly",
      action: "throttle",
      throttleRpm: 30,
    });
    expect(rows.find((r) => r.level === "org_limit")).toMatchObject({
      inForce: false,
      overriddenBy: "Hard limit",
    });
  });

  it("normalizes camelCase budget keys once at the boundary", () => {
    const rows = budgetRows({
      orgLimit: {
        limit: 250,
        onExceed: "throttle",
        throttleRpm: 12,
        alertThreshold: 70,
      },
      orgPeriod: "daily",
      defaultPeriod: "weekly",
      teams: { core: { limit: 50, actionMode: "warn" } },
    });
    expect(rows.find((r) => r.level === "org_limit")).toMatchObject({
      limit: 250,
      period: "daily",
      action: "throttle",
      throttleRpm: 12,
      alertThreshold: 70,
    });
    expect(rows.find((r) => r.level === "teams:core")).toMatchObject({
      limit: 50,
      period: "weekly",
      action: "warn",
    });
  });
});
