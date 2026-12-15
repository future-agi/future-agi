import { describe, expect, it } from "vitest";
import { appliedFilterChips } from "./filterChips";

describe("applied filter chips g24c", () => {
  it("shows a time bound without seconds, in the ruled format", () => {
    const at = new Date(2025, 9, 25, 8, 48, 9);
    const [chip] = appliedFilterChips({ startedAfter: at.toISOString() });
    expect(chip.label).toBe("From: Oct 25, 2025, 08:48 AM");
  });
});
