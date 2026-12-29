import { useEffect, useRef } from "react";
import {
  useQuery,
  useMutation,
  useQueryClient,
  keepPreviousData,
} from "@tanstack/react-query";
import {
  listScenarios,
  scenarioFromApi,
  amendScenarios,
  scenarioCoverage,
  validateScenarios,
  getScenarioValidation,
  getRunningScenarioValidation,
  archiveScenario,
  bulkArchiveScenarios,
  restoreScenario,
  getSourceChanges,
} from "src/api/simulate-environments/scenarios";
import {
  isDesignEnvId,
  readDesignAnswers,
} from "src/api/simulate-environments/designDrafts";
import { harnessEnvironmentKey } from "src/api/simulate-environments/environment";
import { myEnvironmentsListKey } from "src/api/simulate-environments/environments";
import {
  environmentVersionsKey,
  refreshDrafts,
} from "src/api/simulate-environments/versions";
import { agentKeys } from "src/api/agents/agentKeys";
import {
  ENVIRONMENT_LIST_STALE_TIME_MS,
  ENVIRONMENT_UPDATE_RESOURCE,
  useEnvironmentStatusSocket,
} from "src/hooks/useEnvironmentStatusSocket";

const designRowsOf = (queryClient, envId) =>
  isDesignEnvId(envId)
    ? { designRows: readDesignAnswers(queryClient, envId).scenarioRows }
    : {};

/**
 * The scenarios list read path, mirroring useMyEnvironments: 0-indexed page in
 * the UI, 1-indexed on the wire, `select: toPage`, and keepPreviousData so a
 * page/filter change holds the current rows on screen instead of flashing empty.
 *
 * Disconnected sockets fall back to polling from 15s. Filters, page
 * and grouping all live in the key, so a poll never resets what the user chose.
 * The `["harness-scenarios", jobId]` prefix lets Phase 2 invalidate the suite
 * after an amend without knowing the current page.
 */

/** @param {string | null | undefined} jobId */
export const harnessScenariosListKey = (jobId) => ["harness-scenarios", jobId];

export const harnessScenariosKey = (
  jobId,
  {
    page = 0,
    pageSize = 25,
    search = "",
    groupBy,
    ordering,
    filters = {},
  } = {},
) => [
  ...harnessScenariosListKey(jobId),
  { page, pageSize, search, groupBy, ordering, filters },
];

/**
 * Map the RAW response to the page the seam reads: mapped rows plus the server's
 * counts, sections and filter catalogue.
 * @param {(import("./scenarios").ServedScenarioList & {
 *   proof_counts?: Partial<import("src/generated/api-contracts/api.schemas").HarnessLifecycleCountsApi>,
 * }) | null | undefined} data
 */
const toPage = (data) => ({
  rows: (Array.isArray(data?.results) ? data.results : []).map(scenarioFromApi),
  total: data?.count ?? 0,
  pageCount: data?.total_pages ?? 1,
  groups: Array.isArray(data?.groups) ? data.groups : [],
  groupBy: data?.group_by ?? "",
  groupings: Array.isArray(data?.groupings) ? data.groupings : [],
  fields: Array.isArray(data?.fields) ? data.fields : [],
  scenarioEditing: data?.scenario_editing ?? null,
  levelLabels: data?.level_labels ?? {},
  // Proved, kept as written and not proved over the whole suite; the lifecycle counts carry the
  // same three keys plus the four states and replace the proof counts when present.
  proofCounts: data?.lifecycle_counts ?? data?.proof_counts ?? null,
  mustPassSummary: data?.must_pass_summary ?? null,
  qualityReviewCounts: data?.quality_review_counts ?? null,
  // The scenario fields only the grader reads, decided by the environment's rules.
  privateFields: Array.isArray(data?.private_fields) ? data.private_fields : [],
});

/**
 * @param {{
 *   jobId?: string | null,
 *   page?: number,
 *   pageSize?: number,
 *   search?: string,
 *   groupBy?: string | null,
 *   ordering?: string | null,
 *   filters?: Record<string, string | string[]>,
 * }} [options]
 */
