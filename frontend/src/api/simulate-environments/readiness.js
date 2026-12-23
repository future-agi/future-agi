import { useEffect, useRef } from "react";
import {
  keepPreviousData,
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import axios from "src/utils/axios";
import { apiPath } from "src/api/contracts/api-surface";
import { patchHarnessEnvironmentBlockerField } from "./harnessEnvironments";
import {
  VERSION_PIECES,
  environmentVersionsKey,
  retryServerFailures,
  runPlanKey,
  versionPickFields,
} from "./versions";
import {
  ENVIRONMENT_UPDATE_RESOURCE,
  MIN_FALLBACK_POLL_MS,
  useEnvironmentStatusSocket,
} from "src/hooks/useEnvironmentStatusSocket";

// Run readiness for an agent, environment and scenario version together (the pair): what can run, what is held
// back and why. Worked out on every read; Re-check starts a new check of the pair, read again while it runs.

const CHECK_POLL_MS = MIN_FALLBACK_POLL_MS;
// The cases route reads at most this many scenario keys.
export const MAX_CASE_KEYS = 200;

const capabilitiesPath = (envId) =>
  apiPath("/simulate/api/harness-environments/{id}/capabilities/", {
    id: envId,
  });
const recheckPath = (envId) =>
  apiPath("/simulate/api/harness-environments/{id}/capabilities/recheck/", {
    id: envId,
  });
const casesPath = (envId) =>
  apiPath("/simulate/api/harness-environments/{id}/capabilities/cases/", {
    id: envId,
  });

// A pair check is running, or the agent's own start check (after a retry).
const stillChecking = (report) =>
  report?.validation?.state === "validating" ||
  (report?.rows || []).some((row) => row.reason_code === "preflight_pending");

// Under the run plan's key, so saves and default moves read it again too.
const readinessKey = (envId, picks, keys, trials, exclude) => [
  ...runPlanKey(envId, picks),
  "readiness",
  keys ?? null,
  trials,
  exclude?.length ? exclude : null,
];

// The whole suite is a GET; a named selection, or the whole suite but some (`exclude`), goes in a POST body, so any
// number of keys fits.
/**
 * @param {string} envId
 * @param {import("./versions").VersionPicks | null | undefined} picks
 * @param {string[] | null} [keys]
 * @param {number | null} [trials]
 * @param {string[] | null} [exclude]
 * @param {{ signal?: AbortSignal }} [options]
 * @returns {Promise<import("src/generated/api-contracts/api.schemas").HarnessCapabilitySelectionReportApi>}
 */
export const getReadiness = async (
  envId,
  picks,
  keys = null,
  trials = 1,
  exclude = null,
  { signal } = {},
) => {
  const fields = versionPickFields(picks);
  let body = null;
  if (keys) body = { scenario_ids: keys };
  else if (exclude?.length) body = { exclude_scenario_ids: exclude };
  const { data } = body
    ? await axios.post(
        capabilitiesPath(envId),
        { ...fields, ...body, trials },
        { signal },
      )
    : await axios.get(capabilitiesPath(envId), {
        params: { ...fields, trials },
        signal,
      });
  return data;
};

/**
 * @param {string | null | undefined} envId
 * @param {import("./versions").VersionPicks | null | undefined} picks
 * @param {{
 *   keys?: string[] | null,
 *   exclude?: string[] | null,
 *   trials?: number,
 *   enabled?: boolean,
 *   keepPrevious?: boolean,
 * }} [options]
 */
export function useReadiness(
  envId,
  picks,
  {
    keys = null,
    exclude = null,
    trials = 1,
    enabled = true,
    keepPrevious = false,
  } = {},
) {
  const queryClient = useQueryClient();
  const isEnabled = Boolean(envId) && enabled;
  const queryKey = readinessKey(envId, picks, keys, trials, exclude);
  const { fallbackRefetchInterval } = useEnvironmentStatusSocket({
    enabled: isEnabled,
    matches: (event) =>
      (event.resource === ENVIRONMENT_UPDATE_RESOURCE.VERSIONING &&
        (!event.environment_id || event.environment_id === String(envId))) ||
      (event.resource === ENVIRONMENT_UPDATE_RESOURCE.HARNESS_JOB &&
        (event.job_id === String(envId) ||
          event.environment_id === String(envId))),
    onInvalidate: () => {
      queryClient.invalidateQueries({ queryKey });
    },
  });

  return useQuery({
    queryKey,
    // The run plan keeps the last report on screen while a changed pick of scenarios is read.
    placeholderData: keepPrevious ? keepPreviousData : undefined,
    queryFn: ({ signal }) =>
      getReadiness(envId, picks, keys, trials, exclude, { signal }),
    enabled: isEnabled,
    retry: retryServerFailures,
    refetchOnWindowFocus: false,
    refetchIntervalInBackground: false,
    refetchInterval: (query) =>
      fallbackRefetchInterval(query, {
        active: stillChecking(query.state.data),
        baseMs: CHECK_POLL_MS,
      }),
    meta: { errorHandled: true },
  });
}

// Every readiness read of the environment, whatever its picks, with the run plans they sit beside.
export const refreshReadiness = (queryClient, envId) =>
  queryClient.invalidateQueries({
    queryKey: [...environmentVersionsKey(envId), "run-plan"],
  });

/**
 * @param {string} envId
 * @param {import("./versions").VersionPicks | null} [picks]
 * @returns {Promise<import("src/generated/api-contracts/api.schemas").HarnessCapabilityRecheckResponseApi>}
 */
export const recheckReadiness = async (envId, picks) =>
  (await axios.post(recheckPath(envId), versionPickFields(picks))).data;

/** @param {string} envId */
export const useRecheck = (envId) => {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (
      /** @type {import("./versions").VersionPicks | null | undefined} */ picks,
    ) => recheckReadiness(envId, picks),
    onSettled: () => refreshReadiness(queryClient, envId),
    meta: { errorHandled: true },
  });
};

