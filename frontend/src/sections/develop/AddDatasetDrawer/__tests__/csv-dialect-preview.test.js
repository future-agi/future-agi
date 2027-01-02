import { describe, expect, it } from "vitest";
import { csvTable } from "../csvText";
import { parseImport } from "../importFile";

const upload = (text) => parseImport(text, "csv", { rejectMalformedCsv: true });

const alternateDialects = [
  { name: "semicolon", delimiter: ";" },
  { name: "tab", delimiter: "\t" },
  { name: "pipe", delimiter: "|" },
];
const dialects = [{ name: "comma", delimiter: "," }, ...alternateDialects];

// W5-C-004: run these specs on FINAL-1f before applying the parser change.
// Fixtures contain real record separators at runtime, not literal backslash-n.
describe("W5-C-004 hosted CSV dialect preview", () => {
  it("previews the exact semicolon upload without falsely skipping its row", () => {
    const parsed = parseImport(
      "question;answer\nName Paris, France;Paris\n",
      "csv",
    );

    expect(parsed).toEqual({
      columns: ["question", "answer"],
      rows: [["Name Paris, France", "Paris"]],
      records: [{ question: "Name Paris, France", answer: "Paris" }],
      errors: [],
      rejected: [],
      total: 1,
      problem: null,
    });
  });

  it.each(alternateDialects)(
    "preserves commas in unquoted $name fields",
    ({ delimiter }) => {
      const parsed = parseImport(
        `question${delimiter}answer\nName Paris, France${delimiter}Paris\n`,
        "csv",
      );

      expect(parsed.columns).toEqual(["question", "answer"]);
      expect(parsed.records).toEqual([
        { question: "Name Paris, France", answer: "Paris" },
      ]);
      expect(parsed.rows).toEqual([["Name Paris, France", "Paris"]]);
      expect(parsed.total).toBe(1);
      expect(parsed.rejected).toEqual([]);
      expect(parsed.errors).toEqual([]);
      expect(parsed.problem).toBeNull();
    },
  );

  it.each(alternateDialects)(
    "does not collapse plain $name columns into one field",
    ({ delimiter }) => {
      const parsed = parseImport(
        `question${delimiter}answer\nName Paris${delimiter}Paris\n`,
        "csv",
      );

      expect(parsed.columns).toEqual(["question", "answer"]);
      expect(parsed.records).toEqual([
        { question: "Name Paris", answer: "Paris" },
      ]);
      expect(parsed.total).toBe(1);
      expect(parsed.rejected).toEqual([]);
    },
  );

  it.each(dialects)(
    "preserves quoted delimiters, escaped quotes and newlines in $name CSV",
    ({ delimiter }) => {
      const parsed = parseImport(
        `question${delimiter}answer\r\n"First, line\r\nSecond${delimiter}line"${delimiter}"Say ""Paris"""\r\n`,
        "csv",
      );

      expect(parsed.columns).toEqual(["question", "answer"]);
      expect(parsed.records).toEqual([
        {
          question: `First, line\r\nSecond${delimiter}line`,
          answer: 'Say "Paris"',
        },
      ]);
      expect(parsed.total).toBe(1);
      expect(parsed.rejected).toEqual([]);
      expect(parsed.errors).toEqual([]);
    },
  );

  // The server reads the same cases: test_dataset_file_reader.py.
  it.each([
    ["comma", "a,b\n1;2,3\n", ["a", "b"], ["1;2", "3"]],
    ["semicolon", "a;b\n1,5;2,5\n", ["a", "b"], ["1,5", "2,5"]],
    ["tab", "a\tb\n1,5\t2;5\n", ["a", "b"], ["1,5", "2;5"]],
    ["pipe", "a|b\n1,5|2;5\n", ["a", "b"], ["1,5", "2;5"]],
    [
      "the most frequent one",
      "a,b;c;d\n1;2;3\n",
      ["a,b", "c", "d"],
      ["1", "2", "3"],
    ],
    [
      "a tie: a tab first",
      "question\tanswer; expected\nhi\tyes\n",
      ["question", "answer; expected"],
      ["hi", "yes"],
    ],
    [
      "a tie: a tab before a pipe",
      "question\tlabel (yes|no)\nIs it?\tyes\n",
      ["question", "label (yes|no)"],
      ["Is it?", "yes"],
    ],
    [
      "a tie: a semicolon before a pipe",
      "Frage;Label (ja|nein)\nIst es?;ja\n",
      ["Frage", "Label (ja|nein)"],
      ["Ist es?", "ja"],
    ],
    [
      "a tie: a semicolon before a comma",
      'Artikel;Preis (netto, EUR)\nStuhl;"49,90"\n',
      ["Artikel", "Preis (netto, EUR)"],
      ["Stuhl", "49,90"],
    ],
    ["a tie: a comma before a pipe", "a,b|c\n1,2\n", ["a", "b|c"], ["1", "2"]],
    ["one column of numbers", "Preis\n49,90\n", ["Preis"], ["49,90"]],
    [
      "one column of sentences",
      "question\nWhat is it, and why?\n",
      ["question"],
      ["What is it, and why?"],
    ],
    ["a separator in quotes", '"a;b;c",d\n1,2\n', ["a;b;c", "d"], ["1", "2"]],
    ["a quote inside a name", '5" a;b\n1;2\n', ['5" a', "b"], ["1", "2"]],
    ["a blank separates nothing", "a b\nc d\n", ["a b"], ["c d"]],
    ["blank lines", "\na;b\n\n1;2\n\n", ["a", "b"], ["1", "2"]],
    ["a break in the header", '"a\nb";c\n1;2\n', ["a\nb", "c"], ["1", "2"]],
    ["curly quotes as text", "a,b\n“hi,1\n", ["a", "b"], ["“hi", "1"]],
    [
      "curly quotes around a cell",
      "a,b\n“x, y”,1\n",
      ["a", "b"],
      ["x, y", "1"],
    ],
  ])("lets the header decide the separator: %s", (_, text, columns, row) => {
    const parsed = upload(text);

    expect(parsed.problem).toBeNull();
    expect(parsed.columns).toEqual(columns);
    expect(parsed.rows).toEqual([row]);
  });

  it.each([
    [
      "a comma file with as many semicolons in the header",
      "question,answer; expected\nhi,yes\n",
      2,
      "Expected 2 values, found 1",
    ],
    ["a value too few", "input,output\n A\n", 2, "Expected 2 values, found 1"],
    [
      "too many after a break",
      'a,b\n"x\ny",2\n1,2,3\n',
      4,
      "Expected 2 values, found 3",
    ],
    ["a line with a blank", "a,b\n \n1,2\n", 2, "Expected 2 values, found 1"],
    [
      "a quote never closed",
      'a,b\n1,2\n3,"4\n5,6\n',
      3,
      "This quote is never closed",
    ],
    ["text after a quote", 'a,b\n1,"2" x\n', 2, "Text after a closing quote"],
    ["the first of two", 'a,b\n1\n2,"x" y\n', 2, "Expected 2 values, found 1"],
  ])("refuses a file that is no table: %s", (_, text, line, message) => {
    const parsed = upload(text);

    expect(parsed.problem).toMatch(/no rows will be imported\.$/);
    expect(parsed.errors[0]).toEqual({ line, message });
  });

  it.each([
    ["a,b\n", "The file contains only a header row with no data."],
    ["\n\n", "The file contains no data"],
  ])("refuses a file without rows: %j", (text, problem) => {
    expect(upload(text)).toMatchObject({ problem, total: 0 });
  });

  it("refuses a header of more than a million characters", () => {
    const names = "x".repeat(1_000_000);

    expect(csvTable(`${names}\n1\n`).problem).toBeNull();
    [`${names}xx`, `\n\n${names}xx\n1\n`, `"${names}",b\n1,2\n`].forEach(
      (text) =>
        expect(upload(text).problem).toMatch(
          /^The first line has more than 1,000,000 characters/,
        ),
    );
  });

  it("counts the rows without the header, up to 100,000", () => {
    expect(csvTable("a;b\n" + "1;2\n\n".repeat(100_000)).problem).toBeNull();
    expect(upload("a;b\n" + "1;2\n".repeat(100_001)).problem).toBe(
      "File import exceeds 100,000 rows. Split the file into smaller imports.",
    );
  });

  it.each(dialects)(
    "keeps genuine $name width errors and physical line numbers",
    ({ delimiter }) => {
      const parsed = parseImport(
        `question${delimiter}answer\n"First, line\nSecond"${delimiter}Paris\nbad${delimiter}row${delimiter}extra\nLast${delimiter}Rome\n`,
        "csv",
      );

      expect(parsed.columns).toEqual(["question", "answer"]);
      expect(parsed.records).toEqual([
        { question: "First, line\nSecond", answer: "Paris" },
        { question: "Last", answer: "Rome" },
      ]);
      expect(parsed.total).toBe(2);
      expect(parsed.rejected).toEqual([
        {
          line: 4,
          reason: "Expected 2 values, found 3",
          text: `bad${delimiter}row${delimiter}extra`,
        },
      ]);
      expect(parsed.errors).toEqual([
        { line: 4, message: "Expected 2 values, found 3" },
      ]);
    },
  );

  it.each(dialects)("keeps empty $name fields", ({ delimiter }) => {
    const parsed = parseImport(
      `question${delimiter}answer\n${delimiter}Paris\nName Rome${delimiter}\n`,
      "csv",
    );

    expect(parsed.columns).toEqual(["question", "answer"]);
    expect(parsed.records).toEqual([
      { question: "", answer: "Paris" },
      { question: "Name Rome", answer: "" },
    ]);
    expect(parsed.total).toBe(2);
    expect(parsed.rejected).toEqual([]);
  });
});