export function useHarnessScenarios({
  jobId,
  page = 0,
  pageSize = 25,
  search = "",
  groupBy,
  ordering,
  filters = {},
} = {}) {
  const queryClient = useQueryClient();
  const isEnabled = Boolean(jobId);
  const { fallbackRefetchInterval } = useEnvironmentStatusSocket({
    enabled: isEnabled,
    matches: (event) =>
      (event.resource === ENVIRONMENT_UPDATE_RESOURCE.HARNESS_JOB ||
        event.resource === ENVIRONMENT_UPDATE_RESOURCE.CONVERSATION ||
        event.resource === ENVIRONMENT_UPDATE_RESOURCE.VERSIONING ||
        event.resource === ENVIRONMENT_UPDATE_RESOURCE.SOURCE_GENERATION ||
        event.resource === ENVIRONMENT_UPDATE_RESOURCE.EVIDENCE_IMPORT) &&
      (event.environment_id === String(jobId) ||
        event.job_id === String(jobId)),
    onInvalidate: () => {
      queryClient.invalidateQueries({
        queryKey: harnessScenariosListKey(jobId),
      });
    },
  });

  return useQuery({
    queryKey: harnessScenariosKey(jobId, {
      page,
      pageSize,
      search,
      groupBy,
      ordering,
      filters,
    }),
    queryFn: ({ signal }) =>
      listScenarios(
        jobId,
        {
          page: page + 1,
          limit: pageSize,
          search,
          group_by: groupBy,
          ordering,
          ...filters,
        },
        { signal, ...designRowsOf(queryClient, jobId) },
      ),
    select: toPage,
    placeholderData: keepPreviousData,
    staleTime: ENVIRONMENT_LIST_STALE_TIME_MS,
    refetchOnWindowFocus: false,
    refetchIntervalInBackground: false,
    refetchInterval: (q) =>
      fallbackRefetchInterval(q, { active: true, baseMs: 15_000 }),
    enabled: isEnabled,
  });
}

// The coverage grid key sits UNDER the list prefix, so one invalidate of
// `harnessScenariosListKey(jobId)` after an amend refetches both the list and
// the coverage. The grid changes with the filter but not the page, so search +
// filters + the two axes are the only things in the key.
export const harnessScenarioCoverageKey = (
  jobId,
  { search = "", filters = {}, rowAxis, colAxis } = {},
) => [
  ...harnessScenariosListKey(jobId),
  "coverage",
  { search, filters, rowAxis, colAxis },
];

export function useScenarioCoverage(
  jobId,
  { search = "", filters = {}, rowAxis, colAxis } = {},
) {
  const queryClient = useQueryClient();
  return useQuery({
    queryKey: harnessScenarioCoverageKey(jobId, {
      search,
      filters,
      rowAxis,
      colAxis,
    }),
    queryFn: ({ signal }) =>
      scenarioCoverage(
        jobId,
        {
          search,
          // Send an axis only when the user picked one, so the server default
          // (task × overlay) stands until then.
          ...(rowAxis ? { row_axis: rowAxis } : {}),
          ...(colAxis ? { col_axis: colAxis } : {}),
          ...filters,
        },
        { signal, ...designRowsOf(queryClient, jobId) },
      ),
    placeholderData: keepPreviousData,
    staleTime: ENVIRONMENT_LIST_STALE_TIME_MS,
    refetchOnWindowFocus: false,
    enabled: Boolean(jobId),
  });
}

