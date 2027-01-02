// The dataset list through the the interface contract query (the interface contract §5 A2-A4, A6):
// `GET /model-hub/datasets/query/` with the list's search, sort and page
// plus the structured filter (`f`), Group by (`group`) and starred first.
// The rows are get-datasets' own (normalised the same way); the answer
// adds groups, folders, facets, the metadata key types and the left-out
// counts. useDatasetsList
// stays as it is for its other callers.
//
// The real backend serves the same query, and every read of this page uses it,
// filtered or not: its rows carry the star, folder, owner, metadata and agents
// that this page shows and edits, and get-datasets' rows do not. The values the
// filter menu offers are read from every dataset, so a read asks for them only
// when it needs them (`includeFacets`). Without the query surface the list
// falls back to `GET develops/get-datasets/`, with only the fields that route
// takes.
import { useQuery } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";
import { RUNNING_POLL_MS, normalizeDatasetRow } from "./useDatasetsList";
import {
  realListSortFields,
  datasetCaps,
} from "src/sections/develop/realBackendCaps";

/** get-datasets' page_size bound (DatasetListQuerySerializer max_value). */
export const REAL_MAX_PAGE_SIZE = 100;

/**
 * The get-datasets params from the list's view state. Pure. Never sends a
 * field dev's strict serializer refuses (filters, group_by, starred_first);
 * a sort field dev cannot order by falls back to newest first.
 */
export function realDatasetListParams({
  page = 0,
  pageSize = 25,
  search = null,
  sortBy = null,
  sortOrder = "desc",
  starred = false,
  folderPath,
} = {}) {
  const p = Number(page);
  const size = Number(pageSize);
  const params = {
    page: Number.isInteger(p) && p > 0 ? p : 0,
    page_size: Math.min(
      REAL_MAX_PAGE_SIZE,
      Number.isInteger(size) && size > 0 ? size : 25,
    ),
  };
  if (starred === true) params.starred = true;
  if (typeof folderPath === "string") params.folder_path = folderPath;
  const q = typeof search === "string" ? search.trim() : "";
  if (q) params.search_text = q;
  const known = realListSortFields().includes(sortBy);
  params.sort = JSON.stringify([
    {
      column_id: known ? sortBy : "created_at",
      type: known && sortOrder === "asc" ? "ascending" : "descending",
    },
  ]);
  return params;
}

/** get-datasets' answer in the list's shape (no groups, folders, facets). Pure. */
export function realDatasetListResult(result) {
  return {
    items: (result?.datasets ?? []).map(normalizeDatasetRow),
    total: result?.total_count ?? 0,
    totalPages: result?.total_pages ?? 0,
    groups: null,
    folders: [],
    facets: {},
    leftOut: {},
  };
}

/**
 * The request's params from the list's view state. Pure.
 * `filters` is the compact JSON the `f` URL key holds (listFilterModel
 * serializeFilters); `sortBy`/`sortOrder` as useDatasetsList takes them.
 */
export function datasetQueryParams({
  page = 0,
  pageSize = 25,
  search = null,
  sortBy = null,
  sortOrder = "desc",
  filters = "",
  groupBy = "",
  starredFirst = true,
  includeFacets = true,
} = {}) {
  const params = { page, page_size: pageSize };
  if (search) params.search_text = search;
  if (sortBy)
    params.sort = JSON.stringify([
      {
        column_id: sortBy,
        type: sortOrder === "asc" ? "ascending" : "descending",
      },
    ]);
  if (filters) params.filters = filters;
  if (groupBy) params.group_by = groupBy;
  if (!starredFirst) params.starred_first = "false";
  if (!includeFacets) params.include_facets = "false";
  return params;
}

/** The answer, normalised for the list page. Pure. */
export function datasetQueryResult(result) {
  const groups = Array.isArray(result?.groups)
    ? result.groups.map((g) => ({
        ...g,
        datasets: (g.datasets ?? []).map(normalizeDatasetRow),
      }))
    : null;
  return {
    items: (result?.datasets ?? []).map(normalizeDatasetRow),
    total: result?.total_count ?? 0,
    totalPages: result?.total_pages ?? 0,
    groups,
    folders: result?.folders ?? [],
    facets: result?.facets ?? {},
    // Each metadata key typed over every listed dataset (whatever the
    // search); absent when the answer has none.
    ...(result?.metadata_types ? { metadataTypes: result.metadata_types } : {}),
    leftOut: result?.left_out ?? {},
  };
}

/** True while a listed dataset has a running experiment (poll then). */
export const anyRunning = (data) =>
  [
    ...(data?.items ?? []),
    ...(data?.groups ?? []).flatMap((g) => g.datasets),
  ].some((d) => d?.last_experiment?.status === "Running");

/**
 * The 400 sentence of a refused query (shown under the chips). The app's
 * axios rejects with the body plus `statusCode` (src/utils/axios.js); a raw
 * axios error carries `response` (v2.1 g8, org:filter).
 */
export const queryErrorSentence = (error) => {
  const status = error?.statusCode ?? error?.response?.status;
  if (status !== 400) return null;
  const sentence = error?.response?.data?.result ?? error?.result ?? null;
  return typeof sentence === "string" && sentence ? sentence : null;
};

