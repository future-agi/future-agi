import { describe, expect, it } from "vitest";
import { BUDGET_CREDITS_MAX } from "src/api/simulate-environments/codingAgent";
import {
  CONSTRAINT_BUDGET_STEPS,
  DEFAULT_EPOCH_CONSTRAINTS,
  isCustomConstraints,
  normalizeConstraints,
} from "../agentConstraints";

// An Epoch's budget is in simulation credits of $1 each; the API refuses a
// budget_credits above BUDGET_CREDITS_MAX and saves 15 when none is set.
describe("an agent's default Epoch budget", () => {
  it("offers only budgets the API accepts", () => {
    expect(CONSTRAINT_BUDGET_STEPS.length).toBeGreaterThan(0);
    for (const credits of CONSTRAINT_BUDGET_STEPS) {
      expect(Number.isInteger(credits)).toBe(true);
      expect(credits).toBeGreaterThanOrEqual(1);
      expect(credits).toBeLessThanOrEqual(BUDGET_CREDITS_MAX);
    }
    expect(Math.max(...CONSTRAINT_BUDGET_STEPS)).toBe(BUDGET_CREDITS_MAX);
  });

  it("defaults to the API's 15 credits, one of the offered budgets", () => {
    expect(DEFAULT_EPOCH_CONSTRAINTS.budget_credits).toBe(15);
    expect(CONSTRAINT_BUDGET_STEPS).toContain(
      DEFAULT_EPOCH_CONSTRAINTS.budget_credits,
    );
  });

  it("reads an agent saved with the API's default budget as not customised", () => {
    const saved = normalizeConstraints({
      surfaces: ["prompt", "tools"],
      locked_paths: [],
      model: { mode: "locked", approved: [] },
      budget_credits: 15,
      max_minutes: null,
      cost_margin_pct: 25,
      reply_latency_margin_pct: 25,
    });
    expect(isCustomConstraints(saved)).toBe(false);
  });
});
