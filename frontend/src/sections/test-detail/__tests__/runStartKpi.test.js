import { describe, expect, it } from "vitest";
import { AGENT_TYPES } from "src/sections/agents/constants";
import { extractKpis } from "../common";

// `started_at` is read only by the run header ("Run Start: ..."). Routed into a
// card bucket it would paint a phantom metric card holding a timestamp.
describe("started_at KPI", () => {
  it.each([AGENT_TYPES.VOICE, AGENT_TYPES.CHAT])(
    "lands in no card bucket (%s)",
    (agentType) => {
      const { evalMetrics, callDetails, systemMetrics, deterministicEvals } =
        extractKpis(
          { started_at: "2026-12-03T16:33:19Z", total_calls: 5 },
          agentType,
        );

      expect(evalMetrics).not.toHaveProperty("started_at");
      expect(callDetails).not.toHaveProperty("started_at");
      expect(systemMetrics).not.toHaveProperty("started_at");
      expect(deterministicEvals.map((e) => e.id)).not.toContain("started_at");
      expect(callDetails).toHaveProperty("total_calls", 5);
    },
  );
});
