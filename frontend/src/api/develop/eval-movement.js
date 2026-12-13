// How each evaluator of one run moved against the dataset's pinned baseline
// (the experiment's ci-summary read): per evaluator, the rows that got worse
// (`regressed`), got better (`improved`), stayed (`unchanged`) or cannot be
// compared. The results toolbar shows it as per-evaluator chips.
import { useCallback, useEffect, useMemo, useSyncExternalStore } from "react";
import { useQueries, useQueryClient } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";
import {
  getGatewayAuthenticationErrorMessage,
  getSafeActionErrorMessage,
} from "src/utils/errorUtils";
import { datasetRunsKey, datasetRunsParams } from "./runs";

const NO_PIN = "No baseline run is pinned for this dataset.";

// The toolbar also understands the older wording. Only the canonical API
// refusal is evidence for the evaluation drawer's generation-fenced note.
export function isNoBaselineRefusal(error) {
  if (isNoPinnedBaseline(error)) return true;
  if ((error?.statusCode ?? error?.response?.status) !== 409) return false;
  const body = error?.response?.data ?? error;
  return [
    body?.detail,
    body?.result,
    body?.message,
    body?.error?.message,
    body?.error,
  ].some(
    (text) =>
      typeof text === "string" &&
      /^No baseline run is pinned(?: for this dataset)?\.?$/i.test(text.trim()),
  );
}

export function isNoPinnedBaseline(error) {
  if ((error?.statusCode ?? error?.response?.status) !== 409) return false;
  const body = error?.response?.data;
  return [
    error?.result,
    error?.detail,
    error?.message,
    body?.result,
    body?.detail,
    body?.message,
  ].some((value) => typeof value === "string" && value.trim() === NO_PIN);
}

const catalogKey = (datasetId) => [
  ...datasetRunsKey(datasetId),
  datasetRunsParams(),
];
const findQuery = (cache, queryKey) => cache.find({ queryKey, exact: true });

// The dataset catalog's pin: a run id, explicit null (no pin), or undefined
// while it is unknown (pending, failed or not a settled envelope).
function catalogPin(catalog) {
  const body = catalog?.state.data?.data;
  if (body?.status !== true) return undefined;
  const pin = body.result?.pinned_run_id;
  if (pin === null) return null;
  return typeof pin === "string" && pin.length > 0 ? pin : undefined;
}

// Compare fetch-start and catalog generations, not wall-clock error times.
// A refusal can finish *after* a pin even though its read predates the pin.
// Weak keys follow the lifetime of the existing cache entries.
const refusals = new WeakMap();
const readAttempts = new WeakMap();
// Per catalog query: the last generation that confirmed a real pin. Only a
// cache listener (no observer, no read), installed once per QueryCache.
const pinnedAt = new WeakMap();
const pinTransitions = new WeakMap();
const lastCatalogPins = new WeakMap();
const tracked = new WeakSet();

function trackPins(cache) {
  if (tracked.has(cache)) return;
  tracked.add(cache);
  cache.subscribe(({ type, query }) => {
    if (type !== "updated" && type !== "added") return;
    const [family, kind] = query.queryKey;
    if (family !== "develop" || kind !== "dataset-runs") return;
    const pin = catalogPin(query);
    const generation = query.state.dataUpdateCount;
    const previous = lastCatalogPins.get(query);
    if (previous && previous.pin !== pin) {
      pinTransitions.set(query, { pin, generation });
    }
    lastCatalogPins.set(query, { pin, generation });
    if (typeof pin === "string") pinnedAt.set(query, generation);
  });
}

// A newer settled catalog wins over a read begun before it: once it has
// confirmed a pin, that older refusal never shows again. A newer null agrees
// with the refusal, and an unknown catalog is not evidence either way.
function fencedByPin(current, seen) {
  if (!current) return false;
  const since =
    current === seen.catalog && Number.isFinite(seen.generation)
      ? seen.generation
      : 0;
  const latest = Math.max(
    pinnedAt.get(current) ?? 0,
    typeof catalogPin(current) === "string" ? current.state.dataUpdateCount : 0,
  );
  return latest > since;
}

/**
 * Whether an exact no-pin refusal is the current state of one of the
 * eligible movement reads of this experiment. A cache projection only: it
 * attaches no observer and requests no read. A refetch keeps the last
 * settled refusal until it settles with newer evidence.
 */
