import { describe, expect, it } from "vitest";
import { deriveLlmInstructions } from "../llmMessageInstructions";

describe("deriveLlmInstructions", () => {
  it("prefers the first non-empty system message", () => {
    expect(
      deriveLlmInstructions([
        { role: "system", content: "Grade {{output}} for tone" },
        { role: "user", content: "User turn {{input}}" },
      ]),
    ).toBe("Grade {{output}} for tone");
  });

  it("falls back to the first non-empty user message when system role is changed to user", () => {
    expect(
      deriveLlmInstructions([
        { role: "user", content: "Check if {{output}} is polite" },
      ]),
    ).toBe("Check if {{output}} is polite");
  });

  it("falls back to user message when system message is empty or whitespace-only", () => {
    expect(
      deriveLlmInstructions([
        { role: "system", content: "   " },
        { role: "user", content: "Evaluate {{output}}" },
      ]),
    ).toBe("Evaluate {{output}}");
  });

  it("falls back to any non-empty message if neither system nor user has content", () => {
    expect(
      deriveLlmInstructions([
        { role: "assistant", content: "Reference rubric {{expected}}" },
      ]),
    ).toBe("Reference rubric {{expected}}");
  });

  it("returns empty string when all messages are empty or input is invalid", () => {
    expect(deriveLlmInstructions([{ role: "system", content: "" }])).toBe("");
    expect(deriveLlmInstructions([])).toBe("");
    expect(deriveLlmInstructions(null)).toBe("");
  });
});
