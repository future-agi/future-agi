// The editor's live line: how many finished runs match the draft and which
// one leads, computed from the dataset-runs the editor already reads, with the
// repo's expression compiler. Pure.
import { filterRuns } from "src/sections/common/filters/runsScope";
import {
  costOf,
  latencyP50,
} from "src/sections/develop-detail/ExperimentTab/leaderboardModel";
import { isFinishedRun, runColumnValue } from "./leaderboardModel";
import { bestDir, formatMetricValue, metricTitle } from "./metricDisplay";

const isNum = (v) => typeof v === "number" && Number.isFinite(v);

/** The value of a run in a ranking metric (evals, cost and latency). */
export function previewValue(run, def) {
  if (!def) return null;
  if (def.key === "ops:cost") return costOf(run);
  if (def.key === "ops:latency") {
    const s = latencyP50(run);
    return isNum(s) ? s * 1000 : null;
  }
  if (def.key === "ops:tokens") return null;
  return runColumnValue(run, def);
}

/**
 * @returns {{error: string} | {matched: number, leader: null | {name: string, text: string, metric: string}}}
 */
export function previewBoard({ runs, filter, rankDef, columns, datasetNames }) {
  const finished = (runs ?? []).filter(isFinishedRun);
  const text = String(filter ?? "").trim();
  let matched = finished;
  if (text) {
    const res = filterRuns(text, finished, {
      metricDefs: columns,
      datasetNames,
      cost: costOf,
      latencyP50: (r) => {
        const s = latencyP50(r);
        return isNum(s) ? s * 1000 : null;
      },
      metricValue: (run, key) => {
        const def = (columns ?? []).find((c) => c.key === key);
        const value = previewValue(run, def);
        return isNum(value)
          ? { value, n: run?.metrics?.aggregates?.[key]?.n ?? null }
          : null;
      },
    });
    if (res.error) return { error: res.error.message };
    matched = res.runs;
  }
  const sign = bestDir(rankDef) === "asc" ? 1 : -1;
  const ranked = matched
    .map((run) => ({ run, value: previewValue(run, rankDef) }))
    .filter((r) => isNum(r.value))
    .sort((a, b) => sign * (a.value - b.value));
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
