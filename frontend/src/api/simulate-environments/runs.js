import {
  keepPreviousData,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import { useSearchParams } from "react-router-dom";
import axios, { endpoints } from "src/utils/axios";
import { paths } from "src/routes/paths";
import { STOPPABLE_STATUSES } from "src/sections/common/simulation/constants/statusStyles";
import { kpisQueryOptions } from "src/hooks/useKpis";
import {
  ACTIVE_EXECUTION_STATUSES,
  runStateFor,
} from "src/sections/simulate/environments/workspace/runs/runs.constants";
import { MOCK_RUNS } from "./_fixtures/runs";
import { harnessEnvironmentKey } from "./environment";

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

// `summary` reads only each run's id, status and pinned versions, not its calls.
export function listRunTestExecutions(
  runTestId,
  { page, limit, summary } = {},
) {
  return axios
    .get(endpoints.runTests.detailExecutions(runTestId), {
      params: page
        ? { page, limit, ...(summary ? { summary: true } : {}) }
        : undefined,
    })
    .then((res) => res.data);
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
    ),
    executionStatus: raw.status?.toLowerCase(),
    stop: raw?.stop ?? null,
    unfinished: raw?.unfinished ?? null,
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
  };
}

// Maps the raw payload and stamps each run's ordinal — the run's stable
// identity number that the run-detail header also shows (run_results_v3
// `_execution_payload`: the count of the run-test's executions created no later
// than this one). The list arrives newest-first (server `-created_at`) and
// `count` is the run-test's total, so on this page that server count is exactly
// `count - offset - index` for row `index`, where `offset` is the number of rows
// on earlier pages — the same number the detail header reads, so the two never
// disagree (page 2 of 12 runs at 10 per page is Run 2..1). The server order is
// trusted rather than re-sorted: a pending newest run has a null start_time, and
// sorting by it would drop it to the bottom and mislabel it Run 1. Exported so
// `useRunDetail` reuses this exact derivation.
export function mapExecutions(payload, offset = 0) {
  const results = payload?.results ?? [];
  const count = payload?.count ?? results.length;
  return results.map((raw, index) => {
    const ordinal = count - offset - index;
    return { ...executionToRun(raw), ordinal, label: `Run ${ordinal}` };
  });
}

// A new run changes both the run-test's executions and the environment's run
// count, which the Runs tab shows until the runs list loads.
export function refreshAfterRunStart(queryClient, envId, runTestId) {
  queryClient.invalidateQueries({
    queryKey: ["run-test-executions", runTestId],
  });
  queryClient.invalidateQueries({ queryKey: harnessEnvironmentKey(envId) });
}

export function useEnvironmentRuns(
  env,
  envState,
  { page = 0, pageSize = RUNS_PAGE_SIZE } = {},
) {
  const [params] = useSearchParams();
  const client = useQueryClient();
  // Dev-only QA switch — never let it populate fixture runs in a prod build.
  const mockRuns = import.meta.env.DEV && params.get("mockRuns") === "1";
  const runTestId = env?.platform?.runTestId;

  const query = useQuery({
    queryKey: ["run-test-executions", runTestId, page, pageSize],
    queryFn: async ({ queryKey }) => {
      const payload = await listRunTestExecutions(runTestId, {
        page: page + 1,
        limit: pageSize,
      });
      const runs = mapExecutions(payload, page * pageSize);
      const liveIds = new Set(
        (client.getQueryData(queryKey)?.runs ?? [])
          .filter((run) => ACTIVE_EXECUTION_STATUSES.has(run.executionStatus))
          .map((run) => run.executionId),
      );
      for (const run of runs) {
        if (
          liveIds.has(run.executionId) &&
          run.executionStatus &&
          !ACTIVE_EXECUTION_STATUSES.has(run.executionStatus)
        ) {
          client.invalidateQueries({
            queryKey: kpisQueryOptions(run.executionId).queryKey,
          });
        }
      }
      return {
        runs,
        count: payload?.count ?? 0,
        coveredScenarioCount: payload?.covered_scenario_count ?? null,
      };
    },
    enabled: !!runTestId && !mockRuns,
    placeholderData: keepPreviousData,
    refetchInterval: (query) =>
      (query.state.data?.runs || []).some((run) =>
        ACTIVE_EXECUTION_STATUSES.has(run.executionStatus),
      )
        ? 2000
        : false,
  });

  const pageOf = (list) => list.slice(page * pageSize, (page + 1) * pageSize);
  if (mockRuns) {
    return {
      runs: pageOf(MOCK_RUNS),
      count: MOCK_RUNS.length,
      coveredScenarioCount: null,
      isLoading: false,
    };
  }
  if (runTestId) {
    return {
      runs: query.data?.runs ?? [],
      count: query.data?.count ?? null,
      coveredScenarioCount: query.data?.coveredScenarioCount ?? null,
      isLoading: query.isLoading,
      error: query.error,
      refetch: query.refetch,
    };
  }
  const localRuns = envState?.runs ?? [];
  return {
    runs: pageOf(localRuns),
    count: localRuns.length,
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
