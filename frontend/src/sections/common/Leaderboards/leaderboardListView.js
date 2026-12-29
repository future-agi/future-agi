// The Leaderboards list's Filter, Group by and View (the Datasets list's
// toolbar, IN12 step 12): the fields a board row answers, their value menus
// with counts, the filter applied in the page (the list read is one
// workspace-wide call), the Dataset grouping, and the column catalog the
// View menu toggles. Pure: no React, no fetch.
import { metricTitle, UNKNOWN_EVALUATOR } from "./metricDisplay";

export const LEADERBOARD_LIST_SURFACE = "leaderboardList";

/** The table's columns, in order; Name always shows, ⋮ is not listed. */
export const LEADERBOARD_LIST_COLUMNS = Object.freeze([
  { id: "name", label: "Name", locked: true },
  { id: "leader", label: "Leader" },
  { id: "evals", label: "Evals" },
  { id: "datasets", label: "Datasets" },
  { id: "runs", label: "Runs" },
  { id: "updated", label: "Updated" },
]);

export const ACCESS_FIELD = "access";
export const HAS_HIDDEN = "hidden";
const ACCESS_LABELS = Object.freeze({
  [HAS_HIDDEN]: "Has datasets you can't open",
  open: "Every dataset opens",
});

/** The fields Filter leaderboards offers. */
export const LEADERBOARD_FILTER_FIELDS = Object.freeze([
  { id: "dataset", label: "Dataset", type: "categorical", multi: true },
  { id: "evaluator", label: "Evaluator", type: "categorical", multi: true },
  { id: ACCESS_FIELD, label: "Access", type: "categorical" },
]);

export const LEADERBOARD_GROUP_OPTIONS = Object.freeze([
  { id: "", label: "None" },
  { id: "dataset", label: "Dataset" },
]);

const evalNames = (board) =>
  (board.columns ?? board.definition?.columns ?? [])
    .map((c) => metricTitle(c))
    .filter((t) => t && t !== UNKNOWN_EVALUATOR);

/** The values a field holds on one board (ids for datasets). */
export function valuesOf(board, fieldId) {
  if (fieldId === "dataset") return (board.datasets ?? []).map((d) => d.id);
  if (fieldId === "evaluator") return evalNames(board);
  if (fieldId === ACCESS_FIELD)
    return [(board.unavailable_dataset_count ?? 0) > 0 ? HAS_HIDDEN : "open"];
  return [];
}

/** Value menus with counts: `{dataset: [{value, label, count}], ...}`. */
export function leaderboardFacets(boards) {
  const tally = (fieldId, labelOf) => {
    const seen = new Map();
    (boards ?? []).forEach((b) => {
      new Set(valuesOf(b, fieldId)).forEach((v) => {
        const prev = seen.get(v);
        seen.set(v, {
          value: v,
          label: labelOf(b, v),
          count: (prev?.count ?? 0) + 1,
        });
      });
    });
    return [...seen.values()].sort((a, b) =>
      String(a.label).localeCompare(String(b.label)),
    );
  };
  return {
    dataset: tally(
      "dataset",
      (b, id) => (b.datasets ?? []).find((d) => d.id === id)?.name ?? id,
    ),
    evaluator: tally("evaluator", (_b, name) => name),
    [ACCESS_FIELD]: tally(ACCESS_FIELD, (_b, v) => ACCESS_LABELS[v]),
  };
}

const asList = (v) => (Array.isArray(v) ? v : v == null ? [] : [v]);

function matches(board, cond) {
  const { filter_op: op, filter_value: value } = cond.filter_config ?? {};
  const have = valuesOf(board, cond.column_id).map(String);
  const want = asList(value).map(String);
  if (op === "in") return want.some((v) => have.includes(v));
  if (op === "not_in") return !want.some((v) => have.includes(v));
  if (op === "is_null") return !have.length;
  if (op === "is_not_null") return have.length > 0;
  return true;
}

/** The boards every complete condition keeps (conditions are AND). */
export function filterBoards(boards, filters) {
  const list = (filters ?? []).filter((c) => c?.filter_config?.filter_op);
  if (!list.length) return boards ?? [];
  return (boards ?? []).filter((b) => list.every((c) => matches(b, c)));
}

/**
 * Boards under one heading per dataset (a board on two datasets shows under
 * both), named groups first by name, then `No dataset you can open`.
 */
export function groupBoards(boards, group) {
  if (group !== "dataset") return [{ key: "", label: "", boards }];
  const byId = new Map();
  const none = [];
  boards.forEach((b) => {
    const ds = b.datasets ?? [];
    if (!ds.length) none.push(b);
    ds.forEach((d) => {
      const g = byId.get(d.id) ?? { key: d.id, label: d.name, boards: [] };
      g.boards.push(b);
      byId.set(d.id, g);
    });
  });
  const groups = [...byId.values()].sort((a, b) =>
    String(a.label).localeCompare(String(b.label)),
  );
  if (none.length)
    groups.push({
      key: "__none",
      label: "No dataset you can open",
      boards: none,
    });
  return groups;
}
