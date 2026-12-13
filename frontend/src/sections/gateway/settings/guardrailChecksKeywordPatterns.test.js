import { describe, expect, it } from "vitest";
import { keywordConfigErrors, keywordConfigNeedsJson } from "./guardrailChecks";

// A keyword blocklist may carry Go regex patterns in place of or alongside
// words, as the gateway and the policy API read it.
describe("keyword blocklist patterns", () => {
  it.each([
    { patterns: ["\\bproject-[a-z]+\\b"] },
    { words: ["restricted"], patterns: ["(?i)codename\\s+\\w+"] },
    { words: [], patterns: ["secret-[0-9]{4}"] },
    { words: ["restricted"], patterns: [] },
  ])("accepts %j", (config) => {
    expect(keywordConfigErrors(config)).toEqual({});
  });

  it.each([
    [{ patterns: "restricted" }, "patterns"],
    [{ patterns: [""] }, "patterns"],
    [{ patterns: ["(?=lookahead)x"] }, "patterns"],
    [{ patterns: ["(unclosed"] }, "patterns"],
    [{ words: [], patterns: [] }, "patterns"],
    [{ words: "restricted", patterns: ["x"] }, "words"],
    [{ whole_word: true }, "words"],
  ])("refuses %j", (config, field) => {
    expect(keywordConfigErrors(config)).toHaveProperty(field);
  });

  it("edits a config with patterns as JSON, since the line editor holds words only", () => {
    expect(keywordConfigNeedsJson({ patterns: ["x"] })).toBe(true);
    expect(keywordConfigNeedsJson({ words: ["restricted"] })).toBe(false);
  });
});
