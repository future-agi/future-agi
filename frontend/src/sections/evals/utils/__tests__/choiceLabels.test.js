import { describe, expect, it } from "vitest";
import {
  ONE_SCORED_CHOICE,
  TOO_FEW_CHOICES,
  applyChoiceDrafts,
  choiceError,
  duplicateChoices,
} from "../choiceLabels";

describe("choice labels", () => {
  it("finds names that match after trimming, ignoring case", () => {
    const scores = { Yes: 1, "Choice 2": 0, No: 0 };
    expect([...duplicateChoices(scores, { "Choice 2": " yes " })]).toEqual([
      "Choice 2",
    ]);
    expect(duplicateChoices(scores).size).toBe(0);
    // Saved that way before: the first row keeps the name.
    expect([...duplicateChoices({ Yes: 1, yes: 0 })]).toEqual(["yes"]);
  });

  it("never saves a repeated name under the row's old label", () => {
    const scores = { Yes: 1, "Choice 2": 0 };
    const drafts = { "Choice 2": "Yes" };
    expect(applyChoiceDrafts(scores, drafts)).toEqual({ scores, drafts });
    expect(choiceError("deterministic", scores, drafts)).toBe(
      "Choice names must be unique. Rename “Yes”.",
    );
    // The other row is renamed: the typed name is free and is taken.
    expect(applyChoiceDrafts({ Maybe: 1, "Choice 2": 0 }, drafts)).toEqual({
      scores: { Maybe: 1, Yes: 0 },
      drafts: {},
    });
  });

  it("needs two choices for a Choices output, and none for the others", () => {
    expect(choiceError("deterministic", { Yes: 1 })).toBe(TOO_FEW_CHOICES);
    expect(choiceError("deterministic", {})).toBe(TOO_FEW_CHOICES);
    expect(choiceError("deterministic", { Yes: 1, No: 0 })).toBe("");
    expect(choiceError("percentage", { Yes: 1, YES: 0 })).toMatch(/unique/);
    expect(choiceError("pass_fail", { Yes: 1, YES: 0 })).toBe("");
  });

  it("refuses a Scoring output with one choice, which scores every item the same", () => {
    expect(choiceError("percentage", {})).toBe("");
    expect(choiceError("percentage", null)).toBe("");
    expect(choiceError("percentage", { "Choice 1": 0.5 })).toBe(
      ONE_SCORED_CHOICE,
    );
    expect(choiceError("percentage", { Good: 1, Bad: 0 })).toBe("");
  });
});
