import { describe, expect, it } from "vitest";
import { csvText, parseImport, UNREADABLE_FILE } from "../importFile";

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
  "–": 0x96,
};
const windows1252 = (text) =>
  Uint8Array.from(
    [...text].map((ch) => BEYOND_LATIN_1[ch] ?? ch.charCodeAt(0)),
  );
const utf8 = (text) => new TextEncoder().encode(text);
const utf16 = (text, bigEndian = false) =>
  Uint8Array.from(
    [...`\uFEFF${text}`].flatMap((ch) => {
      const pair = [ch.charCodeAt(0) & 0xff, ch.charCodeAt(0) >> 8];
      return bigEndian ? pair.reverse() : pair;
    }),
  );

describe("the text of a CSV file", () => {
  it.each([
    ["Windows-1252", windows1252(TEXT)],
    ["UTF-8", utf8(TEXT)],
    ["UTF-8 with a mark", utf8(`\uFEFF${TEXT}`)],
    ["UTF-16 little endian", utf16(TEXT)],
    ["UTF-16 big endian", utf16(TEXT, true)],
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
      "UTF-8 with half a character",
      Uint8Array.of(...utf8("Müller, Köln, M"), 0xc3, 0x0a),
    ],
    [
      "a UTF-8 mark on Windows-1252",
      Uint8Array.of(0xef, 0xbb, 0xbf, ...windows1252(TEXT)),
    ],
    ["UTF-16 cut in a character", utf16(TEXT).subarray(0, -1)],
    [
      "UTF-8 with a replacement character of its own and half a character",
      Uint8Array.of(...utf8("M\uFFFDller"), 0xc3, 0x0a, ...utf8("Köln")),
    ],
    ["Shift JIS", Uint8Array.of(0x93, 0x8c, 0x8b, 0x9e, 0x81, 0x41)],
  ])("refuses %s", (_, bytes) => {
    expect(() => csvText(bytes)).toThrow(UNREADABLE_FILE);
  });

  it("does not take a closing quote after a sharp s for UTF-8", () => {
    const text = "„Viele Grüße“, mit „Gruß“";

    expect(csvText(windows1252(text))).toBe(text);
  });
});
