import { describe, expect, it } from "vitest";
import { humanizeIdentifier, humanizeUiCopy } from "../humanizeKey";

describe("humanizeKey", () => {
  it("humanizes snake_case, ALL_CAPS_SNAKE, evidence-<hex>, and worker-qualified sub-goals", () => {
    expect(humanizeIdentifier("looked_up")).toBe("Looked up");
    expect(humanizeIdentifier("conversation_coherence")).toBe(
      "Conversation coherence",
    );
    expect(humanizeIdentifier("SYSTEM_PROMPT")).toBe("System prompt");
    expect(humanizeIdentifier("evidence-7f3a9c21")).toBe("Imported scenario");
    expect(humanizeIdentifier("read_only (Order-lookup worker)")).toBe(
      "Read only (Order-lookup worker)",
    );
  });

  it("leaves human-written titles untouched", () => {
    expect(humanizeIdentifier("Verify identity")).toBe("Verify identity");
    expect(humanizeIdentifier("Refund quoted twice")).toBe(
      "Refund quoted twice",
    );
  });

  it("cleans embedded raw tokens in prose without mangling file paths or code spans", () => {
    expect(humanizeUiCopy("Updated SYSTEM_PROMPT for evidence-abcdef12")).toBe(
      "Updated system prompt for imported scenario",
    );
    expect(humanizeUiCopy("Edited prompts/SYSTEM_PROMPT.md")).toBe(
      "Edited prompts/SYSTEM_PROMPT.md",
    );
    expect(humanizeUiCopy("Edited SYSTEM_PROMPT.md")).toBe(
      "Edited SYSTEM_PROMPT.md",
    );
  });
});
