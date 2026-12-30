import {
  keepPreviousData,
  useInfiniteQuery,
  useMutation,
  useQuery,
} from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";
import { paramsSerializer } from "src/utils/utils";

export const CONNECTED_AGENT_FILTERS = [
  "agent_type",
  "source",
  "environments",
  "observe",
];

const AGENT_OPTIONS_VIEW = "options";

/**
 * What the list can be narrowed to; the keys are CONNECTED_AGENT_FILTERS.
 * @typedef {Partial<Record<"agent_type" | "source" | "environments" | "observe", string[]>>} ConnectedAgentFilters
 */

/**
 * One read of the list. `page` is 0-based, or "all" for every page at once.
 * @typedef {object} ConnectedAgentsQuery
 * @property {number | "all"} page
 * @property {number} [pageSize]
 * @property {string} [search]
 * @property {ConnectedAgentFilters | null} [filters]
 * @property {string} [ordering] a list column, "-" first for descending
 * @property {string} [view] "options" asks for the short rows a picker needs
 */

/** @param {ConnectedAgentsQuery} query */
export const connectedAgentsQueryKey = ({
  page,
  pageSize,
  search,
  filters,
  ordering,
  view,
}) => [
  "agents",
  "connected",
  {
    page,
    pageSize,
    search,
    filters,
    ...(ordering && { ordering }),
    ...(view && { view }),
  },
];

/**
 * The list takes a 1-based page; the table keeps a 0-based one. Unknown
 * params are a 400, so send only these.
 *
 * @param {ConnectedAgentsQuery & { page: number }} query
 */
export const buildConnectedAgentsParams = ({
  page,
  pageSize,
  search,
  filters,
  ordering,
  view,
}) => {
  const q = (search || "").trim();
  const params = {
    page: page + 1,
    limit: pageSize,
    ...(q && { search: q }),
    ...(ordering && { ordering }),
    ...(view && { view }),
  };
  CONNECTED_AGENT_FILTERS.forEach((key) => {
    if (filters?.[key]?.length) params[key] = filters[key];
  });
  return params;
};

/** @param {import("src/generated/api-contracts/api.schemas").AgentDefinitionListResponseApi} raw */
export const mapConnectedAgent = (raw) => ({
  id: raw.id,
  name: raw.agent_name,
  description: raw.description ?? null,
  modality: raw.agent_type ?? null,
  direction:
    raw.agent_type === "voice" && typeof raw.inbound === "boolean"
      ? raw.inbound
        ? "inbound"
        : "outbound"
      : null,
  agentKind: raw.agent_kind ?? null,
  provider: raw.provider ?? null,
  source: raw.source ?? null,
  latestLabel: raw.latest_version != null ? `v${raw.latest_version}` : null,
  versionCount: raw.version_count,
  observeProject: raw.observe_project
    ? { id: raw.observe_project.id, name: raw.observe_project.name }
    : null,
  environments: raw.environments,
  environmentCount: raw.environment_count,
  // Whether anything still tests it, listed here or not: the server keeps it if so.
  testedByEnvironment: !!raw.tested_by_environment,
  managedByEnvironment: !!raw.managed_by_environment,
  createdAt: raw.created_at ?? null,
  updatedAt: raw.updated_at ?? null,
});

/**
 * The generated client types this response as a bare array, but the server
 * sends the paginated envelope, so read it here rather than through it.
 *
 * @param {ConnectedAgentsQuery & { page: number }} args
 * @param {AbortSignal} [signal]
 * @returns {Promise<import("src/generated/api-contracts/api.schemas").AgentDefinitionListPaginatedResponseApi>}
 */
const fetchConnectedAgents = async (args, signal) => {
  const res = await axios.get(endpoints.agentDefinitions.list, {
    params: buildConnectedAgentsParams(args),
    paramsSerializer: paramsSerializer(),
    signal,
  });
  return res.data;
};

export const MAX_CONNECTED_AGENT_PAGES = 100;

