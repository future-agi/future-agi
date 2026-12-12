import { describe, expect, it } from "vitest";
import {
  CHECK_ACTIONS,
  MASK_ACTION_WARNING,
  storedCheckKey,
} from "./guardrailChecks";

describe("guardrail check actions", () => {
  it("offers only the actions the gateway runs", () => {
    expect(CHECK_ACTIONS).toEqual(["block", "warn", "log"]);
  });

  // A PII rule can also mask content through its own remediation setting, so
  // the warning speaks only about the action.
  it("scopes the Mask warning to the action", () => {
    expect(MASK_ACTION_WARNING).toBe(
      "The gateway treats the Mask action as Log. This action does not mask content.",
    );
  });
});

describe("storedCheckKey", () => {
  it.each([
    [{ "pii-detector": {} }, "pii-detection", "pii-detector"],
    [{ "secrets-detector": {} }, "secret-detection", "secrets-detector"],
    [{ "injection-detector": {} }, "prompt-injection", "injection-detector"],
    [{ "pii-detector": {}, "pii-detection": {} }, "pii-detection", "pii-detection"],
    [{ "keyword-blocklist": {} }, "keyword-blocklist", "keyword-blocklist"],
    [{ "pii-detector": {} }, "secret-detection", "secret-detection"],
    [{}, "pii-detection", "pii-detection"],
  ])("finds the key in %j for %s", (checks, name, key) => {
    expect(storedCheckKey(checks, name)).toBe(key);
  });
});
