import { describe, expect, it } from "vitest";
import { readRuns, summarizeRun } from "./runModel";
import { apiRuns } from "./__tests__/runsApi";
import { formatCost } from "../utils/formatters";

const rows = [0.1, 0.2].map((cost, i) => ({
  agent_run_id: "r1",
  started_at: new Date(2026, 10, 20, 10, i).toISOString(),
  cost,
  latency_ms: 10,
}));

describe("run spend sums as decimals (g24c words)", () => {
  it("does not leak float noise into a run's spend", () => {
    expect(0.1 + 0.2).not.toBe(0.3);
    const [run] = readRuns(apiRuns(rows));
    expect(formatCost(run.cost)).toBe("$0.30");
    expect(formatCost(summarizeRun(rows).cost)).toBe("$0.30");
  });
});
