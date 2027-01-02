// File import (DL#1, DL#2): check, parse and pre-map a CSV / JSON / JSONL
// file in the browser before upload. Pure; tested in __tests__.
import { readBlobBytes, readBlobText } from "src/utils/readBlob";

export const MAX_BYTES = 25 * 1024 * 1024;
export const ACCEPTED = Object.freeze(["csv", "json", "jsonl"]);
export const PREVIEW_ROWS = 20;

export const extOf = (name) =>
  String(name ?? "")
    .toLowerCase()
    .match(/\.([a-z0-9]+)$/)?.[1] ?? "";

/** `1.8 MB`, `812 KB`, `640 B`. */
export function fmtBytes(n) {
  const b = Number(n) || 0;
  if (b >= 1024 * 1024) return `${(b / (1024 * 1024)).toFixed(1)} MB`;
  if (b >= 1024) return `${Math.round(b / 1024)} KB`;
  return `${b} B`;
}

/** A sentence when the file can't be imported, else null. */
export function fileProblem({ name, size }) {
  const ext = extOf(name);
  if (!ACCEPTED.includes(ext))
    return `.${ext || "file"} isn't supported. Use CSV, JSON or JSONL.`;
  if (size > MAX_BYTES)
    return `This file is ${fmtBytes(size)}. The limit is 25 MB. Split it into files under 25 MB.`;
  return null;
}

export const UNREADABLE_FILE =
  "Couldn't read the file. Try saving it again as UTF-8.";

const UTF_16 = [
  { mark: [0xff, 0xfe], encoding: "utf-16le" },
  { mark: [0xfe, 0xff], encoding: "utf-16be" },
];
const UTF_8_MARK = [0xef, 0xbb, 0xbf];

// Windows-1252 from 0x80 to 0x9F, with a space for a byte without a meaning.
// Some runtimes leave these bytes as they are (Node 22, browsers do not).
const WINDOWS_1252 = "€ ‚ƒ„…†‡ˆ‰Š‹Œ Ž  ‘’“”•–—˜™š›œ žŸ";

/** More characters beyond ASCII are right UTF-8 than places are wrong. */
function isDamagedUtf8(bytes) {
  let right = 0;
  let wrong = 0;
  for (const character of new TextDecoder("utf-8").decode(bytes)) {
    if (character === "\uFFFD") wrong += 1;
    else if (character > "\x7F") right += 1;
  }
  // A replacement character that the file itself has is not a wrong place.
  for (let i = bytes.indexOf(0xef); i !== -1; i = bytes.indexOf(0xef, i + 1)) {
    if (bytes[i + 1] === 0xbf && bytes[i + 2] === 0xbd) {
      wrong -= 1;
      right += 1;
    }
  }
  return right > wrong;
}

/**
 * The text of a CSV file, as the server reads it (csv_text.py): by its byte
 * order mark, else as UTF-8, else as Windows-1252, in which Excel saves a CSV
 * in western countries. Throws for a byte without a meaning there.
 */
export function csvText(bytes) {
  const startsWith = (mark) => mark.every((byte, i) => bytes[i] === byte);
  const marked = UTF_16.find(({ mark }) => startsWith(mark))?.encoding;
  try {
    return new TextDecoder(marked ?? "utf-8", { fatal: true }).decode(bytes);
  } catch {
    if (marked || startsWith(UTF_8_MARK) || isDamagedUtf8(bytes))
      throw new Error(UNREADABLE_FILE);
  }
  return new TextDecoder("windows-1252")
    .decode(bytes)
    .replace(/[\x80-\x9F]/g, (character) => {
      const meaning = WINDOWS_1252[character.charCodeAt(0) - 0x80];
      if (meaning === " ") throw new Error(UNREADABLE_FILE);
      return meaning;
    });
}

/** The text of a chosen file, for the preview. */
export const readImportText = async (file) =>
  extOf(file.name) === "csv"
    ? csvText(await readBlobBytes(file))
    : readBlobText(file);

