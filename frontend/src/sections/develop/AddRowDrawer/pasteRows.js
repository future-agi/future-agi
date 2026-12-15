// Paste is all-or-nothing. Keep the upload reader's delimiter/value semantics,
// but refuse malformed or lossy input before either row adapter can mutate it.
import {
  csvRecords,
  parseImport,
} from "src/sections/develop/AddDatasetDrawer/importFile";

const norm = (s) =>
  String(s ?? "")
    .trim()
    .toLowerCase();
const refused = (error) => ({ columns: [], rows: [], error });
const sameCells = (a, b) =>
  a.length === b.length && a.every((v, i) => v === b[i]);
const objectRecord = (v) =>
  v !== null && typeof v === "object" && !Array.isArray(v);

/** Strict CSV grammar, with physical line and one-based field diagnostics. */
function strictRecords(text, delimiter) {
  const records = [];
  let cells = [];
  let value = "";
  let state = "start";
  let line = 1;
  let start = 1;
  let quoteLine = 1;
  let touched = false;
  const error = (message, at = line) => ({
    error: `Line ${at}, column ${cells.length + 1}: ${message}.`,
  });
  const endCell = () => {
    cells.push(value);
    value = "";
    state = "start";
  };
  const endRecord = () => {
    endCell();
    if (touched || cells.length > 1 || cells[0].trim())
      records.push({ line: start, cells });
    cells = [];
    touched = false;
  };
  for (let i = 0; i < text.length; i += 1) {
    const ch = text[i];
    if (state === "quoted") {
      if (ch === '"') {
        if (text[i + 1] === '"') {
          value += '"';
          i += 1;
        } else state = "closed";
      } else {
        value += ch;
        if (ch === "\n" || (ch === "\r" && text[i + 1] !== "\n")) line += 1;
      }
    } else if (ch === delimiter) {
      endCell();
      touched = true;
    } else if (ch === "\n" || ch === "\r") {
      if (ch === "\r" && text[i + 1] === "\n") i += 1;
      endRecord();
      line += 1;
      start = line;
    } else if (state === "closed") {
      return error("Text after a closing quote");
    } else if (ch === '"') {
      if (state !== "start") return error("Quote inside an unquoted value");
      state = "quoted";
      quoteLine = line;
      touched = true;
    } else {
      state = "unquoted";
      value += ch;
    }
  }
  if (state === "quoted") return error("Unclosed quote", quoteLine);
  if (value !== "" || cells.length || touched) endRecord();
  return { records, error: null };
}

/** A detected TSV keeps its tab boundaries, even when commas look consistent. */
function parseTsv(text) {
  const normalized = text.replace(/[“”„‟]/g, '"');
  const candidates = normalized === text ? [text] : [text, normalized];
  let problem;
  for (const candidate of candidates) {
    const strict = strictRecords(candidate, "\t");
    if (strict.error) {
      problem ??= strict.error;
      continue;
    }
    const columns = strict.records[0]?.cells ?? [];
    const records = strict.records.slice(1);
    const ragged = records.find((r) => r.cells.length !== columns.length);
    if (ragged) {
      problem ??= `Line ${ragged.line}: Expected ${columns.length} values, found ${ragged.cells.length}.`;
      continue;
    }
    return { columns, rows: records.map((r) => r.cells), error: null };
  }
  return refused(problem);
}

/** Accept only a strict interpretation identical to every shared-reader cell. */
function delimitedProblem(text, parsed) {
  const normalized = text.replace(/[“”„‟]/g, '"');
  const candidates = normalized === text ? [text] : [text, normalized];
  let problem;
  let quoteProblem;
  for (const candidate of candidates) {
    for (const delimiter of [",", "\t", ";", "|"]) {
      const loose = csvRecords(candidate, delimiter);
      const headers = loose[0]?.cells.map((h) => h.trim()) ?? [];
      const strict = strictRecords(candidate, delimiter);
      quoteProblem ??= strict.error;
      if (!sameCells(headers, parsed.columns)) continue;
      // An unrelated separator must not disguise a ragged comma sheet as a
      // one-column sheet. Multi-column headers identify alternate separators.
      if (headers.length < 2 && delimiter !== ",") continue;
      if (strict.error) {
        problem ??= strict.error;
        continue;
      }
      const records = strict.records.slice(1);
      const ragged = records.find((r) => r.cells.length !== headers.length);
      if (ragged) {
        problem ??= `Line ${ragged.line}: Expected ${headers.length} values, found ${ragged.cells.length}.`;
        continue;
      }
      if (
        records.length === parsed.rows.length &&
        records.every((r, i) => sameCells(r.cells, parsed.rows[i]))
      )
        return null;
      problem ??= "The pasted values cannot be read without losing data.";
    }
  }
  return (
    problem ??
    quoteProblem ??
    "The pasted values cannot be read without losing data."
  );
}

