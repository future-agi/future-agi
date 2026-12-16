import { EMPTY } from "../../utils/formatters";

// The text a cell shows when it has nothing to say: zero, the empty mark,
// a share of nothing, no calls, a read that is not available.
const QUIET = new Set([
  "0",
  EMPTY,
  "0%",
  "0.0%",
  "0 ms",
  "No calls",
  "Not available",
  "Not reported",
]);

/**
 * Whether a grid cell (AG Grid cellClassRules params) shows a quiet value,
 * read as the cell shows it: through the column's valueFormatter when it
 * has one.
 */
export function isQuietCell(params) {
  const { value, colDef } = params || {};
  let shown = value;
  if (typeof colDef?.valueFormatter === "function") {
    try {
      shown = colDef.valueFormatter(params);
    } catch {
      shown = value;
    }
  }
  if (shown === null || shown === undefined || shown === "") return false;
  return QUIET.has(String(shown).trim());
}
