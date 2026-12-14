import { describe, expect, it } from "vitest";
import { SimulateApiHarnessAdaptationsDesignResponse } from "src/generated/api-contracts/api.zod";

// These are absent while proving/paused, before the user can approve a composition.
const progress = SimulateApiHarnessAdaptationsDesignResponse.pick({
  state: true,
  failure: true,
  composition_id: true,
  recovery: true,
  check: true,
  ready_environment_id: true,
});
const checking = {
  state: "checking",
  failure: null,
  composition_id: null,
  recovery: null,
  check: null,
  ready_environment_id: "6f7f0a44-7f5b-4b6d-9d62-1ad9a4a5cf16",
};

describe("adaptation recovery response", () => {
  it("accepts the server's checking response with no proof or composition yet", () => {
    expect(progress.parse(checking)).toEqual(checking);
  });
  it("preserves the failed scenarios while waiting for a decision", () => {
    const paused = {
      ...checking,
      state: "needs_input",
      recovery: {
        kind: "adaptation_recovery",
        reason: "The combined tool cannot lock only.",
        failed: [
          { scenario_key: "lock-only", reason: "No caller transaction" },
        ],
        proved: 10,
        unscorable: 88,
      },
    };
    expect(progress.parse(paused)).toEqual(paused);
  });
});
