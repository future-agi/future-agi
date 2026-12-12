// Pure CSV file writer with RFC 4180 quoting and OWASP formula-injection guard.
// `columns` = `[{ key, label? }]` (or plain key strings): `key` reads the row
// object, `label` names the column in the header (defaults to `key`).

/** @typedef {{ key: string, label?: string }} ExportColumn */

const asColumns = (columns) =>
  (columns ?? []).map((c) =>
    typeof c === "string"
      ? { key: c, label: c }
      : { key: c.key, label: c.label ?? c.key },
  );

const isBlank = (v) => v === null || v === undefined;

/** A cell as text: objects as JSON, null/undefined as empty. */
export function cellText(value) {
  if (isBlank(value)) return "";
  if (typeof value === "string") return value;
  if (typeof value === "number" || typeof value === "boolean")
    return String(value);
  try {
    return JSON.stringify(value);
  } catch {
    return String(value);
  }
}

// OWASP CSV formula-injection guard: neutralize cells beginning with
// formula triggers (=, +, -, @, \t, \r, including after leading whitespace).
const FORMULA_TRIGGER_RE = /^[\t\r]|^\s*[=+\-@]/;

export function sanitizeCsvFormula(value, text = cellText(value)) {
  if (!text) return text;
  // Pure numeric primitives (e.g. -42, -0.5) are safe numeric literals; string
  // cells starting with formula triggers or leading whitespace + trigger must
  // be neutralized with a leading single quote.
  if (typeof value === "number" && Number.isFinite(value)) return text;
  if (FORMULA_TRIGGER_RE.test(text)) return `'${text}`;
  return text;
}

const csvField = (value) => {
  const s = sanitizeCsvFormula(value, cellText(value));
  return /[",\r\n]/.test(s) || /^\s|\s$/.test(s)
    ? `"${s.replace(/"/g, '""')}"`
    : s;
};

/**
 * RFC 4180 CSV: a header line, then one line per row, CRLF line breaks, a
 * field quoted when it holds a comma, a quote, a line break or edge spaces.
 * @param {object[]} rows
 * @param {(ExportColumn|string)[]} columns
 * @param {{ contextLine?: string }} [opts]
 */
export function toCsv(rows, columns, { contextLine } = {}) {
  const cols = asColumns(columns);
  const lines = [];
  if (contextLine)
    lines.push(`# ${String(contextLine).replace(/[\r\n]+/g, " ")}`);
  lines.push(cols.map((c) => csvField(c.label)).join(","));
  (rows ?? []).forEach((row) =>
    lines.push(cols.map((c) => csvField(row?.[c.key])).join(",")),
  );
  return `${lines.join("\r\n")}\r\n`;
}