/** One CSV line → cells (quotes, escaped quotes, commas inside quotes). */
export function splitCsvLine(line) {
  return csvRecords(String(line ?? ""))[0]?.cells ?? [""];
}

/**
 * CSV text → records `[{line, cells}]` (1-based line where the record
 * starts). Quoted cells may hold delimiters, escaped quotes and line breaks;
 * a quote opens a cell only as its first character, as the server reads it
 * (`5" tall` is plain text). Blank lines are skipped. The default delimiter
 * remains a comma.
 */
export function csvRecords(text, delimiter = ",") {
  return scanCsv(text, delimiter).records;
}

function scanCsv(text, delimiter) {
  const src = String(text ?? "");
  const out = [];
  let cells = [];
  let cur = "";
  let quoted = false;
  let atStart = true;
  let line = 1;
  let start = 1;
  let quoteLine = 1;
  let any = false;
  const endRecord = () => {
    cells.push(cur);
    if (any || cells.length > 1 || cur.trim() !== "")
      out.push({ line: start, cells });
    cells = [];
    cur = "";
    any = false;
    atStart = true;
  };
  for (let i = 0; i < src.length; i += 1) {
    const ch = src[i];
    if (quoted) {
      if (ch === '"' && src[i + 1] === '"') {
        cur += '"';
        i += 1;
      } else if (ch === '"') quoted = false;
      else {
        if (ch === "\n") line += 1;
        cur += ch;
      }
    } else if (ch === '"' && atStart) {
      quoted = true;
      quoteLine = line;
      any = true;
      atStart = false;
    } else if (ch === delimiter) {
      cells.push(cur);
      cur = "";
      any = true;
      atStart = true;
    } else if (ch === "\n" || ch === "\r") {
      if (ch === "\r" && src[i + 1] === "\n") i += 1;
      endRecord();
      line += 1;
      start = line;
    } else {
      cur += ch;
      atStart = false;
    }
  }
  if (cur !== "" || cells.length || any) endRecord();
  return { records: out, openQuoteLine: quoted ? quoteLine : null };
}

const CSV_DELIMITERS = [",", "\t", ";", "|"];

