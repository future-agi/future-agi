import { keepPreviousData, useQuery } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";
import { rlTrainingKeys } from "./keys";
import { useRlAccess } from "./rlAccess";

export const READY_RL_PREFIX = "ready:";
export const isReadyEnvId = (id) =>
  typeof id === "string" && id.startsWith(READY_RL_PREFIX);
export const readyReleaseId = (id) =>
  isReadyEnvId(id) ? id.slice(READY_RL_PREFIX.length) : null;
export const rlTrainingUrl = (key, id, ...rest) =>
  isReadyEnvId(id)
    ? endpoints.rlTrainingReady[key](readyReleaseId(id), ...rest)
    : endpoints.rlTraining[key](id, ...rest);

// runs/, runs/<run_ref>/ and compare/ (rl_ui_runs.py). Rates are
// 0-1. A run_ref (tr_, hr_, or "untagged") is opaque here: it is only sent back.

// The Training runs table's first rows per page; readers that pick no size share its cache entry.
export const RUNS_PAGE_SIZE = 10;

// A decimal string, or null on a stack with no prices: null stays null ("Not priced"), never 0.
export const creditsFromApi = (value) => (value == null ? null : Number(value));

const heldOutSummaryFromApi = (heldOut) =>
  heldOut
    ? {
        evaluationId: heldOut.evaluation_id,
        // running | finished | failed | cancelled
        state: heldOut.state,
        checkpoint: heldOut.checkpoint ?? null,
        passRate: heldOut.pass_rate ?? null,
        ci95: heldOut.ci95 ?? null,
        coverageTooLow: Boolean(heldOut.coverage_too_low),
      }
    : null;

// One lock as a screen names it (rl_ui_runs.lock_ref).
export const lockRefFromApi = (lock) =>
  lock
    ? {
        id: lock.id,
        label: lock.label,
        lockedAt: lock.locked_at ?? null,
        unlockedAt: lock.unlocked_at ?? null,
      }
    : null;

const runBaseFromApi = (row) => ({
  id: row.run_ref,
  // labelled | hosted | untagged
  kind: row.kind,
  trains: row.trains,
  name: row.name ?? null,
  // running | finished | cancelled
  state: row.state,
  // The lock its first attempt was played on; null before any attempt.
  lock: lockRefFromApi(row.lock),
});

export const runFromApi = (row) =>
  row
    ? {
        ...runBaseFromApi(row),
        rounds: row.rounds ?? 0,
        lastCheckpoint: row.last_checkpoint ?? null,
        startedAt: row.started_at ?? null,
        finishedAt: row.ended_at ?? null,
        attempts: row.attempts ?? null,
        unscored: row.not_scored ?? null,
        credits: creditsFromApi(row.credits),
        // Some attempts have no price yet, so the total leaves them out.
        creditsPartial: Boolean(row.credits_partial),
        trainingScore: {
          rate: row.training_pass_rate ?? null,
          passed: row.passed ?? null,
          scored: row.scored ?? null,
        },
        heldOut: heldOutSummaryFromApi(row.held_out),
        trend: row.trend ?? [],
      }
    : null;

// The untagged bucket is a row of its own (kind "untagged"), counted in count and first on
// page 1; run counts on screen use namedCount, the named runs only.
export const runsFromApi = (data = {}) => ({
  count: data.count ?? 0,
  namedCount: data.named_count ?? 0,
  environmentName: data.environment_name ?? null,
  results: (data.results ?? []).map(runFromApi),
});

export const runDetailFromApi = (data = {}) => ({
  ...runBaseFromApi(data),
  attempts: data.tiles?.attempts ?? null,
  unscored: data.tiles?.not_scored ?? null,
  credits: creditsFromApi(data.tiles?.credits),
  creditsPartial: Boolean(data.tiles?.credits_partial),
  trainingScore: { rate: data.tiles?.training_pass_rate ?? null },
  // Bucketed by round, or by day when the run sends no rounds.
  byRound: (data.by_round ?? []).map((row) => ({
    round: row.round ?? null,
    date: row.date ?? null,
    passRate: row.pass_rate ?? null,
  })),
  heldOut: (data.held_out ?? []).map(heldOutSummaryFromApi),
});

const trainingScoredOf = (data, runRef) =>
  (data.scenarios ?? [])
    .flatMap((row) => row.by_run ?? [])
    .filter((cell) => cell.run_ref === runRef)
    .reduce((total, cell) => total + (cell.scored ?? 0), 0);

const rewardVersionsDiffer = (runs) => {
  const named = runs
    .map((run) => run.rewardVersions)
    .filter((versions) => versions.length > 0);
  return new Set(named.map((versions) => versions.join())).size > 1;
};

