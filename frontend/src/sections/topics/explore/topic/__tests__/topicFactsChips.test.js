import { describe, expect, it } from "vitest";
import { headerChips } from "../TopicFacts";

// The topic page header's state chips, and what each says on hover.

describe("headerChips", () => {
  it("says when a new topic was first seen, and what found it", () => {
    const [chip] = headerChips({
      chips: ["new"],
      first_seen_at: "2026-12-13T09:00:00Z",
    });
    expect(chip).toMatchObject({ id: "new", label: "New" });
    expect(chip.tip).toBe("First seen Dec 13. Found by the nightly run.");
  });

  it("says nothing of when a new topic was first seen without the day", () => {
    const [chip] = headerChips({ chips: ["new"] });
    expect(chip.tip).toBeNull();
  });
});
