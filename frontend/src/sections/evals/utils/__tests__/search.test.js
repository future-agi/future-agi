import { describe, expect, it } from "vitest";

import { matchesEvalSearch, normalizeEvalSearchText } from "../search";

describe("normalizeEvalSearchText", () => {
  it("normalizes human-readable eval names", () => {
    expect(normalizeEvalSearchText(" Context   Adherence ")).toBe(
      "context_adherence",
    );
  });

  it("preserves underscore searches", () => {
    expect(normalizeEvalSearchText("context_adherence")).toBe(
      "context_adherence",
    );
  });

  it("keeps empty and nullish search empty", () => {
    expect(normalizeEvalSearchText("")).toBe("");
    expect(normalizeEvalSearchText(null)).toBe("");
    expect(normalizeEvalSearchText(undefined)).toBe("");
  });
});

describe("matchesEvalSearch", () => {
  it("matches spaces, underscores, and hyphens interchangeably", () => {
    expect(matchesEvalSearch("context_adherence", "context adherence")).toBe(
      true,
    );
    expect(matchesEvalSearch("context_adherence", "Context-Adherence")).toBe(
      true,
    );
    expect(matchesEvalSearch("Context Adherence", "context_adherence")).toBe(
      true,
    );
    expect(matchesEvalSearch("context-adherence", "context adherence")).toBe(
      true,
    );
  });

  it("returns true for empty queries and false for non-matching names", () => {
    expect(matchesEvalSearch("context_adherence", "")).toBe(true);
    expect(matchesEvalSearch("context_adherence", "   ")).toBe(true);
    expect(matchesEvalSearch("context_adherence", "groundedness")).toBe(false);
    expect(matchesEvalSearch(null, "context")).toBe(false);
  });
});
