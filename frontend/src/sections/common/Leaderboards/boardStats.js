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

/** The rank of `value` on one metric among `values` (ties share a rank). */
export function rankOnMetric(def, value, values) {
  if (!isNum(value)) return null;
  const lowerBetter = def?.higher_is_better === false;
  return 1 + values.filter((v) => (lowerBetter ? v < value : v > value)).length;
}
