import { useQuery } from "@tanstack/react-query";

import axios, { endpoints } from "src/utils/axios";

/**
 * The reliability payload in the shape the run page reads: the scenario counts
 * as `scenario_result_counts` (with the scored ones), and each row's trial
 * calls as `call_ids`, its unscored verdict as `not_evaluated`. Pure.
 * @param {?Object} reliability
 */
export function mapReliability(reliability) {
  if (!reliability) return reliability;
  const counts =
    reliability.scenarios_failed == null
      ? null
      : {
          passed: reliability.consistent_pass ?? 0,
          flaky: reliability.flaky ?? 0,
          failed: reliability.scenarios_failed,
          running: reliability.scenarios_running ?? 0,
          not_scored: reliability.not_scored ?? 0,
        };
  if (counts) counts.scored = counts.passed + counts.flaky + counts.failed;
  return {
    ...reliability,
    scenario_result_counts: counts,
    rows: (reliability.rows ?? []).map((row) => ({
      ...row,
      verdict: row.verdict === "not_scored" ? "not_evaluated" : row.verdict,
      call_ids:
        row.call_ids ??
        (row.trials ?? []).map((trial) => trial.call_execution_id),
    })),
  };
}

export function useRunAnalytics(executionId) {
  return useQuery({
    queryKey: ["simulation-run-analytics-v3", executionId],
    queryFn: () =>
      axios
        .get(endpoints.runResultsV3.analytics(executionId))
        .then((response) =>
          response.data?.reliability
            ? {
                ...response.data,
                reliability: mapReliability(response.data.reliability),
              }
            : response.data,
        ),
    enabled: !!executionId,
    staleTime: 1000 * 60 * 5,
  });
}

// The run header's reliability numbers, without the full analytics payload.
// Keyed under the analytics key so every analytics invalidation refreshes it.
export function useRunReliability(executionId, { enabled = true } = {}) {
  return useQuery({
    queryKey: ["simulation-run-analytics-v3", executionId, "reliability"],
    queryFn: () =>
      axios
        .get(endpoints.runResultsV3.reliability(executionId))
        .then((response) => mapReliability(response.data)),
    enabled: !!executionId && enabled,
    staleTime: 1000 * 60 * 5,
  });
}

/**
 * The export's body from the table's query: its search and filters. The export
 * has no scenario result filter, so the Failed and Flaky chips are left out.
 * @param {{ search?: string, filters?: Object }} [query]
 */
export function exportBody({ search = "", filters = {} } = {}) {
  const { scenario_result: _result, ...callFilters } = filters;
  return { search, filters: callFilters };
}

export async function exportRunResults(executionId, query) {
  const response = await axios.post(
    endpoints.runResultsV3.export(executionId),
    exportBody(query ?? {}),
    { responseType: "blob" },
  );
  const disposition = response.headers?.["content-disposition"] || "";
  const filename =
    disposition.match(/filename="?([^";]+)"?/i)?.[1] ||
    `simulation-run-${executionId}.csv`;
  const url = URL.createObjectURL(response.data);
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  document.body.appendChild(link);
  link.click();
  link.remove();
  URL.revokeObjectURL(url);
}
