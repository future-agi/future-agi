import { fmtTimeRelative } from "src/sections/common/format/fmt";

/**
 * Where a run opens in full: its experiment, else a dataset comparison.
 * `from` (an in-app path) is the page Back returns to.
 */
export const experimentHref = (row, { from } = {}) => {
  const href = row.experiment_id
    ? `/dashboard/develop/experiment/${row.experiment_id}/data?run=${row.run_id}`
    : `/dashboard/develop/${row.dataset_id}/compare/data?runs=${row.run_id}`;
  return from?.startsWith("/dashboard/")
    ? `${href}&from=${encodeURIComponent(from)}`
    : href;
};

/** True for a click that should follow the href (new tab / window gestures). */
export const isModifiedClick = (e) =>
  e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey;

/** onClick for a run link: a plain click opens the drawer, others navigate. */
export const runLinkClick = (onOpenRun, run) => (e) => {
  if (!onOpenRun || isModifiedClick(e)) return;
  e.preventDefault();
  onOpenRun(run);
};

/** "Run 3 · uploaded 2m ago" from the row's label ("#3") and created_at. */
export function runTip(r) {
  const num = String(r.label ?? "").replace(/^#/, "");
  const head = num ? `Run ${num}` : "Run";
  return r.created_at
    ? `${head} · uploaded ${fmtTimeRelative(r.created_at)}`
    : head;
}
