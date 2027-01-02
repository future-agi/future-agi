// IT-R3 G5 P4: map a pasted sheet's headers onto a dataset — each header →
// an existing column, a metadata key, a new column, or Skip — guessed by
// name and meaning. Pure.
import { INPUT_SYNONYMS } from "src/sections/common/RunSources/runOnRows";
import {
  enforceModeOf,
  validateRow,
} from "src/sections/common/Values/schemaValidate";
import { applyTransforms } from "src/sections/common/Values/transforms";

export const CREATE = "__create__";
export const SKIP = "__skip__";
export const META_PREFIX = "metadata.";

const norm = (s) =>
  String(s ?? "")
    .trim()
    .replace(/([a-z0-9])([A-Z])/g, "$1_$2")
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "_")
    .replace(/^_+|_+$/g, "");

const INPUT_WORDS = new Set([
  ...INPUT_SYNONYMS,
  "user_request",
  "request",
  "user_input",
  "customer_question",
  "ask",
]);
const EXPECTED_WORDS = new Set([
  "answer",
  "expected",
  "expected_answer",
  "expected_output",
  "expected_reply",
  "expected_response",
  "reference",
  "ground_truth",
  "ideal",
  "ideal_answer",
  "reply",
  "response",
  "target",
  "gold",
]);
const META_WORDS = new Set([
  "category",
  "tag",
  "tags",
  "intent",
  "topic",
  "label",
  "source",
  "tier",
  "notes",
  "note",
  "priority",
  "language",
  "locale",
  "channel",
]);

const roleOf = (c) => String(c?.role ?? c?.column_role ?? "").toLowerCase();
const nameOf = (c) => c?.name ?? c?.headerName ?? "";
const idOf = (c) => c?.id ?? c?.field;

/**
 * The guessed target of one header: a column id, `metadata.<key>`, CREATE.
 * Same name first, then meaning (question → the input column, answer → the
 * expected column, category → metadata.category).
 */
export function guessTarget(header, columns = []) {
  const h = norm(header);
  if (!h) return SKIP;
  const same = columns.find((c) => norm(nameOf(c)) === h);
  if (same) return idOf(same);
  if (INPUT_WORDS.has(h)) {
    const col =
      columns.find((c) => roleOf(c) === "input") ??
      columns.find((c) => INPUT_WORDS.has(norm(nameOf(c))));
    if (col) return idOf(col);
  }
  if (EXPECTED_WORDS.has(h)) {
    const col =
      columns.find((c) => roleOf(c) === "expected") ??
      columns.find((c) => EXPECTED_WORDS.has(norm(nameOf(c))));
    if (col) return idOf(col);
  }
  if (META_WORDS.has(h)) return `${META_PREFIX}${h}`;
  return CREATE;
}

/**
 * Header → target for every header; a column is used once (a second header
 * that guesses the same column becomes Create column). When nothing
 * matches, every header defaults to Create column. Unsupported metadata
 * targets also default to Create column.
 */
export function defaultMapping(
  headers = [],
  columns = [],
  { allowMetadata = true } = {},
) {
  const used = new Set();
  const out = Object.create(null);
  headers.forEach((h) => {
    let t = guessTarget(h, columns);
    if (!allowMetadata && String(t).startsWith(META_PREFIX)) t = CREATE;
    if (t !== CREATE && t !== SKIP && !String(t).startsWith(META_PREFIX)) {
      if (used.has(t)) t = CREATE;
      else used.add(t);
    }
    out[h] = t;
  });
  return out;
}

/**
 * Refuse ambiguous or stale destinations before creating columns or rows.
 * `created` holds the names this paste already created, so a retry after a
 * failed row write reuses them instead of reporting them as existing.
 */
export function mappingProblem(
  headers = [],
  mapping = {},
  columns = [],
  created = new Map(),
) {
  const used = new Map();
  for (const h of headers) {
    const t = Object.hasOwn(mapping, h) ? mapping[h] : SKIP;
    if (t === SKIP) continue;
    // The creation endpoint trims input, then compares names exactly. Fuzzy
    // normalization is for suggestions, not destination identity.
    // An empty header is created as "column", as the paste dialog does.
    const createdName = String(h).trim() || "column";
    if (t === CREATE) {
      if (
        !created.has(createdName) &&
        columns.some((c) => nameOf(c) === createdName)
      )
        return `Column "${h}" already exists. Select it or Skip.`;
    } else if (
      !String(t).startsWith(META_PREFIX) &&
      !columns.some((c) => idOf(c) === t)
    ) {
      return `The column selected for "${h}" is no longer available. Select a column or Skip.`;
    }
    const destination = t === CREATE ? `new:${createdName}` : `target:${t}`;
    if (used.has(destination))
      return `"${used.get(destination)}" and "${h}" use the same column or metadata key. Select a different target or Skip.`;
    used.set(destination, h);
  }
  return null;
}

