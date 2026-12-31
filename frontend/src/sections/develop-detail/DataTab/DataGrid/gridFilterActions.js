import { getRandomId } from "src/utils/utils";
import {
  useDevelopFilterStore,
  useDevelopSelectedRowsStore,
} from "src/sections/develop-detail/states";
import { transformFilter, validateFilter } from "../DevelopFilters/common";

// One-click filters from headers, the stats popover and the cell context
// menu (G5, G7). They land in the existing filter panel's store, so they
// show as FilterChips and can be edited in the panel like any other filter.

const sameTarget = (a, b) =>
  a.columnId === b.columnId &&
  a.filterConfig.filterOp === b.filterConfig.filterOp;

/**
 * Add (or replace) one column filter and refresh the grid.
 * filterType: "text" | "number" | "boolean"; filterOp per filter-contract.
 */
export function addColumnFilter(
  api,
  { columnId, filterType, filterOp, filterValue },
) {
  const next = {
    id: getRandomId(),
    columnId,
    filterConfig: { filterType, filterOp, filterValue: filterValue ?? "" },
    _meta: { parentProperty: "" },
  };
  const prev = useDevelopFilterStore.getState().filters ?? [];
  const prevValid = prev.filter(validateFilter).map(transformFilter);
  const nextFilters = [
    ...prev.filter((f) => validateFilter(f) && !sameTarget(f, next)),
    next,
  ];
  const nextValid = nextFilters.filter(validateFilter).map(transformFilter);
  if (
    JSON.stringify(prevValid) !== JSON.stringify(nextValid) &&
    useDevelopSelectedRowsStore?.getState?.()?.selectAll
  ) {
    if (api && !api.isDestroyed?.()) {
      api.setServerSideSelectionState?.({ selectAll: false, toggledNodes: [] });
      api.deselectAll?.();
    }
    useDevelopSelectedRowsStore?.setState?.({
      selectAll: false,
      toggledNodes: [],
    });
  }
  useDevelopFilterStore.getState().setFilters(nextFilters);
  api?.onFilterChanged?.();
}

/** Display text of a cell value for `Filter to “…”` (clipped). */
export function filterValueText(value, max = 28) {
  if (value == null) return "";
  const text = typeof value === "string" ? value : JSON.stringify(value);
  const flat = text.replace(/\s+/g, " ").trim();
  return flat.length > max ? `${flat.slice(0, max - 1)}…` : flat;
}

/** The filter a header/stats action applies, or null. */
export function statsActionFilter(action, column) {
  const columnId = column?.id;
  if (!columnId) return null;
  switch (action) {
    case "failed":
      return {
        columnId,
        filterType: "text",
        filterOp: "equals",
        filterValue: "Failed",
      };
    case "below":
      return column?.stats?.threshold == null
        ? null
        : {
            columnId,
            filterType: "number",
            filterOp: "less_than",
            filterValue: column.stats.threshold,
          };
    case "empty":
      return {
        columnId,
        filterType: "text",
        filterOp: "is_null",
        filterValue: "",
      };
    default:
      return null;
  }
}
