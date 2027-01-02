// How the experiment Summary names runs and evaluations: by the names the
// Data tab shows, never by an internal id.

import { humanMetricName } from "src/sections/common/Leaderboards/metricDisplay";
import { withRecordedTarget } from "src/sections/common/RunSettings/targetLinks";

const ID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
// The trimmed text, or "" for a missing value or one that is only an id.
const shown = (value) => {
  const text = typeof value === "string" ? value.trim() : "";
  return ID.test(text) ? "" : text;
};

/**
 * `Run B-gpt-4o-mini (#2)`: the run's name with its number, as the saved
 * ranking names it. The analysis read labels a run without a number by its
 * id; that id is never shown. A run with neither is `Unnamed run`.
 */
export function summaryRunName(run) {
  const r = withRecordedTarget(run);
  const rawName = shown(r?.name);
  const label = shown(r?.label);
  const target = r?.target ?? {};
  const model =
    target.model ?? r?.config?.model?.id ?? r?.config?.model?.name ?? "";
  const targetName =
    r?.target_type === "prompt" && target.prompt_name
      ? shown(
          [
            target.prompt_name,
            target.prompt_version_name,
            model && `× ${model}`,
          ]
            .filter(Boolean)
            .join(" "),
        )
      : r?.target_type === "agent" && target.graph_name
        ? shown(
            [target.graph_name, target.version_name].filter(Boolean).join(" "),
          )
        : "";
  const modelMatch =
    Boolean(model) &&
    rawName.toLowerCase() === String(model).trim().toLowerCase();
  const name =
    targetName && (!rawName || rawName === label || modelMatch)
      ? targetName
      : rawName || targetName;
  if (name && label && name !== label) return `${name} (${label})`;
  return name || label || "Unnamed run";
}

/** The evaluation's name; a name that is only an id reads `Unnamed evaluation`. */
export function summaryEvaluationName(metric) {
  return humanMetricName(shown(metric?.name)) || "Unnamed evaluation";
}

const idKey = (v) => (v == null || v === "" ? null : String(v));

/** Ranks Choose winner saved from experiment stats (rank 1 wins). */
export function savedRanking(stats) {
  const metadata = stats?.metadata;
  if (!(metadata?.is_winner_chosen || metadata?.isWinnerChosen)) return [];
  return (stats?.table_data || stats?.tableData || [])
    .filter((row) => row?.rank != null && Number.isFinite(Number(row.rank)))
    .map((row, index) => ({
      key: String(row.dataset_id ?? row.datasetId ?? row.run_id ?? index),
      datasetId: row.dataset_id ?? row.datasetId ?? null,
      runId: row.run_id ?? row.runId ?? null,
      isBaseColumn: Boolean(row.is_base_column || row.isBaseColumn),
      rank: Number(row.rank),
      name:
        row.experiment_dataset_name ??
        row.experimentDatasetName ??
        "Unnamed run",
    }))
    .sort((a, b) => a.rank - b.rank);
}

/**
 * Resolve each saved ranking row to its single run by run/variant ID first,
 * dropping only explicit reference base-column rows (matching
 * snapshotDatasetId or base-column flags) while keeping unfetched real
 * variants, and falling back to unique name matching for legacy runs without
 * variant IDs.
 */
export function resolveSavedRanking(
  stats,
  analysisRuns = [],
  catalogRuns = [],
  { snapshotDatasetId = null } = {},
) {
  const raw = savedRanking(stats);
  if (!raw.length) return [];
  const activeRuns = analysisRuns ?? [];
  const allCatalogRuns = catalogRuns ?? [];
  const allKnownRuns = [
    ...activeRuns,
    ...allCatalogRuns.filter(
      (r) => r?.run_id && !activeRuns.some((a) => a.run_id === r.run_id),
    ),
  ];
  const matchById = (row, list) => {
    const runId = idKey(row.runId);
    const datasetId = idKey(row.datasetId);
    if (runId) {
      const byRun = list.find((r) => idKey(r?.run_id) === runId);
      if (byRun) return byRun;
    }
    if (datasetId) {
      const byRunId = list.find((r) => idKey(r?.run_id) === datasetId);
      if (byRunId) return byRunId;
      const byVariant = list.find(
        (r) => idKey(r?.native_variant_id) === datasetId,
      );
      if (byVariant) return byVariant;
    }
    return null;
  };
  const annotated = raw.map((row) => ({
    row,
    activeMatch: matchById(row, activeRuns),
    anyMatch: matchById(row, allKnownRuns),
  }));
  const snapshotKey = idKey(snapshotDatasetId);
  const isReferenceBaseRow = (item) =>
    item.anyMatch == null &&
    (item.row.isBaseColumn ||
      (snapshotKey != null && idKey(item.row.datasetId) === snapshotKey));
  const filtered = annotated.filter((item) => !isReferenceBaseRow(item));
  const droppedNonRun = filtered.length < annotated.length;
  let prevRawRank = null;
  let currentRank = 0;
  return filtered.map((item, idx) => {
    let rank = item.row.rank;
    if (droppedNonRun) {
      if (item.row.rank !== prevRawRank) {
        currentRank = idx + 1;
      }
      rank = currentRank;
    }
    prevRawRank = item.row.rank;
    const matched = item.activeMatch ?? item.anyMatch;
    if (matched) {
      return {
        ...item.row,
        rank,
        displayName: summaryRunName(matched),
      };
    }
    const byName = activeRuns.filter(
      (run) =>
        idKey(run.native_variant_id) == null &&
        run.name === item.row.name &&
        run.label !== run.run_id,
    );
    return {
      ...item.row,
      rank,
      displayName:
        byName.length === 1 ? summaryRunName(byName[0]) : item.row.name,
    };
  });
}