/** `{fills: [names], metadata: [keys], create: [headers], skip: [headers]}`. */
export function mappingSummary(headers = [], mapping = {}, columns = []) {
  const name = (id) => nameOf(columns.find((c) => idOf(c) === id)) || id;
  const out = { fills: [], metadata: [], create: [], skip: [] };
  headers.forEach((h) => {
    const t = Object.hasOwn(mapping, h) ? mapping[h] : SKIP;
    if (t === SKIP) out.skip.push(h);
    else if (t === CREATE) out.create.push(h);
    else if (String(t).startsWith(META_PREFIX))
      out.metadata.push(String(t).slice(META_PREFIX.length));
    else out.fills.push(name(t));
  });
  return out;
}

/**
 * Rows as change-set `add_row` parts: `{cells: {[colId]: v}, metadata}`.
 * `createdIds` maps a header to the id of the column created for it.
 */
export function mappedRows(
  rows = [],
  headers = [],
  mapping = {},
  createdIds = {},
) {
  return rows.map((cells) => {
    const out = { cells: {}, metadata: {} };
    headers.forEach((h, i) => {
      const t = Object.hasOwn(mapping, h) ? mapping[h] : SKIP;
      const v = cells?.[i] ?? "";
      if (t === SKIP) return;
      if (t === CREATE) {
        if (Object.hasOwn(createdIds, h)) out.cells[createdIds[h]] = v;
        return;
      }
      if (String(t).startsWith(META_PREFIX)) {
        if (v !== "") out.metadata[String(t).slice(META_PREFIX.length)] = v;
        return;
      }
      out.cells[t] = v;
    });
    return out;
  });
}

const plural = (n, one, many = `${one}s`) =>
  `${n.toLocaleString("en-US")} ${n === 1 ? one : many}`;

/** `Add 2 rows · 3 new columns` (the button states the result). */
export function addLabel(n, summary) {
  const parts = [`Add ${plural(n, "row")}`];
  if (summary?.create?.length)
    parts.push(plural(summary.create.length, "new column"));
  return parts.join(" · ");
}

/** Why Add is off (null when it can run). */
export function blockedReason({ text, error, n, summary }) {
  if (!String(text ?? "").trim()) return "Paste rows first";
  if (error) return error;
  if (!n) return "No rows under the header line";
  const used =
    (summary?.fills?.length ?? 0) +
    (summary?.metadata?.length ?? 0) +
    (summary?.create?.length ?? 0);
  if (!used)
    return "Every column is set to Skip. Pick a column for at least one.";
  return null;
}

const JSON_TYPES = new Set([
  "json",
  "conversation",
  "checks",
  "trace",
  "array",
]);
const NUMBER_TYPES = new Set(["float", "integer"]);
const BOOLEAN_TYPES = new Set(["boolean", "bool"]);

const TRUE_BOOLS = new Set(["true", "1", "yes", "passed"]);
const FALSE_BOOLS = new Set(["false", "0", "no", "failed"]);

/**
 * First column-type mismatch across mapped pasted rows (e.g. `"abc"` pasted
 * into an `integer` column), or null when every non-empty value fits its
 * destination column type. Empty cells are always allowed.
 */