/** True when the first record has a tab outside quotes (smart quotes count). */
function firstRecordHasTab(text) {
  let quoted = false;
  for (let i = 0; i < text.length; i += 1) {
    const ch = text[i];
    if (ch === '"' || ch === "\u201c" || ch === "\u201d") {
      if (quoted && ch === '"' && text[i + 1] === '"') i += 1;
      else quoted = !quoted;
    } else if (!quoted) {
      if (ch === "\t") return true;
      if (ch === "\n" || ch === "\r") return false;
    }
  }
  return false;
}

/** `csv` | `tsv` | `json` | `jsonl` from the first non-blank characters. */
export function pasteFormat(text) {
  const t = String(text ?? "").trimStart();
  if (t.startsWith("[")) return "json";
  if (t.startsWith("{")) {
    try {
      JSON.parse(t);
      return "json";
    } catch {
      return t.split(/\r?\n/).filter((l) => l.trim()).length > 1
        ? "jsonl"
        : "json";
    }
  }
  return firstRecordHasTab(t) ? "tsv" : "csv";
}

/** The complete sheet, or no columns/rows and a diagnostic. */
export function parsePasted(text) {
  const raw = String(text ?? "");
  const source = raw.charCodeAt(0) === 0xfeff ? raw.slice(1) : raw;
  if (!source.trim()) return refused(null);
  const fmt = pasteFormat(source);
  if (fmt === "json") {
    try {
      const value = JSON.parse(source);
      const records = Array.isArray(value)
        ? value
        : Array.isArray(value?.rows)
          ? value.rows
          : [value];
      const bad = records.findIndex((record) => !objectRecord(record));
      if (bad !== -1)
        return refused(`Record ${bad + 1}: Expected a JSON object.`);
    } catch (e) {
      return refused(`Not valid JSON: ${e.message}`);
    }
  }
  const parsed = fmt === "tsv" ? parseTsv(source) : parseImport(source, fmt);
  if (parsed.error) return refused(parsed.error);
  const headers = parsed.columns.map((h) => String(h ?? "").trim());
  const seen = new Map();
  for (let i = 0; i < headers.length; i += 1) {
    const name = headers[i];
    if (!name) return refused(`Column ${i + 1} needs a name.`);
    const key = norm(name);
    if (seen.has(key))
      return refused(
        `Column ${i + 1} "${name}" repeats column ${seen.get(key) + 1}. Rename one before pasting.`,
      );
    seen.set(key, i);
  }
  if (fmt === "csv") {
    const problem = delimitedProblem(source, parsed);
    if (problem) return refused(problem);
  }
  if (parsed.errors?.length) {
    const { line, message } = parsed.errors[0];
    return refused(`Line ${line}: ${message}`);
  }
  if (parsed.problem) return refused(parsed.problem);
  return { columns: headers, rows: parsed.rows, error: null };
}

/** Map the validated sheet onto existing columns by name. */
export function pastedRows(text, columns = []) {
  const parsed = parsePasted(text);
  if (parsed.error)
    return { rows: [], matched: [], ignored: [], error: parsed.error };
  const byName = new Map(
    (columns ?? []).map((c) => [norm(c.name ?? c.headerName), c]),
  );
  const target = parsed.columns.map((h) => byName.get(norm(h)) ?? null);
  const matched = parsed.columns.filter((_, i) => target[i]);
  const ignored = parsed.columns.filter((h, i) => !target[i] && h);
  const rows = parsed.rows.map((cells) =>
    Object.fromEntries(
      target.flatMap((col, i) =>
        col ? [[col.id ?? col.field, cells[i] ?? ""]] : [],
      ),
    ),
  );
  return { rows, matched, ignored, error: null };
}
