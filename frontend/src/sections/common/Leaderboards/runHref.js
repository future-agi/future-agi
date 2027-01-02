import { fmtTimeRelative } from "src/sections/common/format/fmt";

/**
 * Where a run opens in full: its experiment (focused via `baseline=` so the
 * row drawer's `run=` param never alters the page baseline), else a dataset
 * comparison. `from` (an in-app path) is the page Back returns to.
 */
export const experimentHref = (row, { from } = {}) => {
  const href = row.experiment_id
    ? `/dashboard/develop/experiment/${row.experiment_id}/data?baseline=${row.run_id}`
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

/**
 * Whether two leaderboard runs share a comparison destination: either the same
 * experiment or the same dataset (`/dashboard/develop/:dataset/compare/data`).
 * Cross-dataset pairs cannot both load on a single `:dataset` compare route.
 */
export function canCompareRuns(runA, runB) {
  if (!runA?.run_id || !runB?.run_id) return false;
  if (String(runA.run_id) === String(runB.run_id)) return false;
  const sameExperiment =
    Boolean(runA.experiment_id) &&
    Boolean(runB.experiment_id) &&
    String(runA.experiment_id) === String(runB.experiment_id);
  if (sameExperiment) return true;
  return (
    Boolean(runA.dataset_id) &&
    Boolean(runB.dataset_id) &&
    String(runA.dataset_id) === String(runB.dataset_id)
  );
}

/**
 * Build a side-by-side comparison link for two comparable leaderboard runs,
 * preserving both run identities, the selected metric context, and `from`.
 * Returns null when the two runs do not share an experiment or dataset.
 */
export function compareRunsHref(runA, runB, { metric, from } = {}) {
  if (!canCompareRuns(runA, runB)) return null;
  const runIds = [String(runA.run_id), String(runB.run_id)];
  const params = new URLSearchParams();
  params.set("runs", runIds.join(","));
  if (metric) params.set("metric", String(metric));
  if (from?.startsWith("/dashboard/")) {
    params.set("from", from);
  }
  const sameExperiment =
    Boolean(runA.experiment_id) &&
    Boolean(runB.experiment_id) &&
    String(runA.experiment_id) === String(runB.experiment_id);
  if (sameExperiment) {
    return `/dashboard/develop/experiment/${encodeURIComponent(
      runA.experiment_id,
    )}/data?${params.toString()}`;
  }
  return `/dashboard/develop/${encodeURIComponent(
    runA.dataset_id,
  )}/compare/data?${params.toString()}`;
}
