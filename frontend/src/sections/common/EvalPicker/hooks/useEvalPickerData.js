import { useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { useDebounce } from "src/hooks/use-debounce";
import axios, { endpoints } from "src/utils/axios";
import { matchesTagFilter } from "src/sections/evals/components/tagUtils";
import { useEvalsList } from "src/sections/evals/hooks/useEvalsList";
import { paramsSerializer } from "src/utils/utils";

/**
 * Map one raw eval from the old `getEvalsList(sourceId)` endpoint to the
 * picker row shape. The picker also consumes the typed
 * `eval-templates/list` endpoint whose serializer (EvalTemplateListItem)
 * emits snake_case, so this mapper emits the same snake_case shape; the
 * component then reads one canonical key set regardless of which endpoint
 * supplied the row.
 */
export function normalizeOldEndpointEval(e) {
  const owner = e.owner || (e.type === "futureagi_built" ? "system" : "user");
  const eval_type =
    e.eval_type ||
    (e.eval_template_tags?.includes("CODE_EVAL")
      ? "code"
      : e.eval_template_tags?.includes("AGENT_EVAL")
        ? "agent"
        : "llm");
  const created_by_name =
    e.created_by_name || (owner === "system" ? "System" : "User");
  const templateId = e.template_id || e.eval_template_id || e.id;
  return {
    // IMPORTANT: the picker's config/detail flow operates on eval
    // TEMPLATE ids, not user-eval binding ids. Old getEvalsList
    // returns both (`id` = user eval, `template_id` = template). Use
    // templateId as the canonical row id so opening the config drawer
    // fetches the correct eval detail and renders the right type.
    id: templateId,
    templateId,
    // Only already-attached UserEvalMetric rows carry a distinct
    // `template_id` from the backend; catalog rows (preset / custom
    // templates) return `id = template.id` with no `template_id`.
    // Forwarding `e.id` on catalog rows would cause EvaluationDrawer
    // to route "Add" clicks to /edit_and_run_user_eval/<template_id>
    // and 404 with "Eval not found" (TH-4533).
    userEvalId: e.template_id ? e.id : undefined,
    name: e.name || e.eval_template_name,
    template_type: e.template_type || "single",
    eval_type,
    output_type: e.output_type || e.output || "pass_fail",
    created_by_name,
    last_updated: e.updated_at || e.created_at,
    current_version: e.current_version || null,
    is_draft: e.is_draft || false,
    required_keys: e.eval_required_keys || e.required_keys || [],
    description: e.description,
    model: e.model || e.selected_model,
    owner,
    eval_template_tags: e.eval_template_tags,
    // integration S9b: a typed eval's judge calls a row (the run estimate).
    ...(e.judge_models ? { judge_models: e.judge_models } : {}),
    // Keep original for pass-through
    _original: e,
  };
}

// The old getEvalsList endpoint has no sort: the picker sorts its rows by
// the column the user picked (the same keys the templates endpoint sorts).
const SORT_KEYS = {
  name: (it) => String(it.name ?? "").toLowerCase(),
  last_updated: (it) => String(it.last_updated ?? ""),
  created_by_name: (it) => String(it.created_by_name ?? "").toLowerCase(),
};

/** Rows sorted by `sorting[0]` ({id, desc}); unknown ids keep the order. */
export function sortPickerItems(items, sorting) {
  const s = sorting?.[0];
  const key = s && SORT_KEYS[s.id];
  if (!key) return items;
  const dir = s.desc ? -1 : 1;
  return items
    .map((it, i) => [it, i])
    .sort(([a, i], [b, j]) => dir * key(a).localeCompare(key(b)) || i - j)
    .map(([it]) => it);
}

/**
 * Hook for fetching eval list data in the picker context.
 *
 * Uses the old getEvalsList endpoint (which returns ALL evals including system)
 * when a sourceId is available, falls back to listEvalTemplates otherwise.
 */
export function useEvalPickerData({
  sourceId = "",
  enabled = true,
  lockedFilters = null,
} = {}) {
  const [searchQuery, setSearchQuery] = useState("");
  const [page, setPage] = useState(0);
  const [pageSize, setPageSize] = useState(25);
  const [sorting, setSorting] = useState([{ id: "last_updated", desc: true }]);
  const [filters, setFilters] = useState(null);
  const [filterCombinator, setFilterCombinator] = useState("and");
  const debouncedSearch = useDebounce(searchQuery.trim(), 500);

  const ownerFilter = filters?.owner || "all";
  const apiFilters = useMemo(() => {
    const f = {};
    if (filters?.eval_type) f.eval_type = filters.eval_type;
    if (filters?.output_type) f.output_type = filters.output_type;
    // The Filter panel stores one type; the list API takes a list.
    if (filters?.template_type)
      f.template_type = Array.isArray(filters.template_type)
        ? filters.template_type
        : [filters.template_type];
    if (filters?.tags) f.tags = filters.tags;
    // Locked filters override and cannot be removed by the user.
    const lf = lockedFilters;
    if (lf?.eval_type) f.eval_type = lf.eval_type;
    if (lf?.eval_type_not) f.eval_type_not = lf.eval_type_not;
    if (lf?.output_type) f.output_type = lf.output_type;
    if (lf?.template_type) f.template_type = lf.template_type;
    return Object.keys(f).length > 0 ? f : null;
  }, [filters, lockedFilters]);

  // Use the old endpoint that returns ALL evals (system + user) when sourceId is available
  const oldEndpointQuery = useQuery({
    queryKey: ["eval-picker", "all-evals", sourceId, debouncedSearch],
    queryFn: async () => {
      const params = {};
      if (debouncedSearch) params.search_text = debouncedSearch;
      const { data } = await axios.get(
        endpoints.develop.eval.getEvalsList(sourceId),
        { params, paramsSerializer: paramsSerializer() },
      );
      return data?.result;
    },
    enabled: enabled && !!sourceId,
    keepPreviousData: true,
  });

  // Fallback to the new templates endpoint when no sourceId
  const SORT_FIELD_MAP = {
    name: "name",
    last_updated: "updated_at",
    created_by_name: "created_at",
  };
  const sortBy = sorting[0]
    ? SORT_FIELD_MAP[sorting[0].id] || "updated_at"
    : "updated_at";
  const sortOrder = sorting[0]?.desc ? "desc" : "asc";

  const hasLockedFilters = Boolean(
    lockedFilters &&
      (lockedFilters.eval_type?.length ||
        lockedFilters.eval_type_not?.length ||
        lockedFilters.output_type?.length ||
        lockedFilters.template_type?.length),
  );
  // On the templates endpoint (`!sourceId`), lockedFilters are merged into the
  // same `filters` payload that `filter_combinator=or` ORs together. Force AND
  // and disable OR whenever locked filters are active so locks are never dropped.
  const supportsOrCombinator = Boolean(sourceId) || !hasLockedFilters;
  const orDisabledReason = supportsOrCombinator
    ? undefined
    : "OR matching is disabled while required context filters are locked";
  const hasAlwaysAndFilter = Boolean(filters?.owner || filters?.search);
  const effectiveCombinator =
    !supportsOrCombinator || hasAlwaysAndFilter || filterCombinator !== "or"
      ? "and"
      : "or";

  const newEndpointQuery = useEvalsList({
    page,
    pageSize,
    // Match the eval library: the search box takes precedence over panel Name.
    search: debouncedSearch || filters?.search || null,
    ownerFilter,
    filters: apiFilters,
    filterCombinator: effectiveCombinator,
    sortBy,
    sortOrder,
    enabled: enabled && !sourceId,
  });

  // Normalize response — the old endpoint returns { evals: [...], evalRecommendations: [...] }
  // The new endpoint returns { items: [...], total: N }
  const isUsingOldEndpoint = !!sourceId;
  const rawData = isUsingOldEndpoint
    ? oldEndpointQuery.data
    : newEndpointQuery.data;
  const isLoading = isUsingOldEndpoint
    ? oldEndpointQuery.isLoading
    : newEndpointQuery.isLoading;
  const isFetching = isUsingOldEndpoint
    ? oldEndpointQuery.isFetching
    : newEndpointQuery.isFetching;

  // True while the user is typing (debounce window) or the server is fetching
  // results. `isLoading` only flips during the initial load because the
  // queries use keepPreviousData, so we expose this as the search-in-progress
  // signal for the input adornment.
  const isSearchPending = searchQuery.trim() !== debouncedSearch;
  const isSearching = isSearchPending || isFetching;

  const items = useMemo(() => {
    if (!rawData) return [];
    if (isUsingOldEndpoint) {
      // Old endpoint: { evals: [...] }. See `normalizeOldEndpointEval` above
      // for the field-mapping contract — backend returns snake_case and we
      // preserve it as snake_case (TH-6125 regression).
      const evals = rawData?.evals || [];
      return evals.map(normalizeOldEndpointEval);
    }
    // New endpoint already returns normalized items; still ensure the
    // picker has a stable templateId alias for edit/config flows.
    return (rawData?.items || []).map((item) => ({
      ...item,
      templateId:
        item.templateId || item.template_id || item.eval_template_id || item.id,
    }));
  }, [rawData, isUsingOldEndpoint]);

  // Client-side filtering for the old endpoint. The `getEvalsList(sourceId)`
  // API only accepts `search_text` — it ignores eval_type / output_type /
  // owner / template_type filters. Without this layer the Filter popover
  // looked like it did nothing in the dataset flow.
  const filteredItems = useMemo(() => {
    if (!isUsingOldEndpoint) return items;
    if (!filters && !lockedFilters) return items;
    const lf = lockedFilters;
    const evalTypes = lf?.eval_type || filters?.eval_type;
    const outputTypes = lf?.output_type || filters?.output_type;
    const templateTypes = lf?.template_type;
    const owner = filters?.owner;
    const templateType = filters?.template_type;
    const tags = filters?.tags;
    const nameMatch = filters?.search;
    return items.filter((it) => {
      // Locked filters, owner, and name search always apply with AND.
      if (lf?.eval_type_not?.includes(it.eval_type)) return false;
      if (lf?.eval_type?.length && !lf.eval_type.includes(it.eval_type))
        return false;
      if (lf?.output_type?.length && !lf.output_type.includes(it.output_type))
        return false;
      if (templateTypes?.length && !templateTypes.includes(it.template_type))
        return false;
      if (owner && owner !== "all" && it.owner !== owner) return false;
      if (
        nameMatch &&
        !it.name?.toLowerCase().includes(nameMatch.toLowerCase())
      )
        return false;

      const checks = [];
      if (!lf?.eval_type && evalTypes?.length) {
        checks.push(evalTypes.includes(it.eval_type));
      }
      if (!lf?.output_type && outputTypes?.length) {
        checks.push(outputTypes.includes(it.output_type));
      }
      if (!templateTypes?.length && templateType) {
        checks.push(it.template_type === templateType);
      }
      if (tags?.length) {
        checks.push(matchesTagFilter(it.eval_template_tags, tags));
      }
      if (!checks.length) return true;
      return effectiveCombinator === "or"
        ? checks.some(Boolean)
        : checks.every(Boolean);
    });
  }, [items, isUsingOldEndpoint, filters, lockedFilters, effectiveCombinator]);

  const total = isUsingOldEndpoint ? filteredItems.length : rawData?.total || 0;

  // Client-side sort + pagination for old endpoint (it returns all evals
  // at once, unsorted).
  const paginatedItems = useMemo(() => {
    if (!isUsingOldEndpoint) return filteredItems;
    const start = page * pageSize;
    return sortPickerItems(filteredItems, sorting).slice(
      start,
      start + pageSize,
    );
  }, [filteredItems, isUsingOldEndpoint, page, pageSize, sorting]);

  return {
    items: paginatedItems,
    total,
    isLoading,
    isSearching,
    searchQuery,
    setSearchQuery,
    page,
    setPage,
    pageSize,
    setPageSize,
    sorting,
    setSorting,
    filters,
    setFilters,
    filterCombinator: effectiveCombinator,
    setFilterCombinator,
    supportsOrCombinator,
    orDisabledReason,
  };
}