/** @param {string} envId */
export const usePatchRunPlanBlocker = (envId) => {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (
      /** @type {{ field: string, value: unknown }} */ { field, value },
    ) => patchHarnessEnvironmentBlockerField(envId, field, value),
    onSuccess: (detail) => {
      if (detail) {
        queryClient.setQueryData(["harness-environment", envId], detail);
      }
      queryClient.invalidateQueries({
        queryKey: ["harness-environment", envId],
      });
      queryClient.invalidateQueries({
        queryKey: environmentVersionsKey(envId),
      });
      refreshReadiness(queryClient, envId);
    },
    meta: { errorHandled: true },
  });
};

// The first page (50) of the selected scenarios, each with the rows that hold it back (`by`), narrowed to one row
// when given. `keys` is the selection a run would send; none means the whole suite, less `exclude` when given.
// `trials` changes what holds a case (repeats need World resets), so it goes too.
/**
 * @param {string} envId
 * @param {import("./versions").VersionPicks | null | undefined} picks
 * @param {{
 *   keys?: string[] | null,
 *   exclude?: string[] | null,
 *   row?: string | null,
 *   trials?: number,
 *   signal?: AbortSignal,
 * }} selection
 * @returns {Promise<import("src/generated/api-contracts/api.schemas").HarnessCapabilityCasePageApi["items"]>}
 */
export const getReadinessCases = async (
  envId,
  picks,
  { keys, exclude, row, trials = 1, signal },
) => {
  const params = { ...versionPickFields(picks), trials };
  if (row) params.row = row;
  if (keys) params.keys = keys;
  else if (exclude?.length) params.exclude_keys = exclude;
  const page = (
    await axios.get(casesPath(envId), {
      params,
      signal,
      // Repeated `keys=a&keys=b`, as the route reads them.
      paramsSerializer: { indexes: null },
    })
  ).data;
  return page.items || [];
};

/**
 * @param {string | null | undefined} envId
 * @param {{
 *   picks?: import("./versions").VersionPicks | null,
 *   keys?: string[] | null,
 *   exclude?: string[] | null,
 *   row?: string | null,
 *   trials?: number,
 *   report?: string | null,
 *   enabled?: boolean,
 * }} [options]
 */
export function useReadinessCases(
  envId,
  {
    picks = {},
    keys = null,
    exclude = null,
    row = null,
    trials = 1,
    report = null,
    enabled = true,
  } = {},
) {
  return useQuery({
    // `report` (when the report was worked out) ties the names to the counts beside them.
    queryKey: [
      ...runPlanKey(envId, picks),
      "cases",
      keys,
      exclude?.length ? exclude : null,
      row,
      trials,
      report,
    ],
    queryFn: ({ signal }) =>
      getReadinessCases(envId, picks, { keys, exclude, row, trials, signal }),
    enabled:
      Boolean(envId) &&
      enabled &&
      (keys?.length ?? 0) <= MAX_CASE_KEYS &&
      (exclude?.length ?? 0) <= MAX_CASE_KEYS,
    retry: retryServerFailures,
    refetchOnWindowFocus: false,
    meta: { errorHandled: true },
  });
}

/**
 * Only hand-made picks are in the readiness key, and a default can move without a save here (a new agent version
 * passing its check, polled in), so a moved default reads it again.
 * @param {string | null | undefined} envId
 * @param {Record<string, { id?: string } | null> | null | undefined} defaults
 */
export function useRereadWhenDefaultsMove(envId, defaults) {
  const queryClient = useQueryClient();
  const ids = VERSION_PIECES.map((piece) => defaults?.[piece]?.id);
  const signature = ids.some(Boolean) ? ids.join() : null;
  const was = useRef(null);
  useEffect(() => {
    if (!signature) return;
    if (was.current && was.current !== signature)
      refreshReadiness(queryClient, envId);
    was.current = signature;
  }, [signature, envId, queryClient]);
}
