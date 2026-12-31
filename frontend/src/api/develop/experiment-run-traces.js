import { useQuery } from "@tanstack/react-query";
import axiosInstance, { endpoints } from "src/utils/axios";
import * as generatedApi from "src/generated/api-contracts/api";

const hasExperimentRunRead = () =>
  typeof generatedApi.experimentRunRead === "function";

const experimentRunTracesList = (runId, params, options) => {
  if (typeof generatedApi.experimentRunTracesList === "function") {
    return generatedApi.experimentRunTracesList(runId, params, options);
  }
  return axiosInstance.get(endpoints.develop.experimentRuns.traces(runId), {
    ...options,
    params,
  });
};

// One experiment run's traces, joined by run id:
// GET /model-hub/experiment-runs/{run_id}/traces/. An SDK run's traces are
// stored in an Observe project, so the run page finds them by the run id the
// SDK writes on every span, never by project or project version. Optional run
// header metadata is requested only when generatedApi.experimentRunRead is
// provided by the backend contract.

export const experimentRunTraceKeys = {
  run: (runId) => ["experiment-run", runId],
  traces: (runId, limit, offset) => [
    "experiment-run",
    runId,
    "traces",
    limit,
    offset,
  ],
  items: (runId, limit, offset) => [
    "experiment-run",
    runId,
    "items",
    limit,
    offset,
  ],
};

const resultOf = (response) => response?.data?.result ?? null;

export const useExperimentRunHeader = (runId, options = {}) => {
  const { enabled = true, ...restOptions } = options;
  const supported = hasExperimentRunRead();
  return useQuery({
    queryKey: experimentRunTraceKeys.run(runId),
    queryFn: ({ signal }) => generatedApi.experimentRunRead(runId, { signal }),
    select: resultOf,
    enabled: supported && Boolean(runId) && Boolean(enabled),
    ...restOptions,
  });
};

export const useExperimentRunTraces = (
  runId,
  { limit = 50, offset = 0 } = {},
  options = {},
) =>
  useQuery({
    queryKey: experimentRunTraceKeys.traces(runId, limit, offset),
    queryFn: ({ signal }) =>
      experimentRunTracesList(runId, { limit, offset }, { signal }),
    select: resultOf,
    enabled: Boolean(runId),
    ...options,
  });

// The run's recorded answers and scores: GET /model-hub/experiment-runs/{run_id}/items/.
export const useExperimentRunItems = (runId, { limit = 50, offset = 0 } = {}) =>
  useQuery({
    queryKey: experimentRunTraceKeys.items(runId, limit, offset),
    queryFn: ({ signal }) =>
      generatedApi.experimentRunItemsList(
        runId,
        { limit, offset, max_value_bytes: 4096 },
        { signal },
      ),
    select: resultOf,
    enabled: Boolean(runId),
  });

// The header's ordinal, label and app_url are nullable (SRV-4): a run made
// before ordinals, or a deployment with no frontend URL, has none. A "Your
// code" run's generated runner names it with metadata.label, not
// metadata.name, so the label stands in when there is no name.
export const runTitle = (run) => {
  if (!run) return "";
  const name = run?.metadata?.name || run?.metadata?.label;
  const label = run?.label ?? (run?.ordinal ? `#${run.ordinal}` : null);
  return [label, name].filter(Boolean).join(" ") || run.id;
};

export const notJoinedReasonText = {
  not_found: "not in the span store yet",
  other_run: "its root span names another run",
  no_run_id: "its root span names no run",
};
