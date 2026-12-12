import { describe, expect, it } from "vitest";
import { absentTemplates } from "../absentPathGuard";
import { MADE_REAL, MADE_REAL_PATHS } from "../madeReal";
import { SURFACE_BY_ID } from "../launchSurfaces";

const IMPROVE = "/model-hub/eval-templates/{template_id}/improve/";

describe("evals.agreementTools improve endpoint", () => {
  it("claims the tools and the improve endpoint", () => {
    expect(MADE_REAL.EVAL).toContain("evals.agreementTools");
    expect(MADE_REAL.EVAL).toContain("evals.agreement");
    expect(MADE_REAL_PATHS.EVAL).toContain(IMPROVE);
  });

  it("limits the existing tools contract to served judge improvement", () => {
    expect(SURFACE_BY_ID["evals.agreementTools"]).toMatchObject({
      label: "Improve judge instructions against human labels",
      madeRealBy: "EVAL",
      ships: "shown",
      parent: "evals.agreement",
      claimRequired: true,
      options: [],
    });
    expect(SURFACE_BY_ID["evals.agreementTools"].why).toMatch(
      /does not claim compare, training or confidence/i,
    );
  });

  it("lets the improve call through the absent-path guard", () => {
    expect(absentTemplates()).not.toContain(IMPROVE);
  });
});
