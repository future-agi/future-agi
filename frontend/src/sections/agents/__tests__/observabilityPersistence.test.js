import { describe, expect, it } from "vitest";
import { getAgentFormValues } from "../common";

describe("getAgentFormValues observabilityEnabled", () => {
  it("prefers live agentDetails.observability_enabled over a stale snapshot", () => {
    const values = getAgentFormValues({
      observability_enabled: true,
      configuration_snapshot: {
        agent_name: "Voice agent",
        agent_type: "voice",
        provider: "vapi",
        observability_enabled: false,
      },
    });
    expect(values.observabilityEnabled).toBe(true);
  });

  it("falls back to configuration_snapshot.observability_enabled when top-level field is absent", () => {
    const values = getAgentFormValues({
      configuration_snapshot: {
        agent_name: "Voice agent",
        agent_type: "voice",
        provider: "vapi",
        observability_enabled: true,
      },
    });
    expect(values.observabilityEnabled).toBe(true);
  });

  it("respects explicit false on live agentDetails.observability_enabled", () => {
    const values = getAgentFormValues({
      observability_enabled: false,
      configuration_snapshot: {
        agent_name: "Voice agent",
        agent_type: "voice",
        provider: "vapi",
        observability_enabled: true,
      },
    });
    expect(values.observabilityEnabled).toBe(false);
  });
});
