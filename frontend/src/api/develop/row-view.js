// Dataset Row view reads (PRODUCT-SPEC §3.4, §6.2 N7/N8; §6.1 get-row-data).
// One row = one dataset row id (= example_id, stable across versions).
import {
  keepPreviousData,
  useInfiniteQuery,
  useQuery,
} from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";
import { isSurfaceShown } from "src/launch/launchSwitch";
import { notOfferedLine } from "src/sections/common/Collab/notOffered";
import { isPendingRowId } from "src/sections/develop-detail/DataTab/Versions/pendingRows";
import { parseVersionParam } from "./dataset-versions";

// A pending new row (`new-…`, change-set `add_row`) exists only in the
// browser until a version is saved: never ask the server about it.
const serverRow = (datasetId, rowId) =>
  Boolean(datasetId && rowId) && !isPendingRowId(rowId);

export const rowViewKeys = {
  all: (datasetId) => ["develop", "row-view", datasetId],
  row: (datasetId, rowId, nav) => [
    ...rowViewKeys.all(datasetId),
    "row",
    rowId,
    nav,
  ],
  runs: (datasetId, rowId, params) => [
    ...rowViewKeys.all(datasetId),
    "runs",
    rowId,
    params,
  ],
  activity: (datasetId, rowId) => [
    ...rowViewKeys.all(datasetId),
    "activity",
    rowId,
  ],
  splits: (datasetId) => ["develop", "dataset-splits", datasetId],
};

const statusOf = (error) => error?.statusCode ?? error?.response?.status;

/**
 * integration: the page's `?version=N` (the as-of view), read at call time, or
 * null. Row reads (N7 runs, row comments) pass it so a row deleted later
 * still answers as of that version.
 */
export const asOfVersionParam = () =>
  typeof window === "undefined"
    ? null
    : parseVersionParam(
        new URLSearchParams(window.location.search).get("version"),
      );

// Size of the grid's current set (for `– of 71` when the row is outside it).
async function setTotal(datasetId, { filters, sort, search }) {
  try {
    const res = await axios.get(endpoints.develop.getDatasetDetail(datasetId), {
      params: {
        current_page_index: 0,
        page_size: 1,
        filters: JSON.stringify(filters),
        sort: JSON.stringify(sort),
        ...(search && { search: JSON.stringify(search) }),
      },
    });
    return res.data?.result?.metadata?.total_rows ?? null;
  } catch {
    return null;
  }
}

/**
 * One row as of an older version. get-row-data reads the latest rows and
 * refuses a version, so the row comes from that version's own table (N3),
 * asked by row id with the banner's compare / change. The neighbours are the
 * grid's (`prev` and `next` null).
 */
async function fetchVersionRow(datasetId, rowId, nav) {
  const compare = nav.compare ? { compare: nav.compare } : {};
  const read = async (narrowing) => {
    const res = await axios.get(
      endpoints.develop.versions.table(datasetId, nav.versionId),
      { params: { row_ids: rowId, page_size: 1, ...compare, ...narrowing } },
    );
    return res.data?.result?.table?.[0] ?? null;
  };
  const inView = await read(nav.change ? { change: nav.change } : {});
  // A row the change filter leaves out still opens, outside the set.
  const current = inView ?? (nav.change ? await read({}) : null);
  return {
    current,
    prev: inView ? null : [],
    next: inView ? null : [],
    position: { index: null, total: null },
    outside: Boolean(current && !inView),
    notFound: !current,
  };
}

// get-row-data answers 400 for any id that is not a column of the dataset.
const withoutSystem = (items) =>
  (items ?? []).filter(
    (item) => !String(item?.column_id ?? "").startsWith("system:"),
  );

/**
 * POST get-row-data for one row inside the grid's navigation set. When the
 * row is outside the set (404 with filters on), the row itself is read
 * without filters and `outside` is set; `notFound` when it is gone.
 * `prev` is null when the server sends none (dev's get-row-data answers
 * only `next`): not known, so the Row view asks the grid instead. Both are
 * null when the grid is narrowed or sorted by something get-row-data can't
 * read (`system:*`), and as of an older version (fetchVersionRow).
 * @returns {Promise<{current: object|null, prev: string[]|null,
 *   next: string[]|null, position: {index: number|null, total: number|null},
 *   outside: boolean, notFound: boolean}>}
 */
