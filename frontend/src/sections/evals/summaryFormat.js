import { format } from "date-fns";
import { formatUsdCost } from "src/utils/format-usd-cost";

// One format for the cost, date and empty states every eval summary prints
// (usage list, usage tab, logs, agreement cost lines). Pure.

/** The missing-value glyph: a missing cost or date reads this, never "-" / "–" / "". */
export const EVAL_EMPTY = "—";

/** A zero cost is `$0.00` (a real zero), a missing one is the dash. */
export const evalCostText = (usd) => formatUsdCost(usd, EVAL_EMPTY);

const toDate = (v) => {
  if (v == null || v === "") return null;
  const d = new Date(v);
  return Number.isNaN(d.getTime()) ? null : d;
};

/** `Mar 7, 2026` */
export const evalDateText = (v) => {
  const d = toDate(v);
  return d ? format(d, "MMM d, yyyy") : EVAL_EMPTY;
};

/** `Mar 7, 2026, 3:08 PM` */
export const evalDateTimeText = (v) => {
  const d = toDate(v);
  return d ? format(d, "MMM d, yyyy, h:mm a") : EVAL_EMPTY;
};

/** What an eval chart with no points says. */
export const EVAL_CHART_EMPTY_TEXT = "No data to show for selected period";
