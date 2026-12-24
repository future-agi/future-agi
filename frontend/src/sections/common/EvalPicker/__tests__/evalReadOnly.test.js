import { describe, it, expect } from "vitest";
import {
  extractTaskEvalCodeParams,
  isEvalTemplateReadOnly,
} from "../evalReadOnly";

describe("isEvalTemplateReadOnly", () => {
  it("returns true for system-owned templates", () => {
    expect(isEvalTemplateReadOnly({ owner: "system" })).toBe(true);
  });

  it("returns true when permissions.allow_edit is false even for non-system templates", () => {
    expect(
      isEvalTemplateReadOnly({
        owner: "user",
        permissions: { allow_edit: false, allow_copy: true },
      }),
    ).toBe(true);
    expect(
      isEvalTemplateReadOnly({
        owner: "user",
        permissions: { allowEdit: false },
      }),
    ).toBe(true);
  });

  it("returns false for editable user templates", () => {
    expect(
      isEvalTemplateReadOnly({
        owner: "user",
        permissions: { allow_edit: true },
      }),
    ).toBe(false);
    expect(isEvalTemplateReadOnly(null, undefined)).toBe(false);
  });
});

describe("extractTaskEvalCodeParams", () => {
  it("extracts saved params from evalItem.params, config.params, or config.run_config.params", () => {
    expect(
      extractTaskEvalCodeParams({ params: { min_words: 10, max_words: 50 } }),
    ).toEqual({ min_words: 10, max_words: 50 });

    expect(
      extractTaskEvalCodeParams({
        config: { params: { min_words: 5, max_words: 20 } },
      }),
    ).toEqual({ min_words: 5, max_words: 20 });

    expect(
      extractTaskEvalCodeParams({
        config: { run_config: { params: { regex: "^ok$" } } },
      }),
    ).toEqual({ regex: "^ok$" });
  });

  it("returns undefined when no non-empty params object is present", () => {
    expect(extractTaskEvalCodeParams({ params: {} })).toBeUndefined();
    expect(extractTaskEvalCodeParams({ config: {} })).toBeUndefined();
    expect(extractTaskEvalCodeParams(null)).toBeUndefined();
  });
});
