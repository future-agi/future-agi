import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";

// The types a v1.68.0 server knows.
const V168_TYPES = ["llm", "code", "agent"];

/**
 * POST eval-templates/list/. A v1.68.0 server (the web app went live first, or
 * only the server was rolled back) refuses "dag" in `eval_type_not`, and any
 * page that holds a stored tree. So a request that leaves trees out is asked
 * once more, for the types that server knows.
 */
export async function postEvalsList(body) {
  const url = endpoints.develop.eval.listEvalTemplates;
  try {
    return await axios.post(url, body);
  } catch (error) {
    const { eval_type_not: leftOut, ...filters } = body.filters ?? {};
    const wanted = filters.eval_type?.length ? filters.eval_type : V168_TYPES;
    const types = wanted.filter(
      (type) => V168_TYPES.includes(type) && !leftOut?.includes(type),
    );
    if (
      error?.statusCode !== 400 ||
      !leftOut?.includes("dag") ||
      !types.length
    ) {
      throw error;
    }
    return axios.post(url, {
      ...body,
      filters: { ...filters, eval_type: types },
    });
  }
}

/**
 * Hook to fetch paginated eval template list with filtering and search.
 */
export function useEvalsList({
  page = 0,
  pageSize = 25,
  search = null,
  ownerFilter = "all",
  filters = null,
  filterCombinator = "and",
  sortBy = "updated_at",
  sortOrder = "desc",
  enabled = true,
} = {}) {
  return useQuery({
    queryKey: [
      "evals",
      "list",
      page,
      pageSize,
      search,
      ownerFilter,
      filters,
      filterCombinator,
      sortBy,
      sortOrder,
    ],
    queryFn: async () => {
      const { data } = await postEvalsList({
        page,
        page_size: pageSize,
        search: search || null,
        owner_filter: ownerFilter,
        filters,
        // "and" is the server's default, and a v1.68.0 server knows no other.
        ...(filterCombinator === "or" ? { filter_combinator: "or" } : {}),
        sort_by: sortBy,
        sort_order: sortOrder,
      });
      return data?.result;
    },
    enabled,
    keepPreviousData: true,
  });
}

/**
 * Hook to fetch 30-day chart data for a list of template IDs.
 * Called separately so the table renders instantly while charts load async.
 * Uses ClickHouse for fast analytics.
 */
export function useEvalsListCharts(templateIds = []) {
  return useQuery({
    queryKey: ["evals", "list-charts", ...templateIds],
    queryFn: async () => {
      if (!templateIds.length) {
        return {
          charts: {},
          query_complete: true,
          query_status: "complete",
          query_sampled: false,
          data_stale: false,
        };
      }
      const { data } = await axios.post(
        endpoints.develop.eval.listEvalTemplateCharts,
        { template_ids: templateIds },
      );
      const result = data?.result;

      // Keep the bounded-read contract alongside the chart payload. Dropping
      // these fields makes a cold degraded response (whose server-safe shape
      // contains zero-filled charts) indistinguishable from a genuine exact
      // zero. A stale cached chart is intentionally renderable, but only with
      // its stale label; a degraded/unmarked result is not chart data.
      if (!result || typeof result !== "object") {
        return {
          charts: {},
          query_complete: false,
          query_status: "degraded",
          query_sampled: false,
          query_error_code: "invalid_response",
          data_stale: false,
        };
      }
      const renderable =
        (result.query_complete === true &&
          result.query_status === "complete" &&
          result.query_sampled === false &&
          result.data_stale === false) ||
        (result.query_complete === false &&
          result.query_status === "stale" &&
          result.query_sampled === false &&
          result.data_stale === true);
      return {
        ...result,
        charts:
          renderable && result.charts && typeof result.charts === "object"
            ? result.charts
            : {},
      };
    },
    enabled: templateIds.length > 0,
    staleTime: 30 * 1000, // 30s — charts don't change frequently
  });
}

/**
 * Hook to bulk delete eval templates.
 * Invalidates the eval list cache on success.
 */
export function useBulkDeleteEvals() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (templateIds) => {
      const { data } = await axios.post(
        endpoints.develop.eval.bulkDeleteEvalTemplates,
        {
          template_ids: templateIds,
        },
      );
      return data?.result;
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["evals", "list"] });
    },
  });
}
