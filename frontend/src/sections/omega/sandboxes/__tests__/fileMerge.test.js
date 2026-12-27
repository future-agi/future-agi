import { describe, expect, it } from "vitest";

import {
  changedLines,
  edits,
  fromEditorText,
  mergeTexts,
  toEditorText,
  usesCrlf,
} from "../lib/fileMerge";

const merge = (base, mine, theirs) =>
  mergeTexts(base, mine, edits(base, theirs));

describe("mergeTexts", () => {
  it("keeps changes to different lines, also next to each other", () => {
    expect(merge("a\nb\nc", "a\nB\nc", "A\nb\nc")).toBe("A\nB\nc");
    expect(merge("a\nb\nc\n", "a\nc\n", "a\nb\nc\nd\n")).toBe("a\nc\nd\n");
    expect(merge("a\nb", "a\nB", "a\nb\nc")).toBe("a\nB\nc");
    expect(merge("a\nb", "top\na\nb", "a\nb\nend")).toBe("top\na\nb\nend");
  });

  it("takes the same change once", () => {
    expect(merge("a\nb", "a\nB", "a\nB")).toBe("a\nB");
  });

  it("gives up when both changed the same line or added at the same place", () => {
    expect(merge("a\nb", "a\nB", "a\nbb")).toBeNull();
    expect(merge("a\nb", "a\nx\nb", "a\ny\nb")).toBeNull();
    expect(merge("a\nb\nc", "x", "a\nB\nc")).toBeNull();
  });

  it("joins a file that has grown to 300,000 lines", () => {
    const ids = Array.from({ length: 300_000 }, (_, id) => id).join("\n");
    const joined = merge("id\nend", "ID\nend", `id\nend\n${ids}`);
    expect(joined === `ID\nend\n${ids}`).toBe(true);
  });
});

describe("changedLines", () => {
  it("shows changes with a little around them and leaves the rest out", () => {
    const before = Array.from({ length: 10 }, (_, i) => `line ${i}`).join("\n");
    const after = before.replace("line 5", "line five");
    expect(changedLines(before, after)).toEqual([
      { kind: "gap", text: "" },
      { kind: "same", text: "line 3" },
      { kind: "same", text: "line 4" },
      { kind: "removed", text: "line 5" },
      { kind: "added", text: "line five" },
      { kind: "same", text: "line 6" },
      { kind: "same", text: "line 7" },
      { kind: "gap", text: "" },
    ]);
  });
});

describe("line ends", () => {
  it("come back as most lines had them", () => {
    expect(usesCrlf("a\r\nb\r\n")).toBe(true);
    // A program has added the last line.
    expect(usesCrlf("a\r\nb\r\nc\n")).toBe(true);
    expect(toEditorText("a\r\nb\r\nc\n")).toBe("a\nb\nc\n");
    expect(usesCrlf("a\r\nb\n")).toBe(false);
    expect(usesCrlf("a")).toBe(false);
    expect(toEditorText("a\r\nb\r\n")).toBe("a\nb\n");
    expect(fromEditorText("a\nb\nc", true)).toBe("a\r\nb\r\nc");
    expect(fromEditorText("a\nb", false)).toBe("a\nb");
  });
});
