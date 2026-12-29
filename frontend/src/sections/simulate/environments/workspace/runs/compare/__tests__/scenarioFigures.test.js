import { describe, it, expect } from "vitest";
import { scenarioFigures } from "../scenarioFigures";

const call = (latencyMs, turns, score) => ({
  id: `c${latencyMs}`,
  latencyMs,
  turns,
  evalResults: [{ id: "e1", score }],
});
const row = {
  trials: [
    {
      trialIndex: 1,
      calls: { a: [call(100, 4, 0.5)], b: [call(200, 5, 0.9)] },
    },
    { trialIndex: 2, calls: { a: [call(300, 5, 0.7)], b: [] } },
  ],
};

describe("scenarioFigures", () => {
  it("averages a run's trials and measures each change against the baseline's average", () => {
    const fig = scenarioFigures(row, "a", "b");
    expect(fig.latencyMs).toBe(200);
    expect(fig.turns).toBe(5);
    // Same latency as the baseline: no change. Fewer turns is better.
    expect(fig.diff.measures.latency).toBeNull();
    expect(fig.diff.measures.turns).toBeNull();
    // 60 points against 90: down, worse, in points.
    expect(fig.diff.evals.e1).toEqual({ up: false, better: false, change: 30 });
  });

  it("keeps a non-comparable run's changes without better or worse", () => {
    const fig = scenarioFigures(row, "a", "b", false);
    expect(fig.diff.evals.e1).toEqual({ up: false, better: null, change: 30 });
  });

  it("has no change for the baseline itself, and nothing for a run with no call", () => {
    expect(scenarioFigures(row, "b", "b").diff).toBeNull();
    expect(scenarioFigures(row, "c", "b")).toBeNull();
  });
});
