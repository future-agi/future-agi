import { describe, expect, it } from "vitest";
import { parseImport } from "../importFile";
import { parsePasted } from "../../AddRowDrawer/pasteRows";

const upload = (text) =>
  parseImport(text, "csv", { rejectMalformedCsv: true, renameRepeated: true });

describe("a CSV upload with a quote that is never closed", () => {
  it.each([
    ["in a row", 'a,b\n"unclosed,1\nx,2\n', 2],
    ["in the header", '"a,b\n1,2\n', 1],
    ["after a quoted line break", 'a,b\n"x\ny",1\n"z,2\n', 4],
    ["with semicolons", 'a;b\n"x;1\ny;2\n', 2],
  ])("is refused with its line: %s", (_case, text, line) => {
    const parsed = upload(text);
    expect(parsed.problem).toMatch(/quote that is never closed/);
    expect(parsed.errors).toEqual([
      { line, message: "This quote is never closed" },
    ]);
    expect(parsed.total).toBe(0);
  });

  it.each([
    ["a closed quote", 'a,b\n"x,y",2\n', [["x,y", "2"]]],
    ["an escaped quote", 'a,b\n"say ""hi""",2\n', [['say "hi"', "2"]]],
    ["a quote inside plain text", 'a,b\n5" tall,2\n', [['5" tall', "2"]]],
    ["a line break in quotes", 'a,b\n"x\ny",2\n', [["x\ny", "2"]]],
  ])("still reads %s", (_case, text, rows) => {
    const parsed = upload(text);
    expect(parsed.problem).toBeNull();
    expect(parsed.rows).toEqual(rows);
  });
});

it.each([
  ["a caret", 'name^note\nbob^colors: red,"green\nann^ok\n'],
  ["a colon", 'key:value\n1:a,"b\n2:c\n'],
  ["a space", 'name note\n1 hello,"world\n2 x\n'],
])("does not split at %s", (_case, text) => {
  const [header, ...rows] = text.trim().split("\n");
  expect(upload(text)).toMatchObject({
    problem: null,
    columns: [header],
    rows: rows.map((row) => [row]),
  });
});

it.each([
  ["a space", 'full name,city\nJohn Smith,Paris\nAnn Lee,"Rome\n'],
  ["an underscore", 'user_id;name\nu_1;Ann\nu_2;"Bob\n'],
  ["a hyphen", 'e-mail\tname\na-b\tAnn\nc-d\t"Bob\n'],
])("still refuses an open quote when the header has %s", (_case, text) => {
  expect(upload(text).errors).toEqual([
    { line: 3, message: "This quote is never closed" },
  ]);
});

it("still pastes a cell that opens with a curly quote", () => {
  expect(parsePasted("a,b\n\u201chi,1\nz,2\n")).toEqual({
    columns: ["a", "b"],
    rows: [
      ["\u201chi", "1"],
      ["z", "2"],
    ],
    error: null,
  });
});
