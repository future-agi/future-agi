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

  it("claims improvement, comparison and training, which the server serves", () => {
    expect(SURFACE_BY_ID["evals.agreementTools"]).toMatchObject({
      label: "Improve, compare and train a judge against human labels",
      madeRealBy: "EVAL",
      ships: "shown",
      parent: "evals.agreement",
      claimRequired: true,
      options: [],
    });
    expect(SURFACE_BY_ID["evals.agreementTools"].why).toMatch(
      /stored scores .* charged evaluation/i,
    );
  });

  it("lets the improve call through the absent-path guard", () => {
    expect(absentTemplates()).not.toContain(IMPROVE);
  });
});
