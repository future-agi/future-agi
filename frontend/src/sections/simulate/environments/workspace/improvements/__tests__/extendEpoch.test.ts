import { describe, expect, it } from "vitest";
import { BUDGET_CREDITS_MAX } from "src/api/simulate-environments/codingAgent";
import {
  BUDGET_PRESETS,
  MAX_LINEAGE_CREDITS,
  buildExtendPlan,
  resolveContinuePayload,
} from "../extendEpoch";

const paused = (state: string, budget: number, spent: number) => ({
  state,
  continuable: true,
  lineage_budget_credits: budget,
  lineage_spent_credits: spent,
});

// Budgets are in simulation credits of $1 each; the API refuses a total above
// BUDGET_CREDITS_MAX.
describe("raising a paused Epoch's budget", () => {
  it("offers only budgets the API accepts, up to its maximum", () => {
    expect(MAX_LINEAGE_CREDITS).toBe(BUDGET_CREDITS_MAX);
    expect(Math.max(...BUDGET_PRESETS)).toBe(BUDGET_CREDITS_MAX);
    expect(Math.min(...BUDGET_PRESETS)).toBeGreaterThanOrEqual(1);
  });

  it("starts one step above the budget the Epoch stopped at", () => {
    const plan = buildExtendPlan(paused("out_of_budget", 15, 15.4))!;
    expect(plan.choices).toEqual([25, 50, 100, 250, 500]);
    expect(plan.defaultBudget).toBe(25);
    expect(
      resolveContinuePayload({ plan, selectedBudget: 25, selectedMinutes: 0 }),
    ).toEqual({ budgetCredits: 25, notifyMe: false });
  });

  it("offers more time but no larger budget at the maximum", () => {
    const plan = buildExtendPlan(paused("out_of_time", 500, 120))!;
    expect(plan.choices).toEqual([]);
    expect(plan.canAddCredits).toBe(false);
    expect(buildExtendPlan(paused("out_of_budget", 500, 500))).toBeNull();
  });
});
