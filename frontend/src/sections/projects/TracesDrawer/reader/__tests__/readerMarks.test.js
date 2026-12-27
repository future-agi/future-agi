import { describe, expect, it } from "vitest";
import {
  element,
  textOf,
} from "src/sections/common/SafeMarkdown/markdownModel";
import { rehypeReader } from "../readerMarks";

const text = (value) => ({ type: "text", value });
const list = (items, properties = {}) => ({
  type: "root",
  children: [
    element(
      "ol",
      properties,
      items.flatMap((item) => [text("\n"), element("li", {}, [text(item)])]),
    ),
  ],
});
const marked = (node) => [
  ...(node.tagName === "mark" ? [textOf(node)] : []),
  ...(node.children ?? []).flatMap(marked),
];
const read = (tree, q) => {
  const mark = { q, n: "A", red: true };
  rehypeReader({ marks: [mark], open: new Set(), named: () => [] })()(tree);
  return marked(tree).join("");
};

describe("a quote from a numbered list", () => {
  it("is found with the number the list draws", () => {
    const items = ["Open the app", "Press Sync", "Wait"];
    expect(read(list(items), "2. Press Sync")).toBe("Press Sync");
    expect(read(list(items, { start: 7 }), "8. Press Sync")).toBe("Press Sync");
    expect(read(list(items, { start: 7 }), "2. Press Sync")).toBe("");
  });

  it("is found in a list of thousands without counting it again for each", () => {
    const items = Array.from({ length: 6000 }, (_, k) => `Item ${k} of many`);
    const from = performance.now();
    expect(read(list(items), "5000. Item 4999")).toBe("Item 4999");
    expect(performance.now() - from).toBeLessThan(4000);
  });
});
