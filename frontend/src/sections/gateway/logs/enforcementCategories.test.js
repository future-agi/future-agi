import { describe, expect, it } from "vitest";

import { CATEGORY_LABELS } from "./enforcement";

// A failed request's category says, in the viewer's words, who stopped it:
// the gateway refused an MCP tool call, the viewer's own budget or rate limit
// blocked it at the gateway, or the provider answered with an error. A 429
// from the gateway reads differently from a provider's 429.

describe("the words for each error category", () => {
  it("names the four categories", () => {
    expect(CATEGORY_LABELS).toEqual({
      denied: "Denied",
      budget: "Budget limit",
      rate_limit: "Rate limited by your gateway",
      provider: "Provider error",
    });
  });

  it("has a label for every category the request filter accepts", () => {
    ["denied", "budget", "rate_limit", "provider"].forEach((category) => {
      expect(typeof CATEGORY_LABELS[category]).toBe("string");
      expect(CATEGORY_LABELS[category].trim()).not.toBe("");
    });
  });
});
