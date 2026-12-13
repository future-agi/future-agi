import { describe, expect, it } from "vitest";

import { appliedFilterChips } from "./filterChips";

const UUID = "00000000-0000-4000-8000-000000000001";

// Raw ids (A6): an id filter's chip names what it is for, never the id.
describe("applied filter chips for id filters", () => {
  it("does not print an API key, request or gateway id", () => {
    const chips = appliedFilterChips({
      apiKeyId: UUID,
      requestId: "req-123",
      gatewayId: "gw-9",
    });
    expect(chips.map((chip) => chip.label)).toEqual([
      "API key: this key",
      "Request: this request",
      "Gateway: this gateway",
    ]);
  });

  it("counts several ids instead of listing them", () => {
    const [chip] = appliedFilterChips({ apiKeyId: "a,b" });
    expect(chip.label).toBe("API key: 2 keys");
  });
});
