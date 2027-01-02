// The text and the rows of a CSV file. The server reads the same file by the
// same rules (futureagi/model_hub/utils/csv_text.py), so the preview shows what
// is stored. Change both together.
import { readBlobBytes } from "src/utils/readBlob";

/** Where a line ends: as Windows, an old Mac or anything else writes it. */
export const LINE_END = /\r\n|\r|\n/;
/** MAX_IMPORT_ROWS of the server. */
export const MAX_ROWS = 100_000;
// A file without line breaks is all header. Names are far shorter.
const MAX_HEADER_LENGTH = 1_000_000;

const SAVE_AGAIN =
  'Save the file again as UTF-8 (in Excel: "CSV UTF-8") and upload it again.';
const CORRECT =
  "Correct the file and upload it again; no rows will be imported.";

/** The file cannot be read. The message is for the user. */
export class CsvTextError extends Error {}

const BYTE_ORDER_MARKS = [
  { mark: [0xef, 0xbb, 0xbf], encoding: "utf-8" },
  { mark: [0xff, 0xfe], encoding: "utf-16le" },
  { mark: [0xfe, 0xff], encoding: "utf-16be" },
];

// Windows-1252 from 0x80 to 0x9F, with a space for a byte without a meaning.
// Some runtimes leave these bytes as they are (Node 22, browsers do not).
const WINDOWS_1252 = "€ ‚ƒ„…†‡ˆ‰Š‹Œ Ž  ‘’“”•–—˜™š›œ žŸ";
const REPLACEMENT = "\uFFFD";

const windows1252 = (bytes) =>
  new TextDecoder("windows-1252")
    .decode(bytes)
    .replace(/[\x80-\x9F]/g, (character) => {
      const meaning = WINDOWS_1252[character.charCodeAt(0) - 0x80];
      return meaning === " " ? REPLACEMENT : meaning;
    });

const lineAfter = (before) => before.split(LINE_END).length;
const unreadable = (before) =>
  new CsvTextError(
    `Line ${lineAfter(before)} of the file has a character that can't be read. ${SAVE_AGAIN}`,
  );

/**
 * At least as many whole characters of UTF-8 as broken ones. Only characters
 * beyond ASCII count, and one that was cut counts once.
 */
function isDamagedUtf8(bytes) {
  let whole = 0;
  let broken = 0;
  for (const character of new TextDecoder("utf-8").decode(bytes)) {
    if (character === REPLACEMENT) broken += 1;
    else if (character > "\x7F") whole += 1;
  }
  // A replacement character that the file itself has is a whole one.
  for (let i = bytes.indexOf(0xef); i !== -1; i = bytes.indexOf(0xef, i + 1)) {
    if (bytes[i + 1] === 0xbf && bytes[i + 2] === 0xbd) {
      broken -= 1;
      whole += 1;
    }
  }
  return whole >= broken;
}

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

/**
 * The text of a CSV file, without byte order marks in front:
 * 1. a byte order mark decides;
 * 2. what is valid UTF-8 is UTF-8;
 * 3. a damaged UTF-8 file is refused, nothing is replaced;
 * 4. anything else is Windows-1252, in which Excel saves a CSV in western
 *    countries.
 * Throws a CsvTextError.
 */
export function csvText(bytes) {
  const marked = BYTE_ORDER_MARKS.find(({ mark }) =>
    mark.every((byte, i) => bytes[i] === byte),
  )?.encoding;
  const encoding = marked ?? "utf-8";
  let text;
  try {
    text = new TextDecoder(encoding, { fatal: true }).decode(bytes);
  } catch {
    if (marked || isDamagedUtf8(bytes))
      throw unreadable(readableStart(bytes, encoding));
    text = windows1252(bytes);
    const unknown = text.indexOf(REPLACEMENT);
    if (unknown !== -1) throw unreadable(text.slice(0, unknown));
  }
  text = text.replace(/^\uFEFF+/, "");
  const nul = text.indexOf("\0");
  if (nul !== -1)
    throw new CsvTextError(
      `Line ${lineAfter(text.slice(0, nul))} of the file has an empty (NUL) character, as in a file in UTF-16 without a byte order mark. ${SAVE_AGAIN}`,
    );
  return text;
}

export const readCsvFile = async (file) => csvText(await readBlobBytes(file));

/** Where the quote that opens at `start` closes, or -1. */
function quoteEnd(text, start) {
  let end = text.indexOf('"', start + 1);
  while (end !== -1 && text[end + 1] === '"') end = text.indexOf('"', end + 2);
  return end;
}

/**
 * The separator that stands in the header most often, outside of quotes, or
 * null where the header is too long to be one.
 */
