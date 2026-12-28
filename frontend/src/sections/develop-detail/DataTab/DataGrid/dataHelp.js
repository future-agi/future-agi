// The Data tab's help copy (SVP-4.2). Pure; tested. ONE source: the grid
// footer (one view, A1-09) builds its line from `dataHelpText()`.
import { fmtCount } from "src/sections/common/format/fmt";
import { isSurfaceShown } from "src/launch/launchSwitch";
import { isEmptyValue } from "../DatapointDrawerV2/rowModel";

const has = (cols, role) =>
  (cols ?? []).some((c) => c?.role === role && c?.is_visible !== false);

const wordOf = (kind) =>
  kind === "task_suite"
    ? "task"
    : kind === "conversations"
      ? "conversation"
      : "row";

/**
 * `30 tasks. Each has an input, an expected result and a start state.`
 * `248 rows. Each has an input and an expected result.`
 * Also the parts the footer joins: `count` (`30 tasks`) and `each`
 * (`each has an input, an expected result and a start state`).
 */
/**
 * How many rows have no value in the first visible column of `role`, from
 * real data: the column's `stats.empty_count` when the table sends it, else
 * the loaded saved `rows` (cell `cell_value`, with pending cell edits from
 * `edits` applied), plus pending new rows from their cells. With neither
 * stats nor rows (older callers) saved rows count as filled.
 * `known` is false when only part of the rows is loaded and none of them is
 * empty: then nothing is claimed either way. `atLeast` marks a count from a
 * partial load.
 * @returns {{column: string, missing: number, pending: number,
 *   known: boolean, atLeast: boolean, all: boolean}|null}
 */
export function roleGap(
  columns,
  role,
  { rows, rowsTotal, pendingRows = [], edits = [] } = {},
) {
  const col = (columns ?? []).find(
    (c) => c?.role === role && c?.is_visible !== false,
  );
  if (!col) return null;
  const pending = (pendingRows ?? []).filter((r) => {
    const v = r?.cells?.[col.id];
    return v == null || v === "";
  }).length;
  const stat = Number(col.stats?.empty_count);
  let saved = 0;
  let known = true;
  let atLeast = false;
  let all = false;
  if (col.stats?.empty_count != null && Number.isFinite(stat)) {
    saved = Math.max(0, stat);
    const total = Number(col.stats?.total);
    all = Number.isFinite(total) && total > 0 && saved >= total;
  } else if (Array.isArray(rows)) {
    const edited = new Map();
    (edits ?? []).forEach((o) => {
      if (o?.op === "update_cell" && o.column_id === col.id)
        edited.set(o.row_id, o.value);
    });
    saved = rows.filter((r) => {
      const v = edited.has(r?.row_id)
        ? edited.get(r.row_id)
        : r?.[col.id]?.cell_value;
      return isEmptyValue(v);
    }).length;
    const complete =
      rowsTotal != null &&
      Number.isFinite(Number(rowsTotal)) &&
      rows.length >= Number(rowsTotal);
    atLeast = !complete && saved > 0;
    known = complete || saved > 0;
    all = complete && rows.length > 0 && saved >= rows.length;
  }
  return {
    column: col.name,
    missing: saved + pending,
    pending,
    known,
    atLeast,
    all: all && pending === (pendingRows ?? []).length,
  };
}

/** `3 rows (1 new) have no expected_reply`, `all 3 rows have no answer`. */
function gapLine(gap, word) {
  if (!gap?.missing) return null;
  if (gap.all && gap.missing > 1)
    return `all ${fmtCount(gap.missing, word)} have no ${gap.column}`;
  const n = `${gap.atLeast ? "at least " : ""}${fmtCount(gap.missing, word)}`;
  const isOne = gap.missing === 1 && !gap.atLeast;
  return `${n}${gap.pending ? ` (${fmtCount(gap.pending)} new)` : ""} ${isOne ? "has" : "have"} no ${gap.column}`;
}

/**
 * The expected column a row dataset is judged against (the first visible
 * one) and how many rows have no value there: saved rows from its
 * `stats.empty_count`, pending new rows from their cells (options-truth L3
 * G7 W7: never "each has an expected result" when some do not).
 * @returns {{column: string, missing: number, pending: number}|null}
 */