// Baseline is the first run sent, the target the last; headline and counts compare those two.
export const compareFromApi = (data = {}) => {
  const runs = (data.runs ?? []).map((run) => ({
    id: run.run_ref,
    name: run.name ?? null,
    isBaseline: run.run_ref === data.headline?.baseline,
    trainingRate: run.training_pass_rate ?? null,
    heldOutRate: run.held_out?.pass_rate ?? null,
    rewardVersions: run.reward_versions ?? [],
  }));
  return {
    runs,
    rewardVersionsDiffer: rewardVersionsDiffer(runs),
    headline: {
      // "held_out" or "training"
      basis: data.headline?.basis ?? null,
      delta: data.headline?.delta ?? null,
      // improved | worse | "not enough to tell" | no_held_out
      verdict: data.headline?.verdict ?? null,
      // The training change and its own call, whichever the basis.
      training: {
        delta: data.headline?.training?.delta ?? null,
        // improved | worse | "not enough to tell"
        verdict: data.headline?.training?.verdict ?? null,
        fewestScored: Math.min(
          trainingScoredOf(data, runs[0]?.id),
          trainingScoredOf(data, runs.at(-1)?.id),
        ),
      },
    },
    counts: {
      better: data.counts?.better ?? 0,
      worse: data.counts?.worse ?? 0,
    },
    scenarios: (data.scenarios ?? []).map((row) => ({
      scenarioKey: row.scenario,
      name: row.title ?? row.scenario,
      // One per compared run, in the runs' order.
      rates: runs.map(
        (run) =>
          (row.by_run ?? []).find((cell) => cell.run_ref === run.id)
            ?.pass_rate ?? null,
      ),
    })),
  };
};

// workspace/runs/ (rl_ui_runs.list_workspace_runs) sends one row per run, newest first
// across environments and ready releases, plus a row with run null for an environment with
// none. The page's rows are grouped by target here, in the order each first shows.
export const workspaceRunsFromApi = (data = {}) => {
  const groups = new Map();
  (data.results ?? []).forEach((row) => {
    const isReady = Boolean(row.suite_release_id) && !row.environment_id;
    const environmentId = isReady
      ? `${READY_RL_PREFIX}${row.suite_release_id}`
      : row.environment_id;
    if (!groups.has(environmentId)) {
      groups.set(environmentId, {
        environmentId,
        suiteReleaseId: row.suite_release_id ?? null,
        isReady,
        environmentName: row.environment_name,
        // The environment's active lock, or null when it isn't locked.
        lock: lockRefFromApi(row.active_lock),
        runs: [],
      });
    }
    if (row.run) groups.get(environmentId).runs.push(runFromApi(row.run));
  });
  return { count: data.count ?? 0, groups: [...groups.values()] };
};

const NO_RUNS = { count: 0, named_count: 0, results: [] };

// The Training runs tab lists the active lock's runs (runs/?lock=<id>); earlier locks'
// runs stay with those locks. With no active lock there are none, so nothing is read.
// lockId reads one given lock's runs instead (an earlier lock's). keepPage keeps the page
// on screen while another page or size of the same lock loads (isPlaceholderData).
export const useTrainingRuns = (
  envId,
  {
    page = 1,
    pageSize = RUNS_PAGE_SIZE,
    enabled = true,
    refetchInterval,
    lockId,
    keepPage = false,
  } = {},
) => {
  const isReady = isReadyEnvId(envId);
  const access = useRlAccess(envId, {
    enabled: enabled && !lockId && !isReady,
  });
  // undefined while rl-access loads, null when not locked; a lock with no id (an older
  // backend) lists unfiltered. Ready releases have no lock filter.
  const activeLock = isReady
    ? ""
    : access.data
      ? access.data.locked
        ? access.data.lock?.id ?? ""
        : null
      : undefined;
  const lock = isReady ? "" : lockId ?? activeLock;
  return useQuery({
    queryKey: rlTrainingKeys.runs(envId, page, lock, pageSize),
    queryFn: async () =>
      lock === null
        ? NO_RUNS
        : (
            await axios.get(rlTrainingUrl("runs", envId), {
              params: {
                page,
                page_size: pageSize,
                ...(lock && { lock }),
              },
            })
          ).data,
    select: runsFromApi,
    enabled: Boolean(envId) && enabled && lock !== undefined,
    refetchInterval,
    // Never another environment's or another lock's runs.
    placeholderData: keepPage
      ? (previous, previousQuery) =>
          previousQuery?.queryKey[2] === envId &&
          previousQuery.queryKey[3]?.lock === lock
            ? previous
            : undefined
      : undefined,
    meta: { errorHandled: true },
  });
};

export const useTrainingRun = (envId, runRef, { enabled = true } = {}) =>
  useQuery({
    queryKey: rlTrainingKeys.run(envId, runRef),
    queryFn: async () =>
      (await axios.get(rlTrainingUrl("run", envId, runRef))).data,
    select: runDetailFromApi,
    enabled: Boolean(envId && runRef) && enabled,
    meta: { errorHandled: true },
  });

export const useWorkspaceRuns = ({
  page = 1,
  pageSize,
  enabled = true,
  refetchInterval,
} = {}) =>
  useQuery({
    queryKey: rlTrainingKeys.workspaceRuns(page, pageSize),
    queryFn: async () =>
      (
        await axios.get(endpoints.rlTraining.workspaceRuns, {
          params: { page, page_size: pageSize },
        })
      ).data,
    select: workspaceRunsFromApi,
    enabled,
    refetchInterval,
    // The page being left stays up while the next one loads.
    placeholderData: keepPreviousData,
    meta: { errorHandled: true },
  });

// refs in order: the first is the baseline, the last the run it is measured against.
export const useCompare = (envId, refs = [], { enabled = true } = {}) =>
  useQuery({
    queryKey: rlTrainingKeys.compare(envId, refs),
    queryFn: async () =>
      (
        await axios.get(rlTrainingUrl("compare", envId), {
          params: { runs: refs.join(",") },
        })
      ).data,
    select: compareFromApi,
    enabled: Boolean(envId) && refs.length >= 2 && enabled,
    // The comparison on screen stays while an added or removed run loads.
    placeholderData: keepPreviousData,
    meta: { errorHandled: true },
  });
