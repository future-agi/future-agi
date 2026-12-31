import {
  keepPreviousData,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import { useSearchParams } from "react-router-dom";
import axios, { endpoints } from "src/utils/axios";
import { paths } from "src/routes/paths";
import { kpisQueryOptions } from "src/hooks/useKpis";
import {
  ACTIVE_EXECUTION_STATUSES,
  STOPPABLE_STATUSES,
  runStateFor,
} from "src/api/simulate-environments/runLifecycle";
import { MOCK_RUNS } from "./_fixtures/runs";
import { harnessEnvironmentKey } from "./environment";
import { refreshEnvironmentViews } from "./environmentViews";
import { automaticRunOutcome } from "./automaticRun";
import { agentKeys } from "src/api/agents/agentKeys";
import {
  ENVIRONMENT_LIST_STALE_TIME_MS,
  ENVIRONMENT_UPDATE_RESOURCE,
  MIN_FALLBACK_POLL_MS,
  useEnvironmentStatusSocket,
} from "src/hooks/useEnvironmentStatusSocket";

export { automaticRunOutcome } from "./automaticRun";

// Grading finishes on its own, so an `Evaluating` run offers no Stop here.
const STOPPABLE_RUN_STATUSES = STOPPABLE_STATUSES.filter(
  (s) => s !== "Evaluating",
);

// The Runs tab's data source. For a real completed harness job the env carries
// `platform.runTestId`, so the run history is the product's real executions
// API; otherwise it is the client-seeded `envState.runs` (empty until the
// backend lands). The `?mockRuns=1` QA switch swaps in MOCK_RUNS so the
// populated state can be exercised without a completed job.

// Reads the raw executions payload ({ results, count }) for a run-test. The
// endpoint is already registered — this adds no apiPath.
export const RUNS_PAGE_SIZE = 10;

/**
 * `summary` reads only each run's id, status, agent version, stop, status reason
 * and pinned versions, not its calls. `ids` narrows the page query to those runs.
 * @param {string} runTestId
 * @param {{ page?: number, limit?: number, summary?: boolean, ids?: string[], signal?: AbortSignal }} [options]
 */
export function listRunTestExecutions(
  runTestId,
  { page, limit, summary, ids, signal } = {},
) {
  const hasParams = page != null || ids?.length;
  return axios
    .get(endpoints.runTests.detailExecutions(runTestId), {
      signal,
      params: hasParams
        ? {
            ...(page != null ? { page, limit } : {}),
            ...(summary ? { summary: true } : {}),
            ...(ids?.length ? { ids: ids.join(",") } : {}),
          }
        : undefined,
    })
    .then((res) => res.data);
}

export function baselineRunOf(raw) {
  if (!raw?.id) return null;
  const ordinal = raw.run_number ?? null;
  return {
    id: raw.id,
    executionId: raw.id,
    ordinal,
    label: ordinal != null ? `Run ${ordinal}` : null,
    passRate: raw.graded_pass_rate ?? null,
    scenarioPassRate: raw.scenario_pass_rate ?? null,
    scenarioCounts: { flaky: raw.scenarios_flaky ?? 0 },
  };
}

// A run's scenarios by result from the server's flat `scenarios_*` fields, with
// the scored ones the pass rate divides by; null from a server without them.
export function scenarioCountsOf(raw) {
  if (raw?.scenarios_passed == null) return null;
  const passed = raw.scenarios_passed;
  const flaky = raw.scenarios_flaky ?? 0;
  const failed = raw.scenarios_failed ?? 0;
  return {
    passed,
    flaky,
    failed,
    running: raw.scenarios_running ?? 0,
    not_scored: raw.scenarios_not_scored ?? 0,
    scored: passed + flaky + failed,
  };
}

// Maps one raw execution row to the workspace run shape. The camelCase field
// mapping mirrors the product's TestRunsGrid over the same `results[]`:
// `total_chats` (chat/prompt) falls back to `calls_attempted` (voice). The
// per-outcome counts come from `outcome_*`; only a row without them falls back
// to `completed_calls`/`failed_calls`, or to counts derived from the 0–100
// `success_rate`. The displayed pass rate is `graded_pass_rate` alone, never
// `success_rate`. There is no run name field, so `label` is assigned by
// `mapExecutions` from the server count and order (kept out of this pure
// mapper). `executionId` mirrors `id` so a row click routes into the reused
// product execution detail.
export function executionToRun(raw) {
  const total =
    raw?.total_calls ??
    raw?.total_chats ??
    raw?.calls_attempted ??
    raw?.calls ??
    0;
  const hasOutcomes = raw?.outcome_passed != null;
  const rate = raw?.success_rate ?? 0;
  const passed = hasOutcomes
    ? raw.outcome_passed
    : raw?.completed_calls ?? Math.round((total * rate) / 100);
  const skipped = hasOutcomes ? raw.outcome_skipped ?? 0 : 0;
  const errored = hasOutcomes ? raw.outcome_errored ?? 0 : 0;
  const failed = hasOutcomes
    ? raw.outcome_failed ?? 0
    : raw?.failed_calls ?? Math.max(total - passed, 0);

  return {
    id: raw?.id,
    executionId: raw?.id,
    status: raw.outcome_status,
    // The run's pass rate, 0-100, as its run page and compare read it (`graded_pass_rate`: calls passed over calls
    // that passed or failed); null when none did, or when an older server sends no such field. The trial pass below
    // is the run's reliability, not shown as this.
    passRate: raw.graded_pass_rate ?? null,
    passPassed: raw.graded_passed,
    passMeasured: raw.graded_measured,
    trialsPassed: raw.trials_passed,
    trialsEvaluated: raw.trials_evaluated,
    trialsInconclusive: raw.trials_inconclusive,
    // Scenarios that passed every trial, 0-100, and the counts behind it; null
    // from a server that only counts calls.
    scenarioPassRate: raw.scenario_pass_rate ?? null,
    scenarioCounts: scenarioCountsOf(raw),
    // The change from the run before it, as the server reads it: points of
    // scenario pass and flaky scenarios; null for the first run.
    previousRunId: raw.previous_run_id ?? null,
    deltaScenarioPassRate: raw.delta_scenario_pass_rate ?? null,
    deltaFlaky: raw.delta_flaky ?? null,
    defaultBaseline: baselineRunOf(raw?.default_baseline),
    // The run's lifecycle for the Status column — `status` above is a verdict
    // (passed/failed), this is where the run is (queued/running/completed).
    runState: runStateFor(
      raw.status,
      raw.stop,
      hasOutcomes || raw?.outcome_errored != null
        ? {
            errored: raw?.outcome_errored ?? errored,
            passed,
            failed,
            connectedCalls: raw?.connected_calls ?? 0,
          }
        : null,
      raw?.status_reason,
      raw?.capacity_queue,
    ),
    capacityQueue: raw?.capacity_queue ?? null,
    statusReason: raw?.status_reason ?? null,
    executionStatus: raw.status?.toLowerCase(),
    stop: raw?.stop ?? null,
    unfinished: raw?.unfinished ?? null,
    startedFrom: raw?.started_from ?? null,
    startedBy: raw?.started_by ?? null,
    voice: raw?.agent_type === "voice",
    // Only a run that hasn't finished and isn't already stopping can be stopped.
    stoppable: STOPPABLE_RUN_STATUSES.includes(raw?.status),
    // Its evals are being graded. `runState` reads this as running, like a run
    // whose calls are still going.
    grading: raw?.status === "Evaluating",
    startedAt: raw?.start_time ?? null,
    finishedAt: raw?.completed_at ?? null,
    total,
    passed,
    failed,
    scored: raw.scored,
    errored,
    skipped,
    hasOutcomes,
    scenarioCount: raw?.selected_scenarios ?? null,
    scenarioIds: raw?.scenario_keys ?? [],
    trials: raw?.trials ?? 1,
    agentVersion: raw?.agent_version ?? null,
    // The versions the run was pinned to ({id, label}), null before versioning.
    pinnedAgentVersion: raw?.pinned_agent_version ?? null,
    environmentVersion: raw?.environment_version ?? null,
    suiteVersion: raw?.suite_version ?? null,
    // The split the run took ("train" or "test") and the locked version
    // ({id, label, locked}) it ran under; null for neither.
    split: raw?.split ?? null,
    lockedVersion: raw?.locked_version ?? null,
    agentDiffers: Boolean(raw?.agent_differs),
    durationS: raw?.duration ?? null,
    tokens:
      typeof raw?.total_tokens === "number" && Number.isFinite(raw.total_tokens)
        ? raw.total_tokens
        : null,
    cost: raw?.cost ?? null,
  };
}

// Maps the raw payload and stamps each run's ordinal — the run's stable
// identity number that the run-detail header also shows (run_results_v3
// `_execution_payload`: the count of the run-test's executions created no later
// than this one). The server `run_number` wins when present (so filtered slices
// keep their true run numbers); otherwise the list arrives newest-first (server
// `-created_at`) and `count` is the run-test's total, so `count - offset - index`
// gives the same number (page 2 of 12 runs at 10 per page is Run 2..1). The
// server order is trusted rather than re-sorted: a pending newest run has a null
// start_time, and sorting by it would drop it to the bottom and mislabel it
// Run 1. Exported so `useRunDetail` reuses this exact derivation.
export function mapExecutions(payload, offset = 0) {
  const results = payload?.results ?? [];
  const count = payload?.count ?? results.length;
  return results.map((raw, index) => {
    const ordinal = raw?.run_number ?? count - offset - index;
    return { ...executionToRun(raw), ordinal, label: `Run ${ordinal}` };
  });
}

export const RUN_INDEX_PAGE_SIZE = 500;
export const ACTIVE_RUN_POLL_MIN_MS = 2000;
export const ACTIVE_RUN_POLL_MAX_MS = 10000;
export const ACTIVE_INDEX_POLL_MS = 10000;
export const RUN_INDEX_FULL_RESYNC_POLLS = 10;
export const RUN_INDEX_MAX_TARGETED_IDS = 100;

export function nextActivePollInterval(unchangedPolls) {
  const step = Math.max(0, Number(unchangedPolls) || 0);
  return Math.min(ACTIVE_RUN_POLL_MIN_MS * 2 ** step, ACTIVE_RUN_POLL_MAX_MS);
}

// Every run of the run-test as id, status, stop, reason and pins (summary rows),
// mapped through executionToRun so filter facets read the table's own labels.
// When a previous index already exists, poll only page 1 plus any older active
// run ids so polling cost stays flat as an environment accumulates runs.
export async function listRunFilterIndex(
  runTestId,
  previous = null,
  { signal } = {},
) {
  const prevRuns = Array.isArray(previous?.runs) ? previous.runs : null;
  const prevCount = typeof previous?.count === "number" ? previous.count : null;
  const prevIncrementalPolls =
    typeof previous?.incrementalPolls === "number"
      ? previous.incrementalPolls
      : 0;

  const first = await listRunTestExecutions(runTestId, {
    page: 1,
    limit: RUN_INDEX_PAGE_SIZE,
    summary: true,
    signal,
  });
  const firstRuns = (first?.results ?? []).map(executionToRun);
  const count = first?.count ?? firstRuns.length;
  const pages = first?.total_pages ?? 1;

  // When everything fits on page 1, return the server's exact list directly
  // without merging prior runs (prevents deleted runs lingering as ghosts).
  if (pages <= 1) {
    return { runs: firstRuns, count, incrementalPolls: 0 };
  }

  const canIncrementalMerge =
    prevIncrementalPolls < RUN_INDEX_FULL_RESYNC_POLLS &&
    prevRuns !== null &&
    prevRuns.length > 0 &&
    prevCount !== null &&
    count >= prevCount &&
    count - prevCount < RUN_INDEX_PAGE_SIZE;

  if (canIncrementalMerge) {
    const firstIds = new Set(firstRuns.map((run) => run.id));
    const updatedById = new Map(firstRuns.map((run) => [run.id, run]));
    const olderActiveIds = prevRuns
      .filter(
        (run) =>
          !firstIds.has(run.id) &&
          ACTIVE_EXECUTION_STATUSES.has(run.executionStatus),
      )
      .map((run) => run.executionId)
      .filter(Boolean);

    let targetedRefreshOk = olderActiveIds.length <= RUN_INDEX_MAX_TARGETED_IDS;
    if (targetedRefreshOk && olderActiveIds.length > 0) {
      // Omit summary=true so the backend honors the targeted ids filter.
      // Fall through to a full multi-page refresh if targeted fetch fails.
      try {
        const activePayload = await listRunTestExecutions(runTestId, {
          page: 1,
          limit: olderActiveIds.length,
          ids: olderActiveIds,
          signal,
        });
        for (const raw of activePayload?.results ?? []) {
          const mapped = executionToRun(raw);
          updatedById.set(mapped.id, mapped);
        }
      } catch {
        targetedRefreshOk = false;
      }
    }

    if (targetedRefreshOk) {
      const merged = [
        ...firstRuns,
        ...prevRuns
          .filter((run) => !firstIds.has(run.id))
          .map((run) => updatedById.get(run.id) ?? run),
      ];
      // If deletions + insertions caused merged length to diverge from count,
      // fall through to a full multi-page refresh instead of returning ghost runs.
      if (merged.length === count) {
        return {
          runs: merged,
          count,
          incrementalPolls: prevIncrementalPolls + 1,
        };
      }
    }
  }

  const rest = await Promise.all(
    Array.from({ length: Math.max(pages - 1, 0) }, (_, i) =>
      listRunTestExecutions(runTestId, {
        page: i + 2,
        limit: RUN_INDEX_PAGE_SIZE,
        summary: true,
        signal,
      }),
    ),
  );
  const results = [first, ...rest].flatMap((p) => p?.results ?? []);
  return {
    runs: results.map(executionToRun),
    count: first?.count ?? results.length,
    incrementalPolls: 0,
  };
}

const runsStatusSignature = (runs = []) =>
  runs
    .map(
      (run) =>
        `${run.executionId ?? run.id ?? ""}:${run.executionStatus ?? ""}:${run.runState ?? ""}:${run.passed ?? ""}:${run.failed ?? ""}:${run.errored ?? ""}:${run.skipped ?? ""}:${run.trialsEvaluated ?? ""}:${run.passMeasured ?? ""}:${run.scored ?? ""}`,
    )
    .join("|");

export function useRunFilterIndex(env, envState, { poll = true } = {}) {
  const [params] = useSearchParams();
  const queryClient = useQueryClient();
  const mockRuns = import.meta.env.DEV && params.get("mockRuns") === "1";
  const runTestId = env?.platform?.runTestId;
  const enabled = !!runTestId && !mockRuns;

  const { connected, fallbackRefetchInterval } = useEnvironmentStatusSocket({
    enabled: enabled && poll,
    matches: (event) =>
      (event.resource === ENVIRONMENT_UPDATE_RESOURCE.SIMULATION_RUN &&
        event.run_test_id === String(runTestId)) ||
      (event.resource === ENVIRONMENT_UPDATE_RESOURCE.HARNESS_JOB &&
        Boolean(env?.id) &&
        (event.job_id === String(env.id) ||
          event.environment_id === String(env.id))),
    onInvalidate: () => {
      queryClient.invalidateQueries({
        queryKey: ["run-test-executions", runTestId, "filter-index"],
      });
    },
  });

  const query = useQuery({
    queryKey: ["run-test-executions", runTestId, "filter-index"],
    queryFn: ({ queryKey, signal }) =>
      listRunFilterIndex(runTestId, queryClient.getQueryData(queryKey), {
        signal,
      }),
    enabled,
    placeholderData: keepPreviousData,
    staleTime: ENVIRONMENT_LIST_STALE_TIME_MS,
    refetchOnWindowFocus: false,
    refetchIntervalInBackground: false,
    refetchInterval: (queryState) => {
      const active =
        poll &&
        (queryState.state.data?.runs || []).some((run) =>
          ACTIVE_EXECUTION_STATUSES.has(run.executionStatus),
        );
      // With the socket up too, as the page rows below.
      if (connected && active) return ACTIVE_INDEX_POLL_MS;
      return fallbackRefetchInterval(queryState, {
        active,
        // The index keeps its slower base cadence; page rows poll faster.
        baseMs: ACTIVE_INDEX_POLL_MS,
        signature: runsStatusSignature(queryState.state.data?.runs),
      });
    },
  });

  if (mockRuns) {
    return {
      runs: MOCK_RUNS,
      count: MOCK_RUNS.length,
      isLoading: false,
      error: null,
    };
  }
  if (runTestId) {
    return {
      runs: query.data?.runs ?? [],
      count: query.data?.count ?? null,
      isLoading: query.isLoading,
      error: query.error,
      refetch: query.refetch,
    };
  }
  const localRuns = envState?.runs ?? [];
  return {
    runs: localRuns,
    count: localRuns.length,
    isLoading: false,
    error: null,
  };
}

// A new run changes both the run-test's executions and the environment's run
// count, which the Runs tab shows until the runs list loads.
export function refreshAfterRunStart(queryClient, envId, runTestId) {
  queryClient.invalidateQueries({
    queryKey: ["run-test-executions", runTestId],
  });
  queryClient.invalidateQueries({ queryKey: harnessEnvironmentKey(envId) });
  refreshEnvironmentViews(queryClient);
  queryClient.invalidateQueries({ queryKey: agentKeys.allRuns });
}

export function useEnvironmentRuns(
  env,
  envState,
  { page = 0, pageSize = RUNS_PAGE_SIZE, ids } = {},
) {
  const [params] = useSearchParams();
  const client = useQueryClient();
  // Dev-only QA switch — never let it populate fixture runs in a prod build.
  const mockRuns = import.meta.env.DEV && params.get("mockRuns") === "1";
  const runTestId = env?.platform?.runTestId;
  const pageIds = ids
    ? ids.slice(page * pageSize, (page + 1) * pageSize)
    : null;
  const pageIdsKey = pageIds?.join(",") ?? null;

  const enabled =
    !!runTestId && !mockRuns && (!pageIds || pageIds.length > 0);

  const { connected, fallbackRefetchInterval } = useEnvironmentStatusSocket({
    enabled,
    matches: (event) =>
      (event.resource === ENVIRONMENT_UPDATE_RESOURCE.SIMULATION_RUN &&
        event.run_test_id === String(runTestId)) ||
      (event.resource === ENVIRONMENT_UPDATE_RESOURCE.HARNESS_JOB &&
        Boolean(env?.id) &&
        (event.job_id === String(env.id) ||
          event.environment_id === String(env.id))),
    onInvalidate: () => {
      client.invalidateQueries({
        queryKey: ["run-test-executions", runTestId],
      });
    },
  });

  const query = useQuery({
    queryKey: ["run-test-executions", runTestId, page, pageSize, pageIdsKey],
    queryFn: async ({ queryKey, signal }) => {
      const payload = await listRunTestExecutions(
        runTestId,
        pageIds
          ? { page: 1, limit: pageSize, ids: pageIds, signal }
          : { page: page + 1, limit: pageSize, signal },
      );
      const runs = mapExecutions(payload, pageIds ? 0 : page * pageSize);
      const liveIds = new Set(
        (client.getQueryData(queryKey)?.runs ?? [])
          .filter((run) => ACTIVE_EXECUTION_STATUSES.has(run.executionStatus))
          .map((run) => run.executionId),
      );
      let settled = false;
      for (const run of runs) {
        if (
          liveIds.has(run.executionId) &&
          run.executionStatus &&
          !ACTIVE_EXECUTION_STATUSES.has(run.executionStatus)
        ) {
          settled = true;
          client.invalidateQueries({
            queryKey: kpisQueryOptions(run.executionId).queryKey,
          });
        }
      }
      if (settled) {
        client.invalidateQueries({
          queryKey: ["run-test-executions", runTestId, "filter-index"],
        });
      }
      return {
        runs,
        count: ids ? ids.length : payload?.count ?? 0,
        coveredScenarioCount: payload?.covered_scenario_count ?? null,
      };
    },
    enabled,
    placeholderData: keepPreviousData,
    staleTime: ENVIRONMENT_LIST_STALE_TIME_MS,
    refetchOnWindowFocus: false,
    refetchIntervalInBackground: false,
    refetchInterval: (queryState) => {
      const active = (queryState.state.data?.runs || []).some((run) =>
        ACTIVE_EXECUTION_STATUSES.has(run.executionStatus),
      );
      // With the socket up too: a waiting run moves up the queue when another
      // environment's run leaves it, and one failed call sends no event.
      if (connected && active) return MIN_FALLBACK_POLL_MS;
      return fallbackRefetchInterval(queryState, {
        active,
        baseMs: MIN_FALLBACK_POLL_MS,
        signature: runsStatusSignature(queryState.state.data?.runs),
      });
    },
  });

  const pageOf = (list) => list.slice(page * pageSize, (page + 1) * pageSize);
  if (mockRuns) {
    const list = ids ? MOCK_RUNS.filter((r) => ids.includes(r.id)) : MOCK_RUNS;
    return {
      runs: pageOf(list),
      count: list.length,
      coveredScenarioCount: null,
      isLoading: false,
    };
  }
  if (runTestId) {
    if (pageIds && pageIds.length === 0) {
      return {
        runs: [],
        count: ids.length,
        coveredScenarioCount: null,
        isLoading: false,
        error: null,
        refetch: query.refetch,
      };
    }
    return {
      runs: query.data?.runs ?? [],
      count: ids ? ids.length : query.data?.count ?? null,
      coveredScenarioCount: query.data?.coveredScenarioCount ?? null,
      isLoading: query.isLoading,
      error: query.error,
      refetch: query.refetch,
    };
  }
  const localRuns = envState?.runs ?? [];
  const filteredLocal = ids
    ? localRuns.filter((r) => ids.includes(r.id))
    : localRuns;
  return {
    runs: pageOf(filteredLocal),
    count: filteredLocal.length,
    coveredScenarioCount: null,
    isLoading: false,
  };
}

// Where "Run simulation" / "Start simulation" navigates. A built environment
// carries the harness bridge ids, so it opens the product's own execution
// detail; otherwise it lands on the product's "Run Simulation" entry.
export function runSimulationTarget(env) {
  const runTestId = env?.platform?.runTestId;
  const testExecutionId = env?.platform?.testExecutionId;
  if (runTestId && testExecutionId) {
    return paths.dashboard.simulate.testCallDetails(runTestId, testExecutionId);
  }
  return paths.dashboard.simulate.test;
}

// The selected run already exists as a durable adaptation job. It has no execution
// or scores until the worker finishes preparation and launches the scenarios.
export function adaptationRun(item) {
  const job = item?.job || {};
  const status = item?.status || {};
  const result = job.metadata?.adaptation_result || {};
  const outcome = automaticRunOutcome(item);
  const canceled = outcome === "cancelled";
  const failure =
    status.failure?.message ||
    result.run_failure?.message ||
    result.compose?.message;
  const failed = outcome === "failed";
  const stopping = Boolean(status.cancel_requested_at) && !canceled && !failed;
  return {
    id: job.job_id,
    adaptationJobId: job.job_id,
    compositionId: result.composition_id,
    executionId: null,
    label: "Selected scenarios",
    runState: canceled
      ? "cancelled"
      : failed
        ? "failed"
        : stopping
          ? "cancelling"
          : "booting",
    statusLabel: canceled
      ? "Cancelled"
      : failed
        ? "Failed"
        : stopping
          ? "Cancelling"
          : result.composition_id
            ? "Starting"
            : "Adapting",
    statusReason:
      failure ||
      (canceled
        ? "No scenarios were started."
        : failed
          ? "Adaptation failed. Open the adaptation to see what happened."
          : "Your selected scenarios will start automatically after adaptation. You can close this page."),
    canCancel:
      !canceled && !failed && !stopping && status.state !== "completed",
    startedAt: status.attempt_started_at || status.created_at,
    scenarioCount: null,
    passRate: null,
  };
}
