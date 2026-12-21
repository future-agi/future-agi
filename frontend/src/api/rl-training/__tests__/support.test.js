import { describe, expect, it } from "vitest";
import { supportFromApi } from "../support";

describe("supportFromApi", () => {
  it("reads an unlocked environment: outside agent not served, unserved list not known", () => {
    expect(
      supportFromApi({
        locked: false,
        lock: null,
        outside_agent: {
          supported: false,
          reason_code: "not_served",
          reason: "Lock this environment to train an outside agent.",
          unserved_scenarios: { known: false, count: 0, items: [] },
        },
        hosted_agent: { supported: true, reason_code: null, reason: null },
        held_out: { available: true, reason_code: null, reason: null },
      }),
    ).toEqual({
      outsideAgent: {
        supported: false,
        reasonCode: "not_served",
        reason: "Lock this environment to train an outside agent.",
      },
      hostedAgent: { supported: true, reasonCode: null, reason: null },
      heldOut: { available: true, reasonCode: null, reason: null },
      unservedKnown: false,
      unservedScenarios: [],
    });
  });

  it("keeps why held-out is off", () => {
    expect(
      supportFromApi({
        held_out: {
          available: false,
          reason_code: "setting_off",
          reason: "Held-out evaluation is turned off for this environment.",
        },
      }).heldOut,
    ).toEqual({
      available: false,
      reasonCode: "setting_off",
      reason: "Held-out evaluation is turned off for this environment.",
    });
  });

  it("takes an unserved scenario's reason", () => {
    const support = supportFromApi({
      outside_agent: {
        supported: true,
        unserved_scenarios: {
          known: true,
          count: 1,
          items: [{ scenario: "a", reason: "Needs actors." }],
        },
      },
    });
    expect(support.unservedScenarios).toEqual([
      { scenario: "a", reason: "Needs actors." },
    ]);
  });
});