export function useEvalMovementRefusal(
  experimentId,
  datasetId,
  eligibleRunIds,
) {
  // A projection over a real QueryCache; a client without one (a partial
  // test double) simply has no refusal to report.
  const client = useQueryClient();
  const cache =
    typeof client?.getQueryCache === "function" ? client.getQueryCache() : null;
  const pinKey = useMemo(
    () => (cache && datasetId ? catalogKey(datasetId) : null),
    [cache, datasetId],
  );
  const movementKeys = useMemo(
    () =>
      (eligibleRunIds ?? "")
        .split(",")
        .filter(Boolean)
        .map((id) => evalMovementKey(experimentId, id)),
    [experimentId, eligibleRunIds],
  );
  const snapshot = useCallback(() => {
    if (!cache || !datasetId || !experimentId || !movementKeys.length)
      return false;
    const catalog = findQuery(cache, pinKey);
    return movementKeys.some((key) => {
      const query = findQuery(cache, key);
      const seen = query ? refusals.get(query) : undefined;
      if (!seen || seen.datasetId !== datasetId) return false;
      const state = query.state;
      const current = state.status === "error" && state.error === seen.error;
      const refreshing =
        state.status === "pending" && state.fetchStatus !== "idle";
      if (!current && !refreshing) return false;
      return !fencedByPin(catalog, seen);
    });
  }, [cache, datasetId, experimentId, movementKeys, pinKey]);
  const subscribe = useCallback(
    (onChange) => {
      if (!cache) return () => {};
      trackPins(cache);
      return cache.subscribe(({ type, query }) => {
        if (type !== "updated" && type !== "removed" && type !== "added")
          return;
        const [family, kind, scope, run] = query.queryKey;
        if (
          family === "develop" &&
          ((kind === "eval-movement" &&
            scope === experimentId &&
            movementKeys.some((key) => key[3] === run)) ||
            (kind === "dataset-runs" && scope === datasetId))
        )
          onChange();
      });
    },
    [cache, datasetId, experimentId, movementKeys],
  );
  return useSyncExternalStore(subscribe, snapshot, () => false);
}

export const evalMovementKey = (experimentId, runId) => [
  "develop",
  "eval-movement",
  experimentId,
  runId,
];

/** The ci-summary of each run against the dataset's pinned baseline. */
export function useEvalMovements(
  experimentId,
  runIds,
  { datasetId, pinnedRunId, enabled = true, catalogPending = false } = {},
) {
  const client = useQueryClient();
  const cache = client.getQueryCache();
  const queries = runIds.map((runId) => {
    const key = evalMovementKey(experimentId, runId);
    return {
      queryKey: key,
      // Keep an existing read observer enabled while a settled catalog is
      // refreshed. Disabling an error with no data and enabling it again
      // would silently retry an unrelated refusal; a first read still waits
      // for the catalog to settle.
      enabled: Boolean(
        enabled &&
          experimentId &&
          runId &&
          (!catalogPending || readAttempts.has(findQuery(cache, key))),
      ),
      // The catalog settles first. Failures stay inline until Retry or a new pin.
      refetchOnWindowFocus: false,
      refetchOnReconnect: false,
      retryOnMount: false,
      retry: false,
      staleTime: 15000,
      // Exact no-pin refusals get a hint; other failures are explained inline.
      meta: { errorHandled: true },
      queryFn: async () => {
        trackPins(cache);
        const query = findQuery(cache, key);
        const catalog = datasetId
          ? findQuery(cache, catalogKey(datasetId))
          : undefined;
        const attempt = {
          catalog,
          datasetId,
          generation: catalog?.state.dataUpdateCount,
          pin: catalogPin(catalog),
        };
        if (query) readAttempts.set(query, attempt);
        try {
          const response = await axios.get(
            endpoints.develop.experiment.ciSummary(experimentId),
            { params: { run_id: runId } },
          );
          return response?.data;
        } catch (error) {
          if (
            query &&
            datasetId &&
            readAttempts.get(query) === attempt &&
            isNoPinnedBaseline(error)
          ) {
            refusals.set(query, { ...attempt, error });
          }
          throw error;
        }
      },
    };
  });
  const results = useQueries({ queries });

  const needsNewPin = (query) => {
    const attempt = query && readAttempts.get(query);
    return (
      attempt && typeof pinnedRunId === "string" && attempt.pin !== pinnedRunId
    );
  };

  // Keep the public key stable for the drawer, but re-read against a changed
  // pin even if the last answer is fresh. Reset cancels an older in-flight
  // query so it cannot settle into this key after the pin changes.
  useEffect(() => {
    if (!enabled) return;
    queries.forEach(({ queryKey }) => {
      if (needsNewPin(findQuery(cache, queryKey))) {
        client.resetQueries({ queryKey, exact: true });
      }
    });
  });

  // Don't render a previously cached failure or counts as the new pin's result.
  return results.map((result, i) =>
    needsNewPin(findQuery(cache, queries[i].queryKey)) ? null : result,
  );
}

const GENERIC_CAUSE = "Could not read how the evals moved against the baseline";

const NETWORK_CODES = new Set(["ERR_NETWORK", "ECONNABORTED", "ETIMEDOUT"]);

/**
 * Why a read against the pinned baseline failed, in plain words: not found,
 * no permission, the connection, the server, or a refusal's own words.
 */
export function pinReadCause(error) {
  const gatewayRemedy = getGatewayAuthenticationErrorMessage(error);
  if (gatewayRemedy) return gatewayRemedy;
  const status = Number(error?.statusCode ?? error?.response?.status) || 0;
  if (!status) {
    const code = error?.transportCode ?? error?.code;
    return NETWORK_CODES.has(code) || /network/i.test(error?.message ?? "")
      ? "The connection to the server failed."
      : GENERIC_CAUSE;
  }
  if (status >= 500) return "The server ran into a problem.";
  if (status === 401 || status === 403) {
    return "You don't have permission to see these results.";
  }
  if (status === 404) {
    return getSafeActionErrorMessage(error, "The run was not found.");
  }
  return getSafeActionErrorMessage(error, GENERIC_CAUSE);
}
