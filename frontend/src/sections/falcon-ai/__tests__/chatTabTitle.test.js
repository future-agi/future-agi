import { describe, expect, it } from "vitest";
import { chatTabTitle } from "../chatTabTitle";

describe("the Falcon AI tab title", () => {
  it("names the open chat, or just Chat", () => {
    const conversations = [
      { id: "a", title: "Trace latency" },
      { id: "b", title: "" },
    ];
    expect(chatTabTitle(conversations, "a")).toBe("Trace latency | Chat");
    expect(chatTabTitle(conversations, "b")).toBe("Chat");
    expect(chatTabTitle(conversations, "missing")).toBe("Chat");
    expect(chatTabTitle(undefined, "a")).toBe("Chat");
    expect(chatTabTitle(conversations, null)).toBe("Chat");
  });
});