export async function fetchRowInView(datasetId, rowId, nav = {}) {
  if (nav.versionId) return fetchVersionRow(datasetId, rowId, nav);
  const body = {
    row_id: rowId,
    filters: withoutSystem(nav.filters),
    sort: withoutSystem(nav.sort),
    ...(nav.search && { search: nav.search }),
  };
  const gridOrder =
    body.filters.length !== (nav.filters ?? []).length ||
    body.sort.length !== (nav.sort ?? []).length;
  // The row itself, outside the narrowed set.
  const whole = { row_id: rowId, filters: [], sort: [] };
  const post = (b) =>
    axios.post(endpoints.develop.getRowData(datasetId), b).then(async (r) => {
      const result = r.data?.result ?? {};
      if (result.current && isSurfaceShown("dataset.splits")) {
        const membership = await axios.get(
          `${endpoints.develop.splits.list(datasetId)}membership/`,
          { params: { row_id: rowId } },
        );
        result.current = {
          ...result.current,
          row_meta: {
            ...result.current.row_meta,
            split_ids: membership.data.result.split_ids,
          },
        };
      }
      return {
        current: result.current ?? null,
        prev: gridOrder ? null : result.prev?.row_id ?? null,
        next: gridOrder ? null : result.next?.row_id ?? [],
        position: {
          index: Number.isFinite(result.position?.index)
            ? result.position.index
            : null,
          total: result.position?.total ?? null,
        },
        outside: false,
        notFound: false,
      };
    });
  try {
    return await post(body);
  } catch (error) {
    if (statusOf(error) !== 404) throw error;
    const narrowed =
      body.filters.length > 0 ||
      Boolean(body.search) ||
      body.sort.length > 0;
    if (!narrowed) {
      return {
        current: null,
        prev: [],
        next: [],
        position: { index: null, total: null },
        outside: false,
        notFound: true,
      };
    }
    try {
      const [alone, total] = await Promise.all([
        post(whole),
        setTotal(datasetId, body),
      ]);
      return {
        ...alone,
        prev: [],
        next: [],
        position: { index: null, total },
        outside: true,
      };
    } catch (inner) {
      if (statusOf(inner) !== 404) throw inner;
      return {
        current: null,
        prev: [],
        next: [],
        position: { index: null, total: null },
        outside: false,
        notFound: true,
      };
    }
  }
}

/** The open row plus its neighbours in the grid's navigation set. */
export function useRowInView(datasetId, rowId, nav, options = {}) {
  return useQuery({
    queryKey: rowViewKeys.row(datasetId, rowId, nav),
    queryFn: () => fetchRowInView(datasetId, rowId, nav),
    enabled: serverRow(datasetId, rowId),
    meta: { errorHandled: true },
    retry: false,
    staleTime: 0,
    ...options,
  });
}

/**
 * N7 · GET datasets/{id}/rows/{row_id}/runs/?scope=&sort=&version=
 * `data` = `{summary, metrics, runs}`. As of a version (`?version=N` on the
 * page) the row is read as of N (integration: a row deleted later has its runs).
 * Where the deployment does not offer runs across experiments
 * (notOffered.js), the read stays off whatever the caller asks.
 */
export function useRowRuns(
  datasetId,
  rowId,
  { scope = "all", sort = "newest" } = {},
  { enabled, ...options } = {},
) {
  const version = asOfVersionParam();
  const params = { scope, sort, ...(version != null && { version }) };
  return useQuery({
    queryKey: rowViewKeys.runs(datasetId, rowId, params),
    queryFn: () =>
      axios.get(endpoints.develop.datasetRows.runs(datasetId, rowId), {
        params,
      }),
    select: (res) => res.data?.result,
    placeholderData: keepPreviousData,
    meta: { errorHandled: true },
    ...options,
    enabled:
      !notOfferedLine("dataset.rowExtras.runs") &&
      (enabled ?? serverRow(datasetId, rowId)),
  });
}

/** Events per activity page (the server's default; it allows 1 to 100). */
export const ROW_ACTIVITY_PAGE_SIZE = 50;

/**
 * The cursor of the next (older) activity page, or undefined on the last
 * one. A null or empty cursor is never sent back.
 */
export const nextActivityCursor = (page) =>
  page?.has_more === true &&
  typeof page.next_cursor === "string" &&
  page.next_cursor !== ""
    ? page.next_cursor
    : undefined;

/**
 * Every loaded activity page as one list, in server order (newest first),
 * one entry per event id: a page can repeat an event the page before it
 * already listed.
 */
export function activityEvents(data) {
  const seen = new Set();
  const events = [];
  (data?.pages ?? []).forEach((page) => {
    (page?.events ?? []).forEach((event) => {
      const id = event?.id == null ? null : String(event.id);
      if (id !== null) {
        if (seen.has(id)) return;
        seen.add(id);
      }
      events.push(event);
    });
  });
  return events;
}

/**
 * N8 · GET datasets/{id}/rows/{row_id}/activity/?page_size=&cursor= →
 * `{events, next_cursor, has_more}`, newest first. `data` = the events of
 * every page read so far; `hasNextPage` / `fetchNextPage()` read the next
 * older page with the cursor the last page returned.
 */
export function useRowActivity(datasetId, rowId, options = {}) {
  return useInfiniteQuery({
    queryKey: rowViewKeys.activity(datasetId, rowId),
    queryFn: ({ pageParam }) =>
      axios
        .get(endpoints.develop.datasetRows.activity(datasetId, rowId), {
          params: {
            page_size: ROW_ACTIVITY_PAGE_SIZE,
            ...(pageParam ? { cursor: pageParam } : {}),
          },
        })
        .then((res) => res.data?.result ?? {}),
    initialPageParam: null,
    getNextPageParam: nextActivityCursor,
    select: activityEvents,
    enabled: serverRow(datasetId, rowId),
    meta: { errorHandled: true },
    ...options,
  });
}

/**
 * N6 · GET datasets/{id}/splits/ (read only; L2 owns the split writes).
 * `data` = `{splits: [{id, name, color, description, row_count}], byId}`.
 */
export function useDatasetSplitList(datasetId, options = {}) {
  return useQuery({
    queryKey: rowViewKeys.splits(datasetId),
    queryFn: () => axios.get(endpoints.develop.splits.list(datasetId)),
    select: (res) => {
      const splits = res.data?.result?.splits ?? [];
      return {
        splits,
        byId: Object.fromEntries(splits.map((s) => [s.id, s])),
      };
    },
    enabled: Boolean(datasetId),
    staleTime: 30 * 1000,
    meta: { errorHandled: true },
    ...options,
  });
}
