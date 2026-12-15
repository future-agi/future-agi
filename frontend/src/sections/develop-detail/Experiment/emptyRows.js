// The New experiment drawer warns when every chosen row is empty: each run
// would get blank input for every row.

const cellValue = (row, columnId) => {
  const c = row?.[columnId];
  if (c && typeof c === "object" && "cell_value" in c) return c.cell_value;
  return c;
};
const isBlank = (v) =>
  v === null ||
  v === undefined ||
  (typeof v === "string" && !v.trim()) ||
  (Array.isArray(v) && !v.length);

/**
 * True only when it is known that every chosen row has no value in any of
 * `columns` (the dataset's own columns): from the loaded rows when all of
 * them are loaded, else from each column's stats when the whole dataset is
 * chosen. Anything partial or unknown is false (nothing is claimed).
 */
export function allChosenRowsEmpty({
  columns,
  rows,
  total,
  wholeDataset = true,
}) {
  const cols = (columns ?? []).filter((c) => c?.id);
  if (!cols.length) return false;
  const n = Number(total);
  const list = Array.isArray(rows) ? rows : [];
  if (list.length && Number.isFinite(n) && n > 0 && list.length >= n)
    return list.every((r) => cols.every((c) => isBlank(cellValue(r, c.id))));
  if (!wholeDataset) return false;
  return cols.every((c) => {
    const t = Number(c.stats?.total);
    const e = Number(c.stats?.empty_count);
    return Number.isFinite(t) && t > 0 && Number.isFinite(e) && e >= t;
  });
}

/** The warning line: `All 20 rows are empty, …`. */
export const emptyRowsLine = (count) => {
  const n = Number(count);
  const head =
    n === 1
      ? "The 1 chosen row is empty"
      : Number.isFinite(n) && n > 1
        ? `All ${n.toLocaleString("en-US")} chosen rows are empty`
        : "Every chosen row is empty";
  return `${head}, so every run would get blank input. Fill in the rows on the Data tab first.`;
};
