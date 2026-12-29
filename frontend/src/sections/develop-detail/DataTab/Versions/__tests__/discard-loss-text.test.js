import { describe, expect, it } from "vitest";
import { discardLossText } from "../versionText";

describe("discardLossText names what Discard removes", () => {
  it("counts cell edits and names the version the dataset returns to", () => {
    expect(discardLossText({ edited: 2 }, 1)).toBe(
      "Your edits to 2 cells are removed and the dataset returns to v1.",
    );
    expect(discardLossText({ edited: 1 }, 3)).toBe(
      "Your edit to 1 cell is removed and the dataset returns to v3.",
    );
  });

  it("lists every kind of change in one sentence", () => {
    expect(
      discardLossText({ edited: 2, added: 1, deleted: 3, split_changes: 1 }, 2),
    ).toBe(
      "Your edits to 2 cells, 1 new row, 3 row deletions and 1 split change are removed and the dataset returns to v2.",
    );
    expect(discardLossText({ deleted: null }, 5)).toBe(
      "Your delete of the matching rows is removed and the dataset returns to v5.",
    );
  });

  it("falls back to the last saved state when there is no version", () => {
    expect(discardLossText({ added: 2 }, null)).toBe(
      "Your 2 new rows are removed and the dataset returns to its last saved state.",
    );
    expect(discardLossText({}, undefined)).toBe(
      "Your unsaved changes are removed and the dataset returns to its last saved state.",
    );
  });
});
