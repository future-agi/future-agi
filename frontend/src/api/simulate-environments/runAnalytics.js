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

const EXPORT_FORMAT_META = {
  csv: {
    ext: "csv",
    contentType: "text/csv; charset=utf-8",
  },
  rlds_jsonl: {
    ext: "rlds.jsonl",
    contentType: "application/x-ndjson; charset=utf-8",
  },
  sft_jsonl: {
    ext: "sft.jsonl",
    contentType: "application/x-ndjson; charset=utf-8",
  },
};

function resolveExportFormat(format) {
  if (format == null || format === "") return "csv";
  const normalized = String(format).trim().toLowerCase();
  if (!(normalized in EXPORT_FORMAT_META)) {
    throw new Error(`Unsupported run export format: ${format}`);
  }
  return normalized;
}

/**
 * The export's body from the table's query: its search and filters. The export
 * has no scenario result filter, so the Failed and Flaky chips are left out.
 * When `options` is passed, includes `format` and `include_unmeasured`.
 * @param {{ search?: string, filters?: Object }} [query]
 * @param {{ format?: "csv"|"rlds_jsonl"|"sft_jsonl", includeUnmeasured?: boolean, include_unmeasured?: boolean }} [options]
 */
export function exportBody({ search = "", filters = {} } = {}, options) {
  const { scenario_result: _result, ...callFilters } = filters;
  const body = { search, filters: callFilters };
  if (options && typeof options === "object") {
    body.format = resolveExportFormat(options.format);
    body.include_unmeasured = Boolean(
      options.includeUnmeasured ?? options.include_unmeasured ?? false,
    );
  }
  return body;
}

async function readExportErrorPayload(data) {
  if (typeof Blob !== "undefined" && data instanceof Blob) {
    try {
      const raw =
        typeof data.text === "function"
          ? await data.text()
          : await new Promise((resolve, reject) => {
              const reader = new FileReader();
              reader.onload = () => resolve(String(reader.result ?? ""));
              reader.onerror = () => reject(reader.error);
              reader.readAsText(data);
            });
      const parsed = JSON.parse(raw);
      return parsed && typeof parsed === "object" ? parsed : null;
    } catch {
      return null;
    }
  }
  return data && typeof data === "object" ? data : null;
}

export async function exportRunResults(executionId, query, options = {}) {
  const format = resolveExportFormat(options?.format);
  const includeUnmeasured = Boolean(
    options?.includeUnmeasured ?? options?.include_unmeasured ?? false,
  );
  const meta = EXPORT_FORMAT_META[format];
  // Resolve non-auth 4xx Blob responses here so the shared axios error
  // interceptor does not spread a Blob into `{}` and drop the JSON message.
  const response = await axios.post(
    endpoints.runResultsV3.export(executionId),
    exportBody(query ?? {}, { format, includeUnmeasured }),
    {
      responseType: "blob",
      validateStatus: (status) =>
        (status >= 200 && status < 300) ||
        (status >= 400 && status < 500 && status !== 401 && status !== 403),
    },
  );
  if (typeof response?.status === "number" && response.status >= 400) {
    const parsed = await readExportErrorPayload(response.data);
    const serverMessage =
      parsed?.detail || parsed?.message || parsed?.error || "";
    const trimmed =
      typeof serverMessage === "string" ? serverMessage.trim() : "";
    const exportError = new Error(
      trimmed || `Request failed with status code ${response.status}`,
    );
    exportError.statusCode = response.status;
    if (trimmed) {
      exportError.detail = trimmed;
    }
    exportError.response = response;
    throw exportError;
  }
  const disposition = response.headers?.["content-disposition"] || "";
  const filename =
    disposition.match(/filename="?([^";]+)"?/i)?.[1] ||
    `simulation-run-${executionId}.${meta.ext}`;
  const blob =
    response.data instanceof Blob
      ? response.data
      : new Blob([response.data ?? ""], { type: meta.contentType });
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  document.body.appendChild(link);
  link.click();
  link.remove();
  URL.revokeObjectURL(url);
}