export function columnTypeProblem(rows = [], columns = []) {
  const byId = new Map(
    (columns ?? []).map((c) => [
      idOf(c),
      {
        name: nameOf(c),
        dataType: String(c?.data_type ?? c?.dataType ?? "").toLowerCase(),
      },
    ]),
  );
  for (let i = 0; i < rows.length; i += 1) {
    const cells = rows[i]?.cells ?? {};
    for (const [colId, raw] of Object.entries(cells)) {
      const col = byId.get(colId);
      if (!col || !col.dataType) continue;
      if (raw == null) continue;
      const str = typeof raw === "string" ? raw.trim() : raw;
      if (str === "") continue;
      const rowNo = i + 1;
      if (col.dataType === "integer") {
        const valid =
          typeof str === "number"
            ? Number.isInteger(str)
            : typeof str === "string" && /^[+-]?\d+$/.test(str);
        if (!valid) {
          return `Row ${rowNo}, column "${col.name}": expected a whole number (got "${String(raw).slice(0, 32)}").`;
        }
      } else if (col.dataType === "float") {
        const num = typeof str === "number" ? str : Number(str);
        if (typeof str === "boolean" || !Number.isFinite(num)) {
          return `Row ${rowNo}, column "${col.name}": expected a number (got "${String(raw).slice(0, 32)}").`;
        }
      } else if (BOOLEAN_TYPES.has(col.dataType)) {
        const lower = String(str).toLowerCase();
        if (
          typeof str !== "boolean" &&
          !TRUE_BOOLS.has(lower) &&
          !FALSE_BOOLS.has(lower)
        ) {
          return `Row ${rowNo}, column "${col.name}": expected true or false (got "${String(raw).slice(0, 32)}").`;
        }
      } else if (col.dataType === "array") {
        if (!Array.isArray(raw)) {
          try {
            if (!Array.isArray(JSON.parse(String(str)))) {
              return `Row ${rowNo}, column "${col.name}": expected a JSON array.`;
            }
          } catch {
            return `Row ${rowNo}, column "${col.name}": expected a JSON array.`;
          }
        }
      } else if (col.dataType === "json") {
        if (typeof raw !== "object") {
          try {
            JSON.parse(String(str));
          } catch {
            return `Row ${rowNo}, column "${col.name}": expected valid JSON.`;
          }
        }
      }
    }
  }
  return null;
}

/**
 * W3-2 Reject on paste: indexes of mapped rows that break the dataset's
 * declared schema (the ONE validator), `{index, issues}`; [] unless the
 * schema rejects. Cells are keyed by column id.
 * @param {{cells: object}[]} rows  mappedRows() output
 * @param {{id: string, name: string, data_type?: string}[]} columns
 * @param {{declared?: object, enforce?: string|boolean}|null} schema
 */
export function schemaRejected(rows = [], columns = [], schema = null) {
  if (enforceModeOf(schema) !== "reject" || !schema?.declared) return [];
  const declaredProps = schema.declared?.properties ?? {};
  const cols = columns.map((c) => {
    const dataType = String(c.data_type ?? c.dataType ?? "").toLowerCase();
    const name = nameOf(c);
    const propType = declaredProps[name]?.type;
    const schemaTypes = Array.isArray(propType) ? propType : [propType];
    return {
      id: c.id ?? c.field,
      name,
      json: JSON_TYPES.has(dataType),
      number: NUMBER_TYPES.has(dataType),
      boolean:
        BOOLEAN_TYPES.has(dataType) || schemaTypes.includes("boolean"),
    };
  });
  const out = [];
  rows.forEach((r, index) => {
    const byName = {};
    cols.forEach((c) => {
      if (c.id in (r.cells ?? {})) byName[c.name] = r.cells[c.id];
    });
    const { issues } = validateRow(byName, schema.declared, {
      columns: cols.filter((c) => c.name in byName),
    });
    if (issues.length) out.push({ index, issues });
  });
  return out;
}

/**
 * W3-4: pasted rows after the dataset's transformations (cells by column
 * id) and the notes (`Removed 1 system message (conversation)`).
 */
export function transformRows(rows = [], columns = [], schema = null) {
  if (!schema?.transforms?.length) return { rows, notes: [] };
  const nameOf = new Map(columns.map((c) => [c.id ?? c.field, nameOf2(c)]));
  const idOf = new Map(columns.map((c) => [nameOf2(c), c.id ?? c.field]));
  const notes = [];
  const out = rows.map((r) => {
    const byName = {};
    Object.entries(r.cells ?? {}).forEach(([id, v]) => {
      byName[nameOf.get(id) ?? id] = v;
    });
    const t = applyTransforms(byName, schema);
    notes.push(...t.notes);
    const cells = {};
    Object.entries(t.cells).forEach(([name, v]) => {
      cells[idOf.get(name) ?? name] = v;
    });
    return { ...r, cells };
  });
  return { rows: out, notes };
}
const nameOf2 = (c) => c?.name ?? c?.headerName ?? "";
