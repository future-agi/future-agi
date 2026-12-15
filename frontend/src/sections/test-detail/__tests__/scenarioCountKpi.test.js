import { describe, expect, it } from "vitest";
import { AGENT_TYPES } from "src/sections/agents/constants";
import { extractKpis } from "../common";

// `scenario_count` is read only by the run header ("Scenarios: N"). Routed into
// `evalMetrics` it would paint a phantom "Avg Scenario Count" eval card.
describe("scenario_count KPI", () => {
  it.each([AGENT_TYPES.VOICE, AGENT_TYPES.CHAT])(
    "lands in no card bucket (%s)",
    (agentType) => {
      const { evalMetrics, callDetails, systemMetrics, deterministicEvals } =
        extractKpis({ scenario_count: 5, total_calls: 5 }, agentType);

      expect(evalMetrics).not.toHaveProperty("scenario_count");
      expect(callDetails).not.toHaveProperty("scenario_count");
      expect(systemMetrics).not.toHaveProperty("scenario_count");
      expect(deterministicEvals.map((e) => e.id)).not.toContain(
        "scenario_count",
      );
      expect(callDetails).toHaveProperty("total_calls", 5);
    },
  );
});