/** An agent condition holds ids: only the facets carry the agents' names. */
const filtersByAgent = (filters) => {
  try {
    return JSON.parse(filters || "[]").some((c) => c?.column_id === "agent");
  } catch {
    return false;
  }
};

/**
 * Merge optional rail-level `starred` / `folderPath` shortcuts into the
 * structured `filters` JSON string sent to `GET /model-hub/datasets/query/`.
 * Pure; preserves malformed filter text verbatim so the server can explain it.
 */
export function mergeQueryFilters(
  filters = "",
  { starred = false, folderPath } = {},
) {
  const wantStarred = starred === true;
  const wantFolder = typeof folderPath === "string";
  if (!wantStarred && !wantFolder) return filters;

  let list = [];
  if (typeof filters === "string" && filters.trim()) {
    try {
      const parsed = JSON.parse(filters);
      if (!Array.isArray(parsed)) return filters;
      list = [...parsed];
    } catch {
      return filters;
    }
  }
  if (wantStarred && !list.some((item) => item?.column_id === "starred")) {
    list.push({
      column_id: "starred",
      filter_config: {
        filter_type: "boolean",
        filter_op: "equals",
        filter_value: true,
      },
    });
  }
  if (wantFolder && !list.some((item) => item?.column_id === "folder")) {
    list.push({
      column_id: "folder",
      filter_config: {
        filter_type: "folder",
        filter_op: folderPath === "" ? "is_null" : "starts_with",
        filter_value: folderPath || null,
      },
    });
  }
  return list.length ? JSON.stringify(list) : "";
}

/**
 * True when the server refused `include_facets` itself: a backend older than
 * this page answers 400 `include_facets: Unknown field.`. Reads the answer's
 * body only, never the request (which always names the parameter).
 */
export const refusesIncludeFacets = (error) => {
  const status = error?.statusCode ?? error?.response?.status;
  if (status !== 400) return false;
  const { result, message, detail, details } = error?.response?.data ?? error;
  return /include_facets\W{0,8}unknown field/i.test(
    JSON.stringify([result, message, detail, details]),
  );
};

// Such a backend always sends the value lists, so leaving the parameter out
// costs a heavier answer and nothing else. Remembered until the page reloads,
// so each later read is one request.
let includeFacetsRefused = false;

async function readDatasetQuery(url, params) {
  const { include_facets: includeFacets, ...older } = params;
  if (includeFacets === undefined) return axios.get(url, { params });
  if (!includeFacetsRefused) {
    try {
      return await axios.get(url, { params });
    } catch (error) {
      if (!refusesIncludeFacets(error)) throw error;
      includeFacetsRefused = true;
    }
  }
  return axios.get(url, { params: older });
}

/** The list query's options for this build (pure; real or prototype). */
export function datasetListQueryConfig(
  args = {},
  real = datasetCaps().real,
  listQuery = datasetCaps(real).listQuery,
) {
  const caps = datasetCaps(real);
  const w9QueryUrl = endpoints?.develop?.w9?.datasetsQuery;
  const useW9Query = Boolean(w9QueryUrl) && (!real || listQuery === "w9-query");

  if (!useW9Query) {
    const params = realDatasetListParams({
      ...args,
      starred: caps.listStars && args.starred === true,
      folderPath: caps.listFolders ? args.folderPath : undefined,
    });
    return {
      queryKey: ["datasets", "list", "get-datasets", params],
      queryFn: async () => {
        const { data } = await axios.get(endpoints.develop.getDatasets(), {
          params,
        });
        return realDatasetListResult(data?.result);
      },
      keepPreviousData: true,
      // The page shows its own error with Try again: no second toast.
      meta: { errorHandled: true },
      // No running poll: get-datasets carries no experiment status.
      refetchInterval: false,
    };
  }
  const queryArgs = real
    ? {
        ...args,
        page:
          Number.isInteger(Number(args.page)) && Number(args.page) > 0
            ? Number(args.page)
            : 0,
        pageSize: Math.min(
          REAL_MAX_PAGE_SIZE,
          Number.isInteger(Number(args.pageSize)) && Number(args.pageSize) > 0
            ? Number(args.pageSize)
            : 25,
        ),
        filters: mergeQueryFilters(args.filters ?? "", {
          starred: caps.listStars && args.starred === true,
          folderPath: caps.listFolders ? args.folderPath : undefined,
        }),
        includeFacets: args.includeFacets ?? filtersByAgent(args.filters),
      }
    : args;
  const params = datasetQueryParams(queryArgs);
  return {
    // Every write that changes a dataset refreshes ["datasets", "list"].
    // eslint-disable-next-line @tanstack/query/exhaustive-deps -- both keys hold params; the URL is a constant
    queryKey: real
      ? ["datasets", "list", "query", params]
      : ["datasets", "query", params],
    queryFn: async () => {
      const { data } = await readDatasetQuery(w9QueryUrl, params);
      return datasetQueryResult(data?.result);
    },
    keepPreviousData: true,
    meta: { errorHandled: true },
    // As the list: poll while an experiment runs (paused when hidden).
    refetchInterval:
      !real || caps.listRunningPoll
        ? (query) => (anyRunning(query?.state?.data) ? RUNNING_POLL_MS : false)
        : false,
  };
}

export function useDatasetListQuery(args = {}, options = {}) {
  return useQuery({ ...datasetListQueryConfig(args), ...options });
}