/** The supported delimiter preferred by the hosted reader's csv.Sniffer. */
function preferredCsvDelimiter(text) {
  // Python samples characters, not UTF-16 code units. Stop before copying the
  // rest of a potentially large upload.
  let sample = "";
  let length = 0;
  for (const character of String(text ?? "")) {
    if (length === 4096) break;
    sample += character;
    length += 1;
  }

  // Sniffer tries interior, leading, then trailing quoted-field boundaries.
  // Count only supported delimiters from the first matching pattern; ties
  // retain encounter order. A quote-only match supplies no delimiter.
  const quoteBoundaries = [
    /(?<delimiter>[^\p{L}\p{N}_\n"']) ?(?<quote>["']).*?\k<quote>\k<delimiter>/gsu,
    /(?:^|\n)(?<quote>["']).*?\k<quote>(?<delimiter>[^\p{L}\p{N}_\n"']) ?/gsu,
    /(?<delimiter>[^\p{L}\p{N}_\n"']) ?(?<quote>["']).*?\k<quote>(?:$|\n)/gsu,
  ];
  for (const boundary of quoteBoundaries) {
    const matches = [...sample.matchAll(boundary)];
    if (!matches.length) continue;
    const counts = new Map();
    for (const { groups } of matches) {
      const { delimiter } = groups;
      if (CSV_DELIMITERS.includes(delimiter))
        counts.set(delimiter, (counts.get(delimiter) ?? 0) + 1);
    }
    let preferred = null;
    let most = 0;
    for (const [delimiter, count] of counts) {
      if (count > most) {
        preferred = delimiter;
        most = count;
      }
    }
    if (preferred) return preferred;
    break;
  }

  // Without quoted-field evidence, use Sniffer's frequency modes in chunks
  // of ten nonempty physical lines. Its unquoted ties prefer comma, then tab,
  // then semicolon; pipe is the only other supported candidate.
  const lines = sample.split("\n").filter(Boolean);
  const frequencies = new Map(CSV_DELIMITERS.map((d) => [d, new Map()]));
  const candidates = new Set();
  for (let start = 0; start < lines.length; start += 10) {
    const end = Math.min(start + 10, lines.length);
    for (const delimiter of CSV_DELIMITERS) {
      const counts = frequencies.get(delimiter);
      for (let line = start; line < end; line += 1) {
        const count = lines[line].split(delimiter).length - 1;
        counts.set(count, (counts.get(count) ?? 0) + 1);
      }
    }
    const modes = CSV_DELIMITERS.map((delimiter) => {
      let frequency = 0;
      let occurrences = 0;
      for (const [count, total] of frequencies.get(delimiter)) {
        if (total > occurrences) {
          frequency = count;
          occurrences = total;
        }
      }
      return { delimiter, frequency, score: 2 * occurrences - end };
    });
    for (
      let consistency = 1;
      candidates.size === 0 && consistency >= 0.9;
      consistency -= 0.01
    ) {
      for (const { delimiter, frequency, score } of modes) {
        if (frequency > 0 && score / end >= consistency)
          candidates.add(delimiter);
      }
    }
    if (candidates.size === 1) return candidates.values().next().value;
  }
  return CSV_DELIMITERS.find((delimiter) => candidates.has(delimiter)) ?? null;
}

/**
 * True when the header has none of our separators and another one, such as `^`,
 * splits the file into even columns with every quote closed. The hosted reader
 * also tries one it guesses.
 */
function readsWithOtherDelimiter(text) {
  const header = text.split("\n", 1)[0];
  if (CSV_DELIMITERS.some((delimiter) => header.includes(delimiter)))
    return false;
  const others = new Set(header.match(/[^\p{L}\p{N}\r"]/gu));
  return [...others].some((delimiter) => {
    const { records, openQuoteLine } = scanCsv(text, delimiter);
    const width = records[0]?.cells.length ?? 0;
    return (
      openQuoteLine === null &&
      records.length > 1 &&
      width > 1 &&
      records.every(({ cells }) => cells.length === width)
    );
  });
}

/**
 * Match the hosted reader's widest consistent parse for supported separators.
 * Keep width diagnostics when a ragged multi-column file would otherwise look
 * like a valid single-column file under an unrelated separator.
 */
function csvImportRecords(text, rejectUnclosedQuote) {
  let best = [];
  let widest = [];
  let sawRaggedColumns = false;
  const raw = String(text ?? "");
  const normalized = raw.replace(/[“”„‟]/g, '"');
  // Like FileProcessor, compare raw then normalized parses across separators.
  // Raw wins equal widths so literal smart quotes remain unchanged.
  const candidates = normalized === raw ? [raw] : [raw, normalized];
  for (const candidate of candidates) {
    let readableWidth = 0;
    let unclosedLine = null;
    const preferred = preferredCsvDelimiter(candidate);
    const delimiters = [...new Set([preferred, ...CSV_DELIMITERS])].filter(
      Boolean,
    );
    for (const delimiter of delimiters) {
      const { records: recs, openQuoteLine } = scanCsv(candidate, delimiter);
      if (rejectUnclosedQuote && openQuoteLine !== null) {
        unclosedLine ??= openQuoteLine;
        continue;
      }
      const width = recs[0]?.cells.length ?? 0;
      if (width > (widest[0]?.cells.length ?? 0)) widest = recs;
      if (recs.length < 2) continue;
      if (recs.some(({ cells }) => cells.length !== width)) {
        if (width > 1 && recs.slice(1).some(({ cells }) => cells.length > 1))
          sawRaggedColumns = true;
        continue;
      }
      readableWidth = Math.max(readableWidth, width);
      if (width > (best[0]?.cells.length ?? 0)) best = recs;
    }
    if (
      unclosedLine !== null &&
      readableWidth <= 1 &&
      !readsWithOtherDelimiter(candidate)
    )
      return { records: [], openQuoteLine: unclosedLine };
  }
  const records =
    best.length && (best[0].cells.length > 1 || !sawRaggedColumns)
      ? best
      : widest;
  return { records, openQuoteLine: null };
}

function unclosedQuoteResult(line, text) {
  const reason = "This quote is never closed";
  return {
    columns: [],
    rows: [],
    records: [],
    errors: [{ line, message: reason }],
    rejected: [{ line, reason, text }],
    total: 0,
    problem:
      "The CSV has a quote that is never closed. Correct the file and upload it again; no rows will be imported.",
  };
}

const cellText = (v) =>
  v == null ? "" : typeof v === "object" ? JSON.stringify(v) : String(v);

const isPlainObject = (v) =>
  v != null && typeof v === "object" && !Array.isArray(v);

/** `{"row": {...}}` → `{...}`: unwrap every consecutive root wrapper (W3-1). */
export function unwrapRecord(record) {
  let r = record;
  while (isPlainObject(r)) {
    const keys = isPlainObject(r) ? Object.keys(r) : [];
    if (keys.length === 1 && isPlainObject(r[keys[0]])) r = r[keys[0]];
    else break;
  }
  return r;
}

/**
 * Nested objects → `parent.child` keys, at most `depth` levels (W3-1
 * `Flatten nested objects`). Lists stay values. Pure.
 */
export function flattenRecord(record, depth = 3) {
  const out = {};
  const walk = (obj, prefix, level) => {
    Object.entries(obj).forEach(([k, v]) => {
      const key = prefix ? `${prefix}.${k}` : k;
      if (isPlainObject(v) && Object.keys(v).length && level < depth)
        walk(v, key, level + 1);
      else out[key] = v;
    });
  };
  walk(isPlainObject(record) ? unwrapRecord(record) : {}, "", 1);
  return out;
}

/** A text cell holding a JSON object or list → that value, else the text. */
export function readJsonCell(v) {
  if (typeof v !== "string") return v;
  const t = v.trim();
  if (!(t.startsWith("{") || t.startsWith("["))) return v;
  try {
    const parsed = JSON.parse(t);
    return parsed != null && typeof parsed === "object" ? parsed : v;
  } catch {
    return v;
  }
}

/**
 * `Column "intent" appears twice (columns 3 and 7). Rename one and upload
 * again.` for the first repeated header, else null (OP-01).
 */
export function duplicateHeaderProblem(columns = []) {
  const seen = new Map();
  for (let i = 0; i < columns.length; i += 1) {
    const name = String(columns[i] ?? "").trim();
    if (seen.has(name))
      return `Column "${name}" appears twice (columns ${seen.get(name) + 1} and ${i + 1}). Rename one and upload again.`;
    seen.set(name, i);
  }
  return null;
}

/**
 * Repeated header names, named as the upload route names them (file_reader.py
 * `_deduplicate_columns`): `id, name, id` → `id, name, id_1`, never a name
 * that the file already has. Returns `{columns, renamed}`.
 */
export function renameRepeatedHeaders(columns = []) {
  const taken = new Set(columns.map((c) => c.trim()));
  const used = new Set();
  const nextSuffix = new Map();
  const renamed = [];
  const out = columns.map((column) => {
    const base = column.trim();
    let name = column;
    if (used.has(base)) {
      let suffix = nextSuffix.get(base) ?? 0;
      do {
        suffix += 1;
        name = `${column}_${suffix}`;
      } while (used.has(name.trim()) || taken.has(name.trim()));
      nextSuffix.set(base, suffix);
      renamed.push(name.trim());
    }
    used.add(name.trim());
    return name.trim();
  });
  return { columns: out, renamed };
}

/**
 * Parse file text. Returns `{columns, rows (arrays of strings), records
 * (objects by column, typed values), errors: [{line, message}] (first 5),
 * rejected: [{line, reason, text}] (every skipped line), total, problem,
 * warning?}`. A `problem` stops the import, a `warning` does not.
 * `opts.flatten` unwraps one-key wrappers and flattens nested objects to
 * `parent.child` columns; `opts.parseJson` reads JSON inside text cells.
 * `opts.rejectMalformedCsv` refuses whole-file uploads with malformed rows.
 * `opts.renameRepeated` names repeated headers as the upload route does and
 * warns about it, instead of refusing the file.
 * This is the ONE parser: the upload dialogs and the mock (IM1 `file`
 * source) both call it.
 */
export function parseImport(text, ext, opts = {}) {
  const {
    flatten = false,
    parseJson = false,
    rejectMalformedCsv = false,
    renameRepeated = false,
  } = opts ?? {};
  const rejected = [];
  let records = [];
  let header = null;
  let warning = null;
  const srcLines = String(text ?? "").split(/\r?\n/);
  const lineText = (n) => srcLines[n - 1] ?? "";
  if (ext === "csv") {
    const { records: recs, openQuoteLine } = csvImportRecords(
      text,
      rejectMalformedCsv,
    );
    if (openQuoteLine !== null)
      return unclosedQuoteResult(openQuoteLine, lineText(openQuoteLine));
    header = recs.length ? recs[0].cells.map((h) => h.trim()) : [];
    if (renameRepeated) {
      const unique = renameRepeatedHeaders(recs[0]?.cells);
      header = unique.columns;
      if (unique.renamed.length)
        warning = `Some column names appear more than once. The repeated ones are imported as ${unique.renamed.map((c) => `"${c}"`).join(", ")}.`;
    }
    recs.slice(1).forEach(({ line, cells }) => {
      if (cells.length !== header.length)
        rejected.push({
          line,
          reason: `Expected ${header.length} values, found ${cells.length}`,
          text: lineText(line),
        });
      else
        records.push(
          Object.fromEntries(
            header.map((h, i) => [
              h,
              parseJson ? readJsonCell(cells[i]) : cells[i],
            ]),
          ),
        );
    });
  } else if (ext === "json") {
    try {
      const v = JSON.parse(text);
      records = Array.isArray(v) ? v : Array.isArray(v?.rows) ? v.rows : [v];
    } catch (e) {
      return {
        columns: [],
        rows: [],
        records: [],
        errors: [{ line: 1, message: `Not valid JSON: ${e.message}` }],
        rejected: [
          {
            line: 1,
            reason: `Not valid JSON: ${e.message}`,
            text: lineText(1),
          },
        ],
        total: 0,
        problem: null,
      };
    }
  } else {
    srcLines.forEach((l, i) => {
      if (!l.trim()) return;
      try {
        const v = JSON.parse(l);
        if (isPlainObject(v)) records.push(v);
        else throw new Error("not an object");
      } catch {
        rejected.push({ line: i + 1, reason: "Not a JSON object", text: l });
      }
    });
  }
  records = records.filter(isPlainObject);
  if (ext !== "csv" && parseJson)
    records = records.map((r) =>
      Object.fromEntries(
        Object.entries(r).map(([k, v]) => [k, readJsonCell(v)]),
      ),
    );
  if (flatten) records = records.map((r) => flattenRecord(r));
  let columns = header && !flatten ? header : [];
  if (!header || flatten) {
    columns = [];
    records.forEach((r) =>
      Object.keys(r).forEach((k) => {
        if (!columns.includes(k)) columns.push(k);
      }),
    );
  }
  const rows = records.map((r) => columns.map((c) => cellText(r[c])));
  const errors = rejected
    .slice(0, 5)
    .map((r) => ({ line: r.line, message: r.reason }));
  return {
    columns,
    rows,
    records,
    errors,
    rejected,
    total: rows.length,
    problem:
      (header ? duplicateHeaderProblem(header) : null) ||
      (rejectMalformedCsv && ext === "csv" && rejected.length
        ? "CSV rows have inconsistent column counts. Correct the file and upload it again; no rows will be imported."
        : null),
    ...(warning ? { warning } : {}),
  };
}

/** The first `n` lines of the file with numbers; skipped lines flagged. */
export function rawSourceLines(text, rejected = [], n = 40) {
  const bad = new Set((rejected ?? []).map((r) => r.line));
  return String(text ?? "")
    .split(/\r?\n/)
    .slice(0, n)
    .map((t, i) => ({ no: i + 1, text: t, bad: bad.has(i + 1) }));
}

/** The skipped lines as a downloadable text (`Download the skipped lines`). */
export const rejectedLinesText = (rejected = []) =>
  (rejected ?? []).map((r) => `${r.line}\t${r.reason}\t${r.text}`).join("\n");

// W3-1: one role list for both upload dialogs (create and add rows).
export const ROLE_OPTIONS = Object.freeze([
  { value: "input", label: "Input" },
  { value: "expected", label: "Expected" },
  { value: "metadata", label: "Metadata" },
  { value: "tags", label: "Tags" },
  { value: "id", label: "ID" },
  { value: "split", label: "Split" },
  { value: "ignore", label: "Ignore" },
]);
export const ROLE_VALUES = Object.freeze(ROLE_OPTIONS.map((r) => r.value));

/** Role hints shown under the role picker. */
export const ROLE_HINTS = Object.freeze({
  id: "Rows with the same ID update the row already in the dataset. Inside the file, the last one wins.",
  tags: "Values split on , ; or | and become row tags.",
  split:
    "Rows join the split named in this column. New split names are created when you save the version.",
});

/** Pre-guessed role from a header name. */
export function guessRole(name) {
  const n = String(name ?? "").toLowerCase();
  if (
    /^(input|question|prompt|query|customer_message|message|instruction)s?$|input|question|prompt/.test(
      n,
    )
  )
    return "input";
  if (/expected|answer|reference|label|target|ground_truth|gold/.test(n))
    return "expected";
  if (/^(id|_id|row_id|uuid)$/.test(n)) return "ignore";
  if (/^(split|splits|partition|fold)$/.test(n)) return "split";
  if (/^tags?$/.test(n)) return "tags";
  return "metadata";
}

/**
 * A small CSV in the shape the importer maps by itself: `customer_message`
 * becomes an Input, `expected_reply` an Expected, the rest Metadata.
 */
export const SAMPLE_CSV_NAME = "sample-dataset.csv";
export const SAMPLE_CSV = [
  "customer_message,expected_reply,intent,language",
  '"Where is my order A-1042? It was due Monday.","Sorry for the wait. Order A-1042 left our warehouse on Friday and arrives Thursday. Here is the tracking link.",order_status,en',
  '"I was charged twice for order A-2213.","I\'m sorry about that. I\'ve refunded the duplicate charge on A-2213; it shows on your card in 3-5 business days.",billing,en',
  '"Can I return shoes I bought 40 days ago?","Our return window is 30 days, so these can\'t be returned, but they are under warranty for defects for 1 year.",returns,en',
].join("\n");

/**
 * Why Import is off, as the button's tooltip; null when it is on.
 * @param {{name?: string, hasFile: boolean, problem?: string|null,
 *   parsed?: object|null, keptColumns?: number, busy?: boolean}} s
 */
export function importBlockReason({
  name,
  hasFile,
  problem,
  parsed,
  keptColumns = 0,
  busy = false,
}) {
  if (busy) return "Creating the dataset…";
  if (!hasFile) return "Choose a file first";
  if (problem) return "Fix the file problem shown above first";
  if (!parsed) return "Reading the file…";
  if (!String(name ?? "").trim()) return "Name the dataset first";
  if (parsed.problem) return parsed.problem;
  if (!keptColumns)
    return "Keep at least one column (set a role other than Ignore)";
  return null;
}
