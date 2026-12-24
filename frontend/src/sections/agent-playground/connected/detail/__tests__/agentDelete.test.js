import { describe, it, expect } from "vitest";
import { deleteBlockedReason } from "../agentDelete";

describe("deleteBlockedReason", () => {
  it("lets an agent nothing tests be deleted", () => {
    expect(
      deleteBlockedReason({ environmentCount: 0, testedByEnvironment: false }),
    ).toBeNull();
  });

  it("lets an agent be deleted when its tab lists only a build that tests nothing", () => {
    expect(
      deleteBlockedReason({ environmentCount: 1, testedByEnvironment: false }, [
        { name: "Failed build" },
      ]),
    ).toBeNull();
  });

  it("names how many environments its tab lists when names are unavailable", () => {
    expect(
      deleteBlockedReason({ environmentCount: 2, testedByEnvironment: true }),
    ).toBe("Tested by 2 environments. Delete those environments first.");
  });

  it("names a single blocking environment", () => {
    expect(
      deleteBlockedReason({ environmentCount: 1, testedByEnvironment: true }, [
        { id: "env-1", name: "Billing staging" },
      ]),
    ).toBe("Tested by Billing staging. Delete that environment first.");
  });

  it("names two and three blocking environments", () => {
    expect(
      deleteBlockedReason({ environmentCount: 2, testedByEnvironment: true }, [
        { id: "env-1", name: "Billing staging" },
        { id: "env-2", name: "Refund edge cases" },
      ]),
    ).toBe(
      "Tested by Billing staging and Refund edge cases. Delete those environments first.",
    );
    expect(
      deleteBlockedReason({ environmentCount: 3, testedByEnvironment: true }, [
        { id: "env-1", name: "Billing" },
        { id: "env-2", name: "Refunds" },
        { id: "env-3", name: "Escalations" },
      ]),
    ).toBe(
      "Tested by Billing, Refunds and Escalations. Delete those environments first.",
    );
  });

  it("caps named blockers at three and reports the remaining count", () => {
    expect(
      deleteBlockedReason({ environmentCount: 5, testedByEnvironment: true }, [
        { id: "env-1", name: "Billing" },
        { id: "env-2", name: "Refunds" },
        { id: "env-3", name: "Escalations" },
        { id: "env-4", name: "Canary" },
        { id: "env-5", name: "Nightly" },
      ]),
    ).toBe(
      "Tested by Billing, Refunds, Escalations and 2 more. Delete those environments first.",
    );
  });

  it("keeps an agent its tab lists nothing for, and asks for no deletes", () => {
    expect(
      deleteBlockedReason({ environmentCount: 0, testedByEnvironment: true }),
    ).toBe("Still tested by an environment, so it can't be deleted.");
  });
});
