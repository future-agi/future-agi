// The text of a CSV file. The server reads the same file by the same rules
// (futureagi/model_hub/utils/csv_text.py), so the preview shows what is stored.
import { readBlobBytes } from "src/utils/readBlob";

/** Where a line ends: as Windows, an old Mac or anything else writes it. */
export const LINE_END = /\r\n|\r|\n/;

const SAVE_AGAIN =
  'Save the file again as UTF-8 (in Excel: "CSV UTF-8") and upload it again.';

/** The file cannot be read as text. The message is for the user. */
export class CsvTextError extends Error {}

const UTF_16 = [
  { mark: [0xff, 0xfe], encoding: "utf-16le" },
  { mark: [0xfe, 0xff], encoding: "utf-16be" },
];
const UTF_8_MARK = [0xef, 0xbb, 0xbf];

// Windows-1252 from 0x80 to 0x9F, with a space for a byte without a meaning.
// Some runtimes leave these bytes as they are (Node 22, browsers do not).
const WINDOWS_1252 = "€ ‚ƒ„…†‡ˆ‰Š‹Œ Ž  ‘’“”•–—˜™š›œ žŸ";
const UNKNOWN = "\uFFFD";

const windows1252 = (bytes) =>
  new TextDecoder("windows-1252")
    .decode(bytes)
    .replace(/[\x80-\x9F]/g, (character) => {
      const meaning = WINDOWS_1252[character.charCodeAt(0) - 0x80];
      return meaning === " " ? UNKNOWN : meaning;
    });

// What tells that a text was no Windows-1252. _NOT_WINDOWS_1252 of the server is
// the same list and says what each of them stands for.
const UPPER = "A-ZÀ-ÖØ-Þ";
const LOWER = "a-zà-öø-ÿ";
const LETTER = `${UPPER}${LOWER}ß`;
const CLOSING = "\u00A0\u00AD…‘’“”•–—™›«»©®°²³¹´·";
const STRANGE = "€‚ƒ„†‡ˆ‰Š‹ŒŽ˜šœžŸ¡¢£¤¥¦§¨ª¬¯±µ¶¸º¼½¾¿";
const ANY = `${CLOSING}${STRANGE}`;
const NOT_WINDOWS_1252 = new RegExp(
  [
    `[Â-ÖØ-Û][${STRANGE}]`,
    "×[€‚ƒ„†‡ˆ‰Š‹ŒŽ˜šœžŸ¡¢£¤¥¦§¨ª¬¯±µ¶¸º¿]",
    `[${LOWER}][Â-ÖØ-Û][${ANY}]`,
    `[Â-ÖØ-Û][“”•™›»©®°][${LETTER}]`,
    `(?:^|[^${UPPER}])Ã|Ã[${LOWER}ß‘“•–™›«©®°²³¹´·\u00AD]`,
    `Ã[\u00A0…’”»—][${LETTER}]`,
    `Â[${ANY}]|(?:^|[^${UPPER}])Â(?:[^${LETTER}]|$)|[${LETTER}]Â[a-z]`,
    `[à-ï](?:[${STRANGE}][${ANY}]|[${ANY}][${STRANGE}])|â[€‚„†‡]|ðŸ|ï»¿`,
    "[A-Za-z][¼½¾¶¸¨¯ˆ‰˜ƒ‡‹ŠŸŽ„‚][a-z]",
    `[${LOWER}][¹³][${LOWER}¿]|£[à-öø-ÿ]`,
  ].join("|"),
);
const WORD_OF_ACCENTS = new RegExp(
  `(?:^|[^${LETTER}])[À-ÖØ-öø-ÿ]{3,}(?=[^${LETTER}]|$)`,
  "g",
);
const MANY_WORDS = 10;
const RARE =
  /[\u0300-\u036F\u064B-\u08FF\u0180-\u02AF\u0460-\u05CF\u0600-\u061F]/;

const isWindows1252 = (text) =>
  !NOT_WINDOWS_1252.test(text) &&
  (text.match(WORD_OF_ACCENTS) ?? []).length < MANY_WORDS;

const lineAfter = (before) => before.split(LINE_END).length;
const unreadable = (before) =>
  new CsvTextError(
    `Line ${lineAfter(before)} of the file has a character that can't be read. ${SAVE_AGAIN}`,
  );

/** The text in front of the first byte that `encoding` cannot read. */
function readableStart(bytes, encoding) {
  // With `stream`, a character that is cut at the end is no error yet.
  const read = (length) =>
    new TextDecoder(encoding, { fatal: true }).decode(
      bytes.subarray(0, length),
      { stream: true },
    );
  let good = 0;
  let bad = bytes.length + 1;
  while (bad - good > 1) {
    const middle = (good + bad) >> 1;
    try {
      read(middle);
      good = middle;
    } catch {
      bad = middle;
    }
  }
  return read(good);
}

function decoded(bytes) {
  const startsWith = (mark) => mark.every((byte, i) => bytes[i] === byte);
  const marked = startsWith(UTF_8_MARK)
    ? "utf-8"
    : UTF_16.find(({ mark }) => startsWith(mark))?.encoding;
  const encoding = marked ?? "utf-8";
  let text;
  try {
    text = new TextDecoder(encoding, { fatal: true }).decode(bytes);
  } catch {
    const other = marked ? "" : windows1252(bytes);
    if (marked || !isWindows1252(other))
      throw unreadable(readableStart(bytes, encoding));
    const unknown = other.indexOf(UNKNOWN);
    if (unknown !== -1) throw unreadable(other.slice(0, unknown));
    return other;
  }
  if (!marked && RARE.test(text)) {
    // Every byte fits UTF-8, and yet "Maß 1" can be the better reading.
    const other = windows1252(bytes);
    if (!other.includes(UNKNOWN) && isWindows1252(other)) return other;
  }
  return text;
}

/**
 * The text of a CSV file: by its byte order mark, else as UTF-8, else as
 * Windows-1252, in which Excel saves a CSV in western countries. Throws a
 * CsvTextError where neither is without doubt.
 */
export function csvText(bytes) {
  const text = decoded(bytes).replace(/^\uFEFF+/, "");
  const at = text.indexOf("\0");
  if (at !== -1)
    throw new CsvTextError(
      `Line ${lineAfter(text.slice(0, at))} of the file has an empty (NUL) character, as in a file in UTF-16 without a byte order mark. ${SAVE_AGAIN}`,
    );
  return text;
}

export const readCsvFile = async (file) => csvText(await readBlobBytes(file));