export function missingExpected(columns, pendingRows = []) {
  const gap = roleGap(columns, "expected", { pendingRows });
  return (
    gap && { column: gap.column, missing: gap.missing, pending: gap.pending }
  );
}

export function dataHelpText({
  kind,
  total,
  columns,
  failedRows,
  pendingRows = [],
  rows,
  rowsTotal,
  edits = [],
} = {}) {
  const word = wordOf(kind);
  const parts = [];
  const read = { rows, rowsTotal, pendingRows, edits };
  const suite = kind === "task_suite";
  const inputGap = suite ? null : roleGap(columns, "input", read);
  const gap = suite ? null : roleGap(columns, "expected", read);
  // A role is claimed for every row only when the data shows it.
  const filled = (g) => !g || (g.known && !g.missing);
  if (suite || (has(columns, "input") && filled(inputGap)))
    parts.push("an input");
  if (suite || (has(columns, "expected") && filled(gap)))
    parts.push("an expected result");
  if (suite) parts.push("a start state");
  const marked = has(columns, "input") || has(columns, "expected");
  // L6 launch switch: no run hint while New experiment (and the column
  // role controls it points at) are hidden.
  const runHint = isSurfaceShown("exp.new")
    ? "Mark an expected column to compare answers with it"
    : null;
  const eachText = parts.length
    ? `Each has ${parts.length > 1 ? `${parts.slice(0, -1).join(", ")} and ${parts.at(-1)}` : parts[0]}`
    : marked
      ? null
      : runHint;
  // Rows (saved and new) without an input or expected value are counted,
  // by column name.
  const gapText =
    [gapLine(inputGap, word), gapLine(gap, word)].filter(Boolean).join(" · ") ||
    null;
  const each =
    total || pendingRows.length
      ? parts.length
        ? [eachText, gapText].filter(Boolean).join(" · ")
        : gapText ?? eachText
      : "Add your first row to start";
  const count = fmtCount(total ?? 0, word);
  return {
    lead: each
      ? `${count}. ${each.charAt(0).toUpperCase()}${each.slice(1)}.`
      : `${count}.`,
    count,
    each: each ? each.charAt(0).toLowerCase() + each.slice(1) : "",
    failed: failedRows ? failedRows : null,
  };
}

/**
 * The grid footer (A1-09): the help line folded into the status bar, no
 * extra row above the grid.
 *   `30 tasks · each has an input, an expected result and a start state ·
 *    3 fail at least one check · v2`
 * Filtered → `12 of 30 tasks (filtered)`; pending rows → `+ 2 new, unsaved`;
 * a selection → `3 selected`; no failures → the failed part is dropped.
 *
 * @returns {{count: string, each: string, failed: number|null,
 *   selected: string|null, version: string|null}}
 */
export function dataFooterParts({
  kind,
  total,
  // How many rows there will be, while more are on their way; else null.
  expected = null,
  shown,
  columns,
  failedRows,
  selected,
  version,
  added = 0,
  pendingRows = [],
  rows,
  rowsTotal,
  edits = [],
} = {}) {
  const help = dataHelpText({
    kind,
    total,
    columns,
    failedRows,
    pendingRows,
    rows,
    rowsTotal,
    edits,
  });
  const filtered = shown != null && total != null && shown !== total;
  let count = filtered
    ? `${fmtCount(shown)} of ${fmtCount(total, wordOf(kind))} (filtered)`
    : help.count;
  if (expected > total)
    count += `, still filling (${fmtCount(expected)} expected)`;
  if (added > 0) count += ` + ${fmtCount(added)} new, unsaved`;
  return {
    count,
    each: help.each,
    failed: help.failed,
    selected: selected ? `${fmtCount(selected)} selected` : null,
    version: version != null ? `v${version}` : null,
  };
}

/** The footer as plain text (tests, aria, copy): parts joined by ` · `. */
export function dataFooterText(args) {
  const p = dataFooterParts(args);
  return [
    p.count,
    p.each,
    p.failed ? `${fmtCount(p.failed)} fail at least one check` : null,
    p.selected,
    p.version,
  ]
    .filter(Boolean)
    .join(" · ");
}
