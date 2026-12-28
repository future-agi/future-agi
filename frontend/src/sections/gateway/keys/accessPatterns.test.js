import { describe, expect, it } from "vitest";
import {
  matchGlob,
  matchesPatternList,
  validateAccessPattern,
} from "./accessPatterns";

describe("gateway key access patterns", () => {
  it("matches exact ids and '*' wildcards", () => {
    expect(matchGlob("gpt-4o", "gpt-4o")).toBe(true);
    expect(matchGlob("gpt-4o", "gpt-4o-mini")).toBe(false);
    expect(matchGlob("gpt-4*", "gpt-4o-mini")).toBe(true);
    expect(matchGlob("anthropic/*", "anthropic/claude-3-5-sonnet")).toBe(true);
    expect(matchGlob("*", "anything")).toBe(true);
  });

  it("applies include and exclude-wins semantics", () => {
    expect(matchesPatternList([], "gpt-4o")).toBe(true);
    expect(matchesPatternList(["gpt-4*", "-gpt-4-vision*"], "gpt-4o")).toBe(true);
    expect(
      matchesPatternList(["gpt-4*", "-gpt-4-vision*"], "gpt-4-vision-preview"),
    ).toBe(false);
    expect(
      matchesPatternList(["-gpt-4-vision*", "gpt-4*"], "gpt-4-vision-preview"),
    ).toBe(false);
    expect(matchesPatternList(["-openai"], "anthropic")).toBe(true);
    expect(matchesPatternList(["-openai"], "openai")).toBe(false);
  });

  it("rejects malformed patterns", () => {
    expect(validateAccessPattern("gpt-4*")).toBeNull();
    expect(validateAccessPattern("-gpt-4-vision*")).toBeNull();
    expect(validateAccessPattern("-")).toBeTruthy();
    expect(validateAccessPattern("--gpt-4")).toBeTruthy();
    expect(validateAccessPattern("   ")).toBeTruthy();
    expect(validateAccessPattern("gpt-4,claude")).toBeTruthy();
    expect(validateAccessPattern("a*b*c*d*e*f*g*h*i*j")).toBeTruthy();
  });
});
