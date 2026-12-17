import { describe, it, expect } from "vitest";

import { MODEL_GUARDRAIL_CHECKS } from "../settings/GuardrailConfigTab";
import { STORED_ONLY_CHECKS, isStoredOnlyCheck } from "./storedOnlyChecks";

describe("the checks kept stored-only in the console", () => {
  it("leaves all catalog checks editable when stored-only set is empty", () => {
    expect([...STORED_ONLY_CHECKS]).toEqual([]);
    for (const check of MODEL_GUARDRAIL_CHECKS) {
      expect(isStoredOnlyCheck(check.name)).toBe(false);
    }
    for (const name of ["lakera-guard", "futureagi-eval", "mcp-security"]) {
      expect(isStoredOnlyCheck(name)).toBe(false);
    }
  });
});
