import { describe, expect, it } from "vitest";

import { PARTNER_CHECKS_A } from "./partner-checks-a";

describe("OME-1802: Future AGI Eval guardrail catalog defaults", () => {
  it("does not pre-fill https://api.futureagi.com as defaultValue for base_url", () => {
    const check = PARTNER_CHECKS_A.find((c) => c.name === "futureagi-eval");
    expect(check).toBeDefined();

    const baseUrlField = check.fields.find((f) => f.key === "base_url");
    expect(baseUrlField).toBeDefined();
    expect(baseUrlField.defaultValue).toBeUndefined();
    expect(baseUrlField.placeholder).not.toBe("https://api.futureagi.com");
    expect(baseUrlField.helperText).toMatch(/Leave empty to use this platform/i);
  });
});
