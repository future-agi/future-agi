import { describe, expect, it, vi } from "vitest";

import { catalogEntry } from "..";
import { formToConfig } from "../form-model";
import { GUARDRAIL_CHECKS } from "../../../settings/GuardrailConfigTab";

vi.mock("src/utils/logger", () => ({ logger: { warn: vi.fn() } }));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 8 }),
}));

const remediationFields = (fields) =>
  (fields || []).filter((field) => field.key === "remediation");

describe("PII detection remediation", () => {
  it("is one field in the catalog the Rules drawer and Add check read", () => {
    expect(
      remediationFields(catalogEntry("pii-detection").fields),
    ).toHaveLength(1);
  });

  it("is one field on the Configuration tab", () => {
    const pii = GUARDRAIL_CHECKS.find(
      (check) => check.name === "pii-detection",
    );
    expect(remediationFields(pii.fields)).toHaveLength(1);
  });

  it("removes a stored redact when None is picked, and keeps the rest", () => {
    const config = formToConfig(
      catalogEntry("pii-detection"),
      { entities: ["EMAIL"], remediation: "none" },
      { entities: ["EMAIL"], remediation: "redact" },
    );
    expect(config).toEqual({ entities: ["EMAIL"] });
  });

  it("stores a picked remediation", () => {
    const config = formToConfig(
      catalogEntry("pii-detection"),
      { entities: ["EMAIL"], remediation: "mask" },
      { entities: ["EMAIL"], remediation: "redact" },
    );
    expect(config).toEqual({ entities: ["EMAIL"], remediation: "mask" });
  });
});
