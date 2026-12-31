// The editor's "Only include runs where" rows: field / operator / value rows
// that serialise to the one expression language's text (joined with `and`),
// and simple text parsed back into rows. Text the rows cannot reproduce
// exactly stays in query mode, so nothing is ever rewritten behind the user.

const TEXT_OPS = [
  { op: "=", label: "is" },
  { op: "!=", label: "is not" },
  { op: "contains", label: "contains" },
  { op: "not contains", label: "does not contain" },
  { op: "startswith", label: "starts with" },
];
const LIST_OPS = [
  { op: "contains", label: "includes" },
  { op: "not contains", label: "does not include" },
];
const NUMBER_OPS = [
  { op: "=", label: "is" },
  { op: "!=", label: "is not" },
  { op: ">", label: "is more than" },
  { op: ">=", label: "is at least" },
  { op: "<", label: "is less than" },
  { op: "<=", label: "is at most" },
];
const BOOLEAN_OPS = [{ op: "=", label: "is" }];

export const OPERATORS_BY_TYPE = {
  text: TEXT_OPS,
  list: LIST_OPS,
  number: NUMBER_OPS,
  boolean: BOOLEAN_OPS,
};

/** The runs-catalogue fields a row can pick (names are the catalogue's). */
export const FILTER_FIELDS = [
  { name: "name", label: "Run name", type: "text" },
  { name: "experiment", label: "Experiment", type: "text" },
  {
    name: "kind",
    label: "Kind",
    type: "text",
    // The kinds a run is stored with (leaderboard_fields.filter_fields).
    values: ["prompt", "agent", "external", "http"],
  },
  { name: "model", label: "Model", type: "text" },
  { name: "status", label: "Status", type: "text" },
  { name: "created_by", label: "Created by", type: "text" },
  { name: "dataset", label: "Dataset", type: "text" },
  { name: "tags", label: "Tag", type: "list" },
  { name: "dataset_version", label: "Dataset version", type: "number" },
  { name: "cost_usd", label: "Cost per row (USD)", type: "number" },
  { name: "latency_p50", label: "Median latency (ms)", type: "number" },
  {
    name: "is_baseline",
    label: "Is the dataset baseline",
    type: "boolean",
    values: ["true", "false"],
  },
];

export const fieldOf = (name) => FILTER_FIELDS.find((f) => f.name === name);

export const operatorsFor = (field) =>
  OPERATORS_BY_TYPE[fieldOf(field)?.type] ?? [];

const NUMBER = /^-?\d+(\.\d+)?$/;

/** A fresh row. `id` only keys the React list. */
export const newRow = (id, patch = {}) => ({
  id,
  field: "name",
  op: "=",
  value: "",
  ...patch,
});

/** The row's clause, or null while it is not complete. */
export function clauseOf(row) {
  const field = fieldOf(row.field);
  if (!field || !operatorsFor(row.field).some((o) => o.op === row.op))
    return null;
  const raw = String(row.value ?? "");
  if (field.type === "boolean")
    return raw === "true" || raw === "false"
      ? `${field.name} ${row.op} ${raw}`
      : null;
  if (field.type === "number")
    return NUMBER.test(raw.trim())
      ? `${field.name} ${row.op} ${raw.trim()}`
      : null;
  return raw.trim() ? `${field.name} ${row.op} ${JSON.stringify(raw)}` : null;
}

/** The run_filter text of the complete rows, joined with `and`. */
export const serializeRows = (rows) =>
  (rows ?? []).map(clauseOf).filter(Boolean).join(" and ");

/** Split on `and` outside quotes; null when a quote is left open. */
function splitClauses(text) {
  const parts = [];
  let cur = "";
  let quoted = false;
  for (let i = 0; i < text.length; i += 1) {
    const ch = text[i];
    if (quoted) {
      cur += ch;
      if (ch === "\\") {
        cur += text[i + 1] ?? "";
        i += 1;
      } else if (ch === '"') quoted = false;
    } else if (ch === '"') {
      quoted = true;
      cur += ch;
    } else if (/^\s+and\s+/.test(text.slice(i))) {
      parts.push(cur);
      cur = "";
      i += text.slice(i).match(/^\s+and\s+/)[0].length - 1;
    } else cur += ch;
  }
  if (quoted) return null;
  parts.push(cur);
  return parts;
}

const CLAUSE =
  /^([a-z_]+) (=|!=|>=|<=|>|<|not contains|contains|startswith) (.+)$/s;

/**
 * Rows for a run_filter text, or null when the text is anything but simple
 * `field op value and ...` clauses that serialise back to the same text.
 */
export function parseRows(text, makeId = (i) => `row-${i}`) {
  const source = String(text ?? "").trim();
  if (!source) return [];
  const clauses = splitClauses(source);
  if (!clauses) return null;
  const rows = [];
  for (const clause of clauses) {
    const m = CLAUSE.exec(clause);
    if (!m) return null;
    const [, field, op, raw] = m;
    const def = fieldOf(field);
    if (!def || !operatorsFor(field).some((o) => o.op === op)) return null;
    let value;
    if (def.type === "boolean") value = raw;
    else if (def.type === "number") value = raw;
    else {
      try {
        value = JSON.parse(raw);
      } catch {
        return null;
      }
      if (typeof value !== "string") return null;
    }
    rows.push(newRow(makeId(rows.length), { field, op, value }));
  }
  return serializeRows(rows) === source ? rows : null;
}
