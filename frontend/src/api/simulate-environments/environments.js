import { useEffect, useState } from "react";
import {
  keepPreviousData,
  notifyManager,
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";
import {
  createHarnessJob,
  harnessIdempotencyKey,
  uploadHarnessSecretFile,
} from "src/api/harness/harness";
import { draftToPreflightPayload } from "src/api/simulate-environments/preflightPayload";
import {
  listHarnessEnvironments,
  deleteHarnessEnvironment,
  renameHarnessEnvironment,
  updateHarnessEnvironmentEgressDomains,
  addSuggestedEvaluation,
  deleteAppliedEvaluation,
  setEvaluationRequirement,
  updateAppliedEvaluation,
  addRunEvaluation,
} from "src/api/simulate-environments/harnessEnvironments";
import { harnessEnvironmentKey } from "src/api/simulate-environments/environment";
import { harnessJobKeys } from "src/api/simulate-environments/harnessJobKeys";
import { refreshGradedRun } from "src/api/simulate-environments/runEvals";
import { agentKeys } from "src/api/agents/agentKeys";
import { harnessEnvToRow } from "src/api/simulate-environments/harnessJobToRow";
import {
  AWAITING_APPROVAL_STAGE,
  AWAITING_USER_INPUT_STAGE,
  SOURCE_READ_FAILED_STAGE,
  SOURCE_NEEDS_REPAIR_STAGE,
  ENV_STATUS,
  LIVE_ENV_STATUSES,
  NOT_PROVIDED,
  PARKED_REFETCH_MS,
} from "src/api/simulate-environments/environmentStatus";
import {
  EMPTY_ENV_FILTERS,
  buildEnvironmentListParams,
} from "src/api/simulate-environments/environmentListParams";
import {
  ENVIRONMENT_UPDATE_RESOURCE,
  ENVIRONMENTS_TABLE_STALE_TIME_MS,
  useEnvironmentStatusSocket,
} from "src/hooks/useEnvironmentStatusSocket";

export const SIMULATE_ENVIRONMENTS_KEY = ["simulate-environments"];
// The prefix every page of the list shares — invalidating it refetches whatever
// page is currently shown.
export const myEnvironmentsListKey = () => [
  ...SIMULATE_ENVIRONMENTS_KEY,
  "list",
];
// Keyed by the request it makes, so a filtered page and the unfiltered one
// are separate cache entries and the poll refetches with the same filters.
export const myEnvironmentsQueryKey = (
  page = 0,
  pageSize = 25,
  filters = EMPTY_ENV_FILTERS,
) => [
  ...myEnvironmentsListKey(),
  buildEnvironmentListParams({ page, pageSize, filters }),
];

// Map the RAW paginated payload ({ count, …, results }) to the page the table
// needs: the mapped rows plus the server's total row count for the pager.
// `statusCounts` covers every environment, not just this page or filter;
// NOT_PROVIDED until the backend sends it.
const toPage = (data) => ({
  rows: (Array.isArray(data?.results) ? data.results : []).map(harnessEnvToRow),
  total: data?.count ?? 0,
  statusCounts:
    data && Object.hasOwn(data, "status_counts")
      ? data.status_counts
      : NOT_PROVIDED,
});

// A build takes minutes, so a calmer poll still flips a row soon after it finishes
// without re-reading the whole page every few seconds.
const LIST_REFETCH_MS = 10000;

const isParkedRow = (row) =>
  row?.stage === AWAITING_USER_INPUT_STAGE ||
  row?.stage === SOURCE_READ_FAILED_STAGE ||
  row?.stage === SOURCE_NEEDS_REPAIR_STAGE ||
  row?.status === ENV_STATUS.NEEDS_INPUT ||
  row?.status === ENV_STATUS.SOURCE_FAILED ||
  row?.status === ENV_STATUS.NEEDS_REVIEW ||
  (row?.stage === AWAITING_APPROVAL_STAGE && row?.source_kind !== "design");

export const listRefetchInterval = (data) => {
  const live = (data?.results ?? []).filter((row) =>
    LIVE_ENV_STATUSES.has(row?.status),
  );
  if (live.some((row) => !isParkedRow(row))) return LIST_REFETCH_MS;
  return live.length ? PARKED_REFETCH_MS : false;
};

const listStatusSignature = (data) =>
  (data?.results ?? [])
    .map((row) => `${row?.id ?? ""}:${row?.status ?? ""}:${row?.stage ?? ""}`)
    .join("|");

// Server-paginated: `page` is the table's 0-indexed page, the endpoint is
// 1-indexed. keepPreviousData holds the current page on screen while the next
// one loads, so paging doesn't flash an empty table.
export function useMyEnvironments({
  page = 0,
  pageSize = 25,
  filters = EMPTY_ENV_FILTERS,
  enabled = true,
} = {}) {
  const queryClient = useQueryClient();
  const { fallbackRefetchInterval } = useEnvironmentStatusSocket({
    enabled,
    dedupeKey: myEnvironmentsListKey(),
    matches: (event) =>
      event.resource === ENVIRONMENT_UPDATE_RESOURCE.HARNESS_JOB ||
      event.resource === ENVIRONMENT_UPDATE_RESOURCE.BENCHMARK_IMPORT ||
      event.resource === ENVIRONMENT_UPDATE_RESOURCE.SOURCE_REVIEW,
    onInvalidate: () => {
      queryClient.invalidateQueries({ queryKey: myEnvironmentsListKey() });
    },
  });

  return useQuery({
    queryKey: myEnvironmentsQueryKey(page, pageSize, filters),
    queryFn: ({ signal }) =>
      listHarnessEnvironments(
        buildEnvironmentListParams({ page, pageSize, filters }),
        { signal },
      ),
    select: toPage,
    enabled,
    placeholderData: keepPreviousData,
    staleTime: ENVIRONMENTS_TABLE_STALE_TIME_MS,
    refetchOnWindowFocus: false,
    refetchIntervalInBackground: false,
    refetchInterval: (query) => {
      const baseMs = listRefetchInterval(query.state.data);
      return fallbackRefetchInterval(query, {
        active: baseMs !== false,
        baseMs: baseMs || LIST_REFETCH_MS,
        signature: listStatusSignature(query.state.data),
      });
    },
  });
}

const UNFILTERED_PARAM_KEYS = new Set(["page", "limit"]);

const listedTotalOf = (query) => {
  const data = query.state.data;
  if (Number.isInteger(data?.listed_total)) return data.listed_total;
  const params = query.queryKey[myEnvironmentsListKey().length] || {};
  const unfiltered = Object.keys(params).every((key) =>
    UNFILTERED_PARAM_KEYS.has(key),
  );
  return unfiltered && Number.isInteger(data?.count) ? data.count : null;
};

export const readListedEnvironmentsTotal = (queryClient) => {
  const queries = queryClient
    .getQueryCache()
    .findAll({ queryKey: myEnvironmentsListKey() });
  let latest = null;
  let latestAt = -1;
  queries.forEach((query) => {
    const total = listedTotalOf(query);
    if (total !== null && query.state.dataUpdatedAt > latestAt) {
      latest = total;
      latestAt = query.state.dataUpdatedAt;
    }
  });
  return {
    total: latest,
    isError:
      latest === null &&
      queries.some((query) => query.state.status === "error"),
  };
};

export function useListedEnvironmentsTotal() {
  const queryClient = useQueryClient();
  const [listed, setListed] = useState(() =>
    readListedEnvironmentsTotal(queryClient),
  );
  useEffect(() => {
    const refresh = () => {
      const next = readListedEnvironmentsTotal(queryClient);
      setListed((current) =>
        current.total === next.total && current.isError === next.isError
          ? current
          : next,
      );
    };
    refresh();
    return queryClient
      .getQueryCache()
      .subscribe(notifyManager.batchCalls(refresh));
  }, [queryClient]);
  return listed;
}

export const refreshAfterEnvironmentDelete = (queryClient, deletedIds = []) => {
  const ids = Array.isArray(deletedIds)
    ? deletedIds.filter(Boolean)
    : [deletedIds].filter(Boolean);
  ids.forEach((id) => {
    queryClient.removeQueries({ queryKey: harnessEnvironmentKey(id) });
    queryClient.removeQueries({ queryKey: harnessJobKeys.detail(id) });
  });
  queryClient.invalidateQueries({ queryKey: myEnvironmentsListKey() });
  queryClient.invalidateQueries({ queryKey: agentKeys.connected });
  queryClient.invalidateQueries({ queryKey: agentKeys.details });
  queryClient.invalidateQueries({ queryKey: agentKeys.allEnvironments });
  queryClient.invalidateQueries({ queryKey: agentKeys.allRuns });
  queryClient.invalidateQueries({ queryKey: agentKeys.allVersionLists });
};

export function useDeleteEnvironment() {
  const queryClient = useQueryClient();
  return useMutation({
    // The caller shows its own error snackbar; suppress the global one.
    meta: { errorHandled: true },
    mutationFn: (/** @type {string} */ id) => deleteHarnessEnvironment(id),
    // Refetch the visible page (its rows shift up from later pages), rather than
    // filtering one page in place — which server pagination can't do correctly.
    onSuccess: (_data, id) => refreshAfterEnvironmentDelete(queryClient, [id]),
  });
}

export function useDeleteEnvironments() {
  const queryClient = useQueryClient();
  return useMutation({
    meta: { errorHandled: true },
    mutationFn: async (/** @type {{ id: string }[]} */ environments) => {
      const results = await Promise.allSettled(
        environments.map((env) => deleteHarnessEnvironment(env.id)),
      );
      const deleted = [];
      const failed = [];
      results.forEach((result, index) => {
        const env = environments[index];
        if (result.status === "fulfilled") {
          deleted.push(env);
        } else {
          failed.push({ env, error: result.reason });
        }
      });
      return { deleted, failed };
    },
    onSettled: (result) =>
      refreshAfterEnvironmentDelete(
        queryClient,
        (result?.deleted ?? []).map((env) => env.id),
      ),
  });
}

// Rename. The only editable field is the name; the response is the full
// environment detail with `overview.name` updated, so seed the detail cache from it
// (no refetch) and invalidate the list so the row's name changes there too.
// Blank/too-long/unknown-field bodies come back 400 — the caller surfaces it.
export function useRenameEnvironment() {
  const queryClient = useQueryClient();
  return useMutation({
    meta: { errorHandled: true },
    mutationFn: (/** @type {{ id: string, name: string }} */ { id, name }) =>
      renameHarnessEnvironment(id, name),
    onSuccess: (detail, { id }) => {
      if (detail) queryClient.setQueryData(harnessEnvironmentKey(id), detail);
      queryClient.invalidateQueries({ queryKey: myEnvironmentsListKey() });
      queryClient.invalidateQueries({ queryKey: agentKeys.allEnvironments });
      queryClient.invalidateQueries({ queryKey: agentKeys.allRuns });
      queryClient.invalidateQueries({ queryKey: agentKeys.details });
    },
  });
}

export function useUpdateEnvironmentEgressDomains() {
  const queryClient = useQueryClient();
  return useMutation({
    meta: { errorHandled: true },
    mutationFn: (
      /** @type {{ id: string, allowedEgressDomains: string[] }} */
      { id, allowedEgressDomains },
    ) => updateHarnessEnvironmentEgressDomains(id, allowedEgressDomains),
    onSuccess: (detail, { id }) => {
      if (detail) queryClient.setQueryData(harnessEnvironmentKey(id), detail);
    },
  });
}

// Remove an applied evaluation (soft delete → 204). Re-fetch the detail and
// read `evaluations.selected` rather than dropping the row locally. The caller
// must surface the error: 409 while still building, 404 if already removed.
//
// `onSettled`, not `onSuccess`: a 404 means the row is already gone on the
// server, so the list on screen is the stale one — refetching is exactly what
// reconciles it, and without that the row sits there refusing every retry
// until something else happens to refetch.
//
// This also invalidates every run test's eval list (the remove has only the
// environment id, not the run test's), which the picker's "Added evaluations"
// box reads, so a removed eval can be picked again.
export function useRemoveAppliedEvaluation() {
  const queryClient = useQueryClient();
  return useMutation({
    // The global handler only fires on `error?.result`, which this endpoint's
    // `{"detail": …}` body never has — `EvalsStep` shows the message itself.
    meta: { errorHandled: true },
    mutationFn: (
      /** @type {{ id: string, evalConfigId: string }} */ { id, evalConfigId },
    ) => deleteAppliedEvaluation(id, evalConfigId),
    onSettled: (_data, error, { id }) => {
      queryClient.invalidateQueries({ queryKey: harnessEnvironmentKey(id) });
      queryClient.invalidateQueries({
        queryKey: [...SIMULATE_ENVIRONMENTS_KEY, "run-test"],
      });
      const status = error?.statusCode ?? error?.response?.status;
      if (!error || status === 404) {
        queryClient.invalidateQueries({ queryKey: myEnvironmentsListKey() });
        queryClient.invalidateQueries({ queryKey: agentKeys.allRuns });
        queryClient.invalidateQueries({ queryKey: agentKeys.allEnvironments });
      }
    },
  });
}

// A harness environment's evals live on its run test, like any simulation's,
// so the picker reads and adds them through the run test's own endpoints.
export const environmentRunTestKey = (runTestId) => [
  ...SIMULATE_ENVIRONMENTS_KEY,
  "run-test",
  runTestId,
];

// Every eval bound to the run test — including the result columns the harness
// reports itself — so the picker can show all of them as already added.
export function useEnvironmentRunTest(runTestId, { enabled = true } = {}) {
  return useQuery({
    queryKey: environmentRunTestKey(runTestId),
    // The drawer shows this read's failures itself: a Retry when nothing has
    // loaded, a warning when a refresh fails.
    meta: { errorHandled: true },
    queryFn: async ({ signal }) =>
      (await axios.get(endpoints.runTests.detail(runTestId), { signal })).data,
    enabled: Boolean(runTestId) && enabled,
    select: (data) =>
      Array.isArray(data?.simulate_eval_configs_detail)
        ? data.simulate_eval_configs_detail
        : [],
  });
}

// Edit an eval bound to the environment. The 200 body is the edited row, so it
// replaces that row in the run test's cached list at once — the confirm that
// follows reads the new mapping without waiting on a refetch. The cache holds
// the raw run-test payload (`select` runs on read), hence the unwrap here.
//
// Either way it settles, every run test's eval list is re-read, as a remove
// does: a run page and the picker can each hold one, and after a failure a 404
// means the row is gone on the server, which only a refetch drops from the
// lists on screen.
export function useEditAppliedEvaluation() {
  const queryClient = useQueryClient();
  return useMutation({
    meta: { errorHandled: true },
    mutationFn: (
      /** @type {{ id: string, evalConfigId: string, runTestId: string, body: object }} */
      { id, evalConfigId, body },
    ) => updateAppliedEvaluation(id, evalConfigId, body),
    onSuccess: (updated, { evalConfigId, runTestId }) => {
      queryClient.setQueryData(environmentRunTestKey(runTestId), (raw) =>
        Array.isArray(raw?.simulate_eval_configs_detail)
          ? {
              ...raw,
              simulate_eval_configs_detail:
                raw.simulate_eval_configs_detail.map((c) =>
                  c.id === evalConfigId ? updated : c,
                ),
            }
          : raw,
      );
    },
    onSettled: (_data, _error, { id }) => {
      queryClient.invalidateQueries({ queryKey: harnessEnvironmentKey(id) });
      queryClient.invalidateQueries({
        queryKey: [...SIMULATE_ENVIRONMENTS_KEY, "run-test"],
      });
    },
  });
}

// Add one eval with the person's own mapping, exactly as the simulation page
// does. Refreshing the run test's list here is what moves the new eval out of
// the picker's list and into its "Added evaluations" box.
export function useAddRunTestEval() {
  const queryClient = useQueryClient();
  return useMutation({
    meta: { errorHandled: true },
    mutationFn: (
      /** @type {{ runTestId: string, body: object }} */ { runTestId, body },
    ) =>
      axios.post(endpoints.runTests.addEvals(runTestId), {
        evaluations_config: [body],
      }),
    onSuccess: (_data, { runTestId }) => {
      queryClient.invalidateQueries({
        queryKey: environmentRunTestKey(runTestId),
      });
    },
  });
}

// The run-level add refetches nothing: its 202 is a receipt of grading counts,
// not the detail, so there is nothing to seed here, and the drawer refetches
// the environment detail once, when it closes, where a stale read costs
// nothing.
//
// Add an evaluation from inside a run, by name. Same refusals as the other add
// paths, but the 202 body is the five grading counts rather than the detail.
// The receipt the counts render is this click's confirmation. The counts stay
// on the mutation (`mutation.data`) for the caller to render; they are a
// receipt for one click, not cached state.
export function useAddRunEvaluation() {
  const queryClient = useQueryClient();
  return useMutation({
    meta: { errorHandled: true },
    mutationFn: (
      /** @type {{ id: string, executionId: string, name: string }} */
      { id, executionId, name },
    ) => addRunEvaluation(id, executionId, name),
    onSuccess: (_data, { executionId }) =>
      refreshGradedRun(queryClient, executionId),
  });
}

// Create the real harness job for a build. The draft is mapped to the same
// schema-valid body the preflight used (`draftToPreflightPayload`) — per the
// contract, a create body equals its validated preflight body. The credential
// values the preflight checked ride along write-only as `credential_values`.
// Only the server-minted job id is returned; the raw draft is never echoed back,
// since it can carry source details that would then sit in the mutation cache.
//
// A draft that cannot be built for real (`{ skipped }`) keeps the client-minted
// id, so the mock building path is unchanged for those sources.
export function useBuildEnvironment() {
  const queryClient = useQueryClient();
  return useMutation({
    // The caller surfaces the failure itself (a snackbar on the build page), so
    // opt out of the global mutation-error toast to avoid a double message.
    meta: { errorHandled: true },
    // Its variables hold credential values: drop them once nothing observes it.
    gcTime: 0,
    mutationFn: async ({
      draft,
      credentialValues,
      idempotencyKey,
      sourceSelection,
    } = {}) => {
      const built = draftToPreflightPayload(draft);
      if (built.skipped) {
        return {
          envId: `env-${Date.now().toString(36)}`,
          skipped: built.skipped,
        };
      }
      if (credentialValues && Object.keys(credentialValues).length) {
        built.payload.credential_values = credentialValues;
      }
      if (draft.requiredEnvNames?.length) {
        built.payload.required_env_names = draft.requiredEnvNames;
      }
      if (draft.requiredEnvChoices?.length) {
        built.payload.required_env_choices = draft.requiredEnvChoices;
      }
      if (draft.testFocus) built.payload.test_focus = draft.testFocus;
      if (sourceSelection) built.payload.source_selection = sourceSelection;
      const dto = await createHarnessJob(
        built.payload,
        idempotencyKey || harnessIdempotencyKey(),
      );
      return { envId: dto.job.job_id };
    },
    onSuccess: (result) => {
      // A real job now exists on the server, so the next My-Environments read
      // must include it. The skip path minted a client-side id and created
      // nothing, so it leaves the list alone.
      if (!result.skipped) {
        queryClient.invalidateQueries({ queryKey: myEnvironmentsListKey() });
        queryClient.invalidateQueries({ queryKey: agentKeys.connected });
        queryClient.invalidateQueries({ queryKey: agentKeys.details });
        queryClient.invalidateQueries({ queryKey: agentKeys.allEnvironments });
      }
    },
  });
}

// Upload a credential FILE to the vault (POST /secret-files/) and keep only the
// returned reference — the file bytes never enter the draft, store or cache.
//
// Two names are in play and they are not interchangeable. The upload endpoint
// accepts exactly one label, `GOOGLE_APPLICATION_CREDENTIALS` — Google's own
// variable, whose value is a file PATH — and 422s anything else. The vault
// stores the JSON text rather than a path, so the reply renames it
// `GOOGLE_APPLICATION_CREDENTIALS_JSON`, and that is the name every later step
// uses: the key `agent.secret_refs` is built under, the name the launch check
// scans for, and what the sandbox reads before writing the 0600 file and
// exporting the standard variable itself. So: upload under the plain name, then
// keep whatever the reply calls it. `options` go to the mutation, e.g.
// `gcTime: 0` so a caller's reset() drops the File from the cache at once.
export function useUploadSecretFile(options = {}) {
  return useMutation({
    ...options,
    meta: { errorHandled: true },
    mutationFn: async ({
      file,
      environmentName = "GOOGLE_APPLICATION_CREDENTIALS",
    }) => {
      const formData = new FormData();
      formData.append("file", file);
      formData.append("environment_name", environmentName);
      const res = await uploadHarnessSecretFile(formData);
      return {
        secret_ref: res.secret_ref,
        environment_name: res.environment_name || environmentName,
        name: file.name,
        size: res.size ?? file.size,
      };
    },
  });
}

// TODO: axios.post(endpoints.simulateEnvironments.run(envId))
export function useRunSimulation() {
  return useMutation({
    mutationFn: async (envId) => ({
      envId,
      runId: `run-${Date.now().toString(36)}`,
    }),
  });
}

export function useAddSuggestedEvaluation() {
  const queryClient = useQueryClient();
  return useMutation({
    meta: { errorHandled: true },
    mutationFn: (
      /** @type {{ id?: string, name: string, required?: boolean, passThreshold?: number | null }} */
      { id, ...body },
    ) => addSuggestedEvaluation(id, body),
    onSuccess: (detail, { id }) => {
      if (detail) queryClient.setQueryData(harnessEnvironmentKey(id), detail);
    },
    onSettled: (_data, _error, { id }) => {
      queryClient.invalidateQueries({ queryKey: harnessEnvironmentKey(id) });
      queryClient.invalidateQueries({
        queryKey: [...SIMULATE_ENVIRONMENTS_KEY, "run-test"],
      });
    },
  });
}

export function useSetEvaluationRequirement() {
  const queryClient = useQueryClient();
  return useMutation({
    meta: { errorHandled: true },
    mutationFn: (
      /** @type {{ id: string, evalConfigId: string, required?: boolean, passThreshold?: number | null }} */
      { id, evalConfigId, ...body },
    ) => setEvaluationRequirement(id, evalConfigId, body),
    onSuccess: (detail, { id }) => {
      if (detail) queryClient.setQueryData(harnessEnvironmentKey(id), detail);
      queryClient.invalidateQueries({
        queryKey: [...SIMULATE_ENVIRONMENTS_KEY, "run-test"],
      });
      queryClient.invalidateQueries({ queryKey: myEnvironmentsListKey() });
      queryClient.invalidateQueries({ queryKey: agentKeys.allRuns });
      queryClient.invalidateQueries({ queryKey: agentKeys.allEnvironments });
    },
  });
}