// Edit / delete scenarios through the amend route. The caller surfaces the
// receipts (including `why` on a refusal), so the global error toast is
// suppressed. A success invalidates the whole scenarios prefix — both the
// visible list page and the coverage grid — since a drop or a re-proof reshapes
// the suite and the counts. An edit to a versioned environment also records a
// new scenario version, so the version history is refreshed too.
/** @param {string} jobId */
export function useAmendScenarios(jobId) {
  const queryClient = useQueryClient();
  return useMutation({
    meta: { errorHandled: true },
    mutationFn: (/** @type {import("./scenarios").ScenarioAmend} */ body) =>
      amendScenarios(jobId, body),
    onSuccess: () => {
      queryClient.invalidateQueries({
        queryKey: harnessScenariosListKey(jobId),
      });
      // The header and tab badge read the scenario count from the detail.
      queryClient.invalidateQueries({ queryKey: harnessEnvironmentKey(jobId) });
      // Only the list: a saved version's own diff and scenarios never change.
      queryClient.invalidateQueries({
        queryKey: environmentVersionsKey(jobId),
        exact: true,
      });
      queryClient.invalidateQueries({ queryKey: myEnvironmentsListKey() });
      queryClient.invalidateQueries({ queryKey: agentKeys.details });
      queryClient.invalidateQueries({ queryKey: agentKeys.allEnvironments });
      // With versioning on, the edit lands in the unsaved changes.
      refreshDrafts(queryClient, jobId);
    },
  });
}

// A scenario validation can run up to its deadline, so it is read every 15s while it runs.
export const VALIDATION_POLL_MS = 15_000;

// Under the list prefix, so whatever refreshes the list (a validation ending, an archive) reads it again.
export const runningValidationKey = (envId) => [
  ...harnessScenariosListKey(envId),
  "running-validation",
];

// The default pair's validation still running, so a reload or another page follows it. Read again while it runs;
// when it ends, the scenarios and the run plan are read again, since what can run changed.
/** @param {string | null | undefined} envId */
export function useRunningScenarioValidation(envId) {
  const queryClient = useQueryClient();
  const isEnabled = Boolean(envId);
  const { fallbackRefetchInterval } = useEnvironmentStatusSocket({
    enabled: isEnabled,
    matches: (event) =>
      (event.resource === ENVIRONMENT_UPDATE_RESOURCE.VERSIONING ||
        event.resource === ENVIRONMENT_UPDATE_RESOURCE.HARNESS_JOB) &&
      (event.environment_id === String(envId) ||
        event.job_id === String(envId)),
    onInvalidate: () => {
      queryClient.invalidateQueries({
        queryKey: runningValidationKey(envId),
        exact: true,
      });
    },
  });
  const query = useQuery({
    queryKey: runningValidationKey(envId),
    queryFn: ({ signal }) => getRunningScenarioValidation(envId, { signal }),
    enabled: isEnabled,
    refetchOnWindowFocus: false,
    refetchIntervalInBackground: false,
    refetchInterval: (q) =>
      fallbackRefetchInterval(q, {
        active: Boolean(q.state.data?.job_id),
        baseMs: VALIDATION_POLL_MS,
      }),
    meta: { errorHandled: true },
  });
  const jobId = query.data?.job_id ?? null;
  const was = useRef(jobId);
  useEffect(() => {
    if (was.current && !jobId) {
      queryClient.invalidateQueries({
        queryKey: harnessScenariosListKey(envId),
      });
      queryClient.invalidateQueries({
        queryKey: [...environmentVersionsKey(envId), "run-plan"],
      });
    }
    was.current = jobId;
  }, [jobId, envId, queryClient]);
  return query;
}

/** @param {string} envId */
export function useValidateScenarios(envId) {
  const queryClient = useQueryClient();
  return useMutation({
    meta: { errorHandled: true },
    mutationFn: (
      /** @type {{ keys?: string[], reproveAll?: boolean } | undefined} */ args = {},
    ) => validateScenarios(envId, args),
    onSuccess: () => {
      queryClient.invalidateQueries({
        queryKey: runningValidationKey(envId),
        exact: true,
      });
    },
  });
}

/**
 * Poll one validation until it settles, then refetch the list so each case shows its new state.
 * @param {string | null | undefined} envId
 * @param {string | null | undefined} validationJobId
 */
