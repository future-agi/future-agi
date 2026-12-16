import { describe, expect, it } from "vitest";
import {
  CHECK_ACTIONS,
  MASK_ACTION_WARNING,
  actionChoicesText,
  checkActionsFor,
  storedCheckKey,
} from "./guardrailChecks";

describe("guardrail check actions", () => {
  it("offers only the actions the gateway runs", () => {
    expect(CHECK_ACTIONS).toEqual(["block", "warn", "log"]);
  });

  // The gateway redacts only with checks that can rewrite a request.
  it.each([
    "pii-detection",
    "pii-detector",
    "secret-detection",
    "secrets-detector",
    "keyword-blocklist",
  ])("offers Redact on %s", (name) => {
    expect(checkActionsFor(name)).toEqual(["block", "redact", "warn", "log"]);
    expect(actionChoicesText(name)).toBe("Block, Redact, Warn or Log");
  });

  it.each(["prompt-injection", "content-moderation", "custom-hook", undefined])(
    "does not offer Redact on %s",
    (name) => {
      expect(checkActionsFor(name)).toEqual(["block", "warn", "log"]);
      expect(actionChoicesText(name)).toBe("Block, Warn or Log");
    },
  );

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
