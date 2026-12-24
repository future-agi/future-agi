import { describe, expect, it } from "vitest";
import { headerChips } from "../TopicFacts";
import { withFoundBy } from "../topicChips";

// The topic page header's state chips, and what each says on hover.

describe("the header's New chip", () => {
  it("says when a new topic was first seen, and what found it", () => {
    const [chip] = withFoundBy(
      headerChips({ chips: ["new"], first_seen_at: "2026-12-13T09:00:00Z" }),
    );
    expect(chip).toMatchObject({ id: "new", label: "New" });
    expect(chip.tip).toBe("First seen Dec 13. Found by the nightly run.");
  });

  it("leaves a chip with no day, and every other chip, as it is", () => {
    const [plain] = withFoundBy(headerChips({ chips: ["new"] }));
    expect(plain.tip).toBeNull();
    const tool = { id: "no_tool", label: "No tool", tip: "No tool for it" };
    expect(withFoundBy([tool])).toEqual([tool]);
  });
});
