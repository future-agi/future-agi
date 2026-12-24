import {
  useMutation,
  useQueries,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";

import { CAPABILITY, useFeatureAllowed } from "src/hooks/useCapabilities";
import { useEpochSocket, usePageVisible } from "src/hooks/useEpochSocket";
import { ENVIRONMENT_LIST_STALE_TIME_MS } from "src/hooks/useEnvironmentStatusSocket";
import axios, { endpoints } from "src/utils/axios";
import { getApiErrorData, getApiErrorStatus } from "src/utils/apiError";

import { fetchRunCalls, mapCallRow } from "./runCalls";
import { isDesignEnvId } from "./designDrafts";
import { invalidateCodingAgentBrief } from "./codingAgentBriefKey";
import { environmentVersionsKey } from "./versions";

// Fix my agent v0 (agent-fix-runs).
export const FIX_LIVE_STATES = new Set(["queued", "running", "stopping"]);
export const EPOCH_UPDATE_DEBOUNCE_MIN_MS = 400;
export const EPOCH_UPDATE_DEBOUNCE_JITTER_MS = 1100;

export function nextEpochUpdateDelayMs(random = Math.random) {
  return (
    EPOCH_UPDATE_DEBOUNCE_MIN_MS +
    Math.floor(random() * EPOCH_UPDATE_DEBOUNCE_JITTER_MS)
  );
}
export const FIX_POLL_FALLBACK_MS = 60_000;
export const FIX_POLL_DISCONNECTED_MS = 15_000;
export const FIX_POLL_MS = FIX_POLL_FALLBACK_MS;

// Failures that are ours, not the agent's: the user can only retry.
// Keep in sync with PLATFORM_FAILURE_CODES in futureagi/simulate/selectors/agent_fix.py.
export const OUR_FAILURES = new Set([
  "fix_engine_failed",
  "fix_engine_died",
  "fix_recheck_prepare_failed",
  "fix_sandbox_failed",
  "fix_sandbox_unavailable",
  "fix_verify_unavailable",
  "fix_watch_failed",
  "fix_workflow_lost",
  "fix_dispatch_failed",
  "fix_variations_failed",
  "fix_variations_timeout",
  "public_base_url_missing",
  "scheduler_unavailable",
]);

// Subset of OUR_FAILURES whose stored failure.message holds internal operator
// config or workflow-activity text; suppressed from the inline EpochEnding excerpt
// while pre-existing engine failures (e.g. fix_engine_died) keep their excerpt.
export const INTERNAL_CONFIG_FAILURE_CODES = new Set([
  "fix_recheck_prepare_failed",
  "fix_sandbox_failed",
  "fix_sandbox_unavailable",
  "fix_verify_unavailable",
  "public_base_url_missing",
]);

export const FIX_RUNS_PAGE_SIZE = 25;
const NO_ENVIRONMENTS = [];

// The page, size and states sit after the env id, so invalidating
// fixRunsKey(envId) refreshes every page and filter of that environment.
export const fixRunsKey = (envId, page, pageSize, states = []) =>
  page == null
    ? ["agent-fix-runs", envId]
    : ["agent-fix-runs", envId, page, pageSize, states.join(",")];
export const fixRunKey = (fixId) => ["agent-fix-run", fixId];
// The Epochs page's list, across the workspace's environments: apart from any
// one environment's key, and refreshed with it (refreshFixRuns).
export const WORKSPACE_FIX_RUNS_KEY = ["agent-fix-runs", "workspace"];
export const workspaceFixRunsKey = ({
  envId,
  agentDefinitionId = "",
  page,
  pageSize,
  states,
  search,
}) => [
  ...WORKSPACE_FIX_RUNS_KEY,
  // The filters, which name the list; then the page within it.
  {
    envId: envId || "",
    ...(agentDefinitionId ? { agentDefinitionId } : {}),
    states: states.join(","),
    search,
  },
  page,
  pageSize,
];

// An epoch started, stopped or ended: its environment's lists and the Epochs
// page's list both change.
export const refreshFixRuns = (queryClient, envId) => {
  queryClient.invalidateQueries({ queryKey: fixRunsKey(envId) });
  queryClient.invalidateQueries({ queryKey: WORKSPACE_FIX_RUNS_KEY });
  // Mark cached coding-agent briefs stale without storming an open drawer on
  // progress ticks; the next open reads fresh attempts, locks and blocker state.
  invalidateCodingAgentBrief(queryClient, { refetchType: "none" });
};

// A finished fix is read again while its winner's evals grade: it ships once they have.
export const fixPollInterval = (fix, { socketConnected = false } = {}) =>
  fix && (FIX_LIVE_STATES.has(fix.state) || fix.eval_grading === "pending")
    ? socketConnected
      ? FIX_POLL_FALLBACK_MS
      : FIX_POLL_DISCONNECTED_MS
    : false;

/**
 * One server page, 1-based, as { results, count }; with states, only the fixes
 * in them, counted alone. Without envId, the epochs of every environment in the
 * workspace (or of `agentDefinitionId` alone); `search` matches an environment's
 * or an agent's name.
 * @param {string | null | undefined} envId
 * @param {{ page?: number, limit?: number, states?: readonly string[], search?: string, agentDefinitionId?: string, signal?: AbortSignal }} [options]
 */
export async function listFixRuns(
  envId,
  {
    page = 1,
    limit = FIX_RUNS_PAGE_SIZE,
    states = [],
    search = "",
    agentDefinitionId = "",
    signal,
  } = {},
) {
  // A design's environment has no fixes; it isn't on the server yet.
  if (isDesignEnvId(envId)) return { results: [], count: 0 };
  const params = { page, limit };
  if (envId) params.environment_id = envId;
  if (agentDefinitionId) params.agent_definition_id = agentDefinitionId;
  if (states.length) params.state = states.join(",");
  if (search) params.search = search;
  const res = await axios.get(endpoints.agentFixRuns.list(), {
    params,
    signal,
  });
  return res.data;
}

export async function getFixRun(fixId, { signal } = {}) {
  const res = await axios.get(endpoints.agentFixRuns.detail(fixId), {
    signal,
  });
  return res.data;
}

export const isNotFound = (error) => getApiErrorStatus(error) === 404;

// Only a list showing a live fix polls, so a list of other statuses (Ready for
// review, say) would miss the fix that just reached it. The list that saw it
// live refreshes every list of the environment once it ends.
// The Epochs page lists several environments, so there each ended fix refreshes
// its own.
function useRefreshWhenAFixEnds(envId, results) {
  const queryClient = useQueryClient();
  const live = useRef(new Set());
  useEffect(() => {
    const fixes = results ?? [];
    const ended = new Set(
      fixes
        .filter((f) => live.current.has(f.id) && !FIX_LIVE_STATES.has(f.state))
        .map((f) => envId || f.environment_id),
    );
    live.current = new Set(
      fixes.filter((f) => FIX_LIVE_STATES.has(f.state)).map((f) => f.id),
    );
    ended.forEach((one) => refreshFixRuns(queryClient, one));
  }, [envId, results, queryClient]);
}

// 0-based page in, like the other environment lists; count is the server's
// total across pages, of the given states when there are some. Polls while a
// fix on the visible page is live. Asks nothing when the org lacks Fix my
// agent, since the list answers 402 there.
export function useEnvironmentFixRuns(
  envId,
  { page = 0, pageSize = FIX_RUNS_PAGE_SIZE, states = [] } = {},
) {
  const key = fixRunsKey(envId, page, pageSize, states);
  return useFixRunsList({
    key,
    envId,
    page,
    pageSize,
    states,
    enabled: !!envId,
    // The environment and the states name the list; the page does not.
    listOf: (k) => `${k[1]}|${k[4]}`,
  });
}

// The Epochs page (and an agent's Epochs tab): the epochs of every environment
// in the workspace, or of `envId` / `agentDefinitionId` alone, as
// useEnvironmentFixRuns reads them. `environmentCounts` says how many each
// environment on the page has across every page.
export function useWorkspaceFixRuns({
  envId = "",
  agentDefinitionId = "",
  page = 0,
  pageSize = FIX_RUNS_PAGE_SIZE,
  states = [],
  search = "",
  enabled = true,
} = {}) {
  const key = workspaceFixRunsKey({
    envId,
    agentDefinitionId,
    page,
    pageSize,
    states,
    search,
  });
  return useFixRunsList({
    key,
    envId,
    agentDefinitionId,
    page,
    pageSize,
    states,
    search,
    enabled,
    // The filters name the list (workspaceFixRunsKey); the page does not.
    listOf: (k) => JSON.stringify(k[WORKSPACE_FIX_RUNS_KEY.length]),
  });
}

function useFixRunsList({
  key,
  envId,
  agentDefinitionId = "",
  page,
  pageSize,
  states,
  search = "",
  enabled,
  listOf,
}) {
  const queryClient = useQueryClient();
  const { allowed, isLoading: capabilityLoading } = useFeatureAllowed(
    CAPABILITY.FIX_MY_AGENT,
  );
  const pageVisible = usePageVisible();
  const [hasLive, setHasLive] = useState(false);
  const dataRef = useRef(null);
  const debounceTimerRef = useRef(null);
  const queueTimerRef = useRef(null);

  useEffect(
    () => () => {
      if (debounceTimerRef.current) clearTimeout(debounceTimerRef.current);
      if (queueTimerRef.current) clearTimeout(queueTimerRef.current);
    },
    [],
  );

  const { connected } = useEpochSocket({
    enabled: Boolean(allowed && enabled && (hasLive || pageVisible)),
    environmentId: envId || null,
    onEvent: (msg) => {
      if (msg?.type === "reconnected") {
        queryClient.invalidateQueries({ queryKey: key });
        return;
      }
      if (msg?.type === "epoch_update") {
        if (
          envId &&
          (!msg.data?.environment_id ||
            String(msg.data.environment_id) !== String(envId))
        ) {
          return;
        }
        if (debounceTimerRef.current) clearTimeout(debounceTimerRef.current);
        const targetEnvId = msg.data?.environment_id || envId;
        debounceTimerRef.current = setTimeout(() => {
          debounceTimerRef.current = null;
          refreshFixRuns(queryClient, targetEnvId);
        }, nextEpochUpdateDelayMs());
        return;
      }
      if (msg?.type === "epoch_queue_changed") {
        const queuedIds = (dataRef.current?.results ?? [])
          .filter((f) => f.state === "queued")
          .map((f) => String(f.id));
        if (queuedIds.length === 0) return;
        const affected = msg.data?.affected_fix_run_ids;
        if (
          Array.isArray(affected) &&
          affected.length > 0 &&
          !queuedIds.some((id) => affected.includes(id))
        ) {
          return;
        }
        if (queueTimerRef.current) return;
        const jitter = 500 + Math.floor(Math.random() * 1500);
        queueTimerRef.current = setTimeout(() => {
          queueTimerRef.current = null;
          queryClient.invalidateQueries({ queryKey: key });
        }, jitter);
      }
    },
  });

  const { data, isLoading, error, refetch } = useQuery({
    queryKey: key,
    queryFn: ({ signal }) =>
      listFixRuns(envId, {
        page: page + 1,
        limit: pageSize,
        states,
        search,
        agentDefinitionId,
        signal,
      }),
    enabled: allowed && enabled,
    staleTime: ENVIRONMENT_LIST_STALE_TIME_MS,
    refetchOnWindowFocus: false,
    refetchIntervalInBackground: false,
    // The list says why it failed, and steps back from a page past the end
    // at once: no toast, and no retry of a 404.
    meta: { errorHandled: true },
    retry: (failures, failure) => !isNotFound(failure) && failures < 1,
    // Another page keeps the last one on screen while it loads; another
    // environment or filter never shows the last one's fixes.
    placeholderData: (previous, previousQuery) =>
      previousQuery && listOf(previousQuery.queryKey) === listOf(key)
        ? previous
        : undefined,
    refetchInterval: (query) =>
      (query.state.data?.results || []).some((f) =>
        FIX_LIVE_STATES.has(f.state),
      )
        ? connected
          ? FIX_POLL_FALLBACK_MS
          : FIX_POLL_DISCONNECTED_MS
        : false,
  });
  dataRef.current = data;
  const nextHasLive = (data?.results || []).some((f) =>
    FIX_LIVE_STATES.has(f.state),
  );
  useEffect(() => {
    setHasLive(nextHasLive);
  }, [nextHasLive]);
  useRefreshWhenAFixEnds(envId, data?.results);
  const fixes = data?.results ?? [];
  return {
    fixes,
    count: data?.count ?? 0,
    environmentCounts: data?.environment_counts ?? {},
    // Every environment with an epoch, whatever the page or filter.
    environments: data?.environments ?? NO_ENVIRONMENTS,
    isLoading: capabilityLoading || isLoading,
    // A page past the end answers 404: the list's page can step back.
    error,
    refetch,
  };
}

export function useFixRun(fixId) {
  const queryClient = useQueryClient();
  const [socketTarget, setSocketTarget] = useState({
    wanted: false,
    environmentId: null,
  });
  const dataRef = useRef(null);
  const queueTimerRef = useRef(null);

  useEffect(
    () => () => {
      if (queueTimerRef.current) clearTimeout(queueTimerRef.current);
    },
    [],
  );

  const { connected } = useEpochSocket({
    enabled: Boolean(fixId && socketTarget.wanted),
    environmentId: socketTarget.environmentId,
    fixRunId: fixId || null,
    onEvent: (msg) => {
      if (!fixId) return;
      if (msg?.type === "reconnected") {
        queryClient.invalidateQueries({ queryKey: fixRunKey(fixId) });
        return;
      }
      if (msg?.type === "epoch_update") {
        if (
          !msg.data?.fix_run_id ||
          String(msg.data.fix_run_id) !== String(fixId)
        )
          return;
        queryClient.invalidateQueries({ queryKey: fixRunKey(fixId) });
        if (msg.data?.state && !FIX_LIVE_STATES.has(msg.data.state)) {
          const targetEnvId =
            msg.data?.environment_id || dataRef.current?.environment_id;
          if (targetEnvId) refreshFixRuns(queryClient, targetEnvId);
        }
        return;
      }
      if (msg?.type === "epoch_queue_changed") {
        if (dataRef.current?.state !== "queued") return;
        const affected = msg.data?.affected_fix_run_ids;
        if (
          Array.isArray(affected) &&
          affected.length > 0 &&
          !affected.some((id) => String(id) === String(fixId))
        ) {
          return;
        }
        if (queueTimerRef.current) return;
        const jitter = 200 + Math.floor(Math.random() * 1300);
        queueTimerRef.current = setTimeout(() => {
          queueTimerRef.current = null;
          queryClient.invalidateQueries({ queryKey: fixRunKey(fixId) });
        }, jitter);
      }
    },
  });

  const { data, isLoading, error } = useQuery({
    queryKey: fixRunKey(fixId),
    queryFn: ({ signal }) => getFixRun(fixId, { signal }),
    enabled: !!fixId,
    refetchOnWindowFocus: false,
    refetchIntervalInBackground: false,
    refetchInterval: (query) =>
      fixPollInterval(query.state.data, { socketConnected: connected }),
  });
  dataRef.current = data;
  const needsLiveSocket = Boolean(
    fixId &&
      data &&
      (FIX_LIVE_STATES.has(data.state) || data.eval_grading === "pending"),
  );
  const nextEnvironmentId = needsLiveSocket
    ? data?.environment_id || null
    : null;
  useEffect(() => {
    setSocketTarget((prev) =>
      prev.wanted === needsLiveSocket && prev.environmentId === nextEnvironmentId
        ? prev
        : { wanted: needsLiveSocket, environmentId: nextEnvironmentId },
    );
  }, [needsLiveSocket, nextEnvironmentId]);
  return { fix: data, isLoading, error };
}

const PATCH_OFFER_CODES = new Set([
  "fix_github_not_connected",
  "fix_github_commit_unknown",
  "github_repository_invalid",
]);

export function fixErrorOf(error) {
  const data = getApiErrorData(error);
  const status = getApiErrorStatus(error);
  if (status === 402) {
    const stringCode =
      typeof data.error === "string" && /^[a-z][a-z0-9_]*$/.test(data.error)
        ? data.error
        : null;
    const entitlement = data.upgrade_required === true;
    return {
      code: stringCode || (entitlement ? "entitlement" : "usage"),
      message:
        (typeof data.error === "object" && data.error?.message) ||
        data.message ||
        "",
      offerPatch: false,
    };
  }
  const code = typeof data.error === "string" ? data.error : data.code;
  return {
    code: code || "unknown",
    message: data.message || "",
    offerPatch: PATCH_OFFER_CODES.has(code),
  };
}

export const patchFileName = (fixId, attempt) =>
  `fix-${fixId}-attempt-${attempt}.patch`;

export async function stopFixRun(fixId) {
  const res = await axios.post(endpoints.agentFixRuns.stop(fixId), {});
  return res.data;
}

// The winner ships as is; a trial only its must-pass check refused ships with
// the user's reason (options.overrideReason).
export async function shipCandidate(fix, candidateId, options = {}) {
  const body = options?.overrideReason
    ? { override_reason: options.overrideReason }
    : {};
  // Verify-a-change checks a version the user already created (no diff patch), so
  // shipping always activates that version as the environment's default.
  const verifyChange = Boolean(
    fix.request?.verify_change?.candidate_agent_version_id,
  );
  if (!verifyChange && fix.agent?.kind === "github") {
    const res = await axios.post(
      endpoints.agentFixRuns.pullRequest(fix.id, candidateId),
      body,
    );
    return { kind: "pull_request", url: res.data?.pull_request_url };
  }
  const res = await axios.post(
    endpoints.agentFixRuns.makeDefault(fix.id, candidateId),
    body,
  );
  const outcome = res.data?.outcome;
  // `validating`: it becomes the default once its pairing passes a check.
  return {
    kind: ["already_default", "validating"].includes(outcome)
      ? outcome
      : "activated",
  };
}

export async function fetchCandidatePatch(fixId, candidateId) {
  const res = await axios.get(
    endpoints.agentFixRuns.patch(fixId, candidateId),
    { responseType: "text" },
  );
  return res.data;
}

const refreshFix = (queryClient, fix) => {
  queryClient.invalidateQueries({ queryKey: fixRunKey(fix.id) });
  refreshFixRuns(queryClient, fix.environment_id);
};

export function useStopFixRun(fixId) {
  const queryClient = useQueryClient();
  return useMutation({
    meta: { errorHandled: true },
    mutationFn: () => stopFixRun(fixId),
    onSuccess: (fix) => fix && refreshFix(queryClient, fix),
  });
}

// A failed fix started again: a new fix with the same request, which reuses the
// check runs the failed one finished.
export async function retryFixRun(fixId) {
  const res = await axios.post(endpoints.agentFixRuns.retry(fixId), {});
  return res.data;
}

export function useRetryFixRun(fix) {
  const queryClient = useQueryClient();
  return useMutation({
    meta: { errorHandled: true },
    mutationFn: () => retryFixRun(fix.id),
    onSuccess: () => refreshFix(queryClient, fix),
  });
}

export async function toggleNotifyFixRun(fixId, enabled) {
  const body = enabled == null ? {} : { enabled: Boolean(enabled) };
  const res = await axios.post(endpoints.agentFixRuns.notify(fixId), body);
  return res.data;
}

export function useToggleNotifyFixRun(fix) {
  const queryClient = useQueryClient();
  return useMutation({
    meta: { errorHandled: true },
    mutationFn: (enabled) => toggleNotifyFixRun(fix.id, enabled),
    onSuccess: (data) => {
      if (data && typeof data.notify_me === "boolean") {
        queryClient.setQueryData(fixRunKey(fix.id), (prev) =>
          prev ? { ...prev, notify_me: data.notify_me } : prev,
        );
      }
      refreshFix(queryClient, fix);
    },
  });
}

export async function continueFixRun(
  fixId,
  { budgetCredits, extraMinutes, notifyMe = false },
) {
  const body = {
    ...(budgetCredits != null ? { budget_credits: budgetCredits } : {}),
    ...(extraMinutes != null ? { extra_minutes: extraMinutes } : {}),
    ...(notifyMe ? { notify_me: true } : {}),
  };
  const res = await axios.post(endpoints.agentFixRuns.continueRun(fixId), body);
  return res.data;
}

export function useContinueFixRun(fix) {
  const queryClient = useQueryClient();
  return useMutation({
    meta: { errorHandled: true },
    mutationFn: (
      /** @type {{ budgetCredits?: number, extraMinutes?: number, notifyMe?: boolean }} */ opts,
    ) => continueFixRun(fix.id, opts),
    onSuccess: (updated) => {
      if (updated?.id) {
        queryClient.setQueryData(fixRunKey(fix.id), (prev) =>
          prev ? { ...prev, ...updated } : updated,
        );
      }
      refreshFix(queryClient, updated ?? fix);
      queryClient.invalidateQueries({ queryKey: ["agent-fix-issues"] });
      queryClient.invalidateQueries({ queryKey: ["agent-fix-issue"] });
    },
  });
}

export async function recheckFixRun(fixId, { notifyMe = false } = {}) {
  const body = notifyMe ? { notify_me: true } : {};
  const res = await axios.post(endpoints.agentFixRuns.recheck(fixId), body);
  return res.data;
}

export function useRecheckFixRun(fix) {
  const queryClient = useQueryClient();
  return useMutation({
    meta: { errorHandled: true },
    mutationFn: (/** @type {{ notifyMe?: boolean } | undefined} */ opts) =>
      recheckFixRun(fix.id, opts),
    onSuccess: () => refreshFix(queryClient, fix),
  });
}

export async function setFixRunDisposition(fixId, closedAs) {
  const res = await axios.post(endpoints.agentFixRuns.disposition(fixId), {
    closed_as: closedAs ?? null,
  });
  return res.data;
}

export function useSetFixRunDisposition(fix) {
  const queryClient = useQueryClient();
  return useMutation({
    meta: { errorHandled: true },
    mutationFn: (/** @type {"superseded" | "dismissed" | null} */ closedAs) =>
      setFixRunDisposition(fix.id, closedAs),
    onSuccess: (updated) => {
      if (updated?.id) {
        queryClient.setQueryData(fixRunKey(updated.id), (prev) =>
          prev
            ? {
                ...prev,
                closed_as: updated.closed_as ?? null,
                closed_at: updated.closed_at ?? null,
                closed_by: updated.closed_by ?? null,
                continuable:
                  typeof updated.continuable === "boolean"
                    ? updated.continuable
                    : prev.continuable,
              }
            : prev,
        );
      }
      refreshFix(queryClient, fix);
    },
  });
}

export function useShipCandidate(fix) {
  const queryClient = useQueryClient();
  return useMutation({
    meta: { errorHandled: true },
    mutationFn: (arg) =>
      typeof arg === "string"
        ? shipCandidate(fix, arg)
        : shipCandidate(fix, arg.candidateId, {
            overrideReason: arg.overrideReason,
          }),
    onSuccess: () => {
      refreshFix(queryClient, fix);
      if (fix.environment_id) {
        queryClient.invalidateQueries({
          queryKey: ["agent-fix-verify-options", fix.environment_id],
        });
        queryClient.invalidateQueries({
          queryKey: environmentVersionsKey(fix.environment_id),
        });
        queryClient.invalidateQueries({
          queryKey: ["harness-environment", fix.environment_id],
        });
      }
    },
  });
}

const CALLS_PAGE_SIZE = 200;

// Reads pages until the run's count is reached; a check run can hold more
// calls than one page.
export async function collectAllCalls(fetchPage, pageSize = CALLS_PAGE_SIZE) {
  const rows = [];
  for (let page = 1; ; page += 1) {
    // eslint-disable-next-line no-await-in-loop
    const data = await fetchPage(page, pageSize);
    const results = data?.results ?? [];
    rows.push(...results);
    if (results.length < pageSize || rows.length >= (data?.count ?? 0)) {
      return rows;
    }
  }
}

// One check run's per-call results, mapped the way the run page maps them.
export async function fetchCheckRunTasks(testExecutionId, { signal } = {}) {
  const rows = await collectAllCalls((page, pageSize) =>
    fetchRunCalls(
      testExecutionId,
      { page, page_size: pageSize },
      { signal },
    ),
  );
  return rows.map((row) => mapCallRow(row));
}

// The fix's own check runs are the agent before the change; labels are for
// display only, so every one of them counts as the baseline. Sandbox-free
// verify-change runs have no base check run of their own and compare directly
// against the baseline run (baseline_run / source_run_id).
export function checkRunsForScenarios(fix, candidateId) {
  const candidate = (fix.candidates || []).find((c) => c.id === candidateId);
  const baseRuns = fix.check_runs || [];
  const isVerify = Boolean(
    fix.request?.verify_change?.candidate_agent_version_id,
  );
  const baselineExecId = fix.baseline_run?.id || fix.source_run_id || null;
  const before =
    baseRuns.length > 0
      ? baseRuns
      : isVerify && baselineExecId
        ? [
            {
              id: baselineExecId,
              label: "baseline",
              state: "completed",
              run_id: fix.baseline_run?.run_id ?? null,
              test_execution_id: baselineExecId,
            },
          ]
        : [];
  return {
    before,
    after: candidate?.check_runs || [],
  };
}

// The baseline's and one candidate's check-run results, for the Scenarios
// tab: what the scenario did before the change and after it.
export function useFixScenarioRows(fix, candidateId) {
  const { before: baseline, after: candidateRuns } = checkRunsForScenarios(
    fix,
    candidateId,
  );
  const runs = [...baseline, ...candidateRuns];
  const results = useQueries({
    queries: runs.map((run) => ({
      queryKey: ["agent-fix-run-check-tasks", run.test_execution_id],
      queryFn: ({ signal }) =>
        fetchCheckRunTasks(run.test_execution_id, { signal }),
      enabled: !!run.test_execution_id,
      staleTime: 1000 * 60 * 5,
    })),
  });
  // Each call keeps the check run it came from, so it can link to its run.
  const rowsOf = (list, from) =>
    list.flatMap((r, i) =>
      (r.data ?? []).map((task) => ({ ...task, checkRun: from[i] })),
    );
  return {
    before: rowsOf(results.slice(0, baseline.length), baseline),
    after: rowsOf(results.slice(baseline.length), candidateRuns),
    run: candidateRuns[0],
    isLoading: results.some((r) => r.isLoading),
    isError: results.some((r) => r.isError),
  };
}

export const fixLaunchOptionsKey = (sourceRunId) => [
  "agent-fix-launch-options",
  sourceRunId,
];

export async function getLaunchOptions(sourceRunId, { signal } = {}) {
  const res = await axios.get(endpoints.agentFixRuns.launchOptions(), {
    signal,
    params: { source_run_id: sourceRunId },
  });
  return res.data;
}

// Everything the launch dialog shows and prefills, for one finished run.
// The failing scenarios of a run that an evidence import added: Run Epoch starts a fix on
// them, from the evidence they came from.
export const importedFailingKeys = (options) =>
  (options?.scenarios ?? [])
    .filter((one) => one.evidence_import_id && one.failing_sub_goals?.length)
    .map((one) => one.key);

// Run Epoch's starting cases: the imported failing ones first, then the run's
// other failing cases, only as many as reach the launch minimum. The person can
// still deselect any of them, or add more.
export const epochTargets = (options) => {
  const imported = importedFailingKeys(options);
  const others = (options?.scenarios ?? [])
    .filter((one) => !one.evidence_import_id && one.failing_sub_goals?.length)
    .map((one) => one.key);
  const short = (options?.limits?.scenarios_min ?? 0) - imported.length;
  const added = others.slice(0, Math.max(short, 0));
  return { imported, added, keys: [...imported, ...added] };
};

// What Run Epoch put in the form, so nothing is added silently.
export const epochTargetsNote = ({ imported, added }) => {
  const plural = (n) => (n === 1 ? "" : "s");
  return added.length
    ? `${imported.length} from imported evidence, ${added.length} more failing scenario${plural(added.length)} from this run to reach the minimum`
    : `${imported.length} failing scenario${plural(imported.length)} from imported evidence`;
};

export function useFixLaunchOptions(sourceRunId, { enabled = true } = {}) {
  const { data, isLoading, error } = useQuery({
    queryKey: fixLaunchOptionsKey(sourceRunId),
    queryFn: ({ signal }) => getLaunchOptions(sourceRunId, { signal }),
    enabled: enabled && !!sourceRunId,
  });
  return { options: data, isLoading, error };
}

export async function launchFix(body) {
  const res = await axios.post(endpoints.agentFixRuns.list(), body);
  return res.data;
}

export function useLaunchFix(envId) {
  const queryClient = useQueryClient();
  return useMutation({
    meta: { errorHandled: true },
    mutationFn: (body) => launchFix(body),
    onSuccess: () => refreshFixRuns(queryClient, envId),
  });
}
