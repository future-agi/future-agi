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

describe("what is marked in a reply", () => {
  it("is found across the simple HTML it was written with", () => {
    const tree = {
      type: "root",
      children: [
        element("p", {}, [
          text("The fee is "),
          element("b", {}, [text("2.9%")]),
          element("br"),
          text("for every shop."),
        ]),
      ],
    };
    read(tree, "fee is <b>2.9%</b><br>for every");
    // Its last word stands apart, with the letter that follows it.
    expect(marked(tree)).toEqual(["fee is", "2.9%", "for ", "every"]);
  });

  it("is what one searches for as it reads, across bold and code", () => {
    const find = (query, options = {}) => {
      const tree = {
        type: "root",
        children: [
          element("p", {}, [
            text("Use "),
            element("code", {}, [text("get_user")]),
            text(" to get the User."),
          ]),
        ],
      };
      let drawn = null;
      rehypeReader({
        marks: [],
        open: new Set(),
        named: () => [],
        hits: { query, indexes: [4, 5], current: 5 },
        onDrawn: (is) => {
          drawn = is;
        },
        ...options,
      })()(tree);
      return [marked(tree), drawn];
    };
    expect(find("use get_user  to")).toEqual([
      ["Use ", "get_user", " to"],
      { folds: 0, hits: 1 },
    ]);
    expect(find("user")[1].hits).toBe(2);
    expect(find("nowhere")[1].hits).toBe(0);
  });
});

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
