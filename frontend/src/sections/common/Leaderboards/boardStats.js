// Per-column facts a board view needs, computed once from rows the board
// already has (no new data): the ranked values, the best one, the usual n.
const isNum = (v) => typeof v === "number" && Number.isFinite(v);

/** The most common value of a list, or null. Ties go to the larger value. */
function mostCommon(list) {
  const counts = new Map();
  list.forEach((x) => counts.set(x, (counts.get(x) ?? 0) + 1));
  let best = null;
  let bestCount = 0;
  counts.forEach((count, x) => {
    if (count > bestCount || (count === bestCount && x > best)) {
      best = x;
      bestCount = count;
    }
  });
  return best;
}

/**
 * @returns {Record<string, {values: number[], commonN: number|null, sameN: boolean}>}
 * `sameN` is true when every ranked cell with an n shares one n.
 */
export function columnStats(columns = [], rows = []) {
  const out = {};
  columns.forEach((c) => {
    const values = rows.map((r) => r.values?.[c.key]).filter(isNum);
    const ns = rows
      .filter((r) => isNum(r.values?.[c.key]))
      .map((r) => r.n?.[c.key])
      .filter((n) => n != null);
    out[c.key] = {
      values,
      commonN: mostCommon(ns),
      sameN: ns.length > 0 && new Set(ns).size === 1,
    };
  });
  return out;
}

/**
 * Canonical tie-ranking algorithm shared by board tables, cards, and the run
 * drawer: standard competition ranking ("1224"), where rank = 1 + count of
 * strictly better finite values. Tied runs receive the identical rank everywhere.
 */
export const TIE_RANKING_ALGORITHM = "competition";

/** Compute competition rank (1 + count of strictly better values) for `value`. */
export function competitionRank(value, values, dir = "desc") {
  if (!isNum(value)) return null;
  const asc = dir === "asc";
  return (
    1 +
    (values ?? []).filter((v) => isNum(v) && (asc ? v < value : v > value))
      .length
  );
}

/**
 * Assign canonical competition ranks to ranked rows using `sort` (or inferred
 * metric direction from `columns`). Preserves row order and keeps rows without
 * a finite value unranked.
 */
export function assignCompetitionRanks(rows, sort, columns = []) {
  const list = rows ?? [];
  const col = sort?.column;
  if (!col || !list.length) return list;
  const colDef = (columns ?? []).find((c) => c?.key === col);
  const dir =
    sort?.dir === "asc" || sort?.dir === "desc"
      ? sort.dir
      : colDef?.higher_is_better === false
        ? "asc"
        : "desc";
  const values = list.map((r) => r?.values?.[col]).filter(isNum);
  if (!values.length) return list;
  return list.map((r) => {
    const v = r?.values?.[col];
    if (!isNum(v)) return r;
    const rank = competitionRank(v, values, dir);
    return r.rank === rank ? r : { ...r, rank };
  });
}

/** The rank of `value` on one metric among `values` (ties share a rank). */
export function rankOnMetric(def, value, values) {
  const dir = def?.higher_is_better === false ? "asc" : "desc";
  return competitionRank(value, values, dir);
}
