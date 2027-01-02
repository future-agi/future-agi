import { describe, expect, it } from "vitest";
import { parsePasted, pastedRows } from "../pasteRows";

const columns = [
  { id: "q", name: "question" },
  { id: "s", name: "sku" },
];

const invalidSheets = [
  ["question,sku\nhello,001\nshort", /Line 3: Expected 2 values, found 1/],
  ["question\nhello,extra", /Line 2: Expected 1 values, found 2/],
  [
    "question\tsku\nhello\t001\nextra\t002\tlost",
    /Line 3: Expected 2 values, found 3/,
  ],
  ['question,sku\n"hello,001', /Line 2, column 1: Unclosed quote/],
  [
    'question,sku\nhe"llo,001',
    /Line 2, column 1: Quote inside an unquoted value/,
  ],
  [
    'question,sku\n"hello"suffix,001',
    /Line 2, column 1: Text after a closing quote/,
  ],
  [
    'question,sku\n"hello\nworld"suffix,001',
    /Line 3, column 1: Text after a closing quote/,
  ],
  ['"question,sku\nhello,001', /Line 1, column 1: Unclosed quote/],
  ['question\tsku\n"hello\t001', /Line 2, column 1: Unclosed quote/],
  ["question, question \nhello,other", /Column 2.*question.*column 1/i],
  ["question,\nhello,001", /Column 2.*name/i],
  ['[{"question":"hello"},null]', /Record 2: Expected a JSON object/],
  ['{"rows":[{"question":"hello"},7]}', /Record 2: Expected a JSON object/],
  ['[{"question":"hello"},["lost"]]', /Record 2: Expected a JSON object/],
  ['[false,{"question":"hello"}]', /Record 1: Expected a JSON object/],
  ['[{"question":"hello"},"lost"]', /Record 2: Expected a JSON object/],
  ['{"question":"hello"}\n\n{"broken":}', /Line 3: Not a JSON object/],
  ['{"question":"hello"}\nnull', /Line 2: Not a JSON object/],
  ['[{" question ":"one","question":"two"}]', /Column 2.*question.*column 1/i],
];

describe("paste validation", () => {
  it.each(invalidSheets)("refuses the entire sheet %j", (text, error) => {
    expect(parsePasted(text)).toEqual({
      columns: [],
      rows: [],
      error: expect.stringMatching(error),
    });
    expect(pastedRows(text, columns)).toEqual({
      rows: [],
      matched: [],
      ignored: [],
      error: expect.stringMatching(error),
    });
  });

  it.each([",", "\t", ";", "|"])(
    "preserves quoted values with separator %j",
    (separator) => {
      const text = `${String.fromCharCode(0xfeff)}question${separator}sku\r\n"hello${separator} world\nsaid ""yes"""${separator}00123`;
      const rows = [[`hello${separator} world\nsaid "yes"`, "00123"]];
      expect(parsePasted(text)).toEqual({
        columns: ["question", "sku"],
        rows,
        error: null,
      });
      expect(pastedRows(text, columns).rows).toEqual([
        { q: rows[0][0], s: "00123" },
      ]);
    },
  );

  it.each([
    ["Last, First\tCity\nDoe, Jane\tParis", ["Doe, Jane", "Paris"]],
    [
      '"Last, First"\tCity\n"Doe, Jane\nsaid ""yes"""\t"Paris\tFrance"',
      ['Doe, Jane\nsaid "yes"', "Paris\tFrance"],
    ],
    ["Last, First\tCity\n“Doe, Jane\tJr.”\tParis", ["Doe, Jane\tJr.", "Paris"]],
  ])(
    "preserves explicit tab boundaries in mixed-separator sheets %j",
    (text, values) => {
      expect(parsePasted(text)).toEqual({
        columns: ["Last, First", "City"],
        rows: [values],
        error: null,
      });
      expect(
        pastedRows(text, [
          { id: "person", name: "Last, First" },
          { id: "city", name: "City" },
        ]),
      ).toEqual({
        rows: [{ person: values[0], city: values[1] }],
        matched: ["Last, First", "City"],
        ignored: [],
        error: null,
      });
    },
  );

  it.each([
    [
      "Last, First\tCity\nDoe, Jane\tParis\textra",
      /Line 2: Expected 2 values, found 3/,
    ],
    [
      'Last, First\tCity\n"Doe, Jane"suffix\tParis',
      /Line 2, column 1: Text after a closing quote/,
    ],
  ])("refuses invalid explicit tab sheets %j", (text, error) => {
    expect(parsePasted(text)).toEqual({
      columns: [],
      rows: [],
      error: expect.stringMatching(error),
    });
    expect(pastedRows(text, columns).rows).toEqual([]);
  });

  it.each([
    ["commas", "question,sku\nhello,001\n  "],
    ["commas and curly quotes", "question,sku\n“hello”,001\n  \n"],
    ["tabs", "question\tsku\n  \nhello\t001\n  "],
    ["one column", "question\nhello\n "],
  ])("leaves out a line of only spaces: %s", (_case, text) => {
    const { rows, error } = parsePasted(text);

    expect(error).toBeNull();
    expect(rows).toHaveLength(1);
  });

  it("keeps the shared reader smart-quote normalization and literal quotes", () => {
    expect(parsePasted("question,sku\n“hello, world”,00123")).toEqual({
      columns: ["question", "sku"],
      rows: [["hello, world", "00123"]],
      error: null,
    });
    expect(parsePasted("question\nhello “world”").rows).toEqual([
      ["hello “world”"],
    ]);
  });

  it("preserves BOM-prefixed JSON, nested values and sparse object keys", () => {
    expect(
      parsePasted(
        '﻿[{"question":"00123","sku":{"code":"A"}},{"question":"next"}]',
      ),
    ).toEqual({
      columns: ["question", "sku"],
      rows: [
        ["00123", '{"code":"A"}'],
        ["next", ""],
      ],
      error: null,
    });
  });

  it("handles property-like header names without losing mappings", () => {
    expect(
      pastedRows("__proto__,constructor\none,two", [
        { id: "a", name: "__proto__" },
        { id: "b", name: "constructor" },
      ]),
    ).toEqual({
      rows: [{ a: "one", b: "two" }],
      matched: ["__proto__", "constructor"],
      ignored: [],
      error: null,
    });
  });

  it("keeps CSV when a quoted header value contains a tab", () => {
    expect(parsePasted('"left\tright",other\nx,y')).toEqual({
      columns: ["left\tright", "other"],
      rows: [["x", "y"]],
      error: null,
    });
    expect(parsePasted('"a,b"\tc\nx\ty')).toEqual({
      columns: ["a,b", "c"],
      rows: [["x", "y"]],
      error: null,
    });
  });
});
