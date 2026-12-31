import {
  keepPreviousData,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import axios from "src/utils/axios";
import { apiPath } from "src/api/contracts/api-surface";
import { compareRunsKeyPrefix } from "./runEvals";
import { buildTraceColumns, mapCallRow, mapGroupAggregates } from "./runCalls";
import {
  ENVIRONMENT_UPDATE_RESOURCE,
  MIN_FALLBACK_POLL_MS,
  useEnvironmentStatusSocket,
} from "src/hooks/useEnvironmentStatusSocket";

/**
 * Two to eight finished runs of one environment, scenario by scenario. The
 * first run is the baseline. Search, filters and group-by are the run detail
 * calls table's; pages count scenario rows. Not gated on versioning.
 */

export const COMPARE_PAGE_SIZE = 25;
export const MAX_COMPARE_RUNS = 8;

// Built per request: a path missing from the contract throws, and the page
// should only fail when it asks.
const comparePath = (envId) =>
  apiPath("/simulate/api/harness-environments/{id}/compare-runs/", {
    id: envId,
  });

/**
 * @param {{ page?: number, pageSize?: number, search?: string, filters?: Object, groupBy?: string, ordering?: string }} [opts]
 */
const withDefaults = ({
  page = 1,
  pageSize = COMPARE_PAGE_SIZE,
  search = "",
  filters = {},
  groupBy = "goal",
  ordering = "movement",
} = {}) => ({ page, pageSize, search, filters, groupBy, ordering });

/**
 * The request's query params, as the server reads them.
 * @param {string[]} runIds
 * @param {Object} [opts]
 */
export function compareRunsParams(runIds, opts) {
  const { page, pageSize, search, filters, groupBy, ordering } =
    withDefaults(opts);
  return {
    runs: runIds.join(","),
    page,
    page_size: pageSize,
    search,
    filters: JSON.stringify(filters),
    ...(groupBy ? { group_by: groupBy } : {}),
    ordering,
  };
}

export const getRunComparison = async (envId, runIds, opts, { signal } = {}) =>
  (
    await axios.get(comparePath(envId), {
      signal,
      params: compareRunsParams(runIds, opts),
    })
  ).data;

// Under the prefix the run page and the evals drawer invalidate when grades
// change.
export const compareRunsKey = (envId, runIds, opts) => {
  const { page, pageSize, search, filters, groupBy, ordering } =
    withDefaults(opts);
  return [
    ...compareRunsKeyPrefix,
    envId,
    runIds.join(","),
    page,
    pageSize,
    search,
    filters,
    groupBy,
    ordering,
  ];
};

/**
 * One run of the comparison: its identity and whole-run pooled pass rate
 * (`execution.summary`, as the runs list shows it), plus its figures over the
 * matching calls.
 * @param {Object} raw  A `runs[]` item.
 */
export function mapCompareRun(raw) {
  const ex = raw?.execution ?? {};
  const wholeRun = ex.summary ?? {};
  return {
    id: ex.id,
    ordinal: ex.ordinal ?? null,
    checkLabel: ex.fix_run ? ex.fix_run.label || "check" : null,
    isBaseline: !!raw?.is_baseline,
    agentType: ex.agent_type ?? null,
    agentLabel: ex.pinned_agent_version?.label ?? ex.agent_version ?? null,
    environmentLabel: ex.environment_version?.label ?? null,
    // The versions the run was pinned to ({id, label}), null before versioning.
    environmentVersion: ex.environment_version ?? null,
    suiteVersion: ex.suite_version ?? null,
    // The split the run took and the lock it ran under; null for neither.
    split: ex.split ?? null,
    lockedVersion: ex.locked_version ?? null,
    // Against the baseline: false when the two ran different versions or splits.
    comparable: raw?.comparability?.comparable !== false,
    passRate:
      wholeRun.pass_rate == null ? null : Math.round(wholeRun.pass_rate),
    measured: wholeRun.measured ?? 0,
    passed: wholeRun.outcomes?.passed ?? 0,
    // Scenarios that passed every trial, over the scenarios compared: the run
    // page's number. Null from a server that only counts calls.
    scenarioPassRate:
      raw?.scenario_pass_rate == null
        ? null
        : Math.round(raw.scenario_pass_rate),
    scenarioCounts: raw?.scenario_result_counts ?? null,
    // Must-pass cases this run failed; a failure blocks a release.
    mustPassFailed: Array.isArray(ex.must_pass_failed)
      ? ex.must_pass_failed
      : [],
    // Trials per scenario this run asked for.
    trials: ex.trials ?? null,
    statusCounts: raw?.status_counts ?? {},
    histograms: raw?.histograms ?? {},
  };
}

const MEASURE_KEYS = {
  duration: "duration",
  csat: "csat",
  turns: "turns",
  latency: "latency",
  stop_latency: "stopLatency",
  ai_interruptions: "aiInterruptions",
  tokens: "tokens",
};

/**
 * A call's changes against the baseline's call, as the server computed them;
 * null on the baseline's calls and with nothing to compare.
 * @param {?Object} diff
 */
export function mapCallDiff(diff) {
  if (!diff) return null;
  return {
    was: diff.was ?? null,
    subGoals: diff.sub_goals ?? null,
    measures: Object.fromEntries(
      Object.entries(diff.measures ?? {}).map(([key, change]) => [
        MEASURE_KEYS[key] ?? key,
        change,
      ]),
    ),
    evals: diff.evals ?? {},
  };
}

/**
 * The whole response, adapted for the compare page. Every call goes through
 * the run detail's `mapCallRow`, so a call reads the same on both pages.
 * @param {Object} data
 */
export function mapCompareResponse(data, { liveViewEnabled = false } = {}) {
  const evalColumns = data?.evaluation_columns ?? [];
  const runs = (data?.runs ?? []).map(mapCompareRun);
  const mapCalls = (calls) =>
    Object.fromEntries(
      runs.map((run) => [
        run.id,
        (calls?.[run.id] ?? []).map((call) => ({
          ...mapCallRow(call, evalColumns, { liveViewEnabled }),
          diff: mapCallDiff(call.diff),
        })),
      ]),
    );
  const rows = (data?.rows ?? []).map((row) => ({
    rowId: row.row_id,
    trialIndex: row.trial_index ?? null,
    scenarioKey: row.scenario_key,
    scenario: row.scenario ?? null,
    useCase: row.use_case ?? null,
    persona: row.persona ?? null,
    situation: row.situation ?? null,
    idealOutcome: row.ideal_outcome ?? null,
    // Runs whose scenario content differs from the baseline's for this row.
    editedRunIds: row.edited_run_ids ?? [],
    // Runs pinned to a scenario version unlike the baseline: not checkable.
    unverifiedRunIds: row.unverified_run_ids ?? [],
    // A scenario row's lines are its first trial's calls; a trial row's are
    // its own.
    calls: mapCalls(row.calls ?? row.trials?.[0]?.calls),
    // On a scenario row: each run's result across its trials, and the trials
    // in order with each run's call. Null on a trial row.
    results: row.results
      ? Object.fromEntries(
          Object.entries(row.results).map(([id, result]) => [
            id,
            {
              result: result.result,
              trialsPassed: result.trials_passed ?? null,
              trialsRun: result.trials_run ?? null,
              cause: result.cause ?? null,
            },
          ]),
        )
      : null,
    trials: row.trials
      ? row.trials.map((trial) => ({
          trialIndex: trial.trial_index,
          calls: mapCalls(trial.calls),
        }))
      : null,
  }));
  const groups = (data?.groups ?? []).map((g) => ({
    key: g.key,
    label: g.label,
    rowIds: g.row_ids ?? [],
    // Every row of the group, not only this page's.
    rowCount: g.row_count ?? g.row_ids?.length ?? 0,
    runs: Object.fromEntries(
      Object.entries(g.runs ?? {}).map(([id, entry]) => [
        id,
        mapGroupAggregates(entry),
      ]),
    ),
  }));
  return {
    runs,
    rows,
    groups,
    columns: buildTraceColumns(evalColumns),
    facets: data?.facets ?? {},
    levelLabels: data?.level_labels ?? {},
    changedCount: data?.changed_count ?? 0,
    // Scenarios by result for the chips; null while the server counts calls.
    scenarioStatusCounts: data?.scenario_status_counts ?? null,
    count: data?.count ?? 0,
    page: data?.page ?? 1,
    pageSize: data?.page_size ?? COMPARE_PAGE_SIZE,
    totalPages: data?.total_pages ?? 1,
  };
}

const errorStatus = (error) => error?.statusCode ?? error?.response?.status;
// A refused comparison answers the same way every time; only a server or
// network failure is worth asking again.
const retryServerFailures = (failureCount, error) => {
  const status = errorStatus(error);
  return (status === undefined || status >= 500) && failureCount < 2;
};

/**
 * The one refusal that passes by itself: a run is still going, or its finished
 * calls are being graded again. Every other refusal answers the same way.
 */
export const isWaitingForRun = (error) =>
  error?.error === "comparison_run_unfinished";

// Whether asking again will bring something new. A completed run can still
// have calls scoring (an eval added later, a re-grade). Any other failure ends
// it: the last data would keep it pending.
const isMoving = ({ status, error, data }) =>
  status === "error"
    ? isWaitingForRun(error)
    : (data?.runs ?? []).some((run) => run?.summary?.scoring?.pending > 0);

/**
 * @param {string} envId
 * @param {string[]} runIds  First = baseline.
 * @param {{ page?: number, pageSize?: number, search?: string, filters?: Object, groupBy?: string, ordering?: string }} [opts]
 */
export function compareRunsQueryOptions(envId, runIds, opts) {
  const { liveViewEnabled = false, ...queryOpts } = opts ?? {};
  return {
    queryKey: compareRunsKey(envId, runIds, queryOpts),
    queryFn: ({ signal }) =>
      getRunComparison(envId, runIds, queryOpts, { signal }),
    select: (data) => mapCompareResponse(data, { liveViewEnabled }),
    enabled: Boolean(envId) && runIds.length >= 2,
    placeholderData: keepPreviousData,
    retry: retryServerFailures,
    staleTime: 1000 * 60 * 5,
    refetchOnWindowFocus: false,
    refetchIntervalInBackground: false,
    refetchInterval: (query) =>
      isMoving(query.state) ? MIN_FALLBACK_POLL_MS : false,
    meta: { errorHandled: true },
  };
}

export function useCompareRuns(envId, runIds, opts) {
  const queryClient = useQueryClient();
  const isEnabled = Boolean(envId) && runIds.length >= 2;
  const runIdSet = new Set(runIds.map(String));
  const { connected, fallbackRefetchInterval } = useEnvironmentStatusSocket({
    enabled: isEnabled,
    matches: (event) =>
      event.resource === ENVIRONMENT_UPDATE_RESOURCE.SIMULATION_RUN &&
      Boolean(event.test_execution_id) &&
      runIdSet.has(String(event.test_execution_id)),
    onInvalidate: () => {
      queryClient.invalidateQueries({
        queryKey: [...compareRunsKeyPrefix, envId],
      });
    },
  });

  return useQuery({
    ...compareRunsQueryOptions(envId, runIds, opts),
    refetchInterval: (queryState) => {
      const active = isMoving(queryState.state);
      // With the socket up too: scoring that the server's sweep closes on a
      // finished run sends no event.
      if (connected && active) return MIN_FALLBACK_POLL_MS;
      return fallbackRefetchInterval(queryState, {
        active,
        baseMs: MIN_FALLBACK_POLL_MS,
      });
    },
  });
}