export function useScenarioValidation(envId, validationJobId) {
  const queryClient = useQueryClient();
  const isEnabled = Boolean(envId && validationJobId);
  const queryKey = ["harness-scenario-validation", envId, validationJobId];
  const { fallbackRefetchInterval } = useEnvironmentStatusSocket({
    enabled: isEnabled,
    matches: (event) =>
      (event.resource === ENVIRONMENT_UPDATE_RESOURCE.VERSIONING ||
        event.resource === ENVIRONMENT_UPDATE_RESOURCE.HARNESS_JOB) &&
      (event.environment_id === String(envId) ||
        event.job_id === String(validationJobId) ||
        event.job_id === String(envId)),
    onInvalidate: () => {
      queryClient.invalidateQueries({ queryKey });
    },
  });

  return useQuery({
    // Outside the list prefix: a key under it would be refetched by the invalidate below, forever.
    queryKey,
    queryFn: async ({ signal }) => {
      const status = await getScenarioValidation(envId, validationJobId, {
        signal,
      });
      if (status.state !== "validating") {
        queryClient.invalidateQueries({
          queryKey: harnessScenariosListKey(envId),
        });
      }
      return status;
    },
    enabled: isEnabled,
    refetchOnWindowFocus: false,
    refetchIntervalInBackground: false,
    refetchInterval: (query) =>
      fallbackRefetchInterval(query, {
        active: !query.state.data || query.state.data.state === "validating",
        baseMs: VALIDATION_POLL_MS,
      }),
    meta: { errorHandled: true },
  });
}

/**
 * Archive or restore one scenario; the caller reads `live` and `lifecycle` from the answer.
 * @param {string} envId
 */
export function useArchiveScenario(envId) {
  const queryClient = useQueryClient();
  return useMutation({
    meta: { errorHandled: true },
    /** @param {{ key: string, reason?: string, restore?: boolean }} change */
    mutationFn: ({ key, reason, restore = false }) =>
      restore
        ? restoreScenario(envId, key)
        : archiveScenario(envId, key, reason),
    onSuccess: (data) => {
      queryClient.invalidateQueries({
        queryKey: harnessScenariosListKey(envId),
      });
      queryClient.invalidateQueries({ queryKey: harnessEnvironmentKey(envId) });
      queryClient.invalidateQueries({ queryKey: myEnvironmentsListKey() });
      queryClient.invalidateQueries({ queryKey: agentKeys.details });
      queryClient.invalidateQueries({ queryKey: agentKeys.allEnvironments });
      // A restore that isn't live lands in the unsaved changes.
      if (data?.live === false) refreshDrafts(queryClient, envId);
    },
  });
}

/** @param {string} envId */
export function useBulkArchiveScenarios(envId) {
  const queryClient = useQueryClient();
  return useMutation({
    meta: { errorHandled: true },
    /** @param {{ scenarioKeys: string[], reason?: string }} selection */
    mutationFn: ({ scenarioKeys, reason }) =>
      bulkArchiveScenarios(envId, { scenarioKeys, reason }),
    onSuccess: () => {
      queryClient.invalidateQueries({
        queryKey: harnessScenariosListKey(envId),
      });
      queryClient.invalidateQueries({ queryKey: harnessEnvironmentKey(envId) });
      queryClient.invalidateQueries({ queryKey: myEnvironmentsListKey() });
      queryClient.invalidateQueries({ queryKey: agentKeys.details });
      queryClient.invalidateQueries({ queryKey: agentKeys.allEnvironments });
    },
  });
}

// The rules and files an environment version changed that scenarios cite, before and after.
export function useSourceChanges(envId, versionId, { enabled = true } = {}) {
  return useQuery({
    queryKey: [...harnessScenariosListKey(envId), "source-changes", versionId],
    queryFn: ({ signal }) => getSourceChanges(envId, versionId, { signal }),
    meta: { errorHandled: true },
    enabled: Boolean(enabled && envId && versionId),
  });
}