/**
 * @param {Omit<ConnectedAgentsQuery, "page">} [query]
 * @param {AbortSignal} [signal]
 */
export const fetchAllConnectedAgents = async (
  { pageSize = 100, search, filters } = {},
  signal,
) => {
  /** @type {import("src/generated/api-contracts/api.schemas").AgentDefinitionListResponseApi[]} */
  const results = [];
  const seen = new Set();
  let total = 0;

  const loadPage = async (/** @type {number} */ page) => {
    if (page >= MAX_CONNECTED_AGENT_PAGES) return;
    const data = await fetchConnectedAgents(
      { page, pageSize, search, filters },
      signal,
    );
    if (page === 0) {
      total = data?.count ?? 0;
    }
    const pageResults = data?.results ?? [];
    pageResults.forEach((item) => {
      if (item?.id != null && seen.has(item.id)) return;
      if (item?.id != null) seen.add(item.id);
      results.push(item);
    });
    if (data?.next && pageResults.length > 0) {
      await loadPage(page + 1);
    }
  };

  await loadPage(0);
  return { results, count: total || results.length };
};

/**
 * @param {ConnectedAgentsQuery & { optionsOnly?: boolean }} query
 * @param {{
 *   refetchOnMount?: boolean | "always",
 *   refetchOnWindowFocus?: boolean,
 *   enabled?: boolean,
 *   staleTime?: number,
 * }} [options]
 */
export function useConnectedAgents(
  { page, pageSize, search, filters, ordering, optionsOnly = false },
  { refetchOnMount, refetchOnWindowFocus, enabled, staleTime } = {},
) {
  const view = optionsOnly ? AGENT_OPTIONS_VIEW : undefined;
  return useQuery({
    // ConnectedAgentsView shows a failed read as its own inline error, so it
    // raises no toast.
    meta: { errorHandled: true },
    queryKey: connectedAgentsQueryKey({
      page,
      pageSize,
      search,
      filters,
      ordering,
      view,
    }),
    queryFn: ({ signal }) =>
      page === "all"
        ? fetchAllConnectedAgents({ pageSize, search, filters }, signal)
        : fetchConnectedAgents(
            { page, pageSize, search, filters, ordering, view },
            signal,
          ),
    select: (
      /** @type {Pick<import("src/generated/api-contracts/api.schemas").AgentDefinitionListPaginatedResponseApi, "results" | "count">} */ d,
    ) => ({
      items: (d.results ?? []).map(mapConnectedAgent),
      total: d.count ?? 0,
    }),
    placeholderData: keepPreviousData,
    ...(refetchOnMount !== undefined && { refetchOnMount }),
    ...(refetchOnWindowFocus !== undefined && { refetchOnWindowFocus }),
    ...(enabled !== undefined && { enabled }),
    ...(staleTime !== undefined && { staleTime }),
  });
}

/**
 * The same list a page at a time, for a list that loads more as it scrolls.
 *
 * @param {Omit<ConnectedAgentsQuery, "page">} query
 */
export function useConnectedAgentsInfinite({ pageSize, search, filters }) {
  return useInfiniteQuery({
    queryKey: [
      ...connectedAgentsQueryKey({ page: "all", pageSize, search, filters }),
      "infinite",
    ],
    queryFn: ({ pageParam, signal }) =>
      fetchConnectedAgents(
        { page: pageParam, pageSize, search, filters },
        signal,
      ),
    initialPageParam: 0,
    getNextPageParam: (last, pages) => (last?.next ? pages.length : undefined),
    select: (d) => ({
      items: d.pages.flatMap((p) => (p.results ?? []).map(mapConnectedAgent)),
      total: d.pages[0]?.count ?? 0,
    }),
    placeholderData: keepPreviousData,
  });
}

export function useDeleteConnectedAgents() {
  return useMutation({
    meta: { errorHandled: true },
    mutationFn: (/** @type {string[]} */ agentIds) =>
      axios.delete(endpoints.agentDefinitions.delete, {
        data: { agent_ids: agentIds },
      }),
  });
}
