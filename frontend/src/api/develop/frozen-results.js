// E753-6: API hooks for immutable frozen experiment results snapshots and
// side-by-side regression diffs.
// Routes are mounted in futureagi/model_hub/urls.py and built here rather than
// through apiPath() (same convention as trace-runs.js).
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { uncontractedApiPath } from "src/api/contracts/api-surface";
import axios from "src/utils/axios";

export const frozenResultsUrl = (experimentId) =>
  uncontractedApiPath(
    "/model-hub/experiments/v2/{experiment_id}/frozen-results/",
    { experiment_id: experimentId },
  );

export const frozenResultDetailUrl = (experimentId, snapshotId) =>
  uncontractedApiPath(
    "/model-hub/experiments/v2/{experiment_id}/frozen-results/{snapshot_id}/",
    { experiment_id: experimentId, snapshot_id: snapshotId },
  );

export const frozenSnapshotsKey = (experimentId) => [
  "experiment",
  "frozen-results",
  experimentId ?? null,
];

export const frozenSnapshotDetailKey = (
  experimentId,
  snapshotId,
  compareRunId = null,
) => [
  "experiment",
  "frozen-results",
  "detail",
  experimentId ?? null,
  snapshotId ?? null,
  compareRunId ?? null,
];

/**
 * Serialize RunResultsView grid rows for a given runId into the canonical
 * freeze payload shape (`{example_id, status, scores}`), or null when empty.
 */
export function serializeResultsRowsForFreeze(rows, runId) {
  if (!Array.isArray(rows) || !rows.length || !runId) return undefined;
  return rows
    .filter((row) => row?.example_id)
    .map((row) => {
      const cell = row.results?.[runId] ?? {};
      const scores = {};
      for (const [metricKey, scoreObj] of Object.entries(cell.scores ?? {})) {
        if (!scoreObj || typeof scoreObj !== "object") continue;
        scores[metricKey] = {
          value: scoreObj.value ?? null,
          passed: typeof scoreObj.passed === "boolean" ? scoreObj.passed : null,
          status: scoreObj.status ?? "assessed",
        };
      }
      return {
        example_id: String(row.example_id),
        status: cell.status ?? "completed",
        scores,
      };
    });
}

export function useFrozenSnapshots(experimentId, { enabled = true } = {}) {
  return useQuery({
    queryKey: frozenSnapshotsKey(experimentId),
    queryFn: async () => {
      const res = await axios.get(frozenResultsUrl(experimentId));
      return res?.data?.result?.snapshots ?? [];
    },
    enabled: Boolean(experimentId) && enabled,
    retry: false,
    meta: { errorHandled: true },
  });
}

export function useFrozenSnapshotDetail(
  experimentId,
  snapshotId,
  { compareRunId = null, noiseThreshold, enabled = true } = {},
) {
  return useQuery({
    queryKey: frozenSnapshotDetailKey(experimentId, snapshotId, compareRunId),
    queryFn: async () => {
      const params = {};
      if (compareRunId) params.compare_run_id = compareRunId;
      if (noiseThreshold != null) params.noise_threshold = noiseThreshold;
      const res = await axios.get(
        frozenResultDetailUrl(experimentId, snapshotId),
        Object.keys(params).length ? { params } : undefined,
      );
      return res?.data?.result ?? null;
    },
    enabled: Boolean(experimentId && snapshotId) && enabled,
    retry: false,
    meta: { errorHandled: true },
  });
}

export function useFreezeResultsMutation(experimentId) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({ runId, label, rows, metrics } = {}) => {
      const body = {};
      if (runId) body.run_id = runId;
      if (label != null && String(label).trim())
        body.label = String(label).trim();
      // A run's rows and metrics are read on the server; the API refuses
      // client rows or metrics next to a run_id, so send them only without one.
      if (!runId && rows !== undefined) body.rows = rows;
      if (!runId && metrics !== undefined) body.metrics = metrics;
      const res = await axios.post(frozenResultsUrl(experimentId), body);
      return res?.data?.result ?? null;
    },
    onSuccess: (created) => {
      if (created) {
        queryClient.setQueryData(frozenSnapshotsKey(experimentId), (prev) => {
          const list = Array.isArray(prev) ? prev : [];
          if (list.some((s) => s.snapshot_id === created.snapshot_id))
            return list;
          return [created, ...list];
        });
      }
      return queryClient.invalidateQueries({
        queryKey: frozenSnapshotsKey(experimentId),
      });
    },
  });
}