function headerSeparator(text, skipSpaces) {
  // In this order where two stand there equally often, or none does.
  const counts = { "\t": 0, ";": 0, ",": 0, "|": 0 };
  const start = Math.max(text.search(skipSpaces ? /\S/ : /[^\r\n]/), 0);
  let opens = true;
  for (let at = start; at < text.length; at += 1) {
    if (at - start > MAX_HEADER_LENGTH) return null;
    const ch = text[at];
    if (ch === "\n" || ch === "\r") break;
    if (ch === '"' && opens) {
      at = quoteEnd(text, at);
      if (at === -1) break;
      opens = false;
    } else {
      opens = ch in counts;
      if (opens) counts[ch] += 1;
    }
  }
  return Object.keys(counts).reduce((most, ch) =>
    counts[ch] > counts[most] ? ch : most,
  );
}

/**
 * Records `[{line, cells}]`, and the first quote that cannot be read. With
 * `skipSpaces`, a line of only spaces is no row either.
 */
function scan(text, separator, skipSpaces) {
  const records = [];
  let quote = null;
  let cells = [];
  let cur = "";
  let state = "start"; // of a cell; then "plain", "quoted" or "closed"
  let line = 1;
  let start = 1;
  let opened = null;
  let any = false;
  const problem = (title, reason, at) => ({
    line: at,
    reason,
    problem: `The CSV has ${title}. ${CORRECT}`,
    after: records.length,
  });
  const endRecord = () => {
    cells.push(cur);
    // A blank line is no row.
    if (any || cells.length > 1 || (skipSpaces ? cur.trim() : cur) !== "")
      records.push({ line: start, cells });
    cells = [];
    cur = "";
    any = false;
    state = "start";
  };
  for (let i = 0; i < text.length; i += 1) {
    const ch = text[i];
    if (state === "quoted") {
      if (ch === '"' && text[i + 1] === '"') {
        cur += '"';
        i += 1;
      } else if (ch === '"') state = "closed";
      else {
        if (ch === "\n" || (ch === "\r" && text[i + 1] !== "\n")) line += 1;
        cur += ch;
      }
    } else if (ch === separator) {
      cells.push(cur);
      cur = "";
      any = true;
      state = "start";
    } else if (ch === "\n" || ch === "\r") {
      if (ch === "\r" && text[i + 1] === "\n") i += 1;
      endRecord();
      line += 1;
      start = line;
    } else if (ch === '"' && state === "start") {
      state = "quoted";
      any = true;
      opened = problem(
        "a quote that is never closed",
        "This quote is never closed",
        line,
      );
    } else {
      if (state === "closed")
        quote ??= problem(
          "text after a closing quote",
          "Text after a closing quote",
          line,
        );
      cur += ch;
      state = "plain";
    }
  }
  if (state === "quoted") quote ??= opened;
  if (cur !== "" || cells.length || any) endRecord();
  return { records, quote };
}

/**
 * CSV text → records `[{line, cells}]` (1-based line where the record
 * starts). Quoted cells may hold separators, escaped quotes and line breaks;
 * a quote opens a cell only as its first character (`5" tall` is plain text).
 * Blank lines and lines of only spaces are skipped.
 */
export const csvRecords = (text, separator = ",") =>
  scan(String(text ?? ""), separator, true).records;

function table(text, skipSpaces) {
  const separator = headerSeparator(text, skipSpaces);
  if (separator === null)
    return {
      records: [],
      problem: {
        problem: `The first line has more than ${MAX_HEADER_LENGTH.toLocaleString("en-US")} characters, so it can't hold the column names. Check the line breaks of the file and upload it again.`,
      },
    };
  const { records, quote } = scan(text, separator, skipSpaces);
  const width = records[0]?.cells.length;
  const before = quote ? quote.after : records.length;
  for (let i = 1; i < before; i += 1) {
    const { line, cells } = records[i];
    if (i > MAX_ROWS)
      return {
        records,
        problem: {
          problem: `File import exceeds ${MAX_ROWS.toLocaleString("en-US")} rows. Split the file into smaller imports.`,
        },
      };
    if (cells.length !== width)
      return {
        records,
        problem: {
          line,
          reason: `Expected ${width} values, found ${cells.length}`,
          problem: `CSV rows have inconsistent column counts. ${CORRECT}`,
          ragged: true,
        },
      };
  }
  return { records, problem: quote };
}

/**
 * The records of a CSV file, the header first, and its first problem:
 * `{problem, line?, reason?, ragged?}` or null. The header alone decides the
 * separator, and every row needs as many values as the header. Curly quotes
 * are read as text; only where that gives no table are they read as the quotes
 * around a cell. `skipSpaces` is for pasted text: there, a line of only spaces
 * is no row.
 */
export function csvTable(text, { skipSpaces = false } = {}) {
  let read = table(text, skipSpaces);
  const straight = read.problem && text.replace(/[“”„‟]/g, '"');
  if (straight && straight !== text) {
    const asQuotes = table(straight, skipSpaces);
    if (!asQuotes.problem) read = asQuotes;
  }
  const { records, problem } = read;
  if (problem || records.length > 1) return read;
  return {
    records,
    problem: {
      problem: records.length
        ? "The file contains only a header row with no data."
        : "The file contains no data",
    },
  };
}
