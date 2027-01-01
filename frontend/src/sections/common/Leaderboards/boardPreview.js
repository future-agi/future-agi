// The editor's live line: how many finished runs match the draft and which
// one leads, computed from the dataset-runs the editor already reads, with the
// repo's expression compiler. Pure.
import { filterRuns } from "src/sections/common/filters/runsScope";
import { isFinishedRun } from "./leaderboardModel";
import { bestDir, formatMetricValue, metricTitle } from "./metricDisplay";

const isNum = (v) => typeof v === "number" && Number.isFinite(v);

// Conditions only the saved board can answer: the run list the editor reads
// has no kind, model, creator, tag, dataset version or baseline mark, and it
// sums cost and latency another way than the board. Then there is no line.
const BOARD_ONLY =
  /\b(kind|model|created_by|tags|dataset_version|is_baseline|config_key|cost|cost_usd|latency|latency_p50|tokens|metadata|dataset_metadata)\b/i;

// The run list sends an eval's figure as `metrics[key] = {value, n}`; the
// board's own rows keep theirs under `aggregates` (leaderboard_fields.metric).
const figureOf = (run, key) => {
  const f = run?.metrics?.aggregates?.[key] ?? run?.metrics?.[key];
  const value = f?.avg ?? f?.value;
  return isNum(value) ? { value, n: f.n ?? null } : null;
};

/** The value of a run in a ranking metric; null for cost, latency, tokens. */
export function previewValue(run, def) {
  if (!def || String(def.key).startsWith("ops:")) return null;
  return figureOf(run, def.key)?.value ?? null;
}

/**
 * @returns {null | {error: string} | {matched: number, leader: null | {name: string, text: string, metric: string}}}
 *   null when only the saved board can say
 */
export function previewBoard({ runs, filter, rankDef, columns, datasetNames }) {
  const finished = (runs ?? []).filter(isFinishedRun);
  const text = String(filter ?? "").trim();
  let matched = finished;
  if (text) {
    const res = filterRuns(text, finished, {
      metricDefs: columns,
      datasetNames,
      metricValue: figureOf,
    });
    if (res.error) return { error: res.error.message };
    if (BOARD_ONLY.test(text)) return null;
    matched = res.runs;
  }
  const sign = bestDir(rankDef) === "asc" ? 1 : -1;
  const ranked = matched
    .map((run) => ({ run, value: previewValue(run, rankDef) }))
    .filter((r) => isNum(r.value))
    .sort(
      (a, b) =>
        sign * (a.value - b.value) ||
        // A tie reads as on the board: by dataset, then by run number.
        String(datasetNames?.[a.run.dataset_id] ?? "").localeCompare(
          String(datasetNames?.[b.run.dataset_id] ?? ""),
        ) ||
        String(a.run.label ?? "").localeCompare(
          String(b.run.label ?? ""),
          undefined,
          { numeric: true },
        ),
    );
  const top = ranked[0];
  return {
    matched: matched.length,
    leader: top
      ? {
          name: top.run.name ?? top.run.label ?? "",
          text: formatMetricValue(rankDef, top.value),
          metric: metricTitle(rankDef),
        }
      : null,
  };
}
