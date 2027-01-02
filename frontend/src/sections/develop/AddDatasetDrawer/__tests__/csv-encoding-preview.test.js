import { describe, expect, it } from "vitest";
import { csvText } from "../csvText";
import { parseImport, rawSourceLines } from "../importFile";

// The same files as the server's test_dataset_csv_encoding.py.
const TEXT =
  "Kunde;Notiz;Preis\r\n" +
  "Müller;„Größe passt“ – süß …;5,00 €\r\n" +
  'Jäger;"Straße 5; Köln";1.250,50 €\r\n';

const BEYOND_LATIN_1 = {
  "€": 0x80,
  "„": 0x84,
  "…": 0x85,
  "“": 0x93,
  "”": 0x94,
  "–": 0x96,
};
const windows1252 = (text) =>
  Uint8Array.from(
    [...text].map((ch) => BEYOND_LATIN_1[ch] ?? ch.charCodeAt(0)),
  );
const utf8 = (text) => new TextEncoder().encode(text);
const utf16 = (text, bigEndian = false) =>
  Uint8Array.from(
    [...text].flatMap((ch) => {
      const pair = [ch.charCodeAt(0) & 0xff, ch.charCodeAt(0) >> 8];
      return bigEndian ? pair.reverse() : pair;
    }),
  );
const latin = (...parts) =>
  Uint8Array.from(
    parts.flatMap((part) =>
      typeof part === "string" ? [...windows1252(part)] : part,
    ),
  );

describe("the text of a CSV file", () => {
  it.each([
    ["Windows-1252", windows1252(TEXT)],
    ["UTF-8", utf8(TEXT)],
    ["UTF-8 with a mark", utf8(`\uFEFF${TEXT}`)],
    ["UTF-8 with two marks", utf8(`\uFEFF\uFEFF${TEXT}`)],
    ["UTF-16 little endian", utf16(`\uFEFF${TEXT}`)],
    ["UTF-16 big endian", utf16(`\uFEFF${TEXT}`, true)],
  ])("keeps every character of %s", (_, bytes) => {
    const parsed = parseImport(csvText(bytes), "csv");

    expect(parsed.problem).toBeNull();
    expect(parsed.columns).toEqual(["Kunde", "Notiz", "Preis"]);
    expect(parsed.rows).toEqual([
      ["Müller", "„Größe passt“ – süß …", "5,00 €"],
      ["Jäger", "Straße 5; Köln", "1.250,50 €"],
    ]);
  });

  it.each([
    [
      "one right and one half character",
      latin("name,note\nM", [0xc3, 0xbc], "ller,", [0xc3], "\n"),
      2,
    ],
    ["a UTF-8 mark on Windows-1252", latin([0xef, 0xbb, 0xbf], TEXT), 2],
    [
      "UTF-16 cut in a character",
      utf16(`\uFEFF${TEXT.trim()}`).subarray(0, -1),
      3,
    ],
    ["UTF-16 without a mark", utf16(TEXT), 1],
    [
      "Windows-1252 after UTF-8",
      latin([...utf8(TEXT)], [...windows1252(TEXT)]),
      5,
    ],
    [
      "a byte without a meaning after a single CR",
      latin("id,note\r\n1,ok\r2,", [0x81], "\n"),
      3,
    ],
    ["Shift JIS", latin("a\n", [0x93, 0x8c, 0x8b, 0x9e, 0x81, 0x41]), 2],
    [
      "Windows-1252 that looks like damaged UTF-8",
      windows1252("Titel\nMüller\nMaß\u00A01\n"),
      2,
    ],
  ])("refuses %s and names the line", (_, bytes, line) => {
    expect(() => csvText(bytes)).toThrow(
      new RegExp(`^Line ${line} of the file .*Save the file again as UTF-8`),
    );
  });

  it.each(["id;ipa\n1;/ə/\n", "Ã¼ ß“\n", "ߠ\n", "a\n\uFFFD\n"])(
    "reads valid UTF-8 as UTF-8: %j",
    (text) => {
      expect(csvText(utf8(text))).toBe(text);
    },
  );

  it.each([
    "Gruß\r\n„Viele Grüße“\r\nmit „Gruß“\r\n",
    "Texto\nNÃO, só AMANHÃ” e MAÇÃ…\nÂngela e ÂNGELA\n",
    "Mix\nÄÖÜäöüß€\nmean±sd 10µm 5½ 2×3 m² 20° §5 ©\n",
  ])(
    "reads Windows-1252 with more broken than whole characters: %j",
    (text) => {
      expect(csvText(windows1252(text))).toBe(text);
    },
  );
});

describe("the lines of a CSV file", () => {
  it.each(["a,b\r1,2\r3,4", "a,b\r\n1,2\r3,4\r\n", "a,b\n\n1,2\n3,4\n\n"])(
    "ends one at every line end: %j",
    (text) => {
      expect(parseImport(text, "csv").rows).toEqual([
        ["1", "2"],
        ["3", "4"],
      ]);
    },
  );

  it("names and shows the same line, also behind a break in a cell", () => {
    const text = 'a,b\r"x\ry",2\r3\r4,5';
    const { rejected } = parseImport(text, "csv");

    expect(rejected).toEqual([
      { line: 4, reason: "Expected 2 values, found 1", text: "3" },
    ]);
    expect(rawSourceLines(text, rejected)[3]).toEqual({
      no: 4,
      text: "3",
      bad: true,
    });
  });
});
