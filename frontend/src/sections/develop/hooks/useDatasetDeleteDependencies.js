import { useEffect, useMemo, useState } from "react";
import axios, { endpoints } from "src/utils/axios";
import { isSurfaceShown } from "src/launch/launchSwitch";
import { routeOffered } from "src/sections/common/Collab/routeOffer";

const MAX_LEADERBOARD_PAGES = 100;
const LEADERBOARDS_ROUTE = "/model-hub/leaderboards/";

/**
 * Whether this build has leaderboards. The surface alone does not say:
 * `exp.leaderboards` ships shown while its route is still unclaimed, and the
 * launch guard refuses an unclaimed route before the network.
 */
export const leaderboardsOffered = () =>
  isSurfaceShown("exp.leaderboards") && routeOffered(LEADERBOARDS_ROUTE);

async function fetchLinkedLeaderboardCount(datasetIdSet, signal) {
  let offset = 0;
  let snapshot;
  const seenBoardIds = new Set();
  let linkedCount = 0;

  for (let page = 0; page < MAX_LEADERBOARD_PAGES; page += 1) {
    const resp = await axios.get(endpoints.develop.w5.leaderboards, {
      params: {
        limit: 500,
        offset,
        ...(snapshot ? { snapshot } : {}),
      },
      signal,
    });
    const body = resp?.data;
    const result = body?.result;
    if (body?.status !== true || !result || !Array.isArray(result.results)) {
      return null;
    }
    if (!snapshot && result.snapshot) {
      snapshot = result.snapshot;
    }
    for (const board of result.results) {
      const boardId = board?.id != null ? String(board.id) : null;
      if (boardId && seenBoardIds.has(boardId)) continue;
      if (boardId) seenBoardIds.add(boardId);

      const boardDatasetIds = Array.isArray(board?.dataset_ids)
        ? board.dataset_ids.map((id) => String(id))
        : Array.isArray(board?.datasets)
          ? board.datasets.map((d) => String(d?.id ?? "")).filter(Boolean)
          : [];
      if (boardDatasetIds.some((id) => datasetIdSet.has(id))) {
        linkedCount += 1;
      }
    }
    if (result.next == null) {
      return linkedCount;
    }
    if (!Number.isSafeInteger(result.next) || result.next <= offset) {
      return null;
    }
    offset = result.next;
  }
  return null;
}

async function fetchStoredResultsCount(datasetIds, signal) {
  let total = 0;
  const responses = await Promise.all(
    datasetIds.map((datasetId) =>
      axios.get(endpoints.develop.datasetRuns.list(datasetId), {
        params: { limit: 1, offset: 0 },
        signal,
      }),
    ),
  );
  for (const resp of responses) {
    const body = resp?.data;
    const count = body?.result?.count;
    if (body?.status !== true || !Number.isSafeInteger(count) || count < 0) {
      return null;
    }
    total += count;
  }
  return total;
}

/**
 * Tenant-scoped discovery of downstream leaderboards and stored run results
 * referencing one or more datasets. Returns `null` for any dependency count
 * that cannot be verified from the backend instead of fabricating `0`. A build
 * without leaderboards has none to lose: that count is `0`, with no request.
 */
export async function fetchDatasetDeleteDependencies(
  datasets,
  { signal } = {},
) {
  const datasetIds = [
    ...new Set(
      (datasets ?? [])
        .map((d) => d?.id)
        .filter((id) => id !== undefined && id !== null && String(id) !== "")
        .map(String),
    ),
  ];
  if (datasetIds.length === 0) {
    return { leaderboards: null, results: null };
  }

  const datasetIdSet = new Set(datasetIds);
  const [leaderboards, results] = await Promise.all([
    leaderboardsOffered()
      ? fetchLinkedLeaderboardCount(datasetIdSet, signal).catch(() => null)
      : 0,
    fetchStoredResultsCount(datasetIds, signal).catch(() => null),
  ]);

  return { leaderboards, results };
}

/**
 * Load real workspace leaderboard and stored-result dependency counts when a
 * dataset delete confirmation opens. Never defaults unavailable reads to `0`.
 */
export function useDatasetDeleteDependencies(datasets, { enabled = true } = {}) {
  const datasetIds = useMemo(
    () => [
      ...new Set(
        (datasets ?? [])
          .map((d) => d?.id)
          .filter((id) => id !== undefined && id !== null && String(id) !== "")
          .map(String),
      ),
    ],
    [datasets],
  );
  const idsKey = useMemo(() => [...datasetIds].sort().join(","), [datasetIds]);

  const [state, setState] = useState({
    key: "",
    leaderboards: null,
    results: null,
  });

  useEffect(() => {
    if (!enabled || !idsKey) {
      return undefined;
    }
    const controller = new AbortController();
    let active = true;

    fetchDatasetDeleteDependencies(
      datasetIds.map((id) => ({ id })),
      { signal: controller.signal },
    ).then((deps) => {
      if (!active) return;
      setState({
        key: idsKey,
        leaderboards: deps.leaderboards,
        results: deps.results,
      });
    });

    return () => {
      active = false;
      controller.abort();
    };
  }, [enabled, idsKey, datasetIds]);

  if (!enabled || !idsKey) {
    return {
      leaderboards: null,
      results: null,
      loading: false,
      isUnknown: true,
    };
  }

  const resolved = state.key === idsKey;
  const leaderboards = resolved ? state.leaderboards : null;
  const results = resolved ? state.results : null;

  return {
    leaderboards,
    results,
    loading: !resolved,
    isUnknown: leaderboards === null || results === null,
  };
}
