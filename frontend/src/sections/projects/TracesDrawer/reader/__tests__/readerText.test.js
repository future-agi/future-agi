import { describe, expect, it } from "vitest";
import {
  asJson,
  charactersIn,
  codeLines,
  dirOf,
  find,
  lengthOf,
  repeats,
  shapeOf,
  shared,
  sizeOf,
  tied,
} from "../readerText";

const place = (text, quote) => {
  const found = find(text, quote);
  return found ? [found.a, found.exact] : null;
};

describe("finding a quote in a text", () => {
  it.each([
    ["First x += 1 happens. Then x -= 1 happens.", "x -= 1", [27, true]],
    ["a value of 5 here, or -5 there", "or -5", [19, true]],
    ["if a != b then; if a = b then", "a = b", [19, true]],
    ["another thing. no", "no", [15, true]],
    ["I know this is not right. no", "no", [26, true]],
    ["value is 2*3", "value is 2*3", [0, true]],
    ["if a >= b then", "if a >= b", [0, true]],
  ])("finds %s: %s, sign for sign and at a word", (text, quote, at) => {
    expect(place(text, quote)).toEqual(at);
  });

  it.each([
    [
      "| Smith et al | 2020 | Survey |",
      "| Smith et al | 2020 | Survey |",
      [0, true],
    ],
    ["Smith et al\n2020\nSurvey", "| Smith et al | 2020 | Survey |", [0, true]],
    ["## The plan\nGo on", "The plan Go on", [3, true]],
    ["> quoted words\n> go on", "quoted words go on", [2, true]],
    ["use `npm test` now", "use npm test now", [0, true]],
    ["* one\n* two", "* one * two", [0, true]],
    ["one\ntwo", "* one", [0, true]],
    ["it is **very** old", "it is very old", [0, true]],
  ])("looks past Markdown where it stands: %s", (text, quote, at) => {
    expect(place(text, quote)).toEqual(at);
  });

  it.each([
    ["the total is 150", "total is 1.50"],
    ["if a = b", "if a >= b"],
    ["a b", "if a > b"],
    ["if a b then", "if a > b then"],
    ["23", "2**3"],
    ["value is 23", "value is 2*3"],
    ["getuser first", "get_user first"],
    ["x += 1", "x -= 1"],
    ["on occasion", "no"],
    ["some words", ""],
  ])("never takes one for the other: %s is not %s", (text, quote) => {
    expect(find(text, quote)).toBeNull();
  });

  it("says when only the punctuation differs", () => {
    expect(place("Read Write", "Read, write")).toEqual([0, false]);
  });

  it("finds a quote in which a value was replaced", () => {
    const text = "Write to ana@example.com today, she knows.";
    expect(find(text, "Write to <EMAIL_ADDRESS> today")).toMatchObject({
      a: 0,
      b: 30,
      exact: true,
    });
    // Cut inside the name of what was replaced.
    expect(find(text, "Write to <EMAIL_ADD")).toMatchObject({ a: 0, b: 8 });
    expect(find(text, "Call <PERSON> tomorrow")).toBeNull();
    // The two halves must stand near each other.
    const far = `Write to ${"x ".repeat(200)} today`;
    expect(find(far, "Write to <EMAIL_ADDRESS> today")).toBeNull();
  });

  it("takes whole words around what was replaced", () => {
    const text = "History: the refund was created. Hi Ana, it is done.";
    const hi = text.indexOf("Hi Ana");
    expect(find(text, "Hi <PERSON>")).toMatchObject({ a: hi, b: hi + 2 });
    expect(find(text, "Hi <PERSON>, it is done.")).toMatchObject({
      a: hi,
      b: text.length,
    });
    expect(find("History only.", "Hi <PERSON>")).toBeNull();
    // Where it touches the value there is no end of a word.
    expect(find("Use ref4711 now", "Use ref<NUMBER> now")).toMatchObject({
      a: 0,
      b: 15,
    });
  });
});

describe("comparing a reply with an earlier one", () => {
  const lines = Array.from(
    { length: 12 },
    (_, k) =>
      `${k % 3 ? "    " : ""}value_${k} = compute(${k}, other=${k * 7})`,
  );
  const said = (code, word = "Here") =>
    `${word}:\n\`\`\`python\n${code.join("\n")}\n\`\`\`\nBye.`;
  const kind = (before, after) => {
    const found = repeats(said(after), [{ n: 1, text: said(before, "First") }]);
    return found && [found.kind, found.n, found.m ?? null];
  };

  it("counts code as the same only when nothing one sees differs", () => {
    expect(kind(lines, lines)).toEqual(["code", 12, null]);
    expect(
      kind(
        lines,
        lines.map((l) => `${l}  `),
      ),
    ).toEqual(["code", 12, null]);
    expect(
      kind(
        lines,
        lines.map((l) => `${l}\r`),
      ),
    ).toEqual(["code", 12, null]);
  });

  it("says that the indentation changed, never that nothing did", () => {
    expect(
      kind(
        lines,
        lines.map((l) => l.trimStart()),
      ),
    ).toEqual(["indent", 12, 8]);
    const tabs = lines.map((l) => l.replace(/^ {4}/, "\t"));
    expect(kind(lines, tabs)).toEqual(["indent", 12, 8]);
  });

  it("does not call changed code the same", () => {
    const added = [...lines.slice(0, 5), "", ...lines.slice(5)];
    expect(kind(lines, added)?.[0]).not.toBe("code");
    const changed = lines.map((l, k) => (k === 4 ? l.replace("28", "29") : l));
    expect(kind(lines, changed)?.[0]).toBe("part");
  });

  it("finds the same words, and a list that is back", () => {
    const reply = "I have refunded the order for you, it is all done now.";
    expect(repeats(reply, [{ n: 3, text: `${reply}\n` }])).toEqual({
      of: 3,
      kind: "reply",
    });
    const list = Array.from({ length: 6 }, (_, k) => `${k + 1}. site ${k}`);
    expect(
      repeats([...list, "7. one more", "8. another"].join("\n"), [
        { n: 2, text: list.join("\n") },
      ]),
    ).toEqual({ of: 2, kind: "all", n: 6 });
    expect(repeats("Something new", [{ n: 1, text: reply }])).toBeNull();
  });
});

