import { describe, expect, it } from "vitest";

import { catalogEntry } from "../index";
import {
  formIsComplete,
  formToConfig,
  incompleteReason,
} from "../form-model";

const meta = catalogEntry("input-validation");
const valuesFor = (deny_patterns) => ({ fields: { deny_patterns } });

describe("Input Validation Go named capture groups", () => {
  it.each([
    "(?P<ticket>TCK-[0-9]+)",
    "(?i)(?P<a>x)",
    "(?P<1a>x)",
    "(?P<a>x)(?P<a>y)",
  ])("accepts Go named group pattern %s", (pattern) => {
    const values = valuesFor(pattern);
    expect(formIsComplete(meta, values)).toBe(true);
    expect(incompleteReason(meta, values)).toBeNull();
  });

  it.each(["(?P<user-id>x)", "(?P<ticket>abc"])(
    "refuses malformed Go named group pattern %s",
    (pattern) => {
      const values = valuesFor(pattern);
      expect(formIsComplete(meta, values)).toBe(false);
      expect(incompleteReason(meta, values)).toBe(
        `Invalid regex pattern: ${pattern}`,
      );
    },
  );

  it("preserves the original named group text in saved config", () => {
    const pattern = "(?i)(?P<ticket>TCK-[0-9]+)";
    expect(formToConfig(meta, { deny_patterns: pattern })).toEqual({
      deny_patterns: [pattern],
    });
  });
});
