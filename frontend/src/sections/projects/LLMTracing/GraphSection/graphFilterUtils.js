import { FILTER_FOR_HAS_EVAL } from "../common";
import { isNativeColumnType } from "src/api/contracts/filter-contract";

// Shared by PrimaryGraph.jsx and GraphSection.jsx so the "created_at"
// literal and the default-date-entry construction exist in exactly one place.
export const CREATED_AT = "created_at";

const isNativeScopeFilter = (filter) =>
  isNativeColumnType(filter?.filter_config?.col_type || filter?.col_type);

export const isCreatedAtFilter = (f) =>
  f?.column_id === CREATED_AT && isNativeScopeFilter(f);

export const isProjectScopeFilter = (f) =>
  f?.column_id === "project_id" && isNativeScopeFilter(f);

// Default created_at entry derived from the date picker, added only when the
// combined filters don't already carry an explicit created_at filter.
export const buildDefaultDateEntry = (existingFilters, dateFilter) => {
  const hasDateFilter = (existingFilters || []).some(isCreatedAtFilter);
  const startDate = dateFilter?.dateFilter?.[0];
  const endDate = dateFilter?.dateFilter?.[1];
  if (hasDateFilter || !startDate || !endDate) return [];
  return [
    {
      column_id: CREATED_AT,
      filter_config: {
        filter_type: "datetime",
        filter_op: "between",
        filter_value: [
          new Date(startDate).toISOString(),
          new Date(endDate).toISOString(),
        ],
      },
    },
  ];
};

/**
 * Combine filters for the graph POST body.
 *
 * Keep the merge order stable so every visualization describes the same row
 * set as its grid: validated grid/saved-view filters, explicit graph filters,
 * Display filters, eval-only, then the date constraints. All explicit
 * created_at filters are preserved in source order so graphs intersect every
 * date bound consistently with the trace table.
 *
 * UI-only keys (the FE React-key `id`, etc.) are NOT stripped here — callers
 * pass the result through `toBackendFilters` (../common) at the POST
 * boundary, the single place that owns that concern.
 */
export const combineGraphFilters = ({
  filters,
  extraFilters,
  metricFilters,
  dateFilter,
  hasEvalFilter,
}) => {
  const merged = [
    ...(filters || []),
    ...(extraFilters || []),
    ...(metricFilters || []),
  ];
  const explicitDateFilters = merged.filter(isCreatedAtFilter);
  const nonDateFilters = merged.filter((filter) => !isCreatedAtFilter(filter));

  return [
    ...nonDateFilters,
    ...(hasEvalFilter ? [FILTER_FOR_HAS_EVAL] : []),
    ...(explicitDateFilters.length > 0
      ? explicitDateFilters
      : buildDefaultDateEntry([], dateFilter)),
  ];
};

// Which filter list hydrates the shared filter panel (ObserveToolbar):
// editing the Compare Graph's filters must show/overwrite compare filters,
// never the primary ones.
export const selectPanelGraphFilters = (
  filterTarget,
  extraFilters,
  compareExtraFilters,
) => (filterTarget === "compare" ? compareExtraFilters : extraFilters);

/**
 * Return the one project selected by a positive Project filter.
 *
 * Cross-project user detail has no route-level project id. Its property,
 * retained-attribute, and value catalogs can become project-scoped only after
 * the user chooses Project in the filter panel. Do not guess a scope for a
 * multi-project, negative, or otherwise non-equality predicate.
 */
export const singleProjectIdFromFilters = (filters) => {
  const projectFilters = (filters || []).filter(isProjectScopeFilter);
  if (projectFilters.length !== 1) return null;

  const config = projectFilters[0]?.filter_config || {};
  const operator = config.filter_op;
  if (!new Set(["equals", "is", "in"]).has(operator)) return null;

  const rawValue = config.filter_value;
  const values = (Array.isArray(rawValue) ? rawValue : [rawValue]).filter(
    (value) => typeof value === "string" && value.length > 0,
  );
  return values.length === 1 ? values[0] : null;
};

/**
 * Resolve topology scopes independently for the two compare panes.
 *
 * Project Observe routes have one authoritative route project. Cross-project
 * user detail has no such route scope, so each pane must supply its own single
 * positive Project filter. Never let the currently edited filter panel choose
 * the other pane's project.
 */
export const resolveAgentGraphProjectScopes = ({
  routeProjectId,
  primaryFilters,
  compareFilters,
}) => ({
  primaryProjectId:
    routeProjectId || singleProjectIdFromFilters(primaryFilters),
  compareProjectId:
    routeProjectId || singleProjectIdFromFilters(compareFilters),
});

const NON_FILTERABLE_AGENT_NODE_TYPES = new Set(["start", "end", "aggregate"]);

/**
 * Return true when an Agent Graph / Agent Path node represents a real span
 * type that can be turned into a `node_type` filter. Start/end sentinels and
 * folded overflow buckets (`is_aggregate: true` or `type: "aggregate"`) are
 * synthetic display nodes that match no spans.
 */
export const isFilterableAgentNode = (node) => {
  if (!node || typeof node !== "object") return false;
  if (node.is_aggregate === true) return false;
  if (typeof node.type !== "string" || node.type.trim().length === 0) {
    return false;
  }
  return !NON_FILTERABLE_AGENT_NODE_TYPES.has(node.type.trim().toLowerCase());
};

/**
 * Toggle the `node_type` extra filter for a clicked Agent Graph / Agent Path
 * node. Non-filterable nodes leave the existing filters unchanged.
 */
export const toggleAgentNodeTypeFilter = (extraFilters, nodeData) => {
  const current = Array.isArray(extraFilters) ? extraFilters : [];
  if (!isFilterableAgentNode(nodeData)) return current;
  const isSame = current.some(
    (f) =>
      f.column_id === "node_type" &&
      (Array.isArray(f.filter_config?.filter_value)
        ? f.filter_config.filter_value.includes(nodeData.type)
        : f.filter_config?.filter_value === nodeData.type),
  );
  const others = current.filter((f) => f.column_id !== "node_type");
  return isSame
    ? others
    : [
        ...others,
        {
          column_id: "node_type",
          filter_config: {
            filter_type: "text",
            filter_op: "in",
            filter_value: [nodeData.type],
          },
        },
      ];
};

/**
 * Build a node-click handler bound to one pane's filter setter so primary and
 * compare Agent Graph / Agent Path panes update only their own filter state.
 */
export const createAgentNodeClickHandler = (setPaneFilters) => (nodeData) => {
  if (!isFilterableAgentNode(nodeData)) return;
  setPaneFilters((prev) => toggleAgentNodeTypeFilter(prev, nodeData));
};