describe("what the user repeats of a reply", () => {
  it("is the longest run of forty letters, as the reply has it", () => {
    expect(
      shared(
        "Go to Settings and press the Sync button twice in a row now",
        "you said: go to settings and press the sync button twice in a row",
      )?.q,
    ).toBe("Go to Settings and press the Sync button twice in a row");
    expect(shared("Go to Settings", "go to settings")).toBeNull();
  });

  it("stays quick for the longest messages the server sends", () => {
    const words = (word, by) =>
      Array.from({ length: 6000 }, (_, k) => `${word}${(k * by) % 977}`)
        .join(" ")
        .slice(0, 40000);
    const from = performance.now();
    for (let k = 0; k < 11; k += 1) shared(words("word", 31), words("t", 17));
    expect(performance.now() - from).toBeLessThan(2000);
  });
});

describe("the code of a reply", () => {
  it("is what stands between its fences", () => {
    expect(
      codeLines("See\n```js\na = 1;  \n\n  b\n```\nand ```c``` end"),
    ).toEqual(["a = 1;", "", "  b"]);
    expect(codeLines("```\r\none\r\n```\n```py\ntwo\n  ```")).toEqual([
      "one",
      "two",
    ]);
    // One that was never closed is no piece of code yet.
    expect(codeLines("```js\na\nb")).toEqual([]);
    expect(codeLines("``` on one line ```")).toEqual([]);
  });

  it("is found in one way through a line of nothing but backticks", () => {
    // What a model caught in a loop writes: from every backtick to the end of
    // the line and back would take minutes.
    const from = performance.now();
    for (let k = 0; k < 10; k += 1) {
      expect(codeLines(`${k}${"`".repeat(40000)}`)).toEqual([]);
      expect(codeLines(`${k}\n${"` ```".repeat(8000)}\n`)).toEqual([]);
    }
    expect(performance.now() - from).toBeLessThan(5000);
  });
});

describe("what follows the end of a text", () => {
  it("is tied to its last words, of one long word to its last letters", () => {
    expect(tied("The agent gave a wrong answer.")).toEqual([
      "The agent gave a ",
      "wrong answer.",
    ]);
    expect(tied("Frustrated.", 1)).toEqual(["", "Frustrated."]);
    const address = `https://docs.example.com/${"a".repeat(200)}.`;
    const [before, end] = tied(`It leads to ${address}`);
    expect(before + end).toBe(`It leads to ${address}`);
    expect(end).toHaveLength(6);
    expect(tied("")).toEqual(["", ""]);
  });
});

describe("what a text is", () => {
  it("names its code, its table, its list, else its length", () => {
    expect(shapeOf("```js\na\nb\nc\nd\n```")).toBe("4 lines of code");
    expect(shapeOf("| a |\n| - |\n| 1 |\n| 2 |")).toBe("table of 2 rows");
    expect(shapeOf("1. a\n2. b\n3. c")).toBe("list of 3");
    expect(shapeOf("one")).toBe("1 word");
  });

  it("says a length as its readers count it", () => {
    expect(lengthOf("one two  three")).toBe("3 words");
    // In Chinese and Japanese characters, without the spaces between them.
    expect(lengthOf("三，天地人之道也。 三")).toBe("10 characters");
    expect(shapeOf("天地人之道也。")).toBe("7 characters");
    expect(charactersIn(" ab c ")).toBe(4);
  });

  it("counts wide letters twice and tells which way a text runs", () => {
    expect(sizeOf("abc")).toBe(3);
    expect(sizeOf("请问")).toBe(4);
    expect(dirOf("1. مرحبا hello")).toBe("rtl");
    expect(dirOf("hello مرحبا")).toBe("ltr");
    expect(dirOf("123")).toBeNull();
  });

  it("sets out a reply that is one piece of JSON, and no other", () => {
    expect(asJson('{"a":1}')).toBe('{\n  "a": 1\n}');
    expect(asJson("[broken")).toBeNull();
    expect(asJson("see {this}")).toBeNull();
  });
});
