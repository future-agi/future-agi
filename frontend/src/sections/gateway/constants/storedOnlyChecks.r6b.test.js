import { describe, it, expect } from "vitest";

import { storedOnlyOffMessage } from "./storedOnlyChecks";

// A destructive confirm's body is one consequence line: it does not ask the
// title's question again.
const sentences = (text) => text.split(/(?<=[.?!])\s+/).filter(Boolean);

describe("the turn-off confirmation for a stored-only check", () => {
  it.each([
    ["at once", undefined],
    ["in a draft", "Save and activate"],
  ])("says the consequence in one sentence (%s)", (_, applyLabel) => {
    const message = storedOnlyOffMessage("Llama Guard", applyLabel);
    expect(sentences(message)).toHaveLength(1);
    expect(message).not.toMatch(/\?/);
    expect(message).not.toMatch(/^Turn off/);
    expect(message).toContain("no way to turn it back on");
  });

  it("names the button that applies a draft change", () => {
    expect(storedOnlyOffMessage("Llama Guard", "Save and activate")).toContain(
      "Save and activate",
    );
  });
});
