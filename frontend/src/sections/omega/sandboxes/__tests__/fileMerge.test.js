import { describe, expect, it } from "vitest";

import {
  changedLines,
  fromEditorText,
  mergeTexts,
  toEditorText,
  usesCrlf,
} from "../lib/fileMerge";

describe("mergeTexts", () => {
  it("keeps changes to different lines, also next to each other", () => {
    expect(mergeTexts("a\nb\nc", "a\nB\nc", "A\nb\nc")).toBe("A\nB\nc");
    expect(mergeTexts("a\nb\nc\n", "a\nc\n", "a\nb\nc\nd\n")).toBe("a\nc\nd\n");
    expect(mergeTexts("a\nb", "a\nB", "a\nb\nc")).toBe("a\nB\nc");
    expect(mergeTexts("a\nb", "top\na\nb", "a\nb\nend")).toBe("top\na\nb\nend");
  });

  it("takes the same change once", () => {
    expect(mergeTexts("a\nb", "a\nB", "a\nB")).toBe("a\nB");
  });

  it("gives up when both changed the same line or added at the same place", () => {
    expect(mergeTexts("a\nb", "a\nB", "a\nbb")).toBeNull();
    expect(mergeTexts("a\nb", "a\nx\nb", "a\ny\nb")).toBeNull();
    expect(mergeTexts("a\nb\nc", "x", "a\nB\nc")).toBeNull();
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
  it("come back as they were only when every line had \\r\\n", () => {
    expect(usesCrlf("a\r\nb\r\n")).toBe(true);
    expect(usesCrlf("a\r\nb\n")).toBe(false);
    expect(usesCrlf("a")).toBe(false);
    expect(toEditorText("a\r\nb\r\n")).toBe("a\nb\n");
    expect(fromEditorText("a\nb\nc", true)).toBe("a\r\nb\r\nc");
    expect(fromEditorText("a\nb", false)).toBe("a\nb");
  });
});
