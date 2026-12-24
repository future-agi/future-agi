// W5-5 (W5-SCOPE §7 C2): leaderboards over the API, plus the editor's
// options read from R1 per chosen dataset (columns = their metric defs; the
// runs catalogue = their runs), so the editor validates `Runs where` with
// the same language and catalogue the server uses.
import { useCallback, useMemo, useRef } from "react";
import {
  useMutation,
  useQueries,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";
import { datasetRunsParams, fetchDatasetRuns } from "src/api/develop/runs";
import { runsCatalogFor } from "src/sections/common/filters/runsScope";
import { assignCompetitionRanks } from "./boardStats";
import { columnOptions, tellApart } from "./leaderboardModel";

export const LEADERBOARDS_KEY = ["w5", "leaderboards"];

export async function readBoardPages(url, signal) {
  let first;
  let offset = 0;
  const merged = {};
  const seen = new Set();
  for (let page = 0; page < 100; page += 1) {
    const response = await axios.get(url, {
      params: { limit: 500, offset, snapshot: first?.data?.result?.snapshot },
      signal,
    });
    const result = response?.data?.result;
    if (!result || response.data.status !== true)
      throw new Error("Could not read leaderboards.");
    if (!first) first = response;
    if (
      result.count !== first.data.result.count ||
      result.snapshot !== first.data.result.snapshot
    )
      throw new Error("Leaderboard changed while loading. Retry the read.");
    for (const key of ["results", "rows", "unranked"])
      if (Array.isArray(result[key])) {
        for (const row of result[key]) {
          const id = row.id ?? row.run_id;
          if (!id || seen.has(id))
            throw new Error("Repeated leaderboard row. Retry the read.");
          seen.add(id);
        }
        merged[key] = [...(merged[key] ?? []), ...result[key]];
      }
    if (result.next == null) {
      if (result.count != null && seen.size !== result.count)
        throw new Error("Incomplete leaderboard. Retry the read.");
      return {
        ...first,
        data: {
          ...first.data,
          result: { ...first.data.result, ...merged, next: null },
        },
      };
    }
    if (!Number.isSafeInteger(result.next) || result.next <= offset)
      throw new Error("Leaderboard continuation did not advance.");
    offset = result.next;
  }
  throw new Error("Leaderboard exceeded the read limit.");
}

export function useLeaderboardsList() {
  return useQuery({
    queryKey: [...LEADERBOARDS_KEY, "list"],
    queryFn: ({ signal }) =>
      readBoardPages(endpoints.develop.w5.leaderboards, signal),
    select: (res) => res?.data?.result?.results ?? [],
  });
}

/**
 * Retry a failed board read once, but never a missing (404) or refused
 * (401/403) one: those cannot succeed on retry. The axios interceptor rejects
 * with the response body plus `statusCode`.
 */
export const retryBoardRead = (failureCount, error) =>
  ![401, 403, 404].includes(error?.statusCode) && failureCount < 1;

/** The query key of one board's read. */
export const leaderboardKey = (id) => [...LEADERBOARDS_KEY, "one", id];

/** Normalize board row ranks to standard competition ranking on read. */
export function normalizeBoardRanks(result) {
  if (!result || !Array.isArray(result.rows) || !result.rows.length) {
    return result;
  }
  const sort = result.sort ?? result.definition?.sort;
  if (!sort?.column) return result;
  const normalizedRows = assignCompetitionRanks(
    result.rows,
    sort,
    result.columns ?? [],
  );
  if (normalizedRows === result.rows) return result;
  return { ...result, rows: normalizedRows };
}

export function useLeaderboard(id) {
  return useQuery({
    queryKey: leaderboardKey(id),
    retry: retryBoardRead,
    queryFn: ({ signal }) =>
      readBoardPages(endpoints.develop.w5.leaderboard(id), signal),
    select: (res) => normalizeBoardRanks(res?.data?.result ?? null),
    enabled: Boolean(id),
  });
}

/**
 * How long a list row waits for its leader before it shows "Leader
 * unavailable" with Retry instead of a skeleton.
 */
export const LEADER_READ_TIMEOUT_MS = 15_000;

const TIMED_OUT = ["ECONNABORTED", "ETIMEDOUT"];

/** A row's leader read that timed out is shown as failed at once. */
export const retryLeaderRead = (failureCount, error) =>
  !TIMED_OUT.includes(error?.transportCode) &&
  retryBoardRead(failureCount, error);

/**
 * The leader of one board: the existing board read with `limit=1`, so the
 * server's own ranking and formatting rules apply (nothing is recomputed on
 * the client). Only the rows on screen enable it.
 * Returns {leader: row | null, columns, definition}.
 */
export function useBoardLeader(id, enabled = true) {
  return useQuery({
    queryKey: [...LEADERBOARDS_KEY, "leader", id],
    retry: retryLeaderRead,
    staleTime: 30_000,
    enabled: Boolean(id) && enabled,
    queryFn: async ({ signal }) => {
      const res = await axios.get(endpoints.develop.w5.leaderboard(id), {
        params: { limit: 1 },
        signal,
        timeout: LEADER_READ_TIMEOUT_MS,
      });
      const result = res?.data?.result;
      if (!result || res.data.status !== true)
        throw new Error("Could not read leaderboard.");
      return result;
    },
    select: (result) => ({
      leader: result.rows?.[0] ?? null,
      columns: result.columns ?? [],
      definition: result.definition ?? null,
    }),
  });
}

function useInvalidate() {
  const qc = useQueryClient();
  return () => qc.invalidateQueries({ queryKey: LEADERBOARDS_KEY });
}

export function useCreateLeaderboard() {
  const done = useInvalidate();
  return useMutation({
    mutationFn: (body) => axios.post(endpoints.develop.w5.leaderboards, body),
    // The form and the board show the server's own words where the person is;
    // the app-wide toast would add a bare "Something went wrong" to them.
    meta: { errorHandled: true },
    onSuccess: done,
  });
}

export function useUpdateLeaderboard() {
  const qc = useQueryClient();
  const done = useInvalidate();
  return useMutation({
    mutationFn: ({ id, ...patch }) =>
      axios.patch(endpoints.develop.w5.leaderboard(id), patch),
    meta: { errorHandled: true },
    // Keep the open board's version current at once, so an Edit opened before
    // the refetch lands is not refused for the user's own change. Its rows
    // (several pages) stay until the refetch replaces them. The save resolves
    // without waiting for that refetch, so the editor closes as soon as the
    // change is stored.
    onSuccess: (res, { id }) => {
      const definition = res?.data?.result?.definition;
      if (definition)
        qc.setQueryData(leaderboardKey(id), (old) =>
          old?.data?.result
            ? {
                ...old,
                data: {
                  ...old.data,
                  result: { ...old.data.result, definition },
                },
              }
            : old,
        );
      done();
    },
  });
}

export function useDeleteLeaderboard() {
  const qc = useQueryClient();
  const mutation = useMutation({
    mutationFn: (id) => axios.delete(endpoints.develop.w5.leaderboard(id)),
    // Refresh the list only. Refreshing every leaderboard query would re-read
    // the board just deleted (a 404) while its page is still open; the page
    // drops that read itself once it has navigated away.
    onSuccess: () =>
      qc.invalidateQueries({ queryKey: [...LEADERBOARDS_KEY, "list"] }),
  });
  /** Drop a deleted board's read once its page is gone. */
  const forget = (id) =>
    qc.removeQueries({ queryKey: leaderboardKey(id), exact: true });
  return { ...mutation, forget };
}

/** The server's message for a failed write (`{message, errors}` or text). */
export function boardErrorOf(e) {
  const r = e?.response?.data?.result ?? e?.result ?? null;
  if (r && typeof r === "object")
    return { message: r.message ?? null, errors: r.errors ?? {} };
  return { message: r ?? e?.message ?? "Saving failed.", errors: {} };
}

/** Every dataset a board can read (the dataset picker's list). */
export function useBoardDatasets() {
  return useQuery({
    queryKey: ["w5", "leaderboards", "datasets"],
    queryFn: () => axios.get(endpoints.develop.getDatasetList()),
    select: (res) =>
      (res?.data?.result?.datasets ?? []).map((d) => ({
        id: d.dataset_id,
        name: d.name,
      })),
  });
}

/** The system numbers every run has, with the unit each declares. */
export const SYSTEM_DEFS = [
  ["Cost", "USD"],
  ["Latency", "ms"],
  ["Tokens", "tokens"],
].map(([name, unit]) => ({
  key: `ops:${name.toLowerCase()}`,
  name,
  unit,
  kind: "system",
  higher_is_better: false,
}));

/**
 * Column options and the runs catalogue for the chosen datasets (R1), whose
 * names come from `datasets` (useBoardDatasets).
 */
export function useBoardOptions(datasetIds, datasets = []) {
  const params = datasetRunsParams({ include: "metrics,config" });
  const results = useQueries({
    queries: (datasetIds ?? []).map((id) => ({
      queryKey: ["develop", "dataset-runs", id, params],
      queryFn: ({ signal }) => fetchDatasetRuns(id, params, signal),
      select: (res) => res?.data?.result,
    })),
  });
  const loading = results.some((r) => r.isLoading);
  const key = results.map((r) => r.dataUpdatedAt).join(",");
  const error = results.find((r) => r.isError)?.error;
  // Reopening the editor reuses these queries, so a failed read needs an
  // explicit retry.
  const latest = useRef(results);
  latest.current = results;
  const retry = useCallback(
    () =>
      latest.current.forEach((r) => {
        if (r.isError) r.refetch();
      }),
    [],
  );
  return useMemo(() => {
    const data = results.map((r) => r.data).filter(Boolean);
    const runs = results.flatMap((r, i) =>
      (r.data?.results ?? []).map((run) => ({
        dataset_id: datasetIds[i],
        ...run,
      })),
    );
    const options = columnOptions(
      data.map((d) =>
        [...(d.metric_defs ?? []), ...SYSTEM_DEFS]
          .filter(
            (def, index, all) =>
              all.findIndex((item) => item.key === def.key) === index,
          )
          .map((def) => ({
            ...def,
            kind: def.kind ?? "eval",
          })),
      ),
    );
    const names = new Map(datasets.map((d) => [d.id, d.name]));
    const columns = tellApart(
      options,
      runs.map((run) => ({ ...run, dataset: names.get(run.dataset_id) })),
    );
    return {
      runs,
      loading,
      error,
      retry,
      columns,
      catalog: runsCatalogFor(runs, { metricDefs: columns }),
    };
    // `key` changes whenever any dataset's R1 read changes.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key, loading, error]);
}
